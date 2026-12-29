"""Speak to an Imou camera speaker over port 8086 — Imou's proprietary HTTP talk channel, 16 kHz AAC.

Pure Python with no Home Assistant dependency — same interface as ``talk.TalkSession``
(``with``, ``send_pcm``, ``close``, ``tan_so``).

Why: the camera itself advertises ``MPEG4-GENERIC/16000`` (SDP ``trackID=5 sendonly``), while
port 37777 only accepts 8 kHz PCM — cutting off frequencies above 4 kHz (sibilants). Listening
comparison on a real Imou camera (2026-09-28): 16 kHz is noticeably clearer. Handshake takes ~0.03 s.

Wire sequence follows ha-imou-talkback (vnp1978, MIT), rewritten: HTTP-like ``PLAY
/live/visualtalk.xav...`` requests with WSSE (UsernameToken) auth, then audio interleaved on the
SAME connection as ``$<channel><len>`` wrapping DHAV frames. HA's ffmpeg encodes AAC.

``MoPhienImou`` tries port 8086 first; if unavailable or refused, it falls back to 37777 for one hour.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import socket
import struct
import subprocess
import threading
import time

from .talk import TalkError, TalkSession

CONG_HTTP = 8086
TAN_SO_HTTP = 16000
#: One AAC frame = 1024 samples = 64 ms at 16 kHz.
_KHUNG_GIAY = 1024 / TAN_SO_HTTP
#: Maximum lead ahead of real time for ``send_pcm``: callers rely on ``send_pcm`` return time
#: to know when audio is about to finish (used for post-chime mic masking).
_DI_TRUOC = 0.15
#: Wait after the final frame so the camera finishes playing its buffer before closing.
_DUOI_GIAY = 0.4
_TOI_DA_GIAY = 300.0
_KENH_NOI = 5                         # talkback trackID advertised in the camera SDP
_DUONG = ("/live/visualtalk.xav?channel=1&subtype=0&encrypt=3&imagesize=18&audioType=1"
          "&trackID={track}&method=0")
_SDP = ("v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\ns=Talk\r\nc=IN IP4 0.0.0.0\r\nt=0 0\r\n"
        "m=video 0 RTP/AVP 96\r\na=control:trackID=31\r\n"
        "m=audio 0 RTP/AVP 8 96\r\na=rtpmap:8 PCMA/8000\r\n"
        "a=rtpmap:96 MPEG4-GENERIC/16000/1\r\na=control:trackID=5\r\na=sendrecv\r\n").encode()
_CHU_NONCE = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
#: Backoff duration (seconds) after port 8086 is refused before retrying it.
LUI_37777_GIAY = 3600.0
#: Re-send the talk-channel PLAY request at this interval to keep the session alive. Measured 2026-09-30
#: on real Imou hardware: without it the camera drops the socket after 71-115 s ("Broken pipe"); at 30 s it ran 200+ s.
GIU_PHIEN_GIAY = 30.0


def _wsse(user: str, bi_mat: str, nonce: str, tao: str) -> str:
    # SHA-1 is required by the camera protocol (WSSE UsernameToken), not a local choice.
    so = base64.b64encode(hashlib.sha1(f"{nonce}{tao}{bi_mat}".encode(),
                                       usedforsecurity=False).digest()).decode()
    return (f'UsernameToken Username="{user}", PasswordDigest="{so}", '
            f'Nonce="{nonce}", Created="{tao}"')


def khung_dhav(aac: bytes, seq: int, tick_ms: int, giay: int) -> bytes:
    """Wrap one AAC frame into an interleaved DHAV audio frame (16 kHz) on the talk channel."""
    dai = len(aac) + 36
    dau = bytearray(28)
    struct.pack_into("<4sB3xII", dau, 0, b"DHAV", 0xF0, seq & 0xFFFFFFFF, dai)
    struct.pack_into("<IH", dau, 0x10, giay & 0xFFFFFFFF, tick_ms & 0xFFFF)
    dau[0x16] = 0x04
    dau[0x17] = sum(dau[:0x17]) & 0xFF
    dau[0x18:0x1C] = b"\x83\x01\x1a\x04"          # audio; sample-rate code 4 = 16 kHz
    khung = bytes(dau) + aac + b"dhav" + struct.pack("<I", dai)
    return b"$" + bytes([_KENH_NOI * 2]) + struct.pack(">I", len(khung)) + khung


def cat_adts(du: bytes) -> tuple[list[bytes], bytes]:
    """Split complete ADTS frames from the front of ``du``; returns (frames, trailing remainder)."""
    ra = []
    while len(du) >= 7:
        if du[0] != 0xFF or du[1] & 0xF0 != 0xF0:
            i = du.find(b"\xff", 1)
            du = du[i:] if i > 0 else b""
            continue
        dai = ((du[3] & 0x03) << 11) | (du[4] << 3) | (du[5] >> 5)
        if dai < 7 or len(du) < dai:
            break
        ra.append(du[:dai])
        du = du[dai:]
    return ra, du


class HttpTalkSession:
    """One talk session over port 8086. ``send_pcm`` expects PCM16 mono 16 kHz."""

    tan_so = TAN_SO_HTTP

    def __init__(self, host: str, username: str, password: str, *, ffmpeg: str = "ffmpeg",
                 port: int = CONG_HTTP, timeout: float = 5.0) -> None:
        self.host, self.username, self.password = host, username, password
        self.ffmpeg, self.port, self.timeout = ffmpeg, port, timeout
        self.s: socket.socket | None = None
        self._ff: subprocess.Popen | None = None
        self._cseq = 0
        self._realm = ""
        self._dung = threading.Event()
        self._luong: list[threading.Thread] = []
        self._t_dau: float | None = None
        self._da_ghi = 0.0
        #: Sender thread error (camera closed socket, etc.) — raised by ``send_pcm`` instead of hanging.
        self._loi: BaseException | None = None
        self._khoa_gui = threading.Lock()

    def __enter__(self) -> HttpTalkSession:
        try:
            self._mo()
        except BaseException:
            self.close(cho=False)
            raise
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # handshake ---------------------------------------------------------------
    def _play(self, track: int, *, sdp: bytes = b"", them: str = "") -> int:
        self.s.sendall(self._yeu_cau(track, sdp=sdp, them=them))
        return self._doc_tra_loi()

    def _yeu_cau(self, track: int, *, sdp: bytes = b"", them: str = "") -> bytes:
        nonce = "".join(_CHU_NONCE[b % len(_CHU_NONCE)] for b in os.urandom(32))
        tao = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        bi_mat = self.password
        if self._realm:
            # Camera requested a Digest realm: secret is uppercase MD5 of user:realm:password.
            bi_mat = hashlib.md5(f"{self.username}:{self._realm}:{self.password}".encode(),
                                 usedforsecurity=False).hexdigest().upper()
        dong = [f"PLAY {_DUONG.format(track=track)}{them} HTTP/1.1",
                f"Host: {self.host}:{self.port}", "Connect-Type: P2P", "Connection: keep-alive",
                f"Cseq: {self._cseq}", "Speed: 1.000000", "User-Agent: Http Stream Client/1.0",
                'Authorization: WSSE profile="UsernameToken"',
                "WSSE: " + _wsse(self.username, bi_mat, nonce, tao)]
        if sdp:
            dong += ["Accpet-Sdp: Private", "Private-Type: application/sdp",
                     f"Private-Length: {len(sdp)}"]
        self._cseq += 1
        return ("\r\n".join(dong) + "\r\n\r\n").encode() + sdp

    def _doc_tra_loi(self) -> int:
        du = b""
        while b"\r\n\r\n" not in du:
            b = self.s.recv(4096)
            if not b:
                raise TalkError("camera closed port 8086 connection")
            du += b
            while du.startswith(b"$") and len(du) >= 6:      # discard interleaved media frames
                dai = 6 + struct.unpack_from(">I", du, 2)[0]
                while len(du) < dai:
                    b = self.s.recv(dai - len(du))
                    if not b:
                        raise TalkError("camera closed port 8086 connection")
                    du += b
                du = du[dai:]
        dau, _, con = du.partition(b"\r\n\r\n")
        chu = dau.decode("latin1", "replace")
        m = re.match(r"\S+ (\d+)", chu)
        ma = int(m.group(1)) if m else 0
        tt = {k.lower(): v for k, _, v in (x.partition(": ") for x in chu.split("\r\n")[1:])}
        dai = int(tt.get("private-length") or tt.get("content-length") or 0)
        while len(con) < dai:
            b = self.s.recv(dai - len(con))
            if not b:
                break
            con += b
        if ma == 401 and not self._realm:
            m = re.search(r'realm="([^"]+)"', tt.get("www-authenticate", ""), re.IGNORECASE)
            self._realm = m.group(1) if m else ""
        return ma

    def _mo(self) -> None:
        self.s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        ma = self._play(31, sdp=_SDP)
        if ma == 401 and self._realm:
            ma = self._play(31, sdp=_SDP)             # retry once with realm — never loop forever
        for track, them in ((None, ""), (6, ""), (64, "&talktype=talk")):
            if track is not None:
                ma = self._play(track, them=them)
            if ma != 200:
                raise TalkError(f"camera refused talk on port 8086 (code {ma})")
        self._ff = subprocess.Popen(
            [self.ffmpeg, "-hide_banner", "-loglevel", "error",
             "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
             "-f", "s16le", "-ar", str(TAN_SO_HTTP), "-ac", "1", "-i", "pipe:0",
             "-c:a", "aac", "-b:a", "48k", "-f", "adts", "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.s.settimeout(1.0)
        self._luong = [threading.Thread(target=self._xa, name="dahua-talk-8086-doc", daemon=True),
                       threading.Thread(target=self._gui, args=(self._ff,),
                                        name="dahua-talk-8086-gui", daemon=True),
                       threading.Thread(target=self._giu, name="dahua-talk-8086-giu", daemon=True)]
        for t in self._luong:
            t.start()

    # audio -------------------------------------------------------------------
    def _xa(self) -> None:
        """Drain media sent by the camera on the same socket so the receive buffer never fills."""
        while not self._dung.is_set():
            try:
                if not self.s.recv(65536):
                    return
            except TimeoutError:
                continue
            except OSError:
                return

    def _giu(self) -> None:
        """Keepalive: periodically re-send talk PLAY (camera replies are drained by ``_xa``)."""
        while not self._dung.wait(GIU_PHIEN_GIAY):
            try:
                goi = self._yeu_cau(64, them="&talktype=talk")
                with self._khoa_gui:
                    self.s.sendall(goi)
            except (OSError, AttributeError):
                return

    def _gui(self, ff: subprocess.Popen) -> None:
        # Keep a local ``ff`` ref: ``close`` clears ``self._ff`` while this thread finishes draining.
        du, seq, t0 = b"", 0, None
        tick, giay = int(time.monotonic() * 1000), int(time.time())
        try:
            while True:
                b = ff.stdout.read1(4096)
                if not b:
                    break
                khung, du = cat_adts(du + b)
                for k in khung:
                    if t0 is None:
                        t0 = time.monotonic()
                    cho = t0 + seq * _KHUNG_GIAY - time.monotonic()
                    if cho > 0:
                        time.sleep(cho)
                    with self._khoa_gui:        # avoid interleaving bytes with keepalive requests
                        self.s.sendall(khung_dhav(k, seq, tick + int(seq * 64), giay))
                    seq += 1
        except (OSError, ValueError, AttributeError) as exc:
            # Camera closed the socket or send timed out. Previously exited silently: nobody drained
            # ffmpeg stdout, the pipe filled, ffmpeg blocked, and ``send_pcm`` hung on ``stdin.write``
            # (reported 2026-09-30). Record the error and kill ffmpeg so ``send_pcm`` fails immediately.
            self._loi = exc
            if ff.poll() is None:
                ff.kill()

    def send_pcm(self, pcm: bytes) -> None:
        """Stream PCM16 LE mono 16 kHz. Returns when audio is about to finish (at most ``_DI_TRUOC`` s
        ahead of real time) — matching ``TalkSession.send_pcm``."""
        if self._loi is not None:
            raise TalkError(f"camera stopped taking audio on port 8086 ({self._loi})")
        if self._t_dau is None:
            self._t_dau = time.monotonic()
        try:
            self._ff.stdin.write(pcm)
            self._ff.stdin.flush()
        except (BrokenPipeError, ValueError, AttributeError) as exc:
            raise TalkError(f"audio encoder stopped ({self._loi or exc})") from exc
        self._da_ghi += len(pcm) / (2 * TAN_SO_HTTP)
        cho = self._t_dau + self._da_ghi - _DI_TRUOC - time.monotonic()
        if cho > 0:
            time.sleep(cho)

    def close(self, cho: bool = True) -> None:
        ff, self._ff = self._ff, None
        if ff is not None:
            try:
                ff.stdin.close()
            except OSError:
                pass
            if cho:
                for t in self._luong:
                    if t.name == "dahua-talk-8086-gui":
                        t.join(_TOI_DA_GIAY)
                time.sleep(_DUOI_GIAY)
            if ff.poll() is None:
                ff.kill()
            ff.wait()
        self._dung.set()
        if self.s is not None:
            try:
                self.s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self.s.close()
            self.s = None
        for t in self._luong:
            if t is not threading.current_thread():
                t.join(2)


class _PhienImou:
    """Single talk context: ``with`` opens port 8086 (or 37777 fallback) and returns the active session."""

    def __init__(self, mo: MoPhienImou) -> None:
        self._mo, self._s = mo, None

    def __enter__(self):
        self._s = self._mo.mo_that()
        return self._s

    def __exit__(self, *_exc) -> None:
        if self._s is not None:
            self._s.close()


class MoPhienImou:
    """Talk-session factory for Imou/Dahua cameras: port 8086 (16 kHz) first, 37777 (8 kHz) fallback.

    ``tan_so`` reports the sample rate of the next session so ``Speaker`` generates matching PCM."""

    def __init__(self, host: str, username: str, password: str, *, port: int = 37777,
                 ffmpeg: str = "ffmpeg") -> None:
        self.host, self.username, self.password = host, username, password
        self.port, self.ffmpeg = port, ffmpeg
        self.lui_toi = 0.0                 # monotonic deadline: use port 37777 directly until then

    @property
    def tan_so(self) -> int:
        return TAN_SO_HTTP if self.lui_toi <= time.monotonic() else TalkSession.tan_so

    def __call__(self) -> _PhienImou:
        return _PhienImou(self)

    def mo_that(self):
        if self.lui_toi <= time.monotonic():
            try:
                return HttpTalkSession(self.host, self.username, self.password,
                                       ffmpeg=self.ffmpeg).__enter__()
            except (TalkError, OSError):
                self.lui_toi = time.monotonic() + LUI_37777_GIAY
        return TalkSession(self.host, self.username, self.password, port=self.port).__enter__()


__all__ = ["CONG_HTTP", "HttpTalkSession", "MoPhienImou", "TAN_SO_HTTP", "cat_adts", "khung_dhav"]
