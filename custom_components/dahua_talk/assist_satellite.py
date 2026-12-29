"""Camera audio transport and native Assist satellite with one-turn audio leases.

Supports two operating modes:
* Continuous wake-word mode (default): preserves upstream behavior where FFmpeg
  streams camera microphone audio into ``async_accept_pipeline_from_satellite``
  starting at ``PipelineStage.WAKE_WORD``.
* On-demand mode (``on_demand_mode=True``): keeps camera microphone FFmpeg closed
  while idle and opens capture only during explicit ``listen_and_respond`` calls.

Key guarantees:
* Cooperative cancellation and atomic generation/inhibition checks on every audio
  entry point (TTS, announce, wake sound, audio session).
* Progressive TTS streaming starting on ``INTENT_PROGRESS`` (``tts_start_streaming``)
  using the token announced in ``RUN_START``, with single fallback to ``TTS_END``.
* The caller supplies the native conversation ID and owns all conversation policy.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import struct
import threading
import time
from typing import Any

from homeassistant.components import tts
from homeassistant.components.assist_pipeline import (
    PipelineEvent,
    PipelineEventType,
    PipelineStage,
)
from homeassistant.components.assist_satellite import (
    AssistSatelliteAnnouncement,
    AssistSatelliteConfiguration,
    AssistSatelliteEntity,
    AssistSatelliteEntityFeature,
)
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.media_player import async_process_play_media_url
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import chat_session, entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DahuaTalkConfigEntry
from .const import DOMAIN, EVENT_SESSION, MIC_CHUNK, MIC_RATE
from .baichuan_gate import TalkChannelBusy
from .audio_timing import AudioTiming
from .error_logging import log_exception, log_stderr, redact_secrets
from .entity import DahuaTalkEntity
from .session_control import WavParseError
from .talk import TalkError

_LOGGER = logging.getLogger(__name__)

_TTS_THEM_GIAY = 5.0
_TTS_GOM_TOI_DA = 30.0
_TTS_STREAM_TOI_DA = 90.0
_TING_TOI_DA = 5.0
_THONG_BAO_TOI_DA = 300.0
_TING_DEM = 0.4
_CHO_FFMPEG_THOAT = 5.0
_CHO_GO_GIAY = 10.0
_LUOT_TOI_THIEU = 1.0
_NGHI_LOI_TOI_DA = 60.0
_LUOT_LOI_NHANH = 3.0
_CHO_O_CHON_GIAY = 30.0
_MIC_IM_GIAY = 10.0


def _supports_kwarg(fn: Any, name: str) -> bool:
    """Return True if callable accepts keyword argument ``name`` or ``**kwargs``."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


def tieng_ting(tan_so: int = 8000) -> bytes:
    """Generate a short two-tone ascending chime (C6 -> G6, ~0.3 s) in PCM16 mono."""
    ra = bytearray()
    for hz, giay in ((1047.0, 0.12), (1568.0, 0.18)):
        n = int(tan_so * giay)
        mem = int(tan_so * 0.01)
        for i in range(n):
            bao = min(1.0, i / mem, (n - 1 - i) / mem)
            ra += struct.pack(
                "<h",
                int(0.35 * 32767 * bao * math.sin(2 * math.pi * hz * i / tan_so)),
            )
    return bytes(ra)


def loc_mic(tang_db: float) -> str:
    """Build FFmpeg audio filter graph removing DC offset and optionally applying gain."""
    loc = "highpass=f=80"
    if tang_db > 0:
        loc += f",volume={tang_db:g}dB,alimiter=limit=0.9:attack=5:release=50:level=false"
    return loc


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DahuaTalkConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([DahuaTalkSatellite(entry)])


class DahuaTalkSatellite(DahuaTalkEntity, AssistSatelliteEntity):
    _attr_name = None
    _attr_supported_features = (
        AssistSatelliteEntityFeature.ANNOUNCE
        | AssistSatelliteEntityFeature.START_CONVERSATION
    )

    def __init__(self, entry: DahuaTalkConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}-satellite"
        self._data = entry.runtime_data
        self._hang: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
        self._dang_noi = False
        self._chan_ting = False
        self._tts_xong = asyncio.Event()
        self._co_tts = False
        self._tiep = False
        self._stopping = False

        # Continuous background loop and microphone process tracking.
        self._vong: asyncio.Task | None = None
        self._mic_proc: asyncio.subprocess.Process | None = None
        self._mo_lai_mic = False
        self._duoc_nghe = asyncio.Event()
        self._duoc_nghe.set()

        # Tracked playback/session tasks and cooperative abort signals.
        self._tts_task: asyncio.Task | None = None
        self._announce_task: asyncio.Task | None = None
        self._ting_task: asyncio.Task | None = None
        self._session_task: asyncio.Task | None = None
        self._session_mic_task: asyncio.Task | None = None
        self._session_abort: threading.Event | None = None
        self._active_abort: threading.Event = threading.Event()

        # Per-turn pipeline state for progressive TTS and 15+15 s silence handling.
        self._turn_gen: int = 0
        self._turn_correlation_id: str | None = None
        self._turn_session_id: str | None = None
        self._turn_abort: threading.Event = threading.Event()
        self._turn_tts_token: str | None = None
        self._turn_tts_streamable: bool = False
        self._tts_started_for_turn: bool = False
        self._vad_speech_started: bool = False
        self._last_stt_text: str | None = None
        self._loi_code: str | None = None
        self._loi_luot: str | None = None
        self._turn_audio_timing: AudioTiming | None = None
        self._last_audio_timing: dict[str, Any] | None = None

    # ── HA Satellite Configuration ────────────────────────────────────────────

    def _o_chon(self, khoa: str) -> str | None:
        ma = er.async_get(self.hass).async_get_entity_id(
            "select", DOMAIN, f"{self._entry.entry_id}-{khoa}"
        )
        st = self.hass.states.get(ma) if ma else None
        return ma if st is not None and st.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN) else None

    @property
    def pipeline_entity_id(self) -> str | None:
        return self._o_chon("pipeline")

    @property
    def vad_sensitivity_entity_id(self) -> str | None:
        return self._o_chon("vad_sensitivity")

    @property
    def tts_options(self) -> dict[str, Any] | None:
        # Keep the provider's native PCM properties. The incremental WAV reader
        # discovers rate/channels; Speaker adapts only at the camera boundary.
        # Requesting the camera rate here adds an unnecessary Core FFmpeg stage.
        return {tts.ATTR_PREFERRED_FORMAT: "wav"}

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose safe session, inhibition, and local talkback telemetry."""
        snap = self._data.session.snapshot(talk_channel_active=self._data.speaker.playing)
        snap["on_demand_mode"] = self._data.on_demand_mode
        snap["baichuan_gate_enabled"] = self._data.speaker.admission is not None
        if self._last_audio_timing is not None:
            snap["last_audio_timing"] = self._last_audio_timing
        return snap

    @callback
    def async_get_configuration(self) -> AssistSatelliteConfiguration:
        raise NotImplementedError

    async def async_set_configuration(self, config: AssistSatelliteConfiguration) -> None:
        raise NotImplementedError

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._stopping = False
        self._data.satellite_entity = self
        if self._data.mic_url and not self._data.on_demand_mode:
            self._start_continuous_loop()
        elif not self._data.mic_url:
            _LOGGER.info("%s: no mic URL — speaker/announce only", self.entity_id)
        else:
            _LOGGER.info("%s: on-demand mode active — mic closed while idle", self.entity_id)
        self.async_on_remove(self._data.listen_mute(self._khi_tat_mic))
        self.async_on_remove(self._data.listen_gain(self._khi_doi_tang))
        self.async_on_remove(self._data.listen_on_demand(self._khi_doi_on_demand))

    async def async_will_remove_from_hass(self) -> None:
        self._stopping = True
        self._data.satellite_entity = None
        await self.async_abort_session(reason="unload", already_claimed=False)
        await self._stop_continuous_loop()
        await super().async_will_remove_from_hass()

    def _start_continuous_loop(self) -> None:
        if self._vong is not None and not self._vong.done():
            return
        if not self._data.mic_url or self._data.on_demand_mode or self._stopping:
            return
        self._vong = self._entry.async_create_background_task(
            self.hass, self._chay(), f"{self.entity_id} listen"
        )

    async def _stop_continuous_loop(self) -> None:
        vong = self._vong
        self._vong = None
        if vong is not None and not vong.done():
            vong.cancel()
            _xong, con = await asyncio.wait({vong}, timeout=_CHO_GO_GIAY)
            if con:
                _LOGGER.warning(
                    "%s: listen loop did not stop within %.0f s",
                    self.entity_id,
                    _CHO_GO_GIAY,
                )

    def _loa_con_vang(self) -> bool:
        loa = self._data.speaker
        return loa.playing or time.monotonic() < loa.het_tieng + self._data.che_mic_giay

    @callback
    def _khi_tat_mic(self, tat: bool) -> None:
        if tat:
            self._cat_luot()

    @callback
    def _khi_doi_tang(self, _db: float) -> None:
        if self._mic_proc is not None and self._mic_proc.returncode is None:
            self._mo_lai_mic = True
            self._mic_proc.kill()

    @callback
    def _khi_doi_on_demand(self, enabled: bool) -> None:
        if enabled:
            if self._vong is not None and not self._vong.done():
                self._entry.async_create_background_task(
                    self.hass, self._stop_continuous_loop(), f"{self.entity_id} stop_loop"
                )
        else:
            if self._session_task is None or self._session_task.done():
                self._start_continuous_loop()
        if self.hass is not None and self.entity_id is not None:
            self.async_write_ha_state()

    @callback
    def _dung_doc_mic(self) -> None:
        self._duoc_nghe.clear()
        if self._mic_proc is not None and self._mic_proc.returncode is None:
            self._mo_lai_mic = True
            self._mic_proc.kill()

    @callback
    def _cat_luot(self) -> None:
        while not self._hang.empty():
            self._hang.get_nowait()
        self._hang.put_nowait(None)

    def _emit_session_event(
        self,
        event_name: str,
        *,
        generation: int | None = None,
        **payload: Any,
    ) -> None:
        """Emit session lifecycle event stamped with its originating generation (R09)."""
        origin_gen = self._data.session.audio_generation if generation is None else generation
        data = {
            "entity_id": self.entity_id,
            "event": event_name,
            "audio_generation": origin_gen,
            **payload,
        }
        self.hass.bus.async_fire(EVENT_SESSION, data)

    # ── Continuous Wake-Word Loop ─────────────────────────────────────────────

    async def _cho_o_chon(self) -> None:
        het = self.hass.loop.time() + _CHO_O_CHON_GIAY
        while self.hass.loop.time() < het and (
            self.pipeline_entity_id is None or self.vad_sensitivity_entity_id is None
        ):
            await asyncio.sleep(0.1)

    def _prepare_turn_state(
        self,
        generation: int,
        abort: threading.Event,
        *,
        correlation_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        self._turn_gen = generation
        self._turn_correlation_id = correlation_id
        self._turn_session_id = session_id
        self._turn_abort = abort
        self._turn_tts_token = None
        self._turn_tts_streamable = False
        self._tts_started_for_turn = False
        self._vad_speech_started = False
        self._last_stt_text = None
        self._last_intent_output = {}
        self._co_tts = False
        self._loi_code = None
        self._loi_luot = None
        self._tts_xong.clear()
        self._turn_audio_timing = AudioTiming(generation=generation,
            session_id=session_id, correlation_id=correlation_id)

    def _publish_audio_timing(self, timing: AudioTiming | None) -> None:
        if timing is None:
            return
        timing.mark("turn_finished")
        self._last_audio_timing = timing.snapshot()
        self.hass.bus.async_fire(f"{DOMAIN}_audio_timing", {
            "entity_id": self.entity_id, "timing": self._last_audio_timing})
        _LOGGER.info("%s: audio timing %s", self.entity_id, json.dumps(self._last_audio_timing))
        self.async_write_ha_state()

    async def _chay(self) -> None:
        await self._cho_o_chon()
        mic = self._entry.async_create_background_task(
            self.hass, self._doc_mic(), f"{self.entity_id} mic"
        )
        nghi_loi = 0.0
        loi_da_bao = None
        try:
            while not self._stopping and not self._data.on_demand_mode:
                if self._data.mic_muted or self._data.session.is_inhibited():
                    await asyncio.sleep(1)
                    continue
                bat_dau = PipelineStage.STT if self._tiep else PipelineStage.WAKE_WORD
                self._tiep = False
                turn_abort = threading.Event()
                self._active_abort = turn_abort
                self._prepare_turn_state(self._data.session.audio_generation, turn_abort)
                t0 = self.hass.loop.time()
                try:
                    await self.async_accept_pipeline_from_satellite(
                        audio_stream=self._luong_stt(), start_stage=bat_dau
                    )
                except asyncio.CancelledError:
                    # Distinguish real loop shutdown/unload from HA Core cancelling
                    # self._pipeline_task inside async_internal_start_conversation / announce.
                    current = asyncio.current_task()
                    if self._stopping or self._data.on_demand_mode or (
                        current is not None and current.cancelling() > 0
                    ):
                        raise
                    _LOGGER.debug(
                        "%s: pipeline task cancelled externally, keeping listen loop alive",
                        self.entity_id,
                    )
                    continue
                except Exception as exc:  # noqa: BLE001
                    log_exception(_LOGGER, f"{self.entity_id}: pipeline failed", exc)
                    self._loi_luot = str(exc) or type(exc).__name__
                if self._co_tts and self._loi_luot is None and not turn_abort.is_set():
                    await self._tts_xong.wait()
                if not self._dang_noi and self.state == "responding":
                    self.tts_response_finished()
                self._publish_audio_timing(self._turn_audio_timing)
                if self._tiep:
                    nghi_loi = 0.0
                    continue
                if self._loi_luot is not None and self.hass.loop.time() - t0 >= _LUOT_LOI_NHANH:
                    _LOGGER.debug(
                        "%s: pipeline run failed after listening (%s) — listening again",
                        self.entity_id,
                        self._loi_luot,
                    )
                    self._loi_luot = None
                if self._loi_luot is not None:
                    nghi_loi = min(_NGHI_LOI_TOI_DA, max(5.0, nghi_loi * 2))
                    if self._loi_luot != loi_da_bao:
                        loi_da_bao = self._loi_luot
                        _LOGGER.warning(
                            "%s: Assist pipeline error (%s) — retrying every %.0f s. "
                            "Check the pipeline selected for this camera (wake word "
                            "engine, STT, TTS).",
                            self.entity_id,
                            self._loi_luot,
                            nghi_loi,
                        )
                    self._dung_doc_mic()
                    try:
                        await asyncio.sleep(nghi_loi)
                    finally:
                        self._duoc_nghe.set()
                    continue
                nghi_loi, loi_da_bao = 0.0, None
                con = _LUOT_TOI_THIEU - (self.hass.loop.time() - t0)
                if con > 0:
                    await asyncio.sleep(con)
        finally:
            mic.cancel()
            done, pending = await asyncio.wait({mic}, timeout=_CHO_FFMPEG_THOAT)
            if done:
                await asyncio.gather(*done, return_exceptions=True)
            if pending:
                _LOGGER.warning("%s: microphone task did not stop within %.0f s", self.entity_id, _CHO_FFMPEG_THOAT)

    async def _luong_stt(self):
        while not self._hang.empty():
            self._hang.get_nowait()
        while (khuc := await self._hang.get()) is not None:
            yield khuc

    async def _doc_mic(self) -> None:
        while True:
            try:
                await self._mot_lan_doc_mic()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                _LOGGER.exception("%s: mic reader failed, reopening", self.entity_id)
                await asyncio.sleep(2)

    async def _mot_lan_doc_mic(self) -> None:
        await self._duoc_nghe.wait()
        lenh = [
            get_ffmpeg_manager(self.hass).binary,
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        if self._data.mic_url.lower().startswith("rtsp://"):
            lenh += ["-rtsp_transport", "tcp"]
        lenh += [
            "-i",
            self._data.mic_url,
            "-vn",
            "-af",
            loc_mic(self._data.mic_gain_db),
            "-ac",
            "1",
            "-ar",
            str(MIC_RATE),
            "-f",
            "s16le",
            "pipe:",
        ]
        proc = self._mic_proc = await asyncio.create_subprocess_exec(
            *lenh,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stderr = getattr(proc, "stderr", None)
        stderr_task = (asyncio.create_task(log_stderr(
            stderr, _LOGGER, f"{self.entity_id}: FFmpeg microphone",
            lambda: self._stopping or self._mo_lai_mic)) if stderr is not None else None)
        _LOGGER.debug(
            "%s: mic reader started (ffmpeg pid %s)",
            self.entity_id,
            getattr(proc, "pid", None),
        )
        try:
            while True:
                try:
                    khuc = await asyncio.wait_for(
                        proc.stdout.readexactly(MIC_CHUNK), _MIC_IM_GIAY
                    )
                except TimeoutError as exc:
                    log_exception(_LOGGER, f"{self.entity_id}: no audio from mic for {_MIC_IM_GIAY:.0f} s, reopening", exc)
                    break
                if (
                    self._dang_noi
                    or self._chan_ting
                    or self._data.mic_muted
                    or self._loa_con_vang()
                ):
                    continue
                if self._hang.full():
                    self._hang.get_nowait()
                self._hang.put_nowait(khuc)
        except asyncio.IncompleteReadError as exc:
            if not self._mo_lai_mic:
                log_exception(_LOGGER, f"{self.entity_id}: microphone stream ended", exc)
        finally:
            if proc.returncode is None:
                proc.kill()
            try:
                async with asyncio.timeout(_CHO_FFMPEG_THOAT):
                    await proc.wait()
            except TimeoutError as exc:
                log_exception(_LOGGER, f"{self.entity_id}: microphone cleanup timed out", exc)
                _LOGGER.warning(
                    "%s: mic ffmpeg did not exit %.0f s after kill, reopening anyway",
                    self.entity_id,
                    _CHO_FFMPEG_THOAT,
                )
            if self._mic_proc is proc:
                self._mic_proc = None
            if proc.returncode is None and stderr_task is not None:
                stderr_task.cancel()
            stderr_result = await asyncio.gather(stderr_task, return_exceptions=True) if stderr_task else []
            if stderr_result and isinstance(stderr_result[0], Exception):
                log_exception(_LOGGER, f"{self.entity_id}: microphone stderr reader failed", stderr_result[0])
        if self._mo_lai_mic:
            self._mo_lai_mic = False
        else:
            await asyncio.sleep(2)

    # ── Pipeline Events & Progressive TTS ─────────────────────────────────────

    def _start_tts_if_needed(self, token: str | None) -> bool:
        """Start TTS playback once per turn if generation is still current."""
        if self._tts_started_for_turn or not token:
            return False
        if self._turn_abort.is_set() or not self._data.session.is_generation_current(
            self._turn_gen
        ):
            self._tts_xong.set()
            return False
        luong = tts.async_get_stream(self.hass, token)
        if luong is None:
            return False
        self._tts_started_for_turn = True
        if self._turn_audio_timing is not None:
            self._turn_audio_timing.mark("tts_requested")
        self._co_tts = True
        self._data.session.phase = "responding"
        self._emit_session_event(
            "speaking",
            generation=self._turn_gen,
            correlation_id=self._turn_correlation_id,
            session_id=self._turn_session_id,
        )
        self._tts_task = self._entry.async_create_background_task(
            self.hass,
            self._phat_tts(luong, self._turn_gen, self._turn_abort, self._turn_audio_timing),
            f"{self.entity_id} tts",
        )
        return True

    def on_pipeline_event(self, event: PipelineEvent) -> None:
        data = event.data or {}
        timing = self._turn_audio_timing
        if timing is not None:
            if event.type is PipelineEventType.RUN_START:
                timing.context(pipeline_id=data.get("pipeline"), conversation_id=data.get("conversation_id"))
                timing.mark("run_start")
            elif event.type is PipelineEventType.STT_END:
                timing.mark("stt_end")
            elif event.type is PipelineEventType.INTENT_START:
                timing.mark("intent_start")
            elif event.type is PipelineEventType.INTENT_END:
                timing.mark("intent_end")
            elif event.type is PipelineEventType.INTENT_PROGRESS and (data.get("chat_log_delta") or {}).get("content"):
                timing.mark("first_text")
        if event.type is PipelineEventType.RUN_START:
            tts_out = data.get("tts_output") or {}
            self._turn_tts_token = tts_out.get("token")
            self._turn_tts_streamable = bool(tts_out.get("stream_response"))
        elif event.type is PipelineEventType.WAKE_WORD_END:
            if data.get("wake_word_output") and self._data.ting:
                self._chan_ting = True
                self._ting_task = self._entry.async_create_background_task(
                    self.hass,
                    self._phat_ting(self._turn_gen, self._turn_abort),
                    f"{self.entity_id} ting",
                )
        elif event.type is PipelineEventType.STT_START:
            if not self._turn_abort.is_set() and self._data.session.is_generation_current(
                self._turn_gen
            ):
                self._emit_session_event(
                    "stt_listening",
                    generation=self._turn_gen,
                    correlation_id=self._turn_correlation_id,
                    session_id=self._turn_session_id,
                )
        elif event.type is PipelineEventType.STT_VAD_START:
            self._vad_speech_started = True
        elif event.type is PipelineEventType.STT_END:
            stt_out = data.get("stt_output") or {}
            self._last_stt_text = stt_out.get("text")
            if not self._turn_abort.is_set() and self._data.session.is_generation_current(
                self._turn_gen
            ):
                self._emit_session_event(
                    "processing",
                    generation=self._turn_gen,
                    correlation_id=self._turn_correlation_id,
                    session_id=self._turn_session_id,
                )
        elif event.type is PipelineEventType.INTENT_START:
            if not self._turn_abort.is_set() and self._data.session.is_generation_current(
                self._turn_gen
            ):
                self._emit_session_event(
                    "processing",
                    generation=self._turn_gen,
                    correlation_id=self._turn_correlation_id,
                    session_id=self._turn_session_id,
                )
        elif event.type is PipelineEventType.INTENT_PROGRESS:
            if data.get("tts_start_streaming") and self._turn_tts_token:
                self._start_tts_if_needed(self._turn_tts_token)
        elif event.type is PipelineEventType.INTENT_END:
            ra = data.get("intent_output") or {}
            self._last_intent_output = ra
            self._tiep = bool(ra.get("continue_conversation"))
        elif event.type is PipelineEventType.TTS_START:
            if (
                not self._tts_started_for_turn
                and not self._turn_abort.is_set()
                and self._data.session.is_generation_current(self._turn_gen)
            ):
                self._emit_session_event(
                    "speaking",
                    generation=self._turn_gen,
                    correlation_id=self._turn_correlation_id,
                    session_id=self._turn_session_id,
                )
        elif event.type is PipelineEventType.TTS_END:
            if self._tts_started_for_turn:
                return
            ra = data.get("tts_output") or {}
            token = ra.get("token") or self._turn_tts_token
            if not self._start_tts_if_needed(token):
                self._tts_xong.set()
        elif event.type is PipelineEventType.ERROR:
            if data.get("code") not in ("stt-no-text-recognized", "stt-no-speech"):
                _LOGGER.error("%s: Assist pipeline error: %s", self.entity_id, redact_secrets(str(data)))
            self._loi_code = str(data.get("code") or "") or None
            self._loi_luot = str(data.get("message") or data.get("code") or "error")
            if not self._tts_started_for_turn:
                self._tts_xong.set()

    async def _phat_ting(
        self, expected_gen: int, abort: threading.Event
    ) -> None:
        if abort.is_set() or not self._data.session.is_generation_current(expected_gen):
            self._chan_ting = False
            return
        loa = self._data.speaker
        phat: asyncio.Task | None = None
        try:
            ts = loa.tan_so
            pcm = tieng_ting(ts)

            async def _mot():
                yield pcm

            async with asyncio.timeout(_TING_TOI_DA):
                truoc = loa.het_tieng
                coro = (
                    loa.async_play_pcm(_mot(), ts, huy=abort)
                    if _supports_kwarg(loa.async_play_pcm, "huy")
                    else loa.async_play_pcm(_mot(), ts)
                )
                phat = self.hass.async_create_task(coro)
                while not phat.done() and loa.het_tieng == truoc and not abort.is_set():
                    await asyncio.sleep(0.02)
                con = loa.het_tieng + _TING_DEM - time.monotonic()
                if loa.het_tieng != truoc and con > 0 and not abort.is_set():
                    await asyncio.sleep(con)
                self._chan_ting = False
                await phat
        except (TalkError, OSError, TimeoutError) as exc:
            if not isinstance(exc, TalkChannelBusy):
                log_exception(_LOGGER, f"{self.entity_id}: wake sound failed", exc)
        finally:
            self._chan_ting = False
            if phat is not None and not phat.done():
                phat.cancel()
            if self._ting_task is asyncio.current_task():
                self._ting_task = None

    async def _phat_tts(
        self,
        luong: tts.ResultStream,
        expected_gen: int | None = None,
        abort: threading.Event | None = None,
        timing: AudioTiming | None = None,
    ) -> None:
        if expected_gen is None:
            expected_gen = self._data.session.audio_generation
        if abort is None:
            abort = threading.Event()
        if abort.is_set() or not self._data.session.is_generation_current(expected_gen):
            self._tts_xong.set()
            return
        self._dang_noi = True
        try:
            ext = str(getattr(luong, "extension", "wav") or "wav").lower()
            if ext == "wav":
                async with asyncio.timeout(_TTS_STREAM_TOI_DA):
                    await self._data.speaker.async_play_wav_stream(
                        self._tts_chunks(luong), huy=abort,
                        **({"timing": timing} if timing is not None and _supports_kwarg(
                            self._data.speaker.async_play_wav_stream, "timing") else {})
                    )
            else:
                async with asyncio.timeout(_TTS_GOM_TOI_DA):
                    wav = b"".join([k async for k in luong.async_stream_result()])
                if not abort.is_set() and self._data.session.is_generation_current(expected_gen):
                    async with asyncio.timeout(len(wav) / 16000 + _TTS_THEM_GIAY + 10):
                        await self._data.speaker.async_play_wav(wav, huy=abort)
        except (TalkError, WavParseError, OSError, TimeoutError) as exc:
            if not abort.is_set():
                if not isinstance(exc, TalkChannelBusy):
                    log_exception(_LOGGER, f"{self.entity_id}: reply playback failed", exc)
        finally:
            self._dang_noi = False
            self.tts_response_finished()
            self._tts_xong.set()
            if self._tts_task is asyncio.current_task():
                self._tts_task = None

    async def _tts_chunks(self, stream):
        """Bound producer inactivity while requesting, not playing, each chunk."""
        iterator = aiter(stream.async_stream_result())
        try:
            while True:
                try:
                    async with asyncio.timeout(_TTS_GOM_TOI_DA):
                        chunk = await anext(iterator)
                except StopAsyncIteration:
                    break
                yield chunk
        finally:
            if hasattr(iterator, "aclose"):
                await iterator.aclose()

    async def _wait_echo_mask(self, abort: threading.Event) -> None:
        """Wait for post-speech echo mask cooperatively so aborts never stall."""
        deadline = self._data.speaker.het_tieng + self._data.che_mic_giay
        while not abort.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.05, remaining))

    # ── Standard Assist Satellite Actions ─────────────────────────────────────

    async def async_announce(self, announcement: AssistSatelliteAnnouncement) -> None:
        if self._data.session.is_inhibited():
            _LOGGER.debug("%s: announce rejected while inhibited", self.entity_id)
            return
        gen = self._data.session.audio_generation
        abort = threading.Event()
        self._active_abort = abort
        task = asyncio.current_task()
        self._announce_task = task
        self._dang_noi = True
        try:
            if announcement.tts_token and (
                luong := tts.async_get_stream(self.hass, announcement.tts_token)
            ):
                ext = str(getattr(luong, "extension", "wav") or "wav").lower()
                if ext == "wav":
                    async with asyncio.timeout(_TTS_STREAM_TOI_DA):
                        await self._data.speaker.async_play_wav_stream(
                            self._tts_chunks(luong), huy=abort
                        )
                else:
                    async with asyncio.timeout(_TTS_GOM_TOI_DA):
                        wav = b"".join([k async for k in luong.async_stream_result()])
                    if not abort.is_set() and self._data.session.is_generation_current(gen):
                        async with asyncio.timeout(len(wav) / 16000 + _TTS_THEM_GIAY + 10):
                            await self._data.speaker.async_play_wav(wav, huy=abort)
            elif announcement.media_id:
                url = async_process_play_media_url(self.hass, announcement.media_id)
                async with asyncio.timeout(_THONG_BAO_TOI_DA):
                    play_fn = self._data.speaker.async_play_url
                    if _supports_kwarg(play_fn, "huy"):
                        await play_fn(url, huy=abort)
                    else:
                        await play_fn(url)
        except (TalkError, WavParseError, OSError, TimeoutError) as exc:
            if not abort.is_set():
                if not isinstance(exc, TalkChannelBusy):
                    log_exception(_LOGGER, f"{self.entity_id}: announcement playback failed", exc)
        finally:
            self._dang_noi = False
            if self._announce_task is task:
                self._announce_task = None

    async def async_start_conversation(
        self, start_announcement: AssistSatelliteAnnouncement
    ) -> None:
        if self._data.session.is_inhibited():
            _LOGGER.debug("%s: start_conversation rejected while inhibited", self.entity_id)
            return
        await self.async_announce(start_announcement)
        if self._data.session.is_inhibited() or self._active_abort.is_set():
            return
        self._tiep = True
        self._cat_luot()

    # ── Generic Audio Sessions & Atomic Abort ────────────────────────────────

    async def async_abort_session(
        self,
        reason: str = "human_takeover",
        generation: int | None = None,
        *,
        already_claimed: bool = False,
        origin_generation: int | None = None,
        correlation_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Immediately abort active session, pipeline, TTS, announce, wake sound, and mic."""
        state = self._data.session
        if origin_generation is None:
            origin_generation = state.audio_generation
            correlation_id = state.active_correlation_id
            session_id = state.active_session_id
        if not already_claimed:
            generation = self._data.session.claim_inhibit(0.0, reason=reason)
        if self._session_abort is not None:
            self._session_abort.set()
        self._active_abort.set()
        self._turn_abort.set()
        self._tiep = False
        self._data.speaker.trigger_abort_now()
        self._cat_luot()

        tasks = [
            t
            for t in (
                self._session_task,
                self._session_mic_task,
                self._tts_task,
                self._announce_task,
                self._ting_task,
            )
            if t is not None and not t.done() and t is not asyncio.current_task()
        ]
        for task in tasks:
            task.cancel()

        if self._mic_proc is not None and self._mic_proc.returncode is None:
            self._mo_lai_mic = True
            self._mic_proc.kill()

        cancel_pipeline = getattr(self, "_cancel_running_pipeline", None)
        if callable(cancel_pipeline):
            try:
                await cancel_pipeline()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("%s: _cancel_running_pipeline raised", self.entity_id, exc_info=True)

        if tasks:
            await asyncio.wait(tasks, timeout=_CHO_FFMPEG_THOAT)

        self._dang_noi = False
        self._chan_ting = False
        self._tts_xong.set()
        if self.state == "responding":
            self.tts_response_finished()
        self._emit_session_event(
            "aborted",
            generation=origin_generation,
            reason=reason,
            correlation_id=correlation_id,
            session_id=session_id,
        )
        self.async_write_ha_state()
        return {"generation": generation, "reason": reason}

    @callback
    def request_human_priority(self, reason: str, generation: int,
                               correlation_id: str | None, session_id: str | None) -> None:
        """Invalidate this automated turn when admission yields to another caller."""
        if self._active_abort is not None:
            self._active_abort.set()
        self._emit_session_event("aborted", reason=reason, generation=generation,
                                 correlation_id=correlation_id, session_id=session_id)
        self.async_write_ha_state()

    async def async_begin_audio_session(
        self, *, session_id: str, correlation_id: str | None = None,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """Acquire a technical audio lease; callers own conversation policy."""
        if self._data.session.active_session_id is not None:
            return {"started": False, "reason": "session_active",
                    "generation": self._data.session.audio_generation}
        gen = self._data.session.try_begin_session(
            session_id=session_id, correlation_id=correlation_id,
            expected_generation=expected_generation,
        )
        if gen is None:
            return {"started": False, "reason": self._data.session.last_end_reason,
                    "generation": self._data.session.audio_generation}
        self._emit_session_event("started", generation=gen,
                                 correlation_id=correlation_id, session_id=session_id)
        self.async_write_ha_state()
        return {"started": True, "generation": gen, "session_id": session_id}

    async def async_listen_and_respond(
        self, *, session_id: str, expected_generation: int,
        conversation_id: str | None = None, extra_system_prompt: str | None = None,
    ) -> dict[str, Any]:
        """Run exactly one native STT/intent/TTS turn, returning raw Assist output."""
        state = self._data.session
        if (state.active_session_id != session_id
                or not state.is_generation_current(expected_generation)
                or state.is_inhibited()):
            return {"started": False, "reason": "stale_or_inhibited",
                    "generation": state.audio_generation}
        if self._session_task is not None and not self._session_task.done():
            return {"started": False, "reason": "turn_active",
                    "generation": state.audio_generation}
        # context was added in HA 2026.12; older supported releases accept only CID.
        session_kwargs = ({"context": None} if "context" in inspect.signature(
            chat_session.async_get_chat_session).parameters else {})
        with chat_session.async_get_chat_session(self.hass, conversation_id, **session_kwargs) as sess:
            cid = sess.conversation_id
        self._conversation_id = cid
        self._extra_system_prompt = extra_system_prompt
        abort = threading.Event()
        self._session_abort = self._active_abort = abort
        task = self._entry.async_create_background_task(
            self.hass, self._run_audio_turn(expected_generation, abort, session_id, cid),
            f"{self.entity_id} audio_turn",
        )
        self._session_task = task
        try:
            return await task
        except asyncio.CancelledError:
            abort.set()
            return {"started": True, "conversation_id": cid, "aborted": True,
                    "generation": expected_generation, "error_code": "cancelled"}

    async def _run_audio_turn(
        self, gen: int, abort: threading.Event, session_id: str, conversation_id: str,
    ) -> dict[str, Any]:
        """Bridge a single native pipeline turn without application decisions."""
        mic_task = None
        self._tiep = False
        self._prepare_turn_state(
            gen, abort, correlation_id=self._data.session.active_correlation_id, session_id=session_id,
        )
        timing = self._turn_audio_timing
        try:
            self._data.session.phase = "listening"
            self.async_write_ha_state()
            if self._data.mic_url and (self._vong is None or self._vong.done()):
                self._duoc_nghe.set()
                mic_task = self._entry.async_create_background_task(
                    self.hass, self._doc_mic(), f"{self.entity_id} turn_mic",
                )
                self._session_mic_task = mic_task
            await self.async_accept_pipeline_from_satellite(
                audio_stream=self._luong_stt(), start_stage=PipelineStage.STT,
            )
            if self._co_tts and self._loi_luot is None and not abort.is_set():
                await self._tts_xong.wait()
            if not abort.is_set():
                await self._wait_echo_mask(abort)
        except asyncio.CancelledError:
            abort.set()
        except Exception as exc:  # noqa: BLE001
            log_exception(_LOGGER, f"{self.entity_id}: audio turn failed", exc)
            self._loi_code = "pipeline-exception"
            self._loi_luot = str(exc) or type(exc).__name__
        finally:
            if mic_task is not None and not mic_task.done():
                mic_task.cancel()
                await asyncio.wait({mic_task}, timeout=_CHO_FFMPEG_THOAT)
            if self._session_mic_task is mic_task:
                self._session_mic_task = None
            if self._mic_proc is not None and self._mic_proc.returncode is None:
                self._mo_lai_mic = True
                self._mic_proc.kill()
            self._dang_noi = False
            if self.state == "responding":
                self.tts_response_finished()
            if self._session_task is asyncio.current_task():
                self._session_task = None
            if self._session_abort is abort:
                self._session_abort = None
        self._publish_audio_timing(timing)
        result = {
            "started": True, "generation": gen, "session_id": session_id,
            "conversation_id": conversation_id,
            "stt_text": self._last_stt_text or "",
            "intent_output": self._last_intent_output,
            "continue_conversation": self._tiep,
            "speech_started": self._vad_speech_started,
            "error_code": self._loi_code, "error": self._loi_luot,
            "aborted": abort.is_set() or not self._data.session.is_generation_current(gen),
            "audio_timing": timing.snapshot() if timing is not None else None,
        }
        self._emit_session_event(
            "turn_completed", generation=gen,
            correlation_id=self._turn_correlation_id, session_id=session_id,
        )
        self.async_write_ha_state()
        return result

    async def async_end_audio_session(
        self, *, session_id: str, expected_generation: int, reason: str = "completed",
    ) -> dict[str, Any]:
        """Release only the caller's current lease; stale callers cannot end another."""
        state = self._data.session
        if (state.active_session_id != session_id
                or not state.is_generation_current(expected_generation)):
            return {"released": False, "reason": "stale_session"}
        if self._session_task is not None and not self._session_task.done():
            return {"released": False, "reason": "turn_active"}
        correlation_id = state.active_correlation_id
        state.finish_session(expected_generation, reason)
        self._emit_session_event(
            "finished", generation=expected_generation,
            correlation_id=correlation_id, session_id=session_id, end_reason=reason,
        )
        self.async_write_ha_state()
        return {"released": True, "generation": expected_generation}
