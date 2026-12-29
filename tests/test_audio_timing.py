"""Verify incremental timing at real parser/socket boundaries using no network."""
import asyncio
import io
import threading
import wave
from unittest import mock

import pytest

from custom_components.dahua_talk.audio_timing import AudioTiming
from custom_components.dahua_talk.const import RTSP_PROFILE_REOLINK_PCMU
from custom_components.dahua_talk.rtsp_talk import RtspTalkSession
from custom_components.dahua_talk.speaker import Speaker


async def test_first_rtp_is_sent_while_source_and_intent_are_still_open(hass):
    timing = AudioTiming(session_id="fixture", generation=1)
    timing.mark("intent_start")
    timing.mark("tts_requested")
    sent = asyncio.Event()
    finish = asyncio.Event()
    loop = asyncio.get_running_loop()
    session = RtspTalkSession("example.test", "test", "test", profile=RTSP_PROFILE_REOLINK_PCMU)
    session.sock = mock.Mock()
    session.sock.sendall.side_effect = lambda packet: loop.call_soon_threadsafe(sent.set)
    speaker = Speaker(hass, lambda: session)
    speaker.admission = mock.Mock(async_check=mock.AsyncMock())
    wav = io.BytesIO()
    with wave.open(wav, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(8000)
        f.writeframes(b"\x10\x00" * 2048)
    data = wav.getvalue()

    async def source():
        yield data[:44+2560]
        await finish.wait()
        yield data[44+2560:]

    # The parser, speaker worker, G.711 encoder and socket write boundary are real.
    # Only opening/closing a physical camera and its acoustic drain are mocked.
    with mock.patch.object(session, "_mo"), mock.patch.object(session, "close"), \
            mock.patch.object(session, "finish_pcm", return_value=0):
        task = asyncio.create_task(speaker.async_play_wav_stream(source(), timing=timing))
        try:
            await asyncio.wait_for(sent.wait(), 3)
            # The socket callback can reach the event loop before mark() in the
            # worker; wait for its sender-side timestamp, never fabricate it.
            for _ in range(100):
                if "first_rtp" in timing.snapshot()["marks"]:
                    break
                await asyncio.sleep(.001)
            assert not task.done()
            before = timing.snapshot()
            assert "first_pcm" in before["marks"]
            assert "first_rtp" in before["marks"]
            assert before["first_rtp_before_intent_end"] is None
            timing.mark("intent_end")
        finally:
            finish.set()
            await asyncio.wait_for(task, 3)
    result = timing.snapshot()
    assert result["first_pcm_before_intent_end"] is True
    assert result["first_rtp_before_intent_end"] is True
    assert result["marks"]["first_pcm"]["offset_ms"] <= result["marks"]["admission_started"]["offset_ms"]
    assert result["marks"]["admission_finished"]["offset_ms"] <= result["marks"]["first_rtp"]["offset_ms"]
    assert session.rtp_packets_sent == 2


def test_failed_socket_send_never_claims_first_rtp():
    session = RtspTalkSession("example.test", "test", "test", profile=RTSP_PROFILE_REOLINK_PCMU)
    session.audio_timing = AudioTiming()
    session.sock = mock.Mock()
    session.sock.sendall.side_effect = OSError("Original send failure")
    with pytest.raises(OSError, match="Original send failure"):
        session._send_reolink_packet(b"\xff"*1024, threading.Event())
    assert "first_rtp" not in session.audio_timing.snapshot()["marks"]
    assert session.rtp_packets_sent == 0
