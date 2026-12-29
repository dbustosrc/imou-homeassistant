"""Home Assistant-side camera speaker: accepts audio (PCM streams, WAV, URLs) and plays to the camera.

The transport (Imou 8086 16 kHz, Dahua 37777, RTSP backchannel, or HCNetSDK) is selected by ``mo_phien``;
each session exposes its native sample rate (``tan_so``). Audio is generated at that rate; sources at a
different rate (e.g. 8 kHz A-law intercom) are resampled just before sending.

Each camera runs at most one talk session at a time (``asyncio.Lock``): concurrent announcements and
Assist replies are serialized. The session runs in an executor thread because the camera transport is
blocking (synchronous sockets with real-time pacing).
"""

from __future__ import annotations

import asyncio
import inspect
import io
import logging
import math
import queue
import threading
import time
import wave
from array import array
from collections.abc import AsyncIterator, Callable
from typing import Any

from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.core import HomeAssistant

from .const import ABORT_WAIT_SECONDS
from .audio_timing import AudioTiming
from .baichuan_gate import TalkChannelBusy, TalkChannelUnavailable
from .error_logging import log_exception, log_stderr
from .rtsp_talk import TalkAbortedError
from .session_control import IncrementalWavParser
from .talk import KHOI, TAN_SO, TalkError

_LOGGER = logging.getLogger(__name__)

#: Live source (intercom): drop silent chunks older than this so the queue catches up to real time
#: during pauses (before utterances and between words) without dropping speech. Measured 2026-09-29 on
#: H6C: without this, the whole utterance lagged by channel-open delay (up to 1.25 s) plus 0.3 s pre-buffer.
TRE_SONG_GIAY = 0.15
#: Per-chunk RMS threshold (dBFS) considered silence — also used as the speech threshold by Intercom.
NGUONG_IM_DB = -45.0


#: Software speaker volume: maximum amplitude multiplier. media_player 50% = unity camera gain (1.0),
#: 100% = this factor (+6 dB). Applied before transmission so it works across all talk transports
#: (Imou 8086, Dahua 37777, RTSP backchannel, HCNetSDK) regardless of camera volume API support.
HE_SO_TOI_DA = 2.0


class AudioSourceError(TalkError):
    """Safe decoder/source failure: messages must never contain source URLs."""

    def __init__(self, message: str, *, recoverable: bool = False) -> None:
        super().__init__(message)
        self.recoverable = recoverable


def nhan_bien_do(pcm: bytes, he_so: float) -> bytes:
    """Scale PCM16 by ``he_so`` with int16 saturation clipping so excessive gain clips cleanly without wrapping."""
    if he_so == 1.0 or not pcm:
        return pcm
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    return array("h", (max(-32768, min(32767, int(x * he_so))) for x in a)).tobytes()


def muc_db(pcm: bytes) -> float:
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    tong = sum(x * x for x in a)
    return 10 * math.log10(tong / len(a) / 32768.0 ** 2) if tong else -120.0


def doi_tan_so(pcm: bytes, vao: int, ra: int) -> bytes:
    """Linear-interpolation resampling for PCM16 mono from ``vao`` Hz to ``ra`` Hz (sufficient for 8<->16 kHz speech)."""
    if vao == ra or not pcm:
        return pcm
    a = array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2])
    n = len(a)
    m = n * ra // vao
    out = array("h", bytes(2 * m))
    for j in range(m):
        x = j * vao / ra
        i = int(x)
        s0 = a[i]
        s1 = a[i + 1] if i + 1 < n else s0
        out[j] = int(s0 + (s1 - s0) * (x - i))
    return out.tobytes()


class Speaker:
    """``mo_phien()`` returns a talk session (``http_talk`` port 8086, ``talk.TalkSession`` port 37777,
    ``rtsp_talk.RtspTalkSession`` backchannel, or ``hik_talk``): context manager with ``send_pcm`` and ``tan_so``."""

    def __init__(self, hass: HomeAssistant, mo_phien: Callable[[], object]) -> None:
        self.hass = hass
        self._mo_phien = mo_phien
        self._lock = asyncio.Lock()
        self._state_lock = threading.Lock()
        self.playing = False
        self.worker_stopped = True
        self.channel_locally_free = True
        self._active_abort: threading.Event | None = None
        self._active_abort_async: asyncio.Event | None = None
        self._active_queue: queue.Queue | None = None
        self._active_session: Any = None
        #: Real OS-thread completion signals (never falsely satisfied when an asyncio.Future is cancelled).
        self._live_worker_done: threading.Event | None = None
        self._live_worker_done_async: asyncio.Event | None = None
        #: Speaker software volume multiplier (see `HE_SO_TOI_DA`) — re-read on EVERY chunk so mid-track
        #: changes take effect immediately. Not applied to live intercom sources (human voice stays unity).
        self.he_so = 1.0
        #: ``time.monotonic()`` when the LAST audio packet was sent (``send_pcm`` is real-time paced so this
        #: marks sender-side audio completion, excluding session teardown).
        self.het_tieng = 0.0
        self.playback_diagnostics: dict[str, Any] = {}
        self.admission: Any = None
        self.on_human_priority: Callable[[str], None] | None = None
        self.on_worker_state_changed: Callable[[], None] | None = None
        self._human_connections = 0

    async def async_begin_intercom(self) -> None:
        """A normal authenticated intercom connection takes priority without a separate button."""
        if self.admission is None:
            return
        self._human_connections += 1
        try:
            if self._human_connections == 1:
                if self.on_human_priority is not None:
                    self.on_human_priority("human_intercom")
                result = await self.async_abort()
                if not result["channel_locally_free"]:
                    raise TalkChannelUnavailable("previous_worker_not_stopped")
        except BaseException:
            self._human_connections -= 1
            raise

    def end_intercom(self) -> None:
        if self.admission is not None:
            self._human_connections = max(0, self._human_connections - 1)

    async def _check_admission(self, abort_async: asyncio.Event) -> None:
        if self._human_connections:
            raise TalkChannelBusy("human_intercom_active")
        check = asyncio.create_task(self.admission.async_check())
        aborted = asyncio.create_task(abort_async.wait())
        try:
            done, _ = await asyncio.wait({check, aborted}, return_when=asyncio.FIRST_COMPLETED)
            if aborted in done:
                check.cancel()
                await asyncio.gather(check, return_exceptions=True)
                return
            await check
        finally:
            for task in (check, aborted):
                if not task.done():
                    task.cancel()
            await asyncio.gather(check, aborted, return_exceptions=True)

    @property
    def tan_so(self) -> int:
        """Sample rate of the next session — callers should generate audio at this rate to avoid double resampling."""
        return int(getattr(self._mo_phien, "tan_so", TAN_SO))

    @staticmethod
    def _send_pcm_supports_abort(session: Any) -> bool:
        try:
            sig = inspect.signature(session.send_pcm)
            return len(sig.parameters) >= 2
        except (TypeError, ValueError):
            return False

    def _abort_active_session_sync(self) -> None:
        """Synchronously signal the active session to interrupt blocking I/O."""
        with self._state_lock:
            sess = self._active_session
        abort_fn = getattr(sess, "abort", None)
        if callable(abort_fn):
            try:
                abort_fn()
            except OSError:
                pass

    def trigger_abort_now(self) -> None:
        """Synchronously set abort flag and wake queue (safe inside event loop, zero await)."""
        with self._state_lock:
            huy = self._active_abort
            hang = self._active_queue
            async_ev = self._active_abort_async
        if huy is not None:
            huy.set()
        if async_ev is not None:
            async_ev.set()
        if hang is not None:
            try:
                hang.put_nowait(None)
            except queue.Full:
                pass

    def _on_worker_thread_exited(self, done_ev: threading.Event, done_async: asyncio.Event) -> None:
        """Event-loop callback invoked once the OS executor thread truly exits."""
        done_async.set()
        with self._state_lock:
            is_current = self._live_worker_done is done_ev
            if is_current:
                self._live_worker_done = None
                self._live_worker_done_async = None
        if is_current:
            self.playing = False
            self.worker_stopped = True
            self.channel_locally_free = not self._lock.locked()
            if self.on_worker_state_changed is not None:
                self.on_worker_state_changed()

    def _is_worker_thread_alive(self) -> bool:
        """Return True while an executor worker thread has not yet exited its finally block."""
        with self._state_lock:
            done_ev = self._live_worker_done
        return done_ev is not None and not done_ev.is_set()

    async def async_abort(self, timeout: float = ABORT_WAIT_SECONDS) -> dict[str, bool]:
        """Abort active speaker playback, interrupt socket I/O off-loop, and await REAL thread exit."""
        self.trigger_abort_now()
        if self.hass is not None:
            await self.hass.async_add_executor_job(self._abort_active_session_sync)
        else:
            self._abort_active_session_sync()
        with self._state_lock:
            done_async = self._live_worker_done_async
        if done_async is not None and not done_async.is_set():
            try:
                await asyncio.wait_for(done_async.wait(), timeout=timeout)
            except (TimeoutError, asyncio.CancelledError):
                pass
        thread_stopped = not self._is_worker_thread_alive()
        # Only attempt brief lock drain once the real OS thread has actually exited.
        if thread_stopped and self._lock.locked():
            await asyncio.sleep(0)
            if self._lock.locked():
                try:
                    async with asyncio.timeout(min(0.5, timeout)):
                        async with self._lock:
                            pass
                except TimeoutError:
                    pass
        self.playing = not thread_stopped
        self.worker_stopped = thread_stopped
        self.channel_locally_free = thread_stopped and not self._lock.locked()
        if thread_stopped:
            with self._state_lock:
                if self._live_worker_done is not None and self._live_worker_done.is_set():
                    self._live_worker_done = None
                    self._live_worker_done_async = None
        return {
            "worker_stopped": self.worker_stopped,
            "channel_locally_free": self.channel_locally_free,
        }

    def _phien(self, hang: "queue.Queue", vao: int, song: bool = False,
               huy: threading.Event | None = None,
               done_ev: threading.Event | None = None,
               done_async: asyncio.Event | None = None,
               loop: asyncio.AbstractEventLoop | None = None,
               timing: AudioTiming | None = None) -> float:
        """Executor worker thread: open talk session, pump PCM, and signal real thread exit."""
        giay = bo = 0.0
        huy = huy or threading.Event()
        session = None
        try:
            if huy.is_set():
                return 0.0
            session = self._mo_phien()
            if timing is not None and hasattr(session, "audio_timing"):
                session.audio_timing = timing
            if hasattr(session, "_abort") and isinstance(getattr(session, "_abort"), threading.Event):
                session._abort = huy
            with self._state_lock:
                self._active_session = session
            with session as s:
                if timing is not None:
                    timing.mark("transport_ready")
                ra = int(getattr(s, "tan_so", TAN_SO))
                khoi = KHOI * ra // TAN_SO                  # 40 ms
                supports_abort = self._send_pcm_supports_abort(s)
                du = b""
                while not huy.is_set() and (muc := hang.get()) is not None:
                    if song:
                        luc_toi, khuc = muc
                        if (time.monotonic() - luc_toi > TRE_SONG_GIAY
                                and muc_db(khuc) <= NGUONG_IM_DB):
                            bo += len(khuc) / (2 * vao)
                            continue
                    else:
                        khuc = nhan_bien_do(muc, self.he_so)
                    du += doi_tan_so(khuc, vao, ra)
                    n = len(du) // khoi * khoi
                    if n:
                        sent = s.send_pcm(du[:n], huy) if supports_abort else s.send_pcm(du[:n])
                        actual = sent if isinstance(sent, int) else n
                        if actual > 0:
                            self.het_tieng = time.monotonic()
                            giay += actual / (2 * ra)
                        du = du[n:]
                        if huy.is_set():
                            break
                if du and not huy.is_set():
                    sent = s.send_pcm(du, huy) if supports_abort else s.send_pcm(du)
                    actual = sent if isinstance(sent, int) else len(du)
                    if actual > 0:
                        self.het_tieng = time.monotonic()
                        giay += actual / (2 * ra)
                finish = getattr(s, "finish_pcm", None)
                if callable(finish) and not huy.is_set():
                    actual = finish(huy)
                    if actual > 0:
                        self.het_tieng = time.monotonic()
                        giay += actual / (2 * ra)
        except TalkAbortedError:
            _LOGGER.debug("speaker session aborted cleanly after %.2f s", giay)
        except OSError:
            if not huy.is_set():
                raise
            _LOGGER.debug("speaker socket closed during abort after %.2f s", giay)
        finally:
            if session is not None:
                self.playback_diagnostics.update({
                    "rtsp_profile": getattr(session, "profile", None),
                    "rtp_packets_sent": getattr(session, "rtp_packets_sent", None),
                    "rtp_payload_bytes": getattr(session, "rtp_payload_bytes", None),
                    "rtp_padding_bytes": getattr(session, "rtp_padding_bytes", None),
                })
            if timing is not None:
                timing.mark("playback_finished")
                self.playback_diagnostics["audio_timing"] = timing.snapshot()
            with self._state_lock:
                if session is not None and self._active_session is session:
                    self._active_session = None
            if done_ev is not None:
                done_ev.set()
            if done_async is not None and loop is not None:
                try:
                    loop.call_soon_threadsafe(self._on_worker_thread_exited, done_ev, done_async)
                except RuntimeError:
                    pass
        if bo:
            _LOGGER.debug("live source: skipped %.2f s of silence to catch up, played %.2f s", bo, giay)
        return giay

    async def async_close(self) -> None:
        """Unload entry: release persistent transport resources held across turns (e.g. HCNetSDK login)."""
        await self.async_abort()
        dong = getattr(self._mo_phien, "close", None)
        if dong is not None:
            # Bounded lock wait (issue #4): a wedged playback must not hang entry unload; release after timeout anyway.
            try:
                async with asyncio.timeout(10):
                    await self._lock.acquire()
            except TimeoutError:
                _LOGGER.warning("speaker still busy after 10 s, closing anyway")
                await self.hass.async_add_executor_job(dong)
                return
            try:
                await self.hass.async_add_executor_job(dong)
            finally:
                self._lock.release()

    async def async_play_pcm(self, chunks: AsyncIterator, tan_so: int = TAN_SO,
                             song: bool = False, huy: threading.Event | None = None,
                             timing: AudioTiming | None = None) -> float:
        """Play a PCM16 mono stream at ``tan_so`` Hz and return seconds transmitted.

        Retains ``self._lock`` until the executor worker finishes or reaches
        ``ABORT_WAIT_SECONDS`` on cancellation so no overlapping talkback session
        can start while a previous worker may still emit audio.
        """
        huy = huy or threading.Event()
        if huy.is_set():
            if hasattr(chunks, "aclose"):
                await chunks.aclose()
            return 0.0
        async with self._lock:
            # Fail closed if a prior executor thread timed out on abort and is still alive.
            if self._is_worker_thread_alive():
                self.playing = True
                self.worker_stopped = False
                self.channel_locally_free = False
                if hasattr(chunks, "aclose"):
                    try:
                        await chunks.aclose()
                    except Exception:  # noqa: BLE001
                        pass
                raise TalkError("Previous speaker worker thread is still running")

            hang: queue.Queue = queue.Queue()
            abort_async = asyncio.Event()
            done_ev = threading.Event()
            done_async = asyncio.Event()
            loop = asyncio.get_running_loop()
            if huy.is_set():
                abort_async.set()
            self.playing = True
            self.worker_stopped = False
            self.channel_locally_free = False
            with self._state_lock:
                self._active_abort = huy
                self._active_abort_async = abort_async
                self._active_queue = hang
            # Do not acquire a physical channel until the source has produced PCM.
            viec = None
            self.playback_diagnostics = {"source_pcm_bytes": 0}
            aiter = chunks.__aiter__()
            try:
                try:
                    while not huy.is_set() and not abort_async.is_set():
                        next_task = asyncio.create_task(aiter.__anext__())
                        abort_task = asyncio.create_task(abort_async.wait())
                        try:
                            done, _ = await asyncio.wait(
                                {next_task, abort_task}, return_when=asyncio.FIRST_COMPLETED,
                            )
                        finally:
                            for task in (next_task, abort_task):
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(next_task, abort_task, return_exceptions=True)
                        if abort_task in done or huy.is_set():
                            break
                        try:
                            khuc = next_task.result()
                        except StopAsyncIteration:
                            break
                        if khuc:
                            pcm = khuc[1] if song else khuc
                            if timing is not None:
                                timing.mark("first_pcm")
                            self.playback_diagnostics["source_pcm_bytes"] += len(pcm)
                            if viec is None:
                                if self.admission is not None and not song:
                                    if timing is not None:
                                        timing.mark("admission_started")
                                    try:
                                        await self._check_admission(abort_async)
                                    except (TalkChannelBusy, TalkChannelUnavailable) as exc:
                                        result = "busy" if isinstance(exc, TalkChannelBusy) else "unknown"
                                        self.playback_diagnostics["baichuan_admission"] = result
                                        if self.on_human_priority is not None:
                                            self.on_human_priority("external_channel_" + result)
                                        raise
                                    finally:
                                        if timing is not None:
                                            timing.mark("admission_finished")
                                    self.playback_diagnostics["baichuan_admission"] = "available"
                                if huy.is_set() or abort_async.is_set():
                                    break
                                with self._state_lock:
                                    self._live_worker_done = done_ev
                                    self._live_worker_done_async = done_async
                                viec = self.hass.async_add_executor_job(
                                    self._phien, hang, tan_so, song, huy, done_ev, done_async, loop, timing
                                )
                            hang.put(khuc)
                finally:
                    hang.put(None)          # always close talk session even if source fails
                    if hasattr(chunks, "aclose"):
                        try:
                            await chunks.aclose()
                        except Exception:  # noqa: BLE001
                            pass
                if huy.is_set():
                    await self.hass.async_add_executor_job(self._abort_active_session_sync)
                # Shield executor Future so consumer cancellation never falsely marks it done.
                seconds = await asyncio.shield(viec) if viec is not None else 0.0
                if seconds <= 0 and not huy.is_set() and not song:
                    raise AudioSourceError("empty_or_unsent_audio")
                return seconds
            except BaseException as exc:
                was_aborted = huy.is_set()
                if (isinstance(exc, Exception) and not isinstance(exc, (TalkChannelBusy, TalkAbortedError))
                        and (not was_aborted or isinstance(exc, (AudioSourceError, TalkChannelUnavailable)))):
                    log_exception(_LOGGER, "Camera speaker playback failed", exc)
                if viec is None:
                    done_ev.set()
                    done_async.set()
                if isinstance(exc, AudioSourceError):
                    self.playback_diagnostics["source_error"] = str(exc)
                huy.set()
                abort_async.set()
                hang.put(None)
                try:
                    await self.hass.async_add_executor_job(self._abort_active_session_sync)
                except Exception:  # noqa: BLE001
                    pass
                if viec is not None and not done_ev.is_set():
                    try:
                        await asyncio.wait_for(done_async.wait(), timeout=ABORT_WAIT_SECONDS)
                    except (TimeoutError, asyncio.CancelledError):
                        _LOGGER.warning(
                            "speaker worker thread did not exit within %.1f s after cancel",
                            ABORT_WAIT_SECONDS,
                        )
                if viec is not None:
                    # Retrieve late worker exceptions without cancelling its real thread.
                    viec.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
                if isinstance(exc, Exception) and not was_aborted and done_ev.is_set():
                    # Internal cleanup is not a human Stop. Preserve the original
                    # failure and the caller's abort flag once the thread is safe.
                    huy.clear()
                raise
            finally:
                if timing is not None:
                    self.playback_diagnostics["audio_timing"] = timing.snapshot()
                if viec is None:
                    done_ev.set()
                    done_async.set()
                thread_stopped = done_ev.is_set()
                self.playing = not thread_stopped
                self.worker_stopped = thread_stopped
                self.channel_locally_free = thread_stopped
                with self._state_lock:
                    if thread_stopped:
                        if self._active_abort is huy:
                            self._active_abort = None
                        if self._active_abort_async is abort_async:
                            self._active_abort_async = None
                        if self._active_queue is hang:
                            self._active_queue = None
                        if self._live_worker_done is done_ev:
                            self._live_worker_done = None
                        if self._live_worker_done_async is done_async:
                            self._live_worker_done_async = None
                # Run after the async lock is released; never report a live OS
                # worker as stopped merely because its asyncio waiter ended.
                if self.on_worker_state_changed is not None:
                    loop.call_soon(self.on_worker_state_changed)

    async def _ffmpeg_pcm(self, tan_so: int, args_vao: list[str], du_lieu: bytes | None = None,
                          huy: threading.Event | None = None) -> AsyncIterator[bytes]:
        """Decode any audio source to streamed PCM16 mono at ``tan_so`` Hz using HA's ffmpeg."""
        if huy is not None and huy.is_set():
            return
        proc = await asyncio.create_subprocess_exec(
            get_ffmpeg_manager(self.hass).binary, "-nostdin", "-hide_banner",
            "-loglevel", "error", *args_vao,
            "-vn", "-ac", "1", "-ar", str(tan_so), "-f", "s16le", "pipe:",
            stdin=asyncio.subprocess.PIPE if du_lieu is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        stderr_task = asyncio.create_task(log_stderr(
            proc.stderr, _LOGGER, "FFmpeg speaker decoder", lambda: huy is not None and huy.is_set()))
        if du_lieu is not None:
            proc.stdin.write(du_lieu)
            proc.stdin.close()
        try:
            pending = b""
            source_bytes = 0
            while not (huy is not None and huy.is_set()):
                try:
                    khuc = await asyncio.wait_for(proc.stdout.read(KHOI * 8), timeout=15)
                except TimeoutError as exc:
                    raise AudioSourceError("decoder_read_timeout", recoverable=source_bytes > 0) from exc
                if not khuc:
                    break
                pending += khuc
                size = len(pending) // 2 * 2
                if size:
                    source_bytes += size
                    yield pending[:size]
                    pending = pending[size:]
            if huy is None or not huy.is_set():
                try:
                    code = await asyncio.wait_for(proc.wait(), timeout=3)
                except TimeoutError as exc:
                    raise AudioSourceError("decoder_exit_timeout") from exc
                self.playback_diagnostics["decoder_exit_code"] = code
                if code != 0:
                    raise AudioSourceError("decoder_failed")
                if pending:
                    raise AudioSourceError("incomplete_pcm_sample")
        finally:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            await stderr_task

    async def async_play_url(self, url: str, huy: threading.Event | None = None, tu_giay: float = 0.0) -> float:
        """Play a URL (resolved media source, file, HTTP stream, etc.) starting at ``tu_giay`` seconds
        (resume after pause/announcement). See `async_play_pcm` for ``huy``."""
        ts = self.tan_so
        tua = ["-ss", f"{tu_giay:.2f}"] if tu_giay > 0 else []
        return await self.async_play_pcm(self._ffmpeg_pcm(
            ts, ["-protocol_whitelist", "http,https,file,tcp,tls,crypto,hls", *tua, "-i", url],
            huy=huy), ts, huy=huy)

    async def async_play_wav(self, data: bytes, huy: threading.Event | None = None) -> float:
        """Play a WAV payload. Bypasses ffmpeg when already PCM16 mono at the speaker's native sample rate."""
        ts = self.tan_so
        try:
            with wave.open(io.BytesIO(data), "rb") as w:
                dung = (w.getframerate(), w.getsampwidth(), w.getnchannels()) == (ts, 2, 1)
                pcm = w.readframes(w.getnframes()) if dung else b""
        except (wave.Error, EOFError):
            dung = False
        if dung:
            step = KHOI * ts // TAN_SO

            async def _sliced():
                for i in range(0, len(pcm), step):
                    if huy is not None and huy.is_set():
                        break
                    yield pcm[i:i + step]

            return await self.async_play_pcm(_sliced(), ts, huy=huy)
        return await self.async_play_pcm(
            self._ffmpeg_pcm(ts, ["-i", "pipe:"], data, huy=huy), ts, huy=huy)

    async def async_play_wav_stream(
        self,
        byte_chunks: AsyncIterator[bytes],
        huy: threading.Event | None = None,
        timing: AudioTiming | None = None,
    ) -> float:
        """Incrementally parse a streamed WAV response and play PCM without buffering the full clip."""
        huy = huy or threading.Event()
        parser = IncrementalWavParser()
        first_pcm = b""

        async for raw in byte_chunks:
            if huy.is_set():
                if hasattr(byte_chunks, "aclose"):
                    await byte_chunks.aclose()
                return 0.0
            pcm = parser.feed(raw)
            if parser.header_ready:
                first_pcm = pcm
                if timing is not None:
                    timing.mark("first_pcm")
                break

        if huy.is_set():
            if hasattr(byte_chunks, "aclose"):
                await byte_chunks.aclose()
            return 0.0

        parser.finish()
        src_rate = parser.sample_rate

        async def _pcm_stream() -> AsyncIterator[bytes]:
            try:
                if first_pcm and not huy.is_set():
                    yield first_pcm
                async for raw in byte_chunks:
                    if huy.is_set():
                        break
                    pcm = parser.feed(raw)
                    if pcm:
                        yield pcm
            finally:
                if hasattr(byte_chunks, "aclose"):
                    try:
                        await byte_chunks.aclose()
                    except Exception:  # noqa: BLE001
                        pass

        return await self.async_play_pcm(_pcm_stream(), tan_so=src_rate, huy=huy,
            **({"timing": timing} if timing is not None else {}))
