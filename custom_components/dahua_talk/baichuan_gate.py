"""One-shot speaker admission using Home Assistant's native Reolink SDK.

TalkConfig is an acquisition, not a read-only occupancy sensor. Release only an
acknowledged own acquisition before RTSP, never reset/retry a busy caller. No
Baichuan audio codec or PR API is used. Imports are lazy for non-Reolink cameras.
"""
from __future__ import annotations

import asyncio
import logging
from xml.etree import ElementTree as ET

from .talk import TalkError
from .error_logging import log_exception

_LOGGER = logging.getLogger(__name__)


class TalkChannelBusy(TalkError):
    """Another client owns the speaker; automated playback must yield."""


class TalkChannelUnavailable(TalkError):
    """Admission is unknown or cleanup failed; do not send audio."""


def talk_config(xml: str) -> str:
    """Build the public TalkConfig schema from validated native capabilities."""
    ability = ET.fromstring(xml).find("TalkAbility")
    if ability is None:
        raise TalkChannelUnavailable("invalid_talk_ability")
    duplex = ability.findtext("duplexList/duplex")
    modes = [x.text for x in ability.findall("audioStreamModeList/audioStreamMode")]
    configs = ability.findall("audioConfigList/audioConfig")
    config = next((c for c in configs if c.findtext("audioType") == "adpcm"
                   and c.findtext("samplePrecision") == "16"
                   and c.findtext("soundTrack") == "mono"), None)
    if duplex != "FDX" or "followVideoStream" not in modes or config is None:
        raise TalkChannelUnavailable("unsupported_talk_ability")
    if (config.findtext("sampleRate") not in ("8000", "16000")
            or not (config.findtext("lengthPerEncoder") or "").isdigit()
            or not 0 < int(config.findtext("lengthPerEncoder")) <= 65535):
        raise TalkChannelUnavailable("invalid_talk_audio_profile")
    root = ET.Element("body")
    talk = ET.SubElement(root, "TalkConfig", version="1.1")
    for name, value in (("channelId", "0"), ("duplex", duplex),
                        ("audioStreamMode", "followVideoStream")):
        ET.SubElement(talk, name).text = value
    audio = ET.SubElement(talk, "audioConfig")
    for name in ("audioType", "sampleRate", "samplePrecision", "lengthPerEncoder", "soundTrack"):
        ET.SubElement(audio, name).text = config.findtext(name)
    return ET.tostring(root, encoding="unicode", xml_declaration=True)


class BaichuanGate:
    """Short-lived independent SDK client; no production integration internals."""

    def __init__(self, host: str, username: str, password: str) -> None:
        self._host, self._username, self._password = host, username, password
        self.last_result = "not_checked"

    async def async_check(self) -> None:
        # Complete bounded ownership cleanup even if the producer gets cancelled.
        task = asyncio.create_task(self._probe())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await asyncio.shield(task)
            except Exception as exc:  # Preserve cleanup failure even during cancellation.
                if not isinstance(exc, TalkChannelBusy):
                    log_exception(_LOGGER, "Baichuan admission cleanup failed", exc)
            raise

    async def _probe(self) -> None:
        host = None
        owned = False
        release_attempted = False
        self.last_result = "checking"
        try:
            from reolink_aio.api import Host
            from reolink_aio.exceptions import ApiError

            host = Host(self._host, self._username, self._password, bc_only=True, timeout=3)
            async with asyncio.timeout(15):
                await host.baichuan.login()
                body = talk_config(await host.baichuan.send(cmd_id=10, channel=0, retry=1))
                try:
                    await host.baichuan.send(cmd_id=201, channel=0, body=body, retry=1)
                except ApiError as exc:
                    if exc.rspCode in (421, 422):
                        self.last_result = "busy"
                        raise TalkChannelBusy("external_channel_busy") from None
                    raise
                owned = True
                release_attempted = True
                await host.baichuan.send(cmd_id=11, channel=0, retry=1)
                owned = False
                self.last_result = "available"
        except TalkChannelBusy:
            raise
        except Exception as exc:
            self.last_result = "unknown"
            raise TalkChannelUnavailable("baichuan_admission_failed") from exc
        finally:
            # No second reset after an uncertain release. Never reset unowned talk.
            if host is not None and owned and not release_attempted:
                try:
                    async with asyncio.timeout(4):
                        await host.baichuan.send(cmd_id=11, channel=0, retry=1)
                except Exception as exc:
                    self.last_result = "unknown"
                    log_exception(_LOGGER, "Baichuan owned-session release failed", exc)
            if host is not None:
                try:
                    async with asyncio.timeout(4):
                        await host.logout()
                except Exception as exc:
                    log_exception(_LOGGER, "Baichuan logout failed", exc)
                try:
                    await host._aiohttp_session.close()
                except Exception as exc:
                    log_exception(_LOGGER, "Baichuan HTTP session cleanup failed", exc)
