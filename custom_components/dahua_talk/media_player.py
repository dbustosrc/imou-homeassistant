"""Expose the camera speaker as a media_player: ``tts.speak`` and ``play_media`` play to the camera speaker.

Music (``play_media`` without ``announce``) plays in the BACKGROUND: the service returns immediately,
new tracks replace the active one, and Stop works. Measured 2026-09-30: YouTube playback previously
blocked for the entire track with no Stop button — restarting HA was the only way to silence it, and
HA took a minute to shut down while draining. Announcements (``announce``, ``tts.speak``) still wait
for completion so back-to-back announcements play in order.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.components.media_player.const import ATTR_MEDIA_ANNOUNCE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from . import DahuaTalkConfigEntry
from .entity import DahuaTalkEntity
from .speaker import AudioSourceError, HE_SO_TOI_DA
from .baichuan_gate import TalkChannelBusy, TalkChannelUnavailable
from .error_logging import log_exception
from .talk import TalkError

_LOGGER = logging.getLogger(__name__)

#: Stop / Pause waits at most this many seconds for playback to exit before cancelling — never hangs.
_CHO_DUNG_GIAY = 8.0
#: If the camera drops the talk channel mid-track: auto-resume after playing at least this many seconds, up to max retries per track.
_NOI_LAI_KHI_DA_PHAT_GIAY = 5.0
_NOI_LAI_TOI_DA = 20


async def async_setup_entry(hass: HomeAssistant, entry: DahuaTalkConfigEntry,
                            async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([DahuaTalkPlayer(entry)])


class DahuaTalkPlayer(DahuaTalkEntity, MediaPlayerEntity, RestoreEntity):
    _attr_translation_key = "speaker"
    _attr_supported_features = (MediaPlayerEntityFeature.PLAY_MEDIA
                                 | MediaPlayerEntityFeature.BROWSE_MEDIA
                                 | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
                                 | MediaPlayerEntityFeature.STOP
                                 | MediaPlayerEntityFeature.PAUSE
                                 | MediaPlayerEntityFeature.PLAY
                                 | MediaPlayerEntityFeature.SEEK
                                 | MediaPlayerEntityFeature.VOLUME_SET
                                 | MediaPlayerEntityFeature.VOLUME_STEP)
    #: 50% = camera unity gain (see `speaker.HE_SO_TOI_DA`): newly added cameras sound the same as before.
    _attr_volume_level = 0.5

    def __init__(self, entry: DahuaTalkConfigEntry) -> None:
        super().__init__(entry)
        self._attr_unique_id = f"{entry.entry_id}-speaker"
        self._attr_state = MediaPlayerState.IDLE
        #: Currently playing background track task and its cooperative stop flag.
        self._bai: asyncio.Task | None = None
        self._huy: threading.Event | None = None
        #: Active announce=True playback task and its cooperative abort flag.
        self._ann_task: asyncio.Task | None = None
        self._ann_huy: threading.Event | None = None
        self._announce_lock = asyncio.Lock()
        #: Active/paused track state: URL, start offset of this segment, and monotonic start time —
        #: allows Pause/Play and interrupting announcements to resume at the exact position.
        self._url: str | None = None
        self._tu_giay = 0.0
        self._bat_dau = 0.0
        #: Number of automatic reconnects performed for this track (after mid-track channel drops).
        self._noi_lai = 0
        self._vi_tri: int | None = None
        self._vi_tri_luc = None
        self._ly_do_idle: str | None = None

    async def async_play_media(self, media_type: MediaType | str, media_id: str,
                               **kwargs: Any) -> None:
        data = self._entry.runtime_data
        extra = kwargs.get("extra") or {}
        if data.session.is_inhibited() and not extra.get("bypass_inhibit"):
            _LOGGER.debug("%s: play_media rejected while inhibited", self.entity_id)
            self._ly_do_idle = "inhibited"
            self._attr_state = MediaPlayerState.IDLE
            self.async_write_ha_state()
            return
        goc = media_id
        if media_source.is_media_source_id(media_id):
            play = await media_source.async_resolve_media(self.hass, media_id, self.entity_id)
            media_id = play.url
        url = async_process_play_media_url(self.hass, media_id)
        if data.session.is_inhibited() and not extra.get("bypass_inhibit"):
            self._ly_do_idle = "inhibited"
            self._attr_state = MediaPlayerState.IDLE
            self.async_write_ha_state()
            return
        if kwargs.get(ATTR_MEDIA_ANNOUNCE):
            # Interrupting announcement / TTS: pause music (saving position) and resume afterward.
            queued_gen = data.session.audio_generation
            async with self._announce_lock:
                if data.session.is_inhibited() or not data.session.is_generation_current(queued_gen):
                    return
                dang_phat = self._attr_state == MediaPlayerState.PLAYING and self._url is not None
                if dang_phat:
                    await self.async_media_pause()
                ann_huy = threading.Event()
                self._ann_huy = ann_huy
                ann_task = asyncio.create_task(
                    self._phat(url, ann_huy, thong_bao=True, expected_gen=queued_gen),
                    name=f"{self.entity_id} announce",
                )
                self._ann_task = ann_task
                try:
                    await ann_task
                except asyncio.CancelledError:
                    ann_huy.set()
                    raise
                finally:
                    if self._ann_task is ann_task:
                        self._ann_task = None
                    if self._ann_huy is ann_huy:
                        self._ann_huy = None
                if (dang_phat and not ann_huy.is_set() and not data.session.is_inhibited()
                        and self._ly_do_idle not in ("channel_busy", "channel_unknown")):
                    await self.async_media_play()
            return
        await self._dung_han("interrupted")
        self._noi_lai = 0
        # Track identity + position: media player cards build the seek bar from these attributes.
        self._attr_media_content_id, self._attr_media_content_type = goc, media_type
        self._bat_dau_bai(url, 0.0)

    def _bat_dau_bai(self, url: str, tu_giay: float) -> None:
        self._url, self._tu_giay, self._bat_dau = url, tu_giay, time.monotonic()
        self._dat_vi_tri(tu_giay)
        self._huy = huy = threading.Event()
        gen = self._entry.runtime_data.session.audio_generation
        self._bai = self.hass.async_create_background_task(
            self._phat(url, huy, tu_giay=tu_giay, expected_gen=gen), f"{self.entity_id} play_media")

    async def _phat(self, url: str, huy: threading.Event, *, tu_giay: float = 0.0,
                    thong_bao: bool = False, expected_gen: int | None = None) -> None:
        data = self._entry.runtime_data
        if huy.is_set() or (expected_gen is not None and not data.session.is_generation_current(expected_gen)):
            return
        self._attr_state = MediaPlayerState.PLAYING
        self.async_write_ha_state()
        het_bai = loi_phat = False
        rejected_reason = None
        luc_mo = time.monotonic()
        try:
            seconds = await data.speaker.async_play_url(url, huy, tu_giay)
            if seconds <= 0 and not huy.is_set():
                raise TalkError("No audio transmitted")
            het_bai = not huy.is_set()
        except (TalkError, OSError) as exc:
            if isinstance(exc, (TalkChannelBusy, TalkChannelUnavailable)):
                rejected_reason = "channel_busy" if isinstance(exc, TalkChannelBusy) else "channel_unknown"
            da_phat = time.monotonic() - luc_mo
            can_resume = (
                data.auto_resume_playback
                and (not isinstance(exc, AudioSourceError) or exc.recoverable)
                and rejected_reason is None
                and not thong_bao
                and not huy.is_set()
                and not data.session.is_inhibited()
                and self._huy is huy
                and da_phat >= _NOI_LAI_KHI_DA_PHAT_GIAY
                and self._noi_lai < _NOI_LAI_TOI_DA
            )
            if can_resume:
                log_exception(_LOGGER, f"{self.entity_id}: playback interrupted before automatic resume", exc)
                # Camera dropped the talk channel MID-TRACK (measured 2026-09-30: Imou drops port 8086 after ~70 s
                # with "Broken pipe") — reconnect and resume at the exact offset instead of going silent. Only
                # resume if playback already succeeded for a while; never retry immediate refusals in a loop.
                self._noi_lai += 1
                _LOGGER.info("%s: camera dropped the talk channel after %.0f s (%s), resuming at %.0f s (%d/%d)",
                             self.entity_id, da_phat, exc, tu_giay + da_phat, self._noi_lai, _NOI_LAI_TOI_DA)
                self._bat_dau_bai(url, tu_giay + da_phat)
                return
            if not huy.is_set() or isinstance(exc, AudioSourceError):
                if not isinstance(exc, TalkChannelBusy):
                    log_exception(_LOGGER, f"{self.entity_id}: camera playback failed", exc)
            het_bai = True
            loi_phat = not huy.is_set() or isinstance(exc, AudioSourceError)
        finally:
            if thong_bao:
                if rejected_reason:
                    self._ly_do_idle = rejected_reason
                elif loi_phat:
                    self._ly_do_idle = "error"
                elif huy.is_set():
                    self._ly_do_idle = "stopped"
                else:
                    self._ly_do_idle = "finished"
                # If music is paused waiting to resume, report PAUSED rather than flashing IDLE: music players
                # (e.g. YouTube) treat IDLE as end-of-track and skip to the next song.
                self._attr_state = MediaPlayerState.PAUSED if self._url is not None else MediaPlayerState.IDLE
            elif self._huy is huy and het_bai:     # track finished naturally (not stopped or replaced)
                self._ly_do_idle = rejected_reason or ("error" if loi_phat else "finished")
                self._attr_state = MediaPlayerState.IDLE
                self._url = self._huy = self._bai = None
                self._xoa_bai()
            self.async_write_ha_state()

    async def _dung_thong_bao(self) -> None:
        """Stop an in-flight announce=True playback and wait for speaker teardown."""
        ann_task, ann_huy = self._ann_task, self._ann_huy
        if ann_huy is not None:
            ann_huy.set()
        if ann_task is not None and not ann_task.done():
            await self._entry.runtime_data.speaker.async_abort()
            _xong, con = await asyncio.wait({ann_task}, timeout=_CHO_DUNG_GIAY)
            if con:
                _LOGGER.warning("%s: announce did not stop within %s s, cancelling", self.entity_id,
                                _CHO_DUNG_GIAY)
                ann_task.cancel()
        self._ann_task = self._ann_huy = None

    async def _dung_bai(self) -> None:
        """Stop background playback and any active announcement with a bounded timeout."""
        bai, huy = self._bai, self._huy
        if huy is not None:
            huy.set()
        if self._ann_huy is not None:
            self._ann_huy.set()
        if (bai is not None and not bai.done()) or (self._ann_task is not None and not self._ann_task.done()):
            await self._entry.runtime_data.speaker.async_abort()
        if bai is not None and not bai.done():
            _xong, con = await asyncio.wait({bai}, timeout=_CHO_DUNG_GIAY)
            if con:
                _LOGGER.warning("%s: playback did not stop within %s s, cancelling", self.entity_id,
                                _CHO_DUNG_GIAY)
                bai.cancel()
        self._bai = self._huy = None
        await self._dung_thong_bao()

    async def async_abort_playback(self, reason: str = "aborted") -> None:
        """Abort both background playback and announce=True immediately."""
        await self._dung_han(reason)

    async def async_media_stop(self) -> None:
        """Fully stop active/paused playback and any in-flight announcement."""
        await self._dung_han("stopped")

    async def _dung_han(self, ly_do: str) -> None:
        """Stop completely and record ``idle_reason`` so music integrations distinguish stop/interrupted/finished."""
        await self._dung_bai()
        self._url = None
        self._xoa_bai()
        self._ly_do_idle = ly_do
        self._attr_state = MediaPlayerState.IDLE
        self.async_write_ha_state()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """``idle_reason`` plus local talkback/inhibition diagnostics."""
        data = self._entry.runtime_data
        attrs: dict[str, Any] = {
            "talk_channel_active": data.speaker.playing,
            "channel_locally_free": data.speaker.channel_locally_free,
            "audio_generation": data.session.audio_generation,
            "inhibited": data.session.is_inhibited(),
            "baichuan_gate_enabled": data.speaker.admission is not None,
        }
        if self._attr_state == MediaPlayerState.IDLE and self._ly_do_idle:
            attrs["idle_reason"] = self._ly_do_idle
        attrs["playback_diagnostics"] = dict(data.speaker.playback_diagnostics)
        return attrs

    async def async_media_pause(self) -> None:
        """Pause playback and save the elapsed position so Play resumes from the same spot."""
        if self._url is None or self._attr_state != MediaPlayerState.PLAYING:
            return
        self._tu_giay += time.monotonic() - self._bat_dau
        await self._dung_bai()
        self._dat_vi_tri(self._tu_giay)
        self._attr_state = MediaPlayerState.PAUSED
        self.async_write_ha_state()

    async def async_media_play(self) -> None:
        """Resume paused playback from the saved position."""
        if self._url is None or self._attr_state == MediaPlayerState.PLAYING:
            return
        if self._entry.runtime_data.session.is_inhibited():
            return
        self._bat_dau_bai(self._url, self._tu_giay)

    async def async_media_seek(self, position: float) -> None:
        """Seek to ``position`` seconds (via ffmpeg ``-ss``); while paused, only updates the resume offset."""
        if self._url is None:
            return
        position = max(0.0, float(position))
        if self._attr_state == MediaPlayerState.PLAYING:
            await self._dung_bai()
            self._bat_dau_bai(self._url, position)
        else:
            self._tu_giay = position
            self._dat_vi_tri(position)
        self.async_write_ha_state()

    @property
    def media_position(self) -> int | None:
        return self._vi_tri

    @property
    def media_position_updated_at(self):
        return self._vi_tri_luc

    def _dat_vi_tri(self, giay: float) -> None:
        self._vi_tri = int(giay)
        self._vi_tri_luc = dt_util.utcnow()

    def _xoa_bai(self) -> None:
        self._vi_tri = self._vi_tri_luc = None
        self._attr_media_content_id = self._attr_media_content_type = None

    async def async_will_remove_from_hass(self) -> None:
        self._entry.runtime_data.player_entity = None
        await self._dung_bai()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._entry.runtime_data.player_entity = self
        cu = await self.async_get_last_state()
        muc = (cu.attributes.get("volume_level") if cu is not None else None)
        if isinstance(muc, (int, float)):
            self._dat_am_luong(float(muc))

    def _dat_am_luong(self, muc: float) -> None:
        self._attr_volume_level = min(1.0, max(0.0, muc))
        self._entry.runtime_data.speaker.he_so = HE_SO_TOI_DA * self._attr_volume_level

    async def async_set_volume_level(self, volume: float) -> None:
        """Per-camera software volume (works on all camera types) — takes effect on the next PCM chunk."""
        self._dat_am_luong(volume)
        self.async_write_ha_state()

    async def async_browse_media(self, media_content_type: MediaType | str | None = None,
                                 media_content_id: str | None = None) -> BrowseMedia:
        return await media_source.async_browse_media(
            self.hass, media_content_id,
            content_filter=lambda item: item.media_content_type.startswith("audio/"))
