"""Isolated transport and generic Assist audio-session regression tests.

Covers:
1. IncrementalWavParser (split headers, 0xFFFFFFFF streaming size, metadata subchunk
   skipping, stereo->mono downmix, corrupt/truncated stream errors).
2. RtspTalkSession cooperative abort mid-RTP block and during blocked handshake/socket.
3. Speaker sliced WAV abort, incremental WAV streaming + mid-stream abort, and
   lock/worker_stopped/channel_locally_free guarantees.
4. DahuaTalkPlayer announce=True cancellation, inhibition rejection, and
   auto_resume_playback=False behavior.
5. DahuaTalkSatellite:
   - CancelledError survival when HA Core cancels _pipeline_task during
     start_conversation / announce.
   - on_demand_mode=True spawns zero mic FFmpeg processes while idle.
   - Progressive TTS streaming on RUN_START + INTENT_PROGRESS without double playback
     on TTS_END, plus fallback to TTS_END.
   - Atomic race: abort_session(inhibit_seconds=60) rejects queued audio sessions
     and discards late TTS callbacks from prior generation until release_inhibit.
   - Native HA chat_session reuse within TTL vs fresh session after expiry.
   - Raw STT errors returned without conversation or visitor policy.
   - Startup/reload restore_inhibit restoration.
"""

from __future__ import annotations

import asyncio
import io
import socket
import struct
import threading
import time
import wave
from unittest import mock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components import conversation
from homeassistant.components.assist_pipeline import (
    PipelineEvent,
    PipelineEventType,
    PipelineStage,
)
from homeassistant.core import State
from homeassistant.helpers import chat_session, entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.dahua_talk import assist_satellite as sat_mod
from custom_components.dahua_talk import rtsp_talk
from custom_components.dahua_talk.const import DOMAIN, EVENT_SESSION, CONF_TALK
from custom_components.dahua_talk.session_control import (
    IncrementalWavParser,
    SessionStateManager,
    WavParseError,
)
from custom_components.dahua_talk.speaker import Speaker
from custom_components.dahua_talk.talk import TalkError


def _make_wav_bytes(
    pcm: bytes,
    rate: int = 8000,
    channels: int = 1,
    streaming_size: bool = False,
    with_list_chunk: bool = False,
) -> bytes:
    """Build a standard or streaming (0xFFFFFFFF) RIFF/WAVE payload."""
    fmt_body = struct.pack(
        "<HHIIHH",
        1,
        channels,
        rate,
        rate * channels * 2,
        channels * 2,
        16,
    )
    chunks = bytearray()
    chunks += b"fmt " + struct.pack("<I", len(fmt_body)) + fmt_body
    if with_list_chunk:
        info = b"INFOINAM\x04\x00\x00\x00test"
        chunks += b"LIST" + struct.pack("<I", len(info)) + info
    data_sz = 0xFFFFFFFF if streaming_size else len(pcm)
    chunks += b"data" + struct.pack("<I", data_sz) + pcm
    riff_sz = 0xFFFFFFFF if streaming_size else (4 + len(chunks))
    return b"RIFF" + struct.pack("<I", riff_sz) + b"WAVE" + bytes(chunks)


def _entry(mic: str = "", host: str = "192.168.1.64") -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Doorbell",
        data={
            "name": "Doorbell",
            "host": host,
            "port": 554,
            "username": "admin",
            "password": "secret",
            CONF_TALK: "rtsp",
            "rtsp_path": "/Preview_01_sub",
            "mic_url": mic,
        },
    )


async def _setup_entry(hass, entry: MockConfigEntry):
    assert await async_setup_component(hass, "homeassistant", {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(reg, entry.entry_id)
    mp = next(e.entity_id for e in entries if e.domain == "media_player")
    sat = next(e.entity_id for e in entries if e.domain == "assist_satellite")
    on_demand = next(e.entity_id for e in entries if e.unique_id.endswith("-on_demand_mode"))
    auto_resume = next(e.entity_id for e in entries if e.unique_id.endswith("-auto_resume_playback"))
    sat_entity = hass.data["entity_components"]["assist_satellite"].get_entity(sat)
    return mp, sat, sat_entity, on_demand, auto_resume


# ── 1. IncrementalWavParser ───────────────────────────────────────────────────


def test_incremental_wav_parser_split_chunks_and_streaming_size():
    pcm = struct.pack("<80h", *[1234] * 80)
    wav = _make_wav_bytes(pcm, rate=8000, channels=1, streaming_size=True, with_list_chunk=True)

    # Feed 1 byte at a time to stress arbitrary header/data splits.
    parser = IncrementalWavParser()
    out = bytearray()
    for i in range(len(wav)):
        out.extend(parser.feed(wav[i : i + 1]))
    parser.finish()
    assert parser.header_ready
    assert parser.sample_rate == 8000
    assert parser.channels == 1
    assert bytes(out) == pcm


def test_incremental_wav_parser_stereo_downmix():
    stereo = struct.pack("<4h", 1000, 3000, -2000, -4000)
    wav = _make_wav_bytes(stereo, rate=16000, channels=2)
    parser = IncrementalWavParser()
    out = parser.feed(wav[:17]) + parser.feed(wav[17:])
    parser.finish()
    assert parser.sample_rate == 16000
    assert struct.unpack("<2h", out) == (2000, -3000)


def test_incremental_wav_parser_rejects_corrupt_and_truncated():
    with pytest.raises(WavParseError):
        IncrementalWavParser().feed(b"OggS000000000000")
    p = IncrementalWavParser()
    p.feed(b"RIFF\x24\x00\x00\x00WAVE")
    with pytest.raises(WavParseError):
        p.finish()


# ── 2. RtspTalkSession cooperative abort ──────────────────────────────────────


@pytest.mark.usefixtures("socket_enabled")
def test_rtsp_send_pcm_aborts_mid_block():
    from tests.test_rtsp_talk import CameraRtsp

    cam = CameraRtsp()
    try:
        abort = threading.Event()
        # 1.0 s of 8 kHz PCM = 50 RTP packets (20 ms each).
        pcm = struct.pack("<8000h", *[500] * 8000)
        timer = threading.Timer(0.06, abort.set)
        t0 = time.monotonic()
        timer.start()
        with rtsp_talk.RtspTalkSession("127.0.0.1", "admin", "mk", port=cam.cong) as sess:
            sent = sess.send_pcm(pcm, abort)
        elapsed = time.monotonic() - t0
        timer.cancel()
        assert elapsed < 0.4, f"send_pcm took {elapsed:.2f}s instead of aborting promptly"
        assert sent < len(pcm)
        rtp_packets = [g for ch, g in cam.rtp if ch == 0]
        assert 1 <= len(rtp_packets) <= 10
    finally:
        cam.dong()


@pytest.mark.usefixtures("socket_enabled")
def test_rtsp_handshake_abort_interrupts_stalled_socket():
    """Camera accepts TCP then stalls DESCRIBE response; abort() unblocks promptly."""
    srv = socket.create_server(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    accepted = threading.Event()
    stop = threading.Event()
    conns = []

    def _stall_server():
        try:
            conn, _ = srv.accept()
            conns.append(conn)
            accepted.set()
            stop.wait(5.0)
        except OSError:
            pass

    t = threading.Thread(target=_stall_server, daemon=True)
    t.start()
    try:
        sess = rtsp_talk.RtspTalkSession("127.0.0.1", "admin", "mk", port=port)

        def _trigger_abort():
            accepted.wait(2.0)
            sess.abort()

        killer = threading.Thread(target=_trigger_abort, daemon=True)
        killer.start()
        t0 = time.monotonic()
        with pytest.raises((rtsp_talk.TalkAbortedError, TalkError, OSError)):
            with sess:
                pass
        elapsed = time.monotonic() - t0
        killer.join(2.0)
        assert elapsed < 1.5, f"stalled handshake took {elapsed:.2f}s to abort"
    finally:
        stop.set()
        for c in conns:
            c.close()
        srv.close()
        t.join(2.0)
        assert not t.is_alive()


# ── 3. Speaker sliced WAV, incremental WAV stream & lock/abort guarantees ─────


async def test_speaker_wav_stream_progressive_and_abort(hass):
    sent_blocks: list[bytes] = []
    block_started = asyncio.Event()
    loop = asyncio.get_running_loop()

    class FakeSession:
        tan_so = 8000

        def __init__(self):
            self._abort = threading.Event()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def abort(self):
            self._abort.set()

        def send_pcm(self, pcm: bytes, abort: threading.Event | None = None) -> int:
            sent_blocks.append(pcm)
            loop.call_soon_threadsafe(block_started.set)
            if abort is not None and abort.wait(0.05):
                return 0
            return len(pcm)

    speaker = Speaker(hass, FakeSession)
    pcm_chunk = b"\x01\x02" * 320  # 40 ms @ 8 kHz
    wav = _make_wav_bytes(pcm_chunk * 20, rate=8000, channels=1, streaming_size=True)
    release_rest = asyncio.Event()

    async def slow_stream():
        # Header + first 2 chunks immediately, then stall waiting for release_rest.
        yield wav[:20]
        yield wav[20 : 44 + len(pcm_chunk) * 2]
        await release_rest.wait()
        yield wav[44 + len(pcm_chunk) * 2 :]

    abort = threading.Event()
    play_task = asyncio.create_task(speaker.async_play_wav_stream(slow_stream(), huy=abort))
    await asyncio.wait_for(block_started.wait(), timeout=2.0)
    assert len(sent_blocks) >= 1, "progressive streaming must emit audio BEFORE full stream finishes"
    res = await speaker.async_abort(timeout=2.0)
    release_rest.set()
    await asyncio.wait_for(play_task, timeout=2.0)
    assert res["worker_stopped"] is True
    assert res["channel_locally_free"] is True
    assert speaker.playing is False


async def test_speaker_sliced_wav_abort(hass):
    sent_chunks = 0

    class FakeSession:
        tan_so = 8000

        def __init__(self):
            self._abort = threading.Event()

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def abort(self):
            self._abort.set()

        def send_pcm(self, pcm: bytes, abort: threading.Event | None = None) -> int:
            nonlocal sent_chunks
            sent_chunks += 1
            if abort is not None and abort.wait(0.03):
                return 0
            return len(pcm)

    speaker = Speaker(hass, FakeSession)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x00\x00" * 8000)  # 1.0 s = 25 chunks of 40 ms
    abort = threading.Event()
    task = asyncio.create_task(speaker.async_play_wav(buf.getvalue(), huy=abort))
    await asyncio.sleep(0.08)
    await speaker.async_abort(timeout=2.0)
    await asyncio.wait_for(task, timeout=2.0)
    assert 1 <= sent_chunks < 20


# ── 4. DahuaTalkPlayer announce cancellation, inhibition & auto_resume=False ──


async def test_player_announce_cancelled_by_abort_and_inhibit_rejects_new_play(hass):
    entry = _entry()
    mp, _sat, _sat_e, _on_demand, auto_resume = await _setup_entry(hass, entry)
    started = asyncio.Event()
    calls = 0

    async def play_forever(url, huy=None, tu_giay=0.0):
        nonlocal calls
        calls += 1
        started.set()
        while huy is None or not huy.is_set():
            await asyncio.sleep(0.01)
        return 0.1

    with mock.patch.object(entry.runtime_data.speaker, "async_play_url", play_forever):
        ann_task = asyncio.create_task(
            hass.services.async_call(
                "media_player",
                "play_media",
                {
                    "entity_id": mp,
                    "media_content_id": "http://x/hello.wav",
                    "media_content_type": "music",
                    "announce": True,
                },
                blocking=True,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        res = await hass.services.async_call(
            DOMAIN,
            "abort_session",
            {"entity_id": mp, "inhibit_seconds": 60, "reason": "human_takeover"},
            blocking=True,
            return_response=True,
        )
        await asyncio.wait_for(ann_task, timeout=2.0)
        assert res["inhibited"] is True
        assert res["worker_stopped"] is True
        assert res["channel_locally_free"] is True

        # New play_media must be rejected while inhibited (calls stays 1).
        await hass.services.async_call(
            "media_player",
            "play_media",
            {
                "entity_id": mp,
                "media_content_id": "http://x/late.wav",
                "media_content_type": "music",
                "announce": True,
            },
            blocking=True,
        )
        assert calls == 1
        assert hass.states.get(mp).attributes["inhibited"] is True

        # Release inhibit allows playback again.
        await hass.services.async_call(
            DOMAIN, "release_inhibit", {"entity_id": mp}, blocking=True
        )
        assert hass.states.get(mp).attributes["inhibited"] is False

    # Turn off auto_resume_playback and verify dropped playback does NOT auto-resume.
    await hass.services.async_call("switch", "turn_off", {"entity_id": auto_resume}, blocking=True)
    assert entry.runtime_data.auto_resume_playback is False
    drop_calls = 0
    clock = [0.0]

    async def drop_after_10s(url, huy=None, tu_giay=0.0):
        nonlocal drop_calls
        drop_calls += 1
        clock[0] += 10.0
        raise TalkError("Broken pipe")

    from types import SimpleNamespace
    from custom_components.dahua_talk import media_player as mp_mod

    with (
        mock.patch.object(entry.runtime_data.speaker, "async_play_url", drop_after_10s),
        mock.patch.object(mp_mod, "time", SimpleNamespace(monotonic=lambda: clock[0])),
    ):
        await hass.services.async_call(
            "media_player",
            "play_media",
            {"entity_id": mp, "media_content_id": "http://x/a.wav", "media_content_type": "music"},
            blocking=True,
        )
        await asyncio.sleep(0.05)
    assert drop_calls == 1, "auto_resume_playback=False must not auto-reconnect on drop"


# ── 5. DahuaTalkSatellite: CancelledError survival, on_demand, progressive TTS ─


async def test_satellite_survives_external_pipeline_cancellation(hass):
    """HA Core cancelling _pipeline_task (e.g., start_conversation/announce) must NOT kill _chay()."""
    entry = _entry(mic="http://mic")
    runs = 0

    async def fake_accept(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        nonlocal runs
        runs += 1
        if runs == 1:
            # Simulate Core cancelling _pipeline_task (not the outer _chay task).
            raise asyncio.CancelledError()
        await asyncio.Event().wait()

    async def fake_mic(self):
        await asyncio.Event().wait()

    with (
        mock.patch.object(sat_mod.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", fake_accept),
        mock.patch.object(sat_mod.DahuaTalkSatellite, "_doc_mic", fake_mic),
    ):
        await _setup_entry(hass, entry)
        for _ in range(100):
            if runs >= 2:
                break
            await asyncio.sleep(0.01)
        assert runs >= 2, "_chay() died on internal pipeline CancelledError!"
        await hass.config_entries.async_unload(entry.entry_id)


async def test_on_demand_mode_opens_zero_ffmpeg_while_idle(hass):
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    entry = _entry(mic="rtsp://cam/sub")
    mock_restore_cache(
        hass,
        [State("switch.doorbell_on_demand_microphone_mode", "on")],
    )
    spawned = []

    async def fake_exec(*args, **kw):
        if "-af" in args:
            spawned.append(args)
        raise AssertionError("ffmpeg should not spawn while idle in on_demand_mode")

    with mock.patch.object(sat_mod.asyncio, "create_subprocess_exec", fake_exec):
        _mp, _sat, sat_entity, on_demand, _auto = await _setup_entry(hass, entry)
        # Explicitly toggle on_demand_mode ON to guarantee even if entity_id slug differs.
        await hass.services.async_call("switch", "turn_on", {"entity_id": on_demand}, blocking=True)
        await asyncio.sleep(0.1)
        assert entry.runtime_data.on_demand_mode is True
        assert spawned == []
        assert sat_entity._vong is None or sat_entity._vong.done()
        await hass.config_entries.async_unload(entry.entry_id)


async def test_progressive_tts_starts_on_intent_progress_without_double_play(hass):
    entry = _entry()
    _mp, _sat, sat_entity, _od, _ar = await _setup_entry(hass, entry)
    played_tokens: list[str] = []

    class FakeStream:
        extension = "wav"

        def __init__(self, tok: str):
            self.tok = tok

        async def async_stream_result(self):
            yield _make_wav_bytes(b"\x00\x00" * 160, rate=8000, streaming_size=True)

    async def fake_play_stream(byte_chunks, huy=None):
        played_tokens.append("stream")
        async for _ in byte_chunks:
            pass
        return 0.02

    sat_entity._prepare_turn_state(entry.runtime_data.session.audio_generation, threading.Event())
    with (
        mock.patch.object(sat_mod.tts, "async_get_stream", side_effect=lambda _h, tok: FakeStream(tok)),
        mock.patch.object(entry.runtime_data.speaker, "async_play_wav_stream", fake_play_stream),
    ):
        sat_entity.on_pipeline_event(
            PipelineEvent(
                PipelineEventType.RUN_START,
                {"tts_output": {"token": "tok-early", "stream_response": True}},
            )
        )
        sat_entity.on_pipeline_event(
            PipelineEvent(PipelineEventType.INTENT_PROGRESS, {"tts_start_streaming": True})
        )
        # Subsequent TTS_END must NOT trigger a second playback!
        sat_entity.on_pipeline_event(
            PipelineEvent(PipelineEventType.TTS_END, {"tts_output": {"token": "tok-early"}})
        )
        await asyncio.wait_for(sat_entity._tts_xong.wait(), timeout=2.0)
        await hass.async_block_till_done()
    assert played_tokens == ["stream"]

    # Fallback path: no INTENT_PROGRESS -> TTS_END plays once.
    played_tokens.clear()
    sat_entity._prepare_turn_state(entry.runtime_data.session.audio_generation, threading.Event())
    with (
        mock.patch.object(sat_mod.tts, "async_get_stream", side_effect=lambda _h, tok: FakeStream(tok)),
        mock.patch.object(entry.runtime_data.speaker, "async_play_wav_stream", fake_play_stream),
    ):
        sat_entity.on_pipeline_event(PipelineEvent(PipelineEventType.RUN_START, {}))
        sat_entity.on_pipeline_event(
            PipelineEvent(PipelineEventType.TTS_END, {"tts_output": {"token": "tok-fallback"}})
        )
        await asyncio.wait_for(sat_entity._tts_xong.wait(), timeout=2.0)
        await hass.async_block_till_done()
    assert played_tokens == ["stream"]


# ── 6. Generic one-turn audio API; visit policy is tested in automations ─────

async def test_atomic_abort_rejects_queued_start_and_stale_tts(hass):
    entry = _entry()
    _mp, sat, satellite, _od, _ar = await _setup_entry(hass, entry)
    result = await hass.services.async_call(DOMAIN, "abort_session",
        {"entity_id":sat, "inhibit_seconds":60, "incident_id":"inc-1"},
        blocking=True, return_response=True)
    blocked = await hass.services.async_call(DOMAIN, "begin_audio_session",
        {"entity_id":sat, "session_id":"s1", "correlation_id":"opaque"},
        blocking=True, return_response=True)
    assert not blocked["started"] and blocked["reason"] == "inhibited"
    with mock.patch.object(entry.runtime_data.speaker, "async_play_wav_stream", new_callable=mock.AsyncMock) as play:
        satellite._prepare_turn_state(result["generation"]-1, threading.Event())
        satellite.on_pipeline_event(PipelineEvent(PipelineEventType.TTS_END, {"tts_output":{"token":"stale"}}))
        await hass.async_block_till_done()
        play.assert_not_awaited()
    await hass.services.async_call(DOMAIN, "release_inhibit", {"entity_id":sat}, blocking=True)
    restored=await hass.services.async_call(DOMAIN,"restore_inhibit",
        {"entity_id":sat,"until_utc":time.time()+30},blocking=True,return_response=True)
    assert restored["inhibited"]

async def test_native_chat_session_resume_and_expiry(hass):
    entry = _entry()
    _mp, sat, satellite, _od, _ar = await _setup_entry(hass, entry)
    async def accept(self, audio_stream, start_stage=PipelineStage.STT, **kwargs):
        self.on_pipeline_event(PipelineEvent(PipelineEventType.STT_END,{"stt_output":{"text":"Hola"}}))
        self.on_pipeline_event(PipelineEvent(PipelineEventType.INTENT_END,{"intent_output":{"continue_conversation":False}}))
    lease=await hass.services.async_call(DOMAIN,"begin_audio_session",
        {"entity_id":sat,"session_id":"s1","correlation_id":"opaque"},blocking=True,return_response=True)
    args={"entity_id":sat,"session_id":"s1","expected_generation":lease["generation"]}
    with mock.patch.object(sat_mod.DahuaTalkSatellite,"async_accept_pipeline_from_satellite",accept):
        first=await hass.services.async_call(DOMAIN,"listen_and_respond",args,blocking=True,return_response=True)
        second=await hass.services.async_call(DOMAIN,"listen_and_respond",
            {**args,"conversation_id":first["conversation_id"]},blocking=True,return_response=True)
        assert second["conversation_id"]==first["conversation_id"]
        hass.data[chat_session.DATA_CHAT_SESSION].pop(first["conversation_id"],None)
        expired=await hass.services.async_call(DOMAIN,"listen_and_respond",
            {**args,"conversation_id":first["conversation_id"]},blocking=True,return_response=True)
        assert expired["conversation_id"]!=first["conversation_id"]
    released=await hass.services.async_call(DOMAIN,"end_audio_session",args,blocking=True,return_response=True)
    assert released["released"]
    assert not hass.services.has_service(DOMAIN,"start_visit_conversation")
    assert "transcript" not in first

@pytest.mark.parametrize("code",["stt-no-text-recognized","stt-stream-failed"])
async def test_raw_stt_error_returned_without_visit_policy(hass, code):
    entry=_entry()
    _mp,sat,satellite,_od,_ar=await _setup_entry(hass,entry)
    async def accept(self,audio_stream,start_stage=PipelineStage.STT,**kwargs):
        self.on_pipeline_event(PipelineEvent(PipelineEventType.ERROR,{"code":code,"message":"Original STT diagnostic"}))
    lease=await hass.services.async_call(DOMAIN,"begin_audio_session",
        {"entity_id":sat,"session_id":"error-turn"},blocking=True,return_response=True)
    args={"entity_id":sat,"session_id":"error-turn","expected_generation":lease["generation"]}
    with mock.patch.object(sat_mod.DahuaTalkSatellite,"async_accept_pipeline_from_satellite",accept), \
         mock.patch.object(entry.runtime_data.speaker,"async_play_url",new_callable=mock.AsyncMock) as play:
        result=await hass.services.async_call(DOMAIN,"listen_and_respond",args,blocking=True,return_response=True)
        assert result["error_code"]==code and result["error"]=="Original STT diagnostic"
        play.assert_not_awaited()
    await hass.services.async_call(DOMAIN,"end_audio_session",args,blocking=True,return_response=True)
