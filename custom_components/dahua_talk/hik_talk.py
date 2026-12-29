"""Speak to Hikvision / EZVIZ cameras via HCNetSDK (device port 8000).

Pure Python on the HA side — same interface as ``talk.TalkSession`` (``with``, ``send_pcm``, ``close``,
``tan_so``). Why it is needed: EZVIZ H6C (measured 2026-09-28) has NO other talk path — no RTSP
backchannel, no ONVIF, HTTP/ISAPI blocked; some EZVIZ models accept RTSP backchannel but emit no
sound (issue #1). HCNetSDK over port 8000 opens two-way audio and actually drives the speaker.

HCNetSDK is built for glibc, whereas HA containers (including HA OS) run Alpine (musl) and cannot
load it directly. The integration bundles ``hik/hik_noi-<arch>`` (source ``hik/hik_noi.c``) and a
minimal glibc runtime ``hik/glibc-<arch>``, launched via the bundled glibc loader (verified on HA
Alpine). HCNetSDK itself is NOT in this repo (Hikvision proprietary): ``sdk_tai`` auto-downloads
``lib`` into ``/config/hcnetsdk/lib`` from ``TriTue2011/hcnetsdk-linux``, or users copy it manually.

Pipeline: PCM16 ``tan_so`` -> HA ffmpeg encodes camera's codec (AAC ADTS / G.711) -> framed packets
-> helper process (real-time pacing) -> ``NET_DVR_VoiceComSendData``.

The helper process STAYS ALIVE BETWEEN TURNS (keeping the login), opening/closing only the voice
channel per turn. Measured 2026-09-29 on H6C: login takes 0.6-1.3 s, logout 0.5 s, channel open
0.02-0.27 s. Re-logging on every turn queues intercom audio and adds lag to the whole utterance.
After ``NGHI_GIAY`` seconds idle it logs out and exits automatically; the next turn respawns it.
"""

from __future__ import annotations

import os
import platform
import re
import select
import struct
import subprocess
import threading
import time
from pathlib import Path

from .http_talk import cat_adts
from .talk import AuthError, TalkError

CONG_HIK = 8000
_THU_MUC = Path(__file__).parent / "hik"
#: Maximum seconds to wait for the helper to log in or open the voice channel.
_CHO_MO_GIAY = 15.0
#: Maximum lead ahead of real time for ``send_pcm`` (post-chime mic masking relies on return timing).
_DI_TRUOC = 0.15
_TOI_DA_GIAY = 300.0
#: Idle timeout (seconds) with channel closed before the helper logs out and exits.
NGHI_GIAY = 60
#: Safety margin (seconds) before idle exit to avoid sending commands while the helper is exiting.
_BIEN_NGHI = 5.0
#: Maximum seconds to wait for a camera to release a recently closed voice channel before failing.
_CHO_NHA_KENH = 3.0
_MO_KENH = struct.pack(">I", 0xFFFFFFFF)
_DONG_KENH = struct.pack(">I", 0)


def kien_truc() -> str:
    return platform.machine() or "x86_64"


def sdk_san_sang(sdk_dir: str) -> bool:
    """Return True if HCNetSDK is ready: both the SDK library and the helper binary for this arch exist."""
    return (Path(sdk_dir) / "libhcnetsdk.so").is_file() and (
        _THU_MUC / f"hik_noi-{kien_truc()}").is_file()


def _lenh(host: str, port: int, username: str, sdk_dir: str) -> list[str]:
    ak = kien_truc()
    glibc = _THU_MUC / f"glibc-{ak}"
    tro_giup = _THU_MUC / f"hik_noi-{ak}"
    nap = next(glibc.glob("ld-linux*.so*"), None)
    if nap is None or not tro_giup.is_file():
        raise TalkError(f"no HCNetSDK helper for this machine ({ak})")
    for tep in (nap, tro_giup):
        # HACS / archive extraction may strip execute bits — restore them instead of failing with Permission denied.
        if not os.access(tep, os.X_OK):
            tep.chmod(tep.stat().st_mode | 0o111)
    thu_vien = ":".join([str(glibc), sdk_dir, str(Path(sdk_dir) / "HCNetSDKCom")])
    return [str(nap), "--library-path", thu_vien, str(tro_giup), host, str(port), username]


class TroGiup:
    """A live helper process: logged into the camera, opening/closing voice channels on command.

    Once constructed, login has succeeded (``ma``, ``tan_so`` = camera's required codec and sample rate);
    login failure raises ``AuthError`` / ``TalkError``."""

    def __init__(self, host: str, port: int, username: str, password: str, sdk_dir: str) -> None:
        r, w = os.pipe()
        env = {**os.environ, "HIK_LIB": sdk_dir, "HIK_MK": password, "HIK_BAO_FD": str(w),
               "HIK_NGHI": str(NGHI_GIAY)}
        self._bao, self._du = r, b""
        try:
            self.p = subprocess.Popen(
                _lenh(host, port, username, sdk_dir), stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, pass_fds=(w,))
        except BaseException:
            os.close(r)
            raise
        finally:
            os.close(w)
        #: ``time.monotonic()`` when the channel was last closed (idle timer reference).
        self.ranh_tu = time.monotonic()
        # Reap promptly when the helper exits on idle timeout (issue #2: avoided lingering <defunct> zombies).
        threading.Thread(target=self.p.wait, name="dahua-talk-hik-don", daemon=True).start()
        dong = self._doc(_CHO_MO_GIAY)
        if not dong.startswith("SAN "):
            self.close()
            ma = re.search(r"mã (\d+)", dong)
            if "đăng nhập" in dong and ma and ma.group(1) == "1":
                raise AuthError("wrong password (HCNetSDK error 1)")
            raise TalkError(dong or "HCNetSDK helper did not answer")
        _san, self.ma, tan_so = dong.split()[:3]
        self.tan_so = int(tan_so)

    def _doc(self, cho: float) -> str:
        """Read one line from the status pipe; returns "" on timeout or helper exit."""
        het = time.monotonic() + cho
        while b"\n" not in self._du:
            con = het - time.monotonic()
            if con <= 0 or not select.select([self._bao], [], [], con)[0]:
                return ""
            b = os.read(self._bao, 4096)
            if not b:
                return ""
            self._du += b
        dong, self._du = self._du.split(b"\n", 1)
        return dong.decode("utf-8", "replace").strip()

    def loi_giua_luot(self) -> str:
        """Non-blocking read of the status pipe mid-turn: returns a ``LOI ...`` line if the helper reported
        a send/channel failure, otherwise "". Other lines are preserved for ``_doc``."""
        while select.select([self._bao], [], [], 0)[0]:
            b = os.read(self._bao, 4096)
            if not b:
                return "LOI HCNetSDK helper exited"
            self._du += b
        while b"\n" in self._du:
            dong, _, con = self._du.partition(b"\n")
            chu = dong.decode("utf-8", "replace").strip()
            if chu.startswith("LOI"):
                self._du = con
                return chu
            break
        return ""

    def _gui(self, b: bytes) -> None:
        try:
            self.p.stdin.write(b)
            self.p.stdin.flush()
        except (OSError, ValueError) as exc:
            raise TalkError(f"HCNetSDK helper stopped ({exc})") from exc

    def dung_lai_duoc(self) -> bool:
        """Return True if the helper is alive and well before its idle self-exit deadline."""
        return self.p.poll() is None and time.monotonic() - self.ranh_tu < NGHI_GIAY - _BIEN_NGHI

    def mo_kenh(self) -> None:
        """Open the voice channel, retrying briefly if the camera is still releasing the previous session.

        Measured 2026-09-29 on H6C: after ``StopVoiceCom`` the camera needs ~1.2 s to release the channel;
        reopening immediately returns "(code 29)" (operation failed), causing back-to-back intercom phrases to drop."""
        het = time.monotonic() + _CHO_NHA_KENH
        while True:
            self._gui(_MO_KENH)
            dong = self._doc(_CHO_MO_GIAY)
            if dong == "OK":
                return
            ma = re.search(r"mã (\d+)", dong)
            if not (ma and ma.group(1) == "29" and time.monotonic() < het):
                raise TalkError(dong or "HCNetSDK helper did not answer")
            time.sleep(0.3)

    def dong_kenh(self, cho: float) -> bool:
        """Signal end-of-audio so the helper flushes buffered audio and closes the channel. False on timeout."""
        try:
            self._gui(_DONG_KENH)
        except TalkError:
            return False
        xong = self._doc(cho) == "DONG"
        self.ranh_tu = time.monotonic()
        return xong

    def close(self) -> None:
        """Close stdin so the helper closes any open channel, logs out, and exits."""
        try:
            self.p.stdin.close()
        except OSError:
            pass
        try:
            self.p.wait(3)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait()
        if self._bao >= 0:
            os.close(self._bao)
            self._bao = -1


class HikTalkSession:
    """One talk turn using an already logged-in helper: open channel, stream audio, close channel."""

    def __init__(self, tro_giup: TroGiup, *, ffmpeg: str = "ffmpeg") -> None:
        self.tg, self.ffmpeg = tro_giup, ffmpeg
        self.ma, self.tan_so = tro_giup.ma, tro_giup.tan_so
        self.hong = False                            # helper failed to reply while closing
        self._ff: subprocess.Popen | None = None
        self._luong: threading.Thread | None = None
        self._t_dau: float | None = None
        self._da_ghi = 0.0
        #: Frame-forwarding thread error (helper died, etc.) — raised by ``send_pcm`` instead of stalling ffmpeg stdin.
        self._loi: BaseException | None = None

    def __enter__(self) -> HikTalkSession:
        # Start ffmpeg in parallel with channel open (codec is already known from login).
        ra = (["-c:a", "aac", "-b:a", "32k", "-f", "adts"] if self.ma == "AAC" else
              ["-c:a", "pcm_mulaw" if self.ma == "G711U" else "pcm_alaw",
               "-f", "mulaw" if self.ma == "G711U" else "alaw"])
        self._ff = subprocess.Popen(
            [self.ffmpeg, "-hide_banner", "-loglevel", "error",
             "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
             "-f", "s16le", "-ar", str(self.tan_so), "-ac", "1", "-i", "pipe:0",
             *ra, "-flush_packets", "1", "pipe:1"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            self.tg.mo_kenh()
        except BaseException:
            self._tat_ff()
            raise
        self._luong = threading.Thread(target=self._chuyen, args=(self._ff,),
                                       name="dahua-talk-hik", daemon=True)
        self._luong.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _chuyen(self, ff: subprocess.Popen) -> None:
        """Forward encoded frames from ffmpeg to the helper (4-byte length prefix + payload)."""
        du = b""
        try:
            while b := ff.stdout.read1(4096):
                if self.ma == "AAC":
                    khung, du = cat_adts(du + b)
                else:
                    du += b
                    n = len(du) // 160 * 160
                    khung = [du[i:i + 160] for i in range(0, n, 160)]
                    du = du[n:]
                if khung:
                    self.tg._gui(b"".join(struct.pack(">I", len(k)) + k for k in khung))
        except (OSError, ValueError, TalkError) as exc:
            # Issue #2: previously exited silently, leaving ffmpeg stdout unread until the pipe filled and
            # ``send_pcm`` hung on stdin.write (same class as the port-8086 bug fixed in 0.9.0). Record and kill ffmpeg.
            self._loi = exc
            if ff.poll() is None:
                ff.kill()

    def send_pcm(self, pcm: bytes) -> None:
        """Stream PCM16 LE mono at ``tan_so`` Hz. Returns when audio is nearly finished (like ``TalkSession``).

        On mid-playback disconnect, the helper reports ``LOI ...`` (issue #2 — previously it ignored
        ``NET_DVR_VoiceComSendData`` failures and appeared playing for 44 min into a dead socket), raising
        ``TalkError`` so media_player can reconnect or stop."""
        if self._loi is not None:
            raise TalkError(f"HCNetSDK helper stopped taking audio ({self._loi})")
        if loi := self.tg.loi_giua_luot():
            raise TalkError(loi)
        if self._t_dau is None:
            self._t_dau = time.monotonic()
        try:
            self._ff.stdin.write(pcm)
            self._ff.stdin.flush()
        except (BrokenPipeError, ValueError, AttributeError) as exc:
            raise TalkError(f"audio encoder stopped ({self._loi or exc})") from exc
        self._da_ghi += len(pcm) / (2 * self.tan_so)
        cho = self._t_dau + self._da_ghi - _DI_TRUOC - time.monotonic()
        if cho > 0:
            time.sleep(cho)

    def _tat_ff(self) -> None:
        ff, self._ff = self._ff, None
        if ff is None:
            return
        try:
            ff.stdin.close()
        except OSError:
            pass
        if self._luong is not None:
            self._luong.join(_TOI_DA_GIAY)
        if ff.poll() is None:
            ff.kill()
        ff.wait()

    def close(self) -> None:
        if self._ff is None:
            return
        self._tat_ff()
        # Remaining unplayed audio is at most ~``_DI_TRUOC`` + ffmpeg buffer, plus 0.5 s tail padding.
        con = (self._t_dau or 0) + self._da_ghi - time.monotonic()
        self.hong = not self.tg.dong_kenh(max(0.0, con) + 5.0)


class _PhienHik:
    def __init__(self, mo: MoPhienHik) -> None:
        self._mo, self._s = mo, None

    def __enter__(self) -> HikTalkSession:
        self._s = self._mo._mo_luot()
        return self._s

    def __exit__(self, *_exc) -> None:
        if self._s is not None:
            self._s.close()
            if self._s.hong:
                self._mo.close()


class MoPhienHik:
    """HCNetSDK talk-session factory for ``Speaker``; reuses a logged-in helper across turns.
    ``tan_so`` reflects the camera-reported sample rate (defaults to 16 kHz like H6C before first login)."""

    def __init__(self, host: str, username: str, password: str, *, sdk_dir: str,
                 ffmpeg: str = "ffmpeg", port: int = CONG_HIK) -> None:
        self.host, self.username, self.password = host, username, password
        self.sdk_dir, self.ffmpeg, self.port = sdk_dir, ffmpeg, port
        self.tan_so = 16000                          # EZVIZ H6C reports 16 kHz AAC
        self._tg: TroGiup | None = None
        self._khoa = threading.Lock()

    def __call__(self) -> _PhienHik:
        return _PhienHik(self)

    def _tro_giup(self) -> TroGiup:
        if self._tg is not None and not self._tg.dung_lai_duoc():
            self.close()
        if self._tg is None:
            self._tg = TroGiup(self.host, self.port, self.username, self.password, self.sdk_dir)
            self.tan_so = self._tg.tan_so            # future turns generate audio at this exact rate
        return self._tg

    def _mo_luot(self) -> HikTalkSession:
        with self._khoa:
            moi = self._tg is None or not self._tg.dung_lai_duoc()
            tg = self._tro_giup()
            try:
                return HikTalkSession(tg, ffmpeg=self.ffmpeg).__enter__()
            except TalkError:
                if moi or tg.p.poll() is None:
                    raise                            # freshly logged in failed, or camera refused
            # Cached helper died (e.g. camera rebooted) — re-login once.
            self.close()
            return HikTalkSession(self._tro_giup(), ffmpeg=self.ffmpeg).__enter__()

    def close(self) -> None:
        tg, self._tg = self._tg, None
        if tg is not None:
            tg.close()


def check_hik_talk(host: str, username: str, password: str, sdk_dir: str,
                   port: int = CONG_HIK) -> str:
    """Log in, open and immediately close the voice channel without playing audio. Returns camera's audio codec."""
    tg = TroGiup(host, port, username, password, sdk_dir)
    try:
        tg.mo_kenh()
        tg.dong_kenh(5.0)
        return tg.ma
    finally:
        tg.close()


__all__ = ["CONG_HIK", "HikTalkSession", "MoPhienHik", "TroGiup", "check_hik_talk",
           "sdk_san_sang"]
