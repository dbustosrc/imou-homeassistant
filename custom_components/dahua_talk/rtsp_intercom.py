"""16 kHz intercom: lightweight RTSP server inside HA receiving browser Opus audio from go2rtc.

Why: go2rtc's ``exec:`` path (``intercom.py``) is limited to 8 kHz G.711 — go2rtc 1.9.14 WebRTC
only accepts Opus 48 kHz / PCMU / PCMA 8 kHz from the browser, and ``exec`` writes raw packets to
stdin without packet boundaries so Opus cannot be decoded. Advertising an ONVIF-style backchannel
RTSP source (``a=sendonly``) with ``opus/48000/2`` makes go2rtc negotiate Opus with the browser
and forward intact RTP packets (measured 2026-09-29: 379 PT-96 packets interleaved over TCP).
This integration decodes them with PyAV (bundled in HA for ``stream``) into PCM matching the
speaker sample rate (16 kHz for Imou 8086 / HCNetSDK) — avoiding the 4 kHz cutoff.

Line to paste into go2rtc.yaml: ``rtsp://<HA>:8557/<entry_id>/<key>#backchannel=1`` (per-camera
intercom key, same as HTTP path). Accepts TCP-interleaved RTP only (go2rtc's default).
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from urllib.parse import urlsplit

from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .intercom import CONF_INTERCOM_KEY, Intercom
from .error_logging import log_exception

_LOGGER = logging.getLogger(__name__)

CONG_RTSP = 8557
_PT_OPUS = 96
#: Any RTSP request block (request line + headers) longer than this is not go2rtc — disconnect.
_TOI_DA_YEU_CAU = 8192
_SDP = ("v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\ns=dahua_talk\r\nt=0 0\r\n"
        f"m=audio 0 RTP/AVP {_PT_OPUS}\r\na=rtpmap:{_PT_OPUS} opus/48000/2\r\n"
        "a=control:trackID=0\r\na=sendonly\r\n")


def co_giai_ma_opus() -> bool:
    """Return True if HA provides PyAV with an Opus decoder (official HA builds always include it for ``stream``)."""
    try:
        import av
        av.CodecContext.create("opus", "r")
    except Exception:  # noqa: BLE001 — missing library or missing codec both mean unusable
        return False
    return True


class GiaiMaOpus:
    """Opus packet (RTP payload) -> PCM16 LE mono at ``tan_so`` Hz."""

    def __init__(self, tan_so: int) -> None:
        import av
        self._av = av
        self._ctx = av.CodecContext.create("opus", "r")
        self._doi = av.AudioResampler(format="s16", layout="mono", rate=tan_so)

    def __call__(self, goi: bytes) -> bytes:
        ra = []
        try:
            for khung in self._ctx.decode(self._av.Packet(goi)):
                for k in self._doi.resample(khung):
                    ra.append(bytes(k.planes[0])[: k.samples * 2])
        except self._av.FFmpegError:
            return b""                               # corrupt packet: drop without killing the session
        return b"".join(ra)


def tai_trong_rtp(goi: bytes) -> tuple[int, bytes] | None:
    """Return (PT, payload) of an RTP packet, or None if not a valid RTP v2 packet."""
    if len(goi) < 12 or goi[0] >> 6 != 2:
        return None
    dau = 12 + 4 * (goi[0] & 0x0F)
    if goi[0] & 0x10:                                # header extension
        if len(goi) < dau + 4:
            return None
        dau += 4 + 4 * int.from_bytes(goi[dau + 2:dau + 4], "big")
    cuoi = len(goi) - (goi[-1] if goi[0] & 0x20 else 0)
    return (goi[1] & 0x7F, goi[dau:cuoi]) if dau <= cuoi else None


class MayChuBoDam:
    """RTSP server on ``CONG_RTSP`` shared across all cameras of the integration (routed by URL path)."""

    def __init__(self, hass: HomeAssistant, port: int = CONG_RTSP) -> None:
        self.hass, self.port = hass, port
        self._sv: asyncio.Server | None = None

    @property
    def dang_chay(self) -> bool:
        return self._sv is not None

    async def async_start(self) -> bool:
        if not co_giai_ma_opus():
            _LOGGER.warning("intercom RTSP: this Home Assistant has no Opus decoder (PyAV); "
                            "the go2rtc exec line (8 kHz) stays the intercom path")
            return False
        try:
            self._sv = await asyncio.start_server(self._ket_noi, port=self.port)
        except OSError as exc:
            _LOGGER.warning("intercom RTSP: cannot listen on port %s (%s); the go2rtc exec "
                            "line (8 kHz) stays the intercom path", self.port, exc)
            return False
        return True

    async def async_stop(self) -> None:
        sv, self._sv = self._sv, None
        if sv is not None:
            sv.close()
            await sv.wait_closed()

    def _loa(self, url: str):
        """Resolve ``rtsp://host:port/<entry_id>/<key>[/trackID=0]`` to the camera's Speaker, or None if invalid."""
        phan = [x for x in urlsplit(url).path.split("/") if x]
        if len(phan) < 2:
            return None
        entry = self.hass.config_entries.async_get_entry(phan[0])
        if entry is None or entry.domain != DOMAIN:
            return None
        khoa = str(entry.data.get(CONF_INTERCOM_KEY) or "")
        if not khoa or not hmac.compare_digest(khoa.encode(), phan[1].encode()):
            return None
        data = getattr(entry, "runtime_data", None)
        return (entry.title, data.speaker) if data is not None else None

    async def _ket_noi(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        loa = None                                   # (name, Speaker) after DESCRIBE with valid key
        kenh = 0                                     # interleaved RTP channel (SETUP interleaved=a-b)
        phien: Intercom | None = None
        giai_ma: GiaiMaOpus | None = None
        try:
            while True:
                dau = await r.readexactly(1)
                if dau == b"$":                      # TCP-interleaved RTP packet
                    ch_n = await r.readexactly(3)
                    goi = await r.readexactly(int.from_bytes(ch_n[1:3], "big"))
                    rtp = tai_trong_rtp(goi) if ch_n[0] == kenh and phien else None
                    if rtp and rtp[0] == _PT_OPUS:
                        phien.feed(giai_ma(rtp[1]))
                    continue
                khoi = dau + await r.readuntil(b"\r\n\r\n")
                if len(khoi) > _TOI_DA_YEU_CAU:
                    return
                dong = khoi.decode("utf-8", "replace").split("\r\n")
                lenh, url = (dong[0].split() + ["", ""])[:2]
                hdr = {k.strip().lower(): v.strip()
                       for k, _s, v in (x.partition(":") for x in dong[1:] if ":" in x)}
                if int(hdr.get("content-length", "0") or 0):
                    await r.readexactly(int(hdr["content-length"]))
                cseq = hdr.get("cseq", "0")
                them, than, ma = "", "", "200 OK"
                if lenh == "OPTIONS":
                    them = "Public: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER\r\n"
                elif lenh == "DESCRIBE":
                    loa = self._loa(url)
                    if loa is None:
                        ma = "404 Not Found"
                    else:
                        than = _SDP
                        them = f"Content-Type: application/sdp\r\nContent-Base: {url}/\r\n"
                elif loa is None:
                    ma = "454 Session Not Found"
                elif lenh == "SETUP":
                    tr = hdr.get("transport", "")
                    xen = next((x.split("=", 1)[1] for x in tr.split(";")
                                if x.startswith("interleaved=")), None)
                    if "TCP" not in tr.upper() or xen is None:
                        ma = "461 Unsupported Transport"
                    else:
                        kenh = int(xen.split("-")[0])
                        them = f"Transport: {tr}\r\nSession: 1;timeout=60\r\n"
                elif lenh == "PLAY":
                    ten, speaker = loa
                    if phien is None:
                        phien = Intercom(self.hass, speaker, speaker.tan_so)
                        await phien.async_open()
                        giai_ma = GiaiMaOpus(speaker.tan_so)
                        _LOGGER.debug("intercom %s: RTSP open (Opus → %s Hz)", ten, speaker.tan_so)
                    them = "Session: 1\r\n"
                elif lenh == "TEARDOWN":
                    w.write(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n\r\n".encode())
                    return
                w.write((f"RTSP/1.0 {ma}\r\nCSeq: {cseq}\r\n{them}"
                         f"Content-Length: {len(than.encode())}\r\n\r\n{than}").encode())
                await w.drain()
                if ma.startswith(("404", "454")):
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception as exc:
            log_exception(_LOGGER, "RTSP human intercom request failed", exc)
        finally:
            if phien is not None:
                await phien.async_close()
                _LOGGER.debug("intercom %s: RTSP closed, %.1f s played", loa[0], phien.seconds)
            w.close()


def go2rtc_rtsp_source(entry_id: str, key: str, host: str = "127.0.0.1",
                       port: int = CONG_RTSP) -> str:
    """go2rtc source line for 16 kHz intercom. ``#backchannel=1`` is explicit: go2rtc disables
    the RTSP backchannel whenever the URL contains any other ``#`` option (internal/rtsp/rtsp.go)."""
    return f"rtsp://{host}:{port}/{entry_id}/{key}#backchannel=1"
