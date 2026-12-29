"""Session control, atomic inhibition, and incremental WAV streaming parser.

Pure Python + Home Assistant time/event helpers; never performs blocking I/O
and never modifies Home Assistant Core internals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import struct
import time
from collections.abc import Callable
from typing import Any


class WavParseError(ValueError):
    """Raised when a streamed WAV payload has an invalid or unsupported format."""


class IncrementalWavParser:
    """Incremental RIFF/WAVE header parser yielding normalized mono PCM16 bytes.

    Tolerates headers split across arbitrary network/TTS chunk boundaries,
    extra metadata subchunks (LIST/INFO/JUNK), and streaming placeholder
    chunk sizes (0xFFFFFFFF or 0).
    """

    def __init__(self, max_header_bytes: int = 65536) -> None:
        self._buf = bytearray()
        self._max_header_bytes = max_header_bytes
        self._riff_parsed = False
        self._header_parsed = False
        self._skip_bytes = 0
        self._pcm_remainder = bytearray()
        self.sample_rate: int = 0
        self.channels: int = 0
        self.bits_per_sample: int = 0
        self.audio_format: int = 0

    @property
    def header_ready(self) -> bool:
        """Return True once fmt and data subchunks have been parsed."""
        return self._header_parsed

    def feed(self, chunk: bytes) -> bytes:
        """Feed incoming bytes and return normalized mono PCM16 payload."""
        if not chunk:
            return b""
        if self._header_parsed:
            return self._normalize_pcm(chunk)

        self._buf.extend(chunk)
        if len(self._buf) > self._max_header_bytes:
            raise WavParseError("WAV header exceeds maximum supported size")

        self._try_parse_header()
        if not self._header_parsed or not self._buf:
            return b""

        payload = bytes(self._buf)
        self._buf.clear()
        return self._normalize_pcm(payload)

    def finish(self) -> None:
        """Verify header completeness at end-of-stream."""
        if not self._header_parsed:
            raise WavParseError("Truncated or missing RIFF/WAVE header")

    def _try_parse_header(self) -> None:
        """Parse RIFF container and subchunks until the data subchunk starts."""
        buf = self._buf
        # Handle any bytes remaining to skip from a non-fmt/data subchunk.
        if self._skip_bytes > 0:
            drop = min(self._skip_bytes, len(buf))
            del buf[:drop]
            self._skip_bytes -= drop
            if self._skip_bytes > 0:
                return

        # Parse the initial 12-byte RIFF/WAVE header once.
        if not self._riff_parsed:
            if len(buf) < 12:
                return
            if buf[:4] != b"RIFF" or buf[8:12] != b"WAVE":
                raise WavParseError("Input stream is not a RIFF/WAVE container")
            del buf[:12]
            self._riff_parsed = True

        while len(buf) >= 8:
            sub_id = bytes(buf[:4])
            sub_size = struct.unpack("<I", buf[4:8])[0]
            if sub_id == b"fmt ":
                if sub_size < 16:
                    raise WavParseError(f"Invalid WAV fmt subchunk size: {sub_size}")
                padded = sub_size + (sub_size & 1)
                if len(buf) < 8 + padded:
                    return
                fmt = bytes(buf[8 : 8 + 16])
                audio_fmt, channels, rate, _br, _ba, bits = struct.unpack("<HHIIHH", fmt)
                if audio_fmt != 1:
                    raise WavParseError(f"Unsupported WAV audio format {audio_fmt} (PCM required)")
                if channels not in (1, 2):
                    raise WavParseError(f"Unsupported WAV channel count: {channels}")
                if bits != 16:
                    raise WavParseError(f"Unsupported WAV bit depth: {bits}")
                if rate <= 0:
                    raise WavParseError(f"Invalid WAV sample rate: {rate}")
                self.audio_format = audio_fmt
                self.channels = channels
                self.sample_rate = rate
                self.bits_per_sample = bits
                del buf[: 8 + padded]
            elif sub_id == b"data":
                if self.sample_rate <= 0:
                    raise WavParseError("WAV data subchunk appeared before fmt subchunk")
                del buf[:8]
                self._header_parsed = True
                return
            else:
                # Unknown/metadata subchunk (e.g. LIST, JUNK, fact): skip safely.
                padded = sub_size + (sub_size & 1)
                del buf[:8]
                if len(buf) >= padded:
                    del buf[:padded]
                else:
                    self._skip_bytes = padded - len(buf)
                    buf.clear()
                    return

    def _normalize_pcm(self, raw: bytes) -> bytes:
        """Align to sample frames and downmix stereo PCM16 to mono when needed."""
        frame_bytes = 2 * self.channels
        if self._pcm_remainder:
            data = bytes(self._pcm_remainder) + raw
            self._pcm_remainder.clear()
        else:
            data = raw

        usable = (len(data) // frame_bytes) * frame_bytes
        if usable < len(data):
            self._pcm_remainder.extend(data[usable:])
        if usable == 0:
            return b""
        aligned = data[:usable]
        if self.channels == 1:
            return aligned

        # Downmix interleaved stereo PCM16 LE to mono PCM16 LE.
        out = bytearray(usable // 2)
        for idx, (left, right) in enumerate(struct.iter_unpack("<hh", aligned)):
            struct.pack_into("<h", out, idx * 2, (left + right) // 2)
        return bytes(out)


@dataclass
class SessionStateManager:
    """Synchronous owner of audio generation, inhibition, and audio session state.

    All mutation methods are synchronous (no ``await``) so human takeover
    inhibition takes effect atomically before any queued coroutine can run.
    """

    audio_generation: int = 0
    inhibit_until_mono: float = 0.0
    inhibit_until_utc: float = 0.0
    inhibit_incident_id: str | None = None
    inhibit_reason: str | None = None
    active_session_id: str | None = None
    active_correlation_id: str | None = None
    phase: str = "idle"
    last_end_reason: str | None = None
    last_error: str | None = None
    channel_locally_free: bool = True
    worker_stopped: bool = True
    reconciled: bool = True
    on_inhibit_changed: Callable[[], None] | None = field(default=None, repr=False)

    def inhibition_snapshot(self) -> dict:
        """Persist only technical takeover metadata, never visitor/audio state."""
        return {"until_utc": self.inhibit_until_utc, "incident_id": self.inhibit_incident_id,
                "reason": self.inhibit_reason}

    def _inhibition_changed(self) -> None:
        if self.on_inhibit_changed is not None:
            self.on_inhibit_changed()

    def complete_abort(self) -> None:
        """Normalize telemetry only after the worker has actually stopped."""
        if self.phase == "aborting" and self.worker_stopped and self.channel_locally_free:
            self.phase = "inhibited" if self.is_inhibited() else "idle"

    def is_inhibited(self, now_mono: float | None = None) -> bool:
        """Return True if automated audio/sessions are currently inhibited."""
        now = time.monotonic() if now_mono is None else now_mono
        if not self.reconciled:
            return True
        return now < self.inhibit_until_mono

    def mark_unreconciled(self, reason: str = "awaiting_reconciliation") -> None:
        """Require explicit reconciliation after startup/reload before admitting new audio."""
        self.reconciled = False
        self.inhibit_reason = reason
        if self.phase == "idle":
            self.phase = "awaiting_reconciliation"

    def claim_inhibit(
        self,
        inhibit_seconds: float = 0.0,
        incident_id: str | None = None,
        reason: str = "human_takeover",
        now_mono: float | None = None,
        now_utc: float | None = None,
    ) -> int:
        """Atomically increment generation, inhibit new starts, and clear active session."""
        mono = time.monotonic() if now_mono is None else now_mono
        utc = time.time() if now_utc is None else now_utc
        self.audio_generation += 1
        if inhibit_seconds > 0:
            target_mono = mono + float(inhibit_seconds)
            target_utc = utc + float(inhibit_seconds)
            if target_mono > self.inhibit_until_mono:
                self.inhibit_until_mono = target_mono
                self.inhibit_until_utc = target_utc
            self.inhibit_incident_id = incident_id or self.inhibit_incident_id
            self.inhibit_reason = reason
            self.phase = "inhibited"
        else:
            self.phase = "aborting"
        self.active_session_id = None
        self.active_correlation_id = None
        self.last_end_reason = reason
        self.reconciled = True
        self._inhibition_changed()
        return self.audio_generation

    def restore_inhibit_until(
        self,
        until_utc: float,
        incident_id: str | None = None,
        reason: str = "restored_human_takeover",
        now_mono: float | None = None,
        now_utc: float | None = None,
    ) -> bool:
        """Restore a persisted UTC inhibition deadline after startup or reload."""
        mono = time.monotonic() if now_mono is None else now_mono
        utc = time.time() if now_utc is None else now_utc
        remaining = float(until_utc) - utc
        self.reconciled = True
        if remaining > 0:
            self.audio_generation += 1
            self.inhibit_until_mono = max(self.inhibit_until_mono, mono + remaining)
            self.inhibit_until_utc = max(self.inhibit_until_utc, float(until_utc))
            self.inhibit_incident_id = incident_id or self.inhibit_incident_id
            self.inhibit_reason = reason
            self.phase = "inhibited"
            self._inhibition_changed()
            return True
        if self.phase in ("inhibited", "awaiting_reconciliation") and mono >= self.inhibit_until_mono:
            self.phase = "idle"
        self._inhibition_changed()
        return False

    def release_inhibit(self, reason: str = "explicit_release") -> int:
        """Explicitly clear active inhibition without resurrecting old generations."""
        self.audio_generation += 1
        self.inhibit_until_mono = 0.0
        self.inhibit_until_utc = 0.0
        self.inhibit_incident_id = None
        self.inhibit_reason = None
        self.reconciled = True
        if self.phase in ("inhibited", "aborting"):
            self.phase = "idle"
        self.last_end_reason = reason
        self._inhibition_changed()
        return self.audio_generation

    def try_begin_session(
        self,
        session_id: str,
        correlation_id: str | None = None,
        *,
        expected_generation: int | None = None,
        ignore_inhibit: bool = False,
        now_mono: float | None = None,
    ) -> int | None:
        """Atomically admit a new session or reject if inhibited/stale."""
        if not ignore_inhibit and self.is_inhibited(now_mono):
            self.last_end_reason = "inhibited"
            return None
        if expected_generation is not None and expected_generation != self.audio_generation:
            self.last_end_reason = "stale_generation"
            return None
        self.audio_generation += 1
        self.active_session_id = session_id
        self.active_correlation_id = correlation_id
        self.last_error = None
        self.phase = "starting"
        return self.audio_generation

    def is_generation_current(self, generation: int) -> bool:
        """Return True if generation matches the current audio generation."""
        return generation == self.audio_generation

    def finish_session(self, generation: int, end_reason: str, error: str | None = None) -> None:
        """Mark session finished if generation is still current."""
        if generation != self.audio_generation:
            return
        self.active_session_id = None
        self.active_correlation_id = None
        self.last_end_reason = end_reason
        self.last_error = error
        if not self.is_inhibited():
            self.phase = "idle"


    def snapshot(self, talk_channel_active: bool = False) -> dict[str, Any]:
        """Return safe, JSON-serializable telemetry snapshot."""
        inhibited = self.is_inhibited()
        return {
            "session_id": self.active_session_id,
            "correlation_id": self.active_correlation_id,
            "audio_generation": self.audio_generation,
            "phase": "inhibited" if inhibited and not talk_channel_active else self.phase,
            "talk_channel_active": talk_channel_active,
            "channel_locally_free": self.channel_locally_free,
            "worker_stopped": self.worker_stopped,
            "inhibited": inhibited,
            "inhibit_until_utc": self.inhibit_until_utc if inhibited else 0.0,
            "inhibit_reason": self.inhibit_reason if inhibited else None,
            "last_end_reason": self.last_end_reason,
            "last_error": self.last_error,
        }
