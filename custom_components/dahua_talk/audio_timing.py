"""Content-free sender timing for a single Assist turn, shared with its worker."""

from datetime import datetime, timezone
import threading
import time
from uuid import uuid4


class AudioTiming:
    """Record first occurrences with a monotonic clock; never store text or audio."""

    def __init__(self, **context) -> None:
        self.turn_id = uuid4().hex
        self._lock = threading.Lock()
        self._context = context
        self._marks: dict[str, tuple[int, str]] = {}
        self.mark("turn_started")

    def context(self, **values) -> None:
        with self._lock:
            self._context.update(values)

    def mark(self, name: str) -> None:
        with self._lock:
            if name not in self._marks:
                self._marks[name] = (time.monotonic_ns(), datetime.now(timezone.utc).isoformat())

    def snapshot(self) -> dict:
        with self._lock:
            marks = dict(self._marks)
            context = dict(self._context)
        origin = marks["turn_started"][0]
        result = {"turn_id": self.turn_id, **context,
            "clock": "monotonic_ns", "first_rtp_meaning": "successful_sender_socket_write",
            "marks": {name: {"utc": utc, "offset_ms": round((ns-origin)/1_000_000, 3)}
                for name, (ns, utc) in marks.items()}}
        for name in ("first_pcm", "first_rtp"):
            result[name + "_before_intent_end"] = (
                marks[name][0] < marks["intent_end"][0]
                if name in marks and "intent_end" in marks else None)
        for left, right in (("intent_start", "first_pcm"), ("intent_start", "first_rtp"),
                ("tts_requested", "first_pcm"), ("first_pcm", "first_rtp"),
                ("admission_started", "admission_finished")):
            if left in marks and right in marks:
                result[left + "_to_" + right + "_ms"] = round((marks[right][0]-marks[left][0])/1_000_000, 3)
        return result
