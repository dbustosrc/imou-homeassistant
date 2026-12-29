"""Intercom: phone mic (WebRTC Camera card via go2rtc) -> camera speaker, directly inside HA.

The ``custom:webrtc-camera`` card with ``media: video,audio,microphone`` streams the mic into
go2rtc; go2rtc (since 1.9.10) pipes audio into stdin of an ``exec:...#backchannel=1`` command;
that command (ffmpeg) POSTs an 8 kHz A-law stream to the view below, which plays to the camera
speaker through ``Speaker`` — sharing the session lock with TTS and announcements.

The talk channel opens ONLY WHEN SPEECH IS DETECTED and closes after a silence window: the camera
mutes its own mic whenever the talk channel is open, while the browser streams continuously while
the card is open — holding the channel open permanently would prevent hearing the person at the camera.

go2rtc cannot attach an ``Authorization`` header from an exec command, so the POST endpoint uses
a per-camera random secret key in the URL; the key only grants playback to that specific camera.
"""

from __future__ import annotations

import array
import asyncio
import hmac
import logging
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from aiohttp import web

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .hang_doi import NOI_QUEUE_TOI_DA_KHUC, day_bo_cu_nhat
from .speaker import NGUONG_IM_DB, muc_db
from .talk import TAN_SO
from .error_logging import log_exception

if TYPE_CHECKING:
    from .speaker import Speaker

_LOGGER = logging.getLogger(__name__)

#: Threshold considered human speech (dBFS, per-chunk RMS). Muted browser mic sends
#: zeros; a quiet room after browser noise suppression stays below -55 dBFS.
NGUONG_DB = NGUONG_IM_DB
#: Silence duration (seconds) before closing the channel so the remote side can be heard.
IM_GIAY = 1.5
#: Pre-speech ring buffer duration (seconds) to avoid clipping the start of utterances.
DEM_GIAY = 0.3

#: Required ffmpeg flags for streaming from a pipe: without them, ffmpeg buffers audio to
#: probe the format before emitting output — measured 2026-09-24: 2.5 s in, 0 bytes out.
_FFMPEG_TRUC_TIEP = "-probesize 32 -analyzeduration 0 -fflags nobuffer"


def _bang_alaw() -> list[int]:
    """G.711 A-law -> PCM16 (exact ITU reference ``alaw2linear``; matches ffmpeg on 256/256 codes)."""
    bang = []
    for a in range(256):
        a ^= 0x55
        t = (a & 0x0F) << 4
        seg = (a & 0x70) >> 4
        t = t + 8 if seg == 0 else (t + 0x108) << (seg - 1)
        bang.append(t if a & 0x80 else -t)
    return bang


_ALAW = _bang_alaw()


def alaw_to_pcm(b: bytes) -> bytes:
    return array.array("h", (_ALAW[x] for x in b)).tobytes()


class Intercom:
    """One intercom session: accepts PCM16 at ``tan_so`` Hz, opens speaker on speech, closes on silence."""

    def __init__(self, hass: HomeAssistant, speaker: "Speaker", tan_so: int = TAN_SO) -> None:
        self.hass, self.speaker, self.tan_so = hass, speaker, tan_so
        self.seconds = 0.0            # total seconds played to the speaker
        self._hang: asyncio.Queue[bytes | None] | None = None
        self._viec: list[asyncio.Task] = []
        self._dem: list[tuple[float, bytes]] = []     # (arrival_time, PCM) immediately before speech
        self._im = 0.0
        self._priority_open = False

    async def async_open(self) -> None:
        begin = getattr(self.speaker, "async_begin_intercom", None)
        if begin is not None and not self._priority_open:
            await begin()
            self._priority_open = True

    async def _nguon(self, hang: asyncio.Queue) -> AsyncIterator[tuple[float, bytes]]:
        while (khuc := await hang.get()) is not None:
            yield khuc

    async def _phat(self, hang: asyncio.Queue) -> None:
        try:
            self.seconds += await self.speaker.async_play_pcm(self._nguon(hang), self.tan_so,
                                                              song=True)
        except Exception as exc:  # noqa: BLE001 — a single failed turn must not kill the whole session
            log_exception(_LOGGER, "Human intercom playback failed", exc)
            # Drain queued chunks so the producer does not stall.
            while not hang.empty():
                hang.get_nowait()

    def feed(self, pcm: bytes) -> None:
        pcm = pcm[: len(pcm) // 2 * 2]
        if not pcm:
            return
        luc = time.monotonic()
        co_tieng = muc_db(pcm) > NGUONG_DB
        self._im = 0.0 if co_tieng else self._im + len(pcm) / (2 * self.tan_so)
        if self._hang is None:
            if not co_tieng:
                self._dem.append((luc, pcm))
                while sum(len(p) for _t, p in self._dem[1:]) >= DEM_GIAY * self.tan_so * 2:
                    self._dem.pop(0)
                return
            self._hang = asyncio.Queue(maxsize=NOI_QUEUE_TOI_DA_KHUC)
            self._viec.append(self.hass.async_create_task(self._phat(self._hang)))
            for muc in self._dem:                   # pre-speech buffer preserves original arrival timestamps
                day_bo_cu_nhat(self._hang, muc)
            self._dem = []
        day_bo_cu_nhat(self._hang, (luc, pcm))
        if self._im >= IM_GIAY:
            self.stop_talking()

    def stop_talking(self) -> None:
        """Close the talk channel so the camera mic resumes; reopens automatically when speech resumes."""
        if self._hang is not None:
            day_bo_cu_nhat(self._hang, None)
            self._hang = None
        self._dem, self._im = [], 0.0

    async def async_close(self) -> None:
        try:
            self.stop_talking()
            if self._viec:
                await asyncio.gather(*self._viec)
        finally:
            if self._priority_open:
                self._priority_open = False
                self.speaker.end_intercom()


class IntercomView(HomeAssistantView):
    """go2rtc POSTs an 8 kHz A-law stream here (authenticated via per-camera URL key)."""

    url = "/api/dahua_talk/intercom/{entry_id}"
    name = "api:dahua_talk:intercom"
    requires_auth = False

    async def post(self, request: web.Request, entry_id: str) -> web.Response:
        hass: HomeAssistant = request.app["hass"]
        entry = hass.config_entries.async_get_entry(entry_id)
        khoa = str(entry.data.get(CONF_INTERCOM_KEY) or "") if entry and entry.domain == DOMAIN else ""
        gui = request.query.get("k", "")
        if not khoa or not hmac.compare_digest(khoa.encode(), gui.encode()) \
                or getattr(entry, "runtime_data", None) is None:
            return web.Response(status=401)
        phien = Intercom(hass, entry.runtime_data.speaker)
        _LOGGER.debug("intercom %s: open", entry.title)
        try:
            await phien.async_open()
            while khuc := await request.content.readany():
                phien.feed(alaw_to_pcm(khuc))
        finally:
            await phien.async_close()
            _LOGGER.debug("intercom %s: closed, %.1f s played", entry.title, phien.seconds)
        return web.json_response({"seconds": round(phien.seconds, 1)})


CONF_INTERCOM_KEY = "intercom_key"


def go2rtc_source(hass: HomeAssistant, entry_id: str, key: str, ha_url: str = "") -> str:
    """Source line to paste into go2rtc.yaml (at the end of the camera stream's sources list).

    ``ha_url`` = HA address reachable from the host running go2rtc. Leave empty to use
    ``127.0.0.1`` — valid only when go2rtc shares HA's network (HA OS go2rtc add-on, or
    both containers on ``network_mode: host`` on the same machine). If go2rtc runs on another
    machine/VM, inside Frigate, or on a bridge network, pass HA's LAN address.

    go2rtc splits exec commands on spaces and options on '#': the URL must not contain either
    character (the key is generated via token_urlsafe, so it never does).
    """
    goc = (ha_url or "").strip().rstrip("/")
    if not goc:
        http = getattr(hass, "http", None)
        cong = getattr(http, "server_port", None) or 8123
        # If HA serves SSL on its port, call https (ffmpeg skips certificate verification
        # by default, so domain-issued certificates still work against 127.0.0.1).
        kieu = "https" if getattr(http, "ssl_certificate", None) else "http"
        goc = f"{kieu}://127.0.0.1:{cong}"
    url = f"{goc}/api/dahua_talk/intercom/{entry_id}?k={key}"
    return (f"exec:ffmpeg -hide_banner -loglevel error {_FFMPEG_TRUC_TIEP} "
            f"-f alaw -ar 8000 -ac 1 -i - -c:a copy -f alaw -flush_packets 1 "
            f"-method POST {url}#backchannel=1#audio=alaw/8000")
