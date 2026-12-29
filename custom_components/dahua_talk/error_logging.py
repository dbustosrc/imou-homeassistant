"""Complete error text and exception chains; redact secrets, never truncate."""
from __future__ import annotations

import codecs
import logging
import re
import traceback


def redact_secrets(text: str) -> str:
    """Keep error content intact except credential-bearing fields."""
    text = re.sub(r"(?i)((?:https?|rtsp)://)[^/\s@]+@", r"\1[REDACTED]@", text)
    text = re.sub(r"(?i)([?&](?:authsig|token|access_token|api_key|apikey|password|signature|key|k|x-amz-signature)=)[^&\s'\"<>]+",
                  r"\1[REDACTED]", text)
    return re.sub(r"(?i)(authorization:\s*(?:bearer|basic)\s+)\S+", r"\1[REDACTED]", text)


def log_exception(logger: logging.Logger, context: str, exc: BaseException) -> None:
    """Emit the original full traceback once, including chained SDK exceptions."""
    if getattr(exc, "_assist_camera_logged", False):
        return
    original = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    logger.error("%s\n%s", context, redact_secrets(original))
    exc._assist_camera_logged = True


async def log_stderr(stream, logger: logging.Logger, context: str, cancelled=lambda: False) -> None:
    """Drain every FFmpeg error line, preserving Unicode across read boundaries."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    while chunk := await stream.read(4096):
        pending += decoder.decode(chunk)
        while "\n" in pending:
            line, pending = pending.split("\n", 1)
            if not cancelled():
                logger.error("%s: %s", context, redact_secrets(line))
    pending += decoder.decode(b"", final=True)
    if pending and not cancelled():
        logger.error("%s: %s", context, redact_secrets(pending))
