"""Native, device-free playback regressions (also runnable with unittest)."""

import asyncio
import io
import shutil
import struct
import threading
import unittest
import wave
from types import SimpleNamespace
from unittest import mock

from custom_components.dahua_talk.const import RTSP_PROFILE_REOLINK_PCMU
from custom_components.dahua_talk.rtsp_talk import RtspTalkSession, NoBackchannelError
from custom_components.dahua_talk.speaker import AudioSourceError, Speaker


class MemorySocket:
    def __init__(self):
        self.frames = []

    def sendall(self, data):
        self.frames.append(data)

    def shutdown(self, *_):
        pass

    def close(self):
        pass


class MemorySession(RtspTalkSession):
    def _mo(self):
        self.sock = MemorySocket()
        self.memory = self.sock


class PlaybackProfileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.hass = SimpleNamespace(
            async_add_executor_job=lambda fn, *args: self.loop.run_in_executor(None, fn, *args)
        )
        self.sessions = []

    def make_speaker(self, profile=RTSP_PROFILE_REOLINK_PCMU):
        def factory():
            session = MemorySession("never-connect.invalid", "", "", profile=profile)
            self.sessions.append(session)
            return session
        return Speaker(self.hass, factory)

    @staticmethod
    async def chunks(*values):
        for value in values:
            yield value

    async def test_full_frames_cross_chunks_and_tail(self):
        speaker = self.make_speaker()
        pcm = struct.pack("<h", 3000) * 13440
        seconds = await speaker.async_play_pcm(self.chunks(*(pcm[i:i+640] for i in range(0, len(pcm), 640))))
        self.assertAlmostEqual(seconds, 1.68)
        frames = self.sessions[0].memory.frames
        self.assertEqual(len(frames), 14)
        headers = [struct.unpack(">BBHII", f[4:16]) for f in frames]
        self.assertTrue(all(len(f[16:]) == 1024 for f in frames))
        self.assertTrue(all(h[1] == 0x80 for h in headers))
        self.assertEqual([h[3] for h in headers], list(range(0, 14*1024, 1024)))
        self.assertTrue(all((b[2]-a[2]) & 65535 == 1 for a,b in zip(headers, headers[1:])))
        self.assertEqual(speaker.playback_diagnostics["source_pcm_bytes"], 26880)
        self.assertEqual(speaker.playback_diagnostics["rtp_padding_bytes"], 896)
        self.assertEqual(frames[-1][-896:], b"\xff" * 896)

    async def test_generic_packetization_preserved(self):
        speaker = self.make_speaker("generic")
        self.assertAlmostEqual(await speaker.async_play_pcm(self.chunks(b"\0\0" * 320)), .04)
        frames = self.sessions[0].memory.frames
        self.assertEqual([len(f[16:]) for f in frames], [160, 160])
        self.assertEqual([f[5] for f in frames], [128, 0])

    async def test_abort_does_not_flush_buffered_tail(self):
        speaker = self.make_speaker()
        ready = asyncio.Event()
        async def stream():
            yield b"\0\0" * 160
            ready.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(speaker.async_play_pcm(stream()))
        await ready.wait()
        result = await speaker.async_abort()
        await task
        self.assertEqual(self.sessions[0].memory.frames, [])
        self.assertTrue(result["worker_stopped"] and result["channel_locally_free"])

    async def test_empty_source_never_opens_camera(self):
        speaker = self.make_speaker()
        with self.assertRaisesRegex(AudioSourceError, "empty_or_unsent_audio"):
            await speaker.async_play_pcm(self.chunks())
        self.assertEqual(self.sessions, [])
        self.assertTrue(speaker.channel_locally_free)

    async def test_ffmpeg_bad_source_is_error_and_no_connection(self):
        speaker = self.make_speaker()
        binary = shutil.which("ffmpeg")
        self.assertIsNotNone(binary)
        with mock.patch("custom_components.dahua_talk.speaker.get_ffmpeg_manager", return_value=SimpleNamespace(binary=binary)):
            with self.assertRaisesRegex(AudioSourceError, "decoder_failed"):
                await speaker.async_play_url("file:/nonexistent/source-with-private-token.wav")
        self.assertEqual(self.sessions, [])
        self.assertNotIn("private-token", str(speaker.playback_diagnostics))
        self.assertNotEqual(speaker.playback_diagnostics["decoder_exit_code"], 0)

    async def test_ffmpeg_valid_wav_to_memory(self):
        speaker = self.make_speaker()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(8000)
            wav.writeframes(b"\0\0" * 1200)
        binary = shutil.which("ffmpeg")
        with mock.patch("custom_components.dahua_talk.speaker.get_ffmpeg_manager", return_value=SimpleNamespace(binary=binary)):
            seconds = await speaker.async_play_pcm(speaker._ffmpeg_pcm(8000, ["-i", "pipe:"], buf.getvalue()))
        self.assertAlmostEqual(seconds, .15)
        self.assertEqual(speaker.playback_diagnostics["decoder_exit_code"], 0)

    async def test_source_failure_after_pcm_aborts_and_drains(self):
        speaker = self.make_speaker()
        async def stream():
            yield b"\0\0" * 1200
            await asyncio.sleep(.02)
            raise AudioSourceError("decoder_failed")
        with self.assertRaises(AudioSourceError):
            await speaker.async_play_pcm(stream())
        self.assertTrue(speaker.worker_stopped and speaker.channel_locally_free)
        self.assertEqual(speaker.playback_diagnostics["rtp_padding_bytes"], 0)

    async def test_abort_before_first_chunk_opens_no_camera(self):
        speaker = self.make_speaker()
        async def stalled():
            await asyncio.Event().wait()
            yield b""
        task = asyncio.create_task(speaker.async_play_pcm(stalled()))
        await asyncio.sleep(.02)
        result = await speaker.async_abort()
        await task
        self.assertEqual(self.sessions, [])
        self.assertTrue(result["channel_locally_free"])

    async def test_profile_rejects_pcma_before_setup(self):
        session = RtspTalkSession("never-connect.invalid", "", "", profile=RTSP_PROFILE_REOLINK_PCMU)
        sdp = "v=0\r\nm=audio 0 RTP/AVP 8\r\na=sendonly\r\na=control:track3\r\n"
        with mock.patch("custom_components.dahua_talk.rtsp_talk.socket.create_connection", return_value=MemorySocket()), mock.patch.object(session, "_yeu_cau", return_value=(200, "", sdp)) as request:
            with self.assertRaises(NoBackchannelError):
                session._mo()
        self.assertEqual(request.call_count, 1)

    async def test_config_profile_default_validation_and_factory(self):
        from custom_components.dahua_talk import _mo_phien_noi
        from custom_components.dahua_talk.config_flow import _schema
        from custom_components.dahua_talk.const import LOAI_ONVIF
        import voluptuous as vol
        data = {"name": "Fixture", "host": "never-connect.invalid", "username": "fixture", "password": "fixture"}
        schema = _schema(LOAI_ONVIF, {})
        validated = schema(data)
        self.assertEqual(validated["rtsp_profile"], "generic")
        validated = schema({**data, "rtsp_profile": RTSP_PROFILE_REOLINK_PCMU})
        validated["talk_protocol"] = "rtsp"
        self.assertEqual(_mo_phien_noi(validated)().profile, RTSP_PROFILE_REOLINK_PCMU)
        with self.assertRaises(vol.Invalid):
            schema({**data, "rtsp_profile": "invalid"})


if __name__ == "__main__":
    unittest.main()
