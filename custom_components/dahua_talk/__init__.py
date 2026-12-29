"""Assist Camera (domain dahua_talk) — turns camera mic and speaker (Imou/Dahua, EZVIZ, ONVIF) into an HA Assist satellite and speaker.

Each camera is a config entry that creates:

* ``assist_satellite`` — listens to the camera mic, runs HA's Assist pipeline (wake word,
  STT, intent handling, TTS reply), plays replies to the camera speaker; supports
  follow-up conversation when the reply asks a question; ``assist_satellite.announce`` plays announcements.
* ``media_player`` — plays ``tts.speak`` / ``media_player.play_media`` to the camera speaker.
* Pipeline selector, end-of-speech sensitivity selector, mic mute switch, and mic gain control.
* Intercom: phone mic via the WebRTC Camera card (go2rtc) -> camera speaker; service
  ``dahua_talk.get_intercom_source`` returns the line to paste into go2rtc.yaml — RTSP source on port 8557
  (Opus -> 16 kHz, ``rtsp_intercom``), or the 8 kHz ``exec:`` line when HA lacks an Opus decoder.

Speaker audio goes over camera port 37777 (Dahua talk protocol), or over RTSP/ONVIF
backchannel for EZVIZ/Hikvision/ONVIF cameras (``rtsp_talk``). The mic reads from a URL
(go2rtc stream or RTSP) using HA's ffmpeg. No external services beyond HA are required.
"""

from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import urlsplit
from dataclasses import dataclass, field
import math
import logging

import voluptuous as vol

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME,
                                 EVENT_HOMEASSISTANT_STOP, Platform)
from homeassistant.core import (Event, HomeAssistant, ServiceCall, ServiceResponse,
                                SupportsResponse, callback)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.storage import Store

from .const import (CONF_MIC_URL, CONF_RTSP_PATH, CONF_TALK, DEFAULT_PORT, DEFAULT_RTSP_PATH,
                    DOMAIN, EVENT_ENTRY_LOADED, HIK_SDK_DIR, TALK_HIK, TALK_RTSP)
from .intercom import CONF_INTERCOM_KEY, IntercomView, go2rtc_source
from .hik_talk import MoPhienHik
from .http_talk import MoPhienImou
from .rtsp_intercom import MayChuBoDam, go2rtc_rtsp_source
from .rtsp_talk import RtspTalkSession
from .const import (CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC, RTSP_PROFILE_REOLINK_PCMU,
                    RTSP_PROFILE_REOLINK_HYBRID)
from .baichuan_gate import BaichuanGate
from .session_control import SessionStateManager
from .speaker import Speaker
from .error_logging import log_exception

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [Platform.ASSIST_SATELLITE, Platform.MEDIA_PLAYER, Platform.NUMBER, Platform.SELECT,
             Platform.SWITCH]


@dataclass
class DahuaTalkData:
    speaker: Speaker
    mic_url: str
    mic_muted: bool = False
    #: Mic gain (dB) applied before feeding the pipeline — camera mics are quiet and may miss
    #: wake word at 3 m (measured: needs +18 dB). Close speech works better at 0 dB (measured
    #: 2026-09-26: okay_nabu 5/6 at 0 dB vs 1/6 at +30 dB) — defaults to 0.
    mic_gain_db: float = 0.0
    #: Play a chime on the speaker when wake word is detected so the caller knows it is listening (separate switch).
    ting: bool = True
    #: Seconds to mute the satellite mic after the last speaker packet (camera speaker latency + room echo). Issue
    #: #3 (2026-09-29): EZVIZ via HCNetSDK re-enabled its mic while the speaker was still playing, feeding the reply
    #: tail back into the mic and self-waking 9 times in 6 min. Defaults by talk path (``che_mic_mac_dinh``), tunable per camera.
    che_mic_giay: float = 0.5
    #: On-demand mode: keep mic FFmpeg closed while idle; only capture during explicit sessions.
    on_demand_mode: bool = False
    #: Auto-resume long background music on unexpected talk drop (disable for concierge/doorbell).
    auto_resume_playback: bool = True
    #: Synchronous session generation, inhibition, and native conversation reference owner.
    session: SessionStateManager = field(default_factory=SessionStateManager)
    inhibit_store: Store | None = None
    player_entity: Any = None
    satellite_entity: Any = None
    _nghe_doi: list = field(default_factory=list)
    _nghe_tang: list = field(default_factory=list)
    _mode_listeners: list = field(default_factory=list)

    @callback
    def set_mic_muted(self, tat: bool) -> None:
        self.mic_muted = tat
        for ham in list(self._nghe_doi):
            ham(tat)

    @callback
    def listen_mute(self, ham) -> callable:
        self._nghe_doi.append(ham)
        return lambda: self._nghe_doi.remove(ham)

    @callback
    def set_mic_gain(self, db: float) -> None:
        if db == self.mic_gain_db:
            return
        self.mic_gain_db = db
        for ham in list(self._nghe_tang):
            ham(db)

    @callback
    def listen_gain(self, ham) -> callable:
        self._nghe_tang.append(ham)
        return lambda: self._nghe_tang.remove(ham)

    @callback
    def set_on_demand_mode(self, enabled: bool, *, from_restore: bool = False) -> None:
        # Inhibition is restored before entity setup. Microphone mode neither
        # requires an external coordinator nor clears an active human takeover.
        if enabled == self.on_demand_mode:
            return
        self.on_demand_mode = enabled
        for cb in list(self._mode_listeners):
            cb(enabled)

    async def async_save_inhibit(self) -> None:
        if self.inhibit_store is not None:
            await self.inhibit_store.async_save(self.session.inhibition_snapshot())

    @callback
    def listen_on_demand(self, cb) -> callable:
        self._mode_listeners.append(cb)
        return lambda: self._mode_listeners.remove(cb)


type DahuaTalkConfigEntry = ConfigEntry[DahuaTalkData]


def _resolve_entry_from_entity(hass: HomeAssistant, entity_id: str) -> DahuaTalkConfigEntry:
    rec = er.async_get(hass).async_get(entity_id)
    entry = hass.config_entries.async_get_entry(rec.config_entry_id) if rec else None
    if entry is None or entry.domain != DOMAIN:
        raise ServiceValidationError(f"{entity_id} is not an Assist Camera entity")
    return entry


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    hass.http.register_view(IntercomView())
    may_chu = MayChuBoDam(hass)
    if await may_chu.async_start():
        async def _dung(_e: Event) -> None:
            await may_chu.async_stop()
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _dung)

    async def _nguon_bo_dam(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry_from_entity(hass, call.data["entity_id"])
        key, ha_url = entry.data[CONF_INTERCOM_KEY], call.data.get("ha_url", "")
        exec_16 = go2rtc_source(hass, entry.entry_id, key, ha_url)
        if not may_chu.dang_chay:
            return {"source": exec_16}
        host = urlsplit(ha_url).hostname if ha_url else "127.0.0.1"
        # ``exec_source``: legacy 8 kHz fallback for go2rtc setups that cannot reach HA port 8557.
        return {"source": go2rtc_rtsp_source(entry.entry_id, key, host, may_chu.port),
                "exec_source": exec_16}

    async def _abort_session(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry_from_entity(hass, call.data["entity_id"])
        data = entry.runtime_data
        inhibit_s = float(call.data.get("inhibit_seconds", 0.0))
        incident_id = str(call.data.get("incident_id") or "") or None
        reason = str(call.data.get("reason") or "human_takeover")
        origin_gen = data.session.audio_generation
        origin_correlation = data.session.active_correlation_id
        origin_session = data.session.active_session_id
        # Synchronous atomic gate BEFORE any await so queued starts cannot slip through.
        gen = data.session.claim_inhibit(inhibit_s, incident_id=incident_id, reason=reason)
        data.speaker.trigger_abort_now()
        if data.satellite_entity is not None:
            await data.satellite_entity.async_abort_session(
                reason=reason, generation=gen, already_claimed=True,
                origin_generation=origin_gen, correlation_id=origin_correlation,
                session_id=origin_session,
            )
        if data.player_entity is not None:
            await data.player_entity.async_abort_playback(reason=reason)
        speaker_result = await data.speaker.async_abort()
        data.session.worker_stopped = speaker_result["worker_stopped"]
        data.session.channel_locally_free = speaker_result["channel_locally_free"]
        data.session.complete_abort()
        await data.async_save_inhibit()
        if data.satellite_entity is not None:
            data.satellite_entity.async_write_ha_state()
        if data.player_entity is not None:
            data.player_entity.async_write_ha_state()
        return {
            "generation": gen,
            "inhibited": data.session.is_inhibited(),
            "inhibit_until_utc": data.session.inhibit_until_utc,
            "worker_stopped": data.session.worker_stopped,
            "channel_locally_free": data.session.channel_locally_free,
            "reason": reason,
        }

    async def _release_inhibit(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry_from_entity(hass, call.data["entity_id"])
        data = entry.runtime_data
        reason = str(call.data.get("reason") or "explicit_release")
        gen = data.session.release_inhibit(reason=reason)
        await data.async_save_inhibit()
        if data.satellite_entity is not None:
            data.satellite_entity.async_write_ha_state()
        if data.player_entity is not None:
            data.player_entity.async_write_ha_state()
        return {"generation": gen, "inhibited": False, "reason": reason}

    async def _restore_inhibit(call: ServiceCall) -> ServiceResponse:
        entry = _resolve_entry_from_entity(hass, call.data["entity_id"])
        data = entry.runtime_data
        until_utc = float(call.data.get("until_utc", 0.0))
        incident_id = str(call.data.get("incident_id") or "") or None
        reason = str(call.data.get("reason") or "restored_human_takeover")
        active = data.session.restore_inhibit_until(until_utc, incident_id=incident_id, reason=reason)
        await data.async_save_inhibit()
        if data.satellite_entity is not None:
            data.satellite_entity.async_write_ha_state()
        if data.player_entity is not None:
            data.player_entity.async_write_ha_state()
        return {"inhibited": active, "inhibit_until_utc": data.session.inhibit_until_utc}

    def _satellite(call: ServiceCall):
        data = _resolve_entry_from_entity(hass, call.data["entity_id"]).runtime_data
        if data.satellite_entity is None:
            raise ServiceValidationError("Assist satellite entity is not enabled for this camera")
        return data.satellite_entity

    async def _begin_audio(call: ServiceCall) -> ServiceResponse:
        return await _satellite(call).async_begin_audio_session(
            **{k: v for k, v in call.data.items() if k != "entity_id"}
        )

    async def _listen_respond(call: ServiceCall) -> ServiceResponse:
        return await _satellite(call).async_listen_and_respond(
            **{k: v for k, v in call.data.items() if k != "entity_id"}
        )

    async def _end_audio(call: ServiceCall) -> ServiceResponse:
        return await _satellite(call).async_end_audio_session(
            **{k: v for k, v in call.data.items() if k != "entity_id"}
        )

    hass.services.async_register(
        DOMAIN, "get_intercom_source", _nguon_bo_dam,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            # HA address reachable by go2rtc — leave empty when go2rtc shares HA's network.
            vol.Optional("ha_url"): vol.All(
                str, vol.Match(r"^https?://[^\s#]+$",
                               msg="ha_url phải dạng http(s)://địa-chỉ:cổng, không dấu cách hay #")),
        }),
        supports_response=SupportsResponse.ONLY)

    hass.services.async_register(
        DOMAIN, "abort_session", _abort_session,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Optional("inhibit_seconds", default=0.0): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=3600.0)),
            vol.Optional("incident_id", default=""): str,
            vol.Optional("reason", default="human_takeover"): str,
        }),
        supports_response=SupportsResponse.OPTIONAL)

    hass.services.async_register(
        DOMAIN, "release_inhibit", _release_inhibit,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Optional("reason", default="explicit_release"): str,
        }),
        supports_response=SupportsResponse.OPTIONAL)

    hass.services.async_register(
        DOMAIN, "restore_inhibit", _restore_inhibit,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("until_utc"): vol.Coerce(float),
            vol.Optional("incident_id", default=""): str,
            vol.Optional("reason", default="restored_human_takeover"): str,
        }),
        supports_response=SupportsResponse.OPTIONAL)

    hass.services.async_register(
        DOMAIN, "begin_audio_session", _begin_audio,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("session_id"): str,
            vol.Optional("correlation_id"): str,
            vol.Optional("expected_generation"): vol.Coerce(int),
        }), supports_response=SupportsResponse.ONLY)
    hass.services.async_register(
        DOMAIN, "listen_and_respond", _listen_respond,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("session_id"): str,
            vol.Required("expected_generation"): vol.Coerce(int),
            vol.Optional("conversation_id"): vol.Any(str, None),
            vol.Optional("extra_system_prompt"): str,
        }), supports_response=SupportsResponse.ONLY)
    hass.services.async_register(
        DOMAIN, "end_audio_session", _end_audio,
        schema=vol.Schema({
            vol.Required("entity_id"): cv.entity_id,
            vol.Required("session_id"): str,
            vol.Required("expected_generation"): vol.Coerce(int),
            vol.Optional("reason", default="completed"): str,
        }), supports_response=SupportsResponse.ONLY)
    return True


def _mo_phien_noi(d, ffmpeg: str = "ffmpeg", sdk_dir: str = "") -> callable:
    """Return a talk-session opener matching the camera's protocol (legacy entries without this key default to Dahua).

    Imou/Dahua: port 8086 (16 kHz AAC, clearer) first, port 37777 (8 kHz PCM) fallback.
    EZVIZ / Hikvision without a working backchannel: HCNetSDK port 8000."""
    host, user, pw = d[CONF_HOST], d[CONF_USERNAME], d[CONF_PASSWORD]
    port = int(d.get(CONF_PORT, DEFAULT_PORT))
    if d.get(CONF_TALK) == TALK_HIK:
        return MoPhienHik(host, user, pw, sdk_dir=sdk_dir, ffmpeg=ffmpeg)
    if d.get(CONF_TALK) == TALK_RTSP:
        path = d.get(CONF_RTSP_PATH) or DEFAULT_RTSP_PATH
        profile = d.get(CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC)
        if profile == RTSP_PROFILE_REOLINK_HYBRID:
            profile = RTSP_PROFILE_REOLINK_PCMU
        return lambda: RtspTalkSession(host, user, pw, port=port, path=path, profile=profile)
    return MoPhienImou(host, user, pw, port=port, ffmpeg=ffmpeg)


def che_mic_mac_dinh(d) -> float:
    """Default post-speech mic mute duration by talk path. HCNetSDK (EZVIZ): measured 2026-09-29,
    the camera only muted its mic ~2 s for a 2.6 s utterance with 1.3-1.5 s speaker lag -> 1.8 s. Other paths: 0.5 s."""
    return 1.8 if d.get(CONF_TALK) == TALK_HIK else 0.5


async def async_setup_entry(hass: HomeAssistant, entry: DahuaTalkConfigEntry) -> bool:
    if not entry.data.get(CONF_INTERCOM_KEY):
        # Per-camera intercom key, generated once and preserved so the line pasted into
        # go2rtc.yaml remains valid across HA restarts.
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_INTERCOM_KEY: secrets.token_urlsafe(24)})
    d = entry.data
    entry.runtime_data = DahuaTalkData(
        speaker=Speaker(hass, _mo_phien_noi(d, get_ffmpeg_manager(hass).binary,
                                            hass.config.path(HIK_SDK_DIR))),
        mic_url=str(d.get(CONF_MIC_URL) or ""),
        che_mic_giay=che_mic_mac_dinh(d),
    )
    data = entry.runtime_data
    store = data.inhibit_store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.inhibit")
    try:
        saved = await store.async_load()
        if saved is not None:
            if (not isinstance(saved, dict) or isinstance(saved.get("until_utc"), bool)
                    or not isinstance(saved.get("until_utc"), (float, int))
                    or not math.isfinite(saved["until_utc"])
                    or any(saved.get(k) is not None and not isinstance(saved[k], str)
                           for k in ("reason", "incident_id"))):
                raise ValueError("Invalid stored technical inhibition metadata")
            data.session.restore_inhibit_until(saved["until_utc"],
                incident_id=saved.get("incident_id"), reason=saved.get("reason") or "restored_human_takeover")
    except Exception as exc:
        # Never expose playback before a persisted human takeover can be read.
        log_exception(_LOGGER, "Could not restore technical audio inhibition", exc)
        raise ConfigEntryNotReady("Could not restore technical audio inhibition") from exc
    data.session.on_inhibit_changed = lambda: store.async_delay_save(data.session.inhibition_snapshot, 0)

    @callback
    def sync_worker_state() -> None:
        data.session.worker_stopped = data.speaker.worker_stopped
        data.session.channel_locally_free = data.speaker.channel_locally_free
        data.session.complete_abort()
        if data.satellite_entity is not None:
            data.satellite_entity.async_write_ha_state()

    data.speaker.on_worker_state_changed = sync_worker_state
    if d.get(CONF_TALK) == TALK_RTSP and d.get(CONF_RTSP_PROFILE) == RTSP_PROFILE_REOLINK_HYBRID:
        data.speaker.admission = BaichuanGate(d[CONF_HOST], d[CONF_USERNAME], d[CONF_PASSWORD])

        def yield_automation(reason: str) -> None:
            generation = data.session.audio_generation
            correlation_id, session_id = data.session.active_correlation_id, data.session.active_session_id
            data.session.claim_inhibit(reason=reason)
            if data.satellite_entity is not None:
                data.satellite_entity.request_human_priority(reason, generation, correlation_id, session_id)

        data.speaker.on_human_priority = yield_automation
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    sat_entity_id = getattr(entry.runtime_data.satellite_entity, "entity_id", None)
    hass.bus.async_fire(
        EVENT_ENTRY_LOADED,
        {
            "entry_id": entry.entry_id,
            "entity_id": sat_entity_id,
            "on_demand_mode": entry.runtime_data.on_demand_mode,
            "reconciled": entry.runtime_data.session.reconciled,
        },
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DahuaTalkConfigEntry) -> bool:
    ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if ok:
        await entry.runtime_data.speaker.async_close()
        await entry.runtime_data.async_save_inhibit()
    return ok
