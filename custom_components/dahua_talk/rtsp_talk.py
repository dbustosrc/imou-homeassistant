"""Speak to a camera speaker via RTSP/ONVIF audio backchannel (EZVIZ, Hikvision, ONVIF cameras).

Pure Python with no Home Assistant dependency — same interface as ``talk.TalkSession``
(``with``, ``send_pcm``) so ``Speaker`` can use both interchangeably.

Cameras with a backchannel respond to ``DESCRIBE`` carrying ``Require:
www.onvif.org/ver20/backchannel`` with an ``a=sendonly`` audio track (camera-receive direction).
Open it via ``SETUP`` (TCP-interleaved RTP over RTSP) and ``PLAY``, then send paced G.711 RTP
packets. Verified 2026-09-26 on an EZVIZ camera: ISAPI returned 404, while RTSP offered an
8 kHz PCMU backchannel with 200 OK across all five steps.
"""

from __future__ import annotations

import array
import functools
import hashlib
import random
import re
import socket
import struct
import threading
import time

from .talk import KHOI, TAN_SO, AuthError, TalkError
from .const import RTSP_PROFILE_GENERIC, RTSP_PROFILE_REOLINK_PCMU


class NoBackchannelError(TalkError):
    """Camera speaks RTSP, but this stream has no audio backchannel (no speaker or wrong stream)."""


class TalkAbortedError(TalkError):
    """Raised when an RTSP talkback session is explicitly aborted."""

CONG_RTSP = 554
#: Hikvision-style main stream path — also used by EZVIZ.
DUONG_MAC_DINH = "/Streaming/Channels/101"

_BACKCHANNEL = "Require: www.onvif.org/ver20/backchannel\r\n"
#: 20 ms per RTP packet (160 samples at 8 kHz) — standard G.711 packetization.
_MAU_GOI = 160
#: Keepalive interval; RTSP servers typically drop idle sessions after 60 seconds.
_GIU_GIAY = 25.0


# ── G.711 (ITU-T), reference Sun g711.c implementation (audioop removed in Python 3.13). ──

def _doan(v: int, bien: tuple[int, ...]) -> int:
    for i, b in enumerate(bien):
        if v <= b:
            return i
    return len(bien)


def _ulaw(s: int) -> int:
    v = s >> 2
    mask = 0xFF
    if v < 0:
        v, mask = -v, 0x7F
    v = min(v, 8159) + 33
    seg = _doan(v, (0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF))
    if seg >= 8:
        return 0x7F ^ mask
    return ((seg << 4) | ((v >> (seg + 1)) & 0xF)) ^ mask


def _alaw(s: int) -> int:
    v = s >> 3
    if v >= 0:
        mask = 0xD5
    else:
        mask, v = 0x55, -v - 1
    seg = _doan(v, (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF))
    if seg >= 8:
        return 0x7F ^ mask
    a = seg << 4
    a |= ((v >> 1) if seg < 2 else (v >> seg)) & 0xF
    return a ^ mask


@functools.lru_cache(maxsize=2)
def _bang(loai: int) -> bytes:
    """65,536-entry PCM16 -> G.711 byte lookup table, built lazily on first use."""
    ham = _ulaw if loai == 0 else _alaw
    return bytes(ham(i - 65536 if i >= 32768 else i) for i in range(65536))


def ma_hoa(pcm: bytes, loai: int) -> bytes:
    """Encode PCM16 LE mono to G.711 (``loai`` 0 = PCMU/u-law, 8 = PCMA/A-law)."""
    bang = _bang(loai)
    return bytes(bang[x & 0xFFFF] for x in array.array("h", pcm))


# ── RTSP ────────────────────────────────────────────────────────────────────────

def _md5(x: str) -> str:
    # MD5 is required by the RTSP Digest authentication specification (RFC 2617).
    return hashlib.md5(x.encode(), usedforsecurity=False).hexdigest()


def duong_tieng_nguoc(sdp: str) -> tuple[str, int] | None:
    """Return (control_uri, payload_type) for the camera-receive (sendonly) G.711 track, or None."""
    for m in re.split(r"\r?\n(?=m=)", sdp)[1:]:
        dong = m.splitlines()
        if not dong[0].startswith("m=audio") or "a=sendonly" not in dong:
            continue
        loai = [int(x) for x in dong[0].split()[3:] if x.isdigit()]
        ctl = next((d.split(":", 1)[1] for d in dong if d.startswith("a=control:")), "")
        for chon in (0, 8):                     # prefer u-law — standard on ONVIF and EZVIZ
            if chon in loai:
                return ctl, chon
    return None


class RtspTalkSession:
    """One RTSP backchannel talk session. Use as a ``with`` context (blocking)."""

    #: ``send_pcm`` expects PCM16 mono at this sample rate.
    tan_so = TAN_SO

    def __init__(self, host: str, username: str, password: str, *, port: int = CONG_RTSP,
                 path: str = DUONG_MAC_DINH, timeout: float = 5.0,
                 abort: threading.Event | None = None,
                 profile: str = RTSP_PROFILE_GENERIC) -> None:
        if profile not in (RTSP_PROFILE_GENERIC, RTSP_PROFILE_REOLINK_PCMU):
            raise TalkError("Unknown RTSP audio profile")
        self.profile = profile
        self.rtp_packets_sent = 0
        self.audio_timing = None
        self.rtp_payload_bytes = 0
        self.rtp_padding_bytes = 0
        self._pending_g711 = bytearray()
        self._next_packet_at: float | None = None
        self.host, self.username, self.password = host, username, password
        self.port, self.timeout = port, timeout
        self.url = f"rtsp://{host}:{port}{path if path.startswith('/') else '/' + path}"
        self.sock: socket.socket | None = None
        self._sock_lock = threading.Lock()
        self._cseq = 0
        self._xac_thuc: dict[str, str] | None = None
        self._phien = ""
        self._loai = 0
        self._seq = random.randint(0, 0xFFFF)
        self._ts = random.randint(0, 0xFFFFFFFF)
        self._ssrc = random.randint(0, 0xFFFFFFFF)
        self._rtp_channel = 0
        if profile == RTSP_PROFILE_REOLINK_PCMU:
            self._ts = 0
        self._dau = True
        self._khoa_gui = threading.Lock()
        self._dung = threading.Event()
        self._abort = abort or threading.Event()
        self._aborted = False
        self._teardown_sent = False
        self._luong: list[threading.Thread] = []

    def is_aborted(self, abort: threading.Event | None = None) -> bool:
        """Return True if this session or caller abort event has been triggered."""
        return (
            self._aborted
            or self._dung.is_set()
            or self._abort.is_set()
            or (abort is not None and abort.is_set())
        )

    def _raise_if_aborted(self, abort: threading.Event | None = None) -> None:
        if self.is_aborted(abort):
            raise TalkAbortedError("RTSP talk session aborted")

    def abort(self) -> None:
        """Interrupt any in-flight connect/read/write immediately from another thread."""
        self._aborted = True
        self._dung.set()
        self._abort.set()
        with self._sock_lock:
            sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self) -> "RtspTalkSession":
        try:
            self._mo()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- request / response (used only before the receiver thread starts) --

    def _doc_tra_loi(self) -> tuple[int, str, str]:
        du = b""
        while b"\r\n\r\n" not in du:
            self._raise_if_aborted()
            c = self.sock.recv(4096)
            if not c:
                raise ConnectionError("camera closed the RTSP connection")
            du += c
            # Skip interleaved RTP/RTCP packets ("$" + channel + length) preceding the RTSP reply.
            while du[:1] == b"$" and len(du) >= 4:
                n = struct.unpack(">H", du[2:4])[0]
                if len(du) < 4 + n:
                    break
                du = du[4 + n:]
        dau, _, than = du.partition(b"\r\n\r\n")
        dau_s = dau.decode(errors="replace")
        m = re.search(r"Content-Length:\s*(\d+)", dau_s, re.I)
        while m and len(than) < int(m.group(1)):
            self._raise_if_aborted()
            c = self.sock.recv(4096)
            if not c:
                break
            than += c
        ma = re.match(r"RTSP/1\.0 (\d{3})", dau_s)
        if not ma:
            raise TalkError("device does not speak RTSP on this port")
        return int(ma.group(1)), dau_s, than.decode(errors="replace")

    def _dau_xac_thuc(self, method: str, uri: str) -> str:
        x = self._xac_thuc
        if not x:
            return ""
        ha1 = _md5(f"{self.username}:{x['realm']}:{self.password}")
        ha2 = _md5(f"{method}:{uri}")
        if "qop" in x:
            nc, cn = "00000001", f"{random.getrandbits(64):016x}"
            r = _md5(f"{ha1}:{x['nonce']}:{nc}:{cn}:auth:{ha2}")
            them = f', qop=auth, nc={nc}, cnonce="{cn}"'
        else:
            r, them = _md5(f"{ha1}:{x['nonce']}:{ha2}"), ""
        return (f'Authorization: Digest username="{self.username}", realm="{x["realm"]}", '
                f'nonce="{x["nonce"]}", uri="{uri}", response="{r}"{them}\r\n')

    def _yeu_cau(self, method: str, uri: str, them: str = "", *, cho: bool = True
                 ) -> tuple[int, str, str]:
        for lan in range(2):
            if method != "TEARDOWN":
                self._raise_if_aborted()
            self._cseq += 1
            with self._khoa_gui:
                if self.sock is None:
                    raise ConnectionError("RTSP socket is closed")
                self.sock.sendall((f"{method} {uri} RTSP/1.0\r\nCSeq: {self._cseq}\r\n"
                                   f"User-Agent: dahua_talk\r\n{_BACKCHANNEL}{them}"
                                   f"{self._dau_xac_thuc(method, uri)}\r\n").encode())
            if not cho:
                return 0, "", ""
            ma, dau, than = self._doc_tra_loi()
            if ma == 401 and lan == 0:
                w = re.search(r'WWW-Authenticate:\s*Digest\s+(.+)', dau, re.I)
                if not w:
                    raise AuthError("login refused: camera wants an unsupported auth scheme")
                self._xac_thuc = dict(re.findall(r'(\w+)="?([^",]+)"?', w.group(1)))
                continue
            if ma == 401:
                raise AuthError("login refused: wrong username or password")
            return ma, dau, than
        raise AuthError("login refused")

    # -- open / stream / close --

    def _mo(self) -> None:
        self._raise_if_aborted()
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        with self._sock_lock:
            self.sock = sock
        if self.is_aborted():
            self._raise_if_aborted()
        ma, dau, sdp = self._yeu_cau("DESCRIBE", self.url, "Accept: application/sdp\r\n")
        if ma != 200:
            raise TalkError(f"DESCRIBE failed ({ma})")
        tim = duong_tieng_nguoc(sdp)
        if tim is None:
            raise NoBackchannelError("camera has no RTSP/ONVIF audio backchannel on this stream")
        ctl, self._loai = tim
        if self.profile == RTSP_PROFILE_REOLINK_PCMU and self._loai != 0:
            raise NoBackchannelError("Reolink PCMU profile requires a PCMU backchannel")
        goc = re.search(r"Content-Base:\s*(\S+)", dau, re.I)
        goc = goc.group(1) if goc else self.url
        if not ctl.startswith("rtsp://"):
            ctl = goc.rstrip("/") + "/" + ctl.lstrip("/")
        self._raise_if_aborted()
        ma, dau, _ = self._yeu_cau("SETUP", ctl, "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n")
        phien = re.search(r"Session:\s*([^;\r\n]+)", dau, re.I)
        if ma != 200 or not phien:
            raise TalkError(f"SETUP of the backchannel failed ({ma})")
        self._phien = phien.group(1).strip()
        transport = re.search(r"Transport:\s*([^\r\n]+)", dau, re.I)
        channels = re.search(r"interleaved=(\d+)-(\d+)", transport.group(1), re.I) if transport else None
        if self.profile == RTSP_PROFILE_REOLINK_PCMU:
            if not channels or not 0 <= int(channels.group(1)) < int(channels.group(2)) <= 255:
                raise TalkError("Invalid negotiated RTSP interleaved channels")
            self._rtp_channel = int(channels.group(1))
        self._raise_if_aborted()
        range_header = "" if self.profile == RTSP_PROFILE_REOLINK_PCMU else "Range: npt=0.000-\r\n"
        ma, _, _ = self._yeu_cau("PLAY", goc, f"Session: {self._phien}\r\n{range_header}")
        if ma != 200:
            raise TalkError(f"PLAY failed ({ma})")
        self.sock.settimeout(2.0)
        for dich, ten in ((self._xa, "rtsp-talk-rx"), (self._giu, "rtsp-talk-keepalive")):
            self._luong.append(threading.Thread(target=dich, name=ten, daemon=True))
            self._luong[-1].start()

    def _xa(self) -> None:
        """Drain everything sent by the camera (RTCP, keepalive replies) so the socket buffer never fills."""
        while not self._dung.is_set():
            with self._sock_lock:
                sock = self.sock
            if sock is None:
                return
            try:
                data = sock.recv(4096)
                if not data:
                    return
            except TimeoutError:
                continue
            except OSError:
                return

    def _giu(self) -> None:
        goc = self.url
        while not self._dung.wait(_GIU_GIAY):
            if self.is_aborted():
                return
            try:
                self._yeu_cau("GET_PARAMETER", goc, f"Session: {self._phien}\r\n", cho=False)
            except (OSError, TalkError):
                return

    def send_pcm(self, pcm: bytes, abort: threading.Event | None = None) -> int:
        """Encode PCM16 LE mono 8 kHz to 20 ms G.711 RTP packets paced in real time.

        Checks cooperative abort before every 20 ms RTP packet and wakes immediately
        if aborted during inter-packet pacing. Returns bytes actually sent.
        """
        if self.profile == RTSP_PROFILE_REOLINK_PCMU:
            if self.is_aborted(abort):
                return 0
            self._pending_g711.extend(ma_hoa(pcm, 0))
            sent = 0
            while len(self._pending_g711) >= 1024:
                payload = bytes(self._pending_g711[:1024])
                if not self._send_reolink_packet(payload, abort):
                    break
                del self._pending_g711[:1024]
                sent += 2048
            return sent
        t0 = time.monotonic()
        buoc = _MAU_GOI * 2
        sent_bytes = 0
        wait_event = abort if abort is not None else self._abort
        for i in range(0, len(pcm), buoc):
            if self.is_aborted(abort):
                break
            slice_pcm = pcm[i:i + buoc]
            tai = ma_hoa(slice_pcm, self._loai)
            rtp = struct.pack(">BBHII", 0x80, (0x80 if self._dau else 0) | self._loai,
                              self._seq, self._ts, self._ssrc) + tai
            with self._khoa_gui:
                if self.is_aborted(abort) or self.sock is None:
                    break
                self.sock.sendall(b"$\x00" + struct.pack(">H", len(rtp)) + rtp)
            if self.rtp_packets_sent == 0 and self.audio_timing is not None:
                self.audio_timing.mark("first_rtp")
            sent_bytes += len(slice_pcm)
            self.rtp_packets_sent += 1
            self.rtp_payload_bytes += len(tai)
            self._dau = False
            self._seq = (self._seq + 1) & 0xFFFF
            self._ts = (self._ts + len(tai)) & 0xFFFFFFFF
            cho = t0 + (i + buoc) / (2 * TAN_SO) - time.monotonic()
            if cho > 0:
                if wait_event.wait(cho) or self.is_aborted(abort):
                    break
        return sent_bytes

    def _send_reolink_packet(self, payload: bytes, abort: threading.Event | None) -> bool:
        """Reolink PCMU uses full 1024-sample frames and a continuous sample clock."""
        rtp = struct.pack(">BBHII", 0x80, 0x80, self._seq, self._ts, self._ssrc) + payload
        with self._khoa_gui:
            if self.is_aborted(abort) or self.sock is None:
                return False
            self.sock.sendall(b"$" + bytes([self._rtp_channel]) + struct.pack(">H", len(rtp)) + rtp)
        if self.rtp_packets_sent == 0 and self.audio_timing is not None:
            self.audio_timing.mark("first_rtp")
        self.rtp_packets_sent += 1
        self.rtp_payload_bytes += len(payload)
        self._seq = (self._seq + 1) & 0xFFFF
        self._ts = (self._ts + len(payload)) & 0xFFFFFFFF
        now = time.monotonic()
        self._next_packet_at = max(self._next_packet_at or now, now) + len(payload) / TAN_SO
        (abort if abort is not None else self._abort).wait(max(0, self._next_packet_at - time.monotonic()))
        return True

    def finish_pcm(self, abort: threading.Event | None = None) -> int:
        """Flush a natural final frame, padding with G.711 silence; never flush on abort."""
        if self.profile != RTSP_PROFILE_REOLINK_PCMU or self.is_aborted(abort):
            self._pending_g711.clear()
            return 0
        count = len(self._pending_g711)
        if count:
            padding = 1024 - count
            payload = bytes(self._pending_g711) + b"\xff" * padding
            self._pending_g711.clear()
            if not self._send_reolink_packet(payload, abort):
                return 0
            self.rtp_padding_bytes += padding
        if self.rtp_packets_sent:
            # Camera acknowledges transport, not acoustic completion. Lab-validated
            # drain is interruptible and never applied during a human abort.
            (abort if abort is not None else self._abort).wait(3.0)
        return count * 2

    def close(self) -> None:
        self._dung.set()
        with self._sock_lock:
            sock = self.sock
        if sock is not None:
            if self._phien and not self._aborted:
                try:
                    sock.settimeout(0.3)
                    self._yeu_cau("TEARDOWN", self.url, f"Session: {self._phien}\r\n", cho=False)
                    self._teardown_sent = True
                except (OSError, TalkError):
                    pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        with self._sock_lock:
            self.sock = None
        for t in self._luong:
            if t is not threading.current_thread():
                t.join(1.0)
        self._luong.clear()


def check_rtsp_talk(host: str, username: str, password: str, port: int = CONG_RTSP,
                    path: str = DUONG_MAC_DINH, *, profile: str = RTSP_PROFILE_GENERIC) -> None:
    """Probe whether the camera supports an RTSP backchannel (auth + DESCRIBE) without emitting audio."""
    s = RtspTalkSession(host, username, password, port=port, path=path, profile=profile)
    try:
        s.sock = socket.create_connection((host, port), timeout=s.timeout)
        ma, _, sdp = s._yeu_cau("DESCRIBE", s.url, "Accept: application/sdp\r\n")
        if ma != 200:
            raise TalkError(f"DESCRIBE failed ({ma})")
        backchannel = duong_tieng_nguoc(sdp)
        if backchannel is None:
            raise NoBackchannelError("camera has no RTSP/ONVIF audio backchannel on this stream")
        if profile == RTSP_PROFILE_REOLINK_PCMU and backchannel[1] != 0:
            raise NoBackchannelError("Reolink PCMU profile requires a PCMU audio backchannel")
    finally:
        s.close()


__all__ = ["CONG_RTSP", "DUONG_MAC_DINH", "KHOI", "NoBackchannelError", "RtspTalkSession",
           "TalkAbortedError", "check_rtsp_talk", "ma_hoa"]
