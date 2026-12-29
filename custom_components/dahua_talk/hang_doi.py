"""Bounded queue for audio streams: drops the OLDEST chunk when full, always keeping the newest audio and EOF marker.

Repository resource rule (docs/QUY-TAC-TAI-NGUYEN.md): queues must NEVER be unbounded. PCM audio arrives continuously;
if the talkback channel stalls while the producer keeps pushing, an unbounded queue grows and exhausts Home Assistant RAM."""

from __future__ import annotations

import asyncio
from typing import Any

#: Maximum queued chunks waiting to be sent to the camera (tens of ms each): enough for a few seconds of jitter, no more.
NOI_QUEUE_TOI_DA_KHUC = 400


def day_bo_cu_nhat(hang: "asyncio.Queue[Any]", muc: Any) -> bool:
    """Push ``muc`` into ``hang``; drop oldest items first when full. Returns True if any old chunk was dropped."""
    da_bo = False
    while hang.full():
        try:
            hang.get_nowait()
        except asyncio.QueueEmpty:
            break
        da_bo = True
    hang.put_nowait(muc)
    return da_bo
