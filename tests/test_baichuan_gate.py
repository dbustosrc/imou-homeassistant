"""Device-free tests of installed-SDK admission, turn ownership and RTSP parity."""
import asyncio
import struct
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from custom_components.dahua_talk.baichuan_gate import (
    BaichuanGate, TalkChannelBusy, TalkChannelUnavailable, talk_config,
)
from custom_components.dahua_talk.speaker import Speaker
from custom_components.dahua_talk.intercom import Intercom
from custom_components.dahua_talk.rtsp_talk import RtspTalkSession
from custom_components.dahua_talk.const import RTSP_PROFILE_REOLINK_PCMU

ABILITY = '''<body><TalkAbility><duplexList><duplex>FDX</duplex></duplexList>
<audioStreamModeList><audioStreamMode>followVideoStream</audioStreamMode></audioStreamModeList>
<audioConfigList><audioConfig><audioType>adpcm</audioType><sampleRate>16000</sampleRate>
<samplePrecision>16</samplePrecision><lengthPerEncoder>1024</lengthPerEncoder>
<soundTrack>mono</soundTrack></audioConfig></audioConfigList></TalkAbility></body>'''


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    def sdk(self, statuses=None):
        from reolink_aio.exceptions import ApiError
        calls = []
        async def send(*, cmd_id, **kwargs):
            calls.append((cmd_id,kwargs))
            error = (statuses or {}).get(cmd_id)
            if error:
                if isinstance(error, Exception):
                    raise error
                raise ApiError('fixture-private-credential',rspCode=error)
            return ABILITY if cmd_id==10 else ''
        client = SimpleNamespace(baichuan=SimpleNamespace(login=mock.AsyncMock(),send=send),
            logout=mock.AsyncMock(),_aiohttp_session=SimpleNamespace(close=mock.AsyncMock()))
        return client,calls

    async def check(self, client):
        with mock.patch('reolink_aio.api.Host',return_value=client):
            await BaichuanGate('fixture','user','private').async_check()

    async def test_success_is_acquire_then_owned_release_only(self):
        client,calls=self.sdk()
        await self.check(client)
        self.assertEqual([cmd for cmd,_ in calls],[10,201,11])
        self.assertTrue(all(kw['retry']==1 for _,kw in calls))
        client.logout.assert_awaited_once()
        client._aiohttp_session.close.assert_awaited_once()

    async def test_busy_never_resets_or_retries(self):
        for status in (421,422):
            client,calls=self.sdk({201:status})
            with self.assertRaisesRegex(TalkChannelBusy,'external_channel_busy') as exc:
                await self.check(client)
            self.assertNotIn('private',str(exc.exception))
            self.assertEqual([cmd for cmd,_ in calls],[10,201])

    async def test_uncertain_release_fails_closed_without_second_reset(self):
        client,calls=self.sdk({11:TimeoutError()})
        with self.assertRaises(TalkChannelUnavailable) as raised:await self.check(client)
        self.assertIsInstance(raised.exception.__cause__,TimeoutError)
        self.assertEqual([cmd for cmd,_ in calls],[10,201,11])

    async def test_unknown_acquisition_is_not_reset(self):
        client,calls=self.sdk({201:TimeoutError()})
        with self.assertRaises(TalkChannelUnavailable):await self.check(client)
        self.assertEqual([cmd for cmd,_ in calls],[10,201])

    async def test_cancel_finishes_acquisition_cleanup(self):
        client,calls=self.sdk()
        entered=asyncio.Event();resume=asyncio.Event();original=client.baichuan.send
        async def send(**kwargs):
            if kwargs['cmd_id']==201:
                entered.set();await resume.wait()
            return await original(**kwargs)
        client.baichuan.send=send
        with mock.patch('reolink_aio.api.Host',return_value=client):
            task=asyncio.create_task(BaichuanGate('fixture','','').async_check())
            await entered.wait();task.cancel();resume.set()
            with self.assertRaises(asyncio.CancelledError):await task
        self.assertEqual([cmd for cmd,_ in calls],[10,201,11])

    async def test_invalid_ability_opens_no_talk(self):
        with self.assertRaises(TalkChannelUnavailable):talk_config(ABILITY.replace('FDX','invalid'))


class SpeakerGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop=asyncio.get_running_loop()
        self.factory=mock.Mock()
        self.speaker=Speaker(SimpleNamespace(async_add_executor_job=lambda f,*a:
            self.loop.run_in_executor(None,f,*a)),self.factory)
        self.speaker.admission=SimpleNamespace(async_check=mock.AsyncMock())
        self.speaker.on_human_priority=mock.Mock()

    @staticmethod
    async def source(*chunks):
        for chunk in chunks:yield chunk

    async def test_busy_discards_source_without_rtsp_or_retry(self):
        self.speaker.admission.async_check.side_effect=TalkChannelBusy('external_channel_busy')
        with self.assertRaises(TalkChannelBusy):
            await self.speaker.async_play_pcm(self.source(b'\0\0'*320))
        self.factory.assert_not_called()
        self.speaker.admission.async_check.assert_awaited_once()
        self.speaker.on_human_priority.assert_called_once_with('external_channel_busy')
        self.assertTrue(self.speaker.channel_locally_free)

    async def test_empty_and_aborted_sources_do_not_probe(self):
        with self.assertRaises(Exception):await self.speaker.async_play_pcm(self.source())
        abort=threading.Event();abort.set()
        await self.speaker.async_play_pcm(self.source(b'\0\0'),huy=abort)
        self.speaker.admission.async_check.assert_not_awaited()

    async def test_one_probe_before_entire_stream(self):
        order=[]
        self.speaker.admission.async_check.side_effect=lambda:order.append('gate')
        class Session:
            tan_so=8000
            def __enter__(self):order.append('rtsp');return self
            def __exit__(self,*_):pass
            def send_pcm(self,pcm,abort):return len(pcm)
        self.factory.return_value=Session()
        await self.speaker.async_play_pcm(self.source(b'\0\0'*320,b'\0\0'*320))
        self.assertEqual(order,['gate','rtsp'])
        self.speaker.admission.async_check.assert_awaited_once()

    async def test_human_intercom_bypasses_gate_and_blocks_automation_until_close(self):
        intercom=Intercom(self.speaker.hass,self.speaker)
        await intercom.async_open()
        with self.assertRaises(TalkChannelBusy):
            await self.speaker.async_play_pcm(self.source(b'\0\0'))
        self.speaker.admission.async_check.assert_not_awaited()
        self.speaker.on_human_priority.assert_any_call('human_intercom')
        await intercom.async_close()
        self.assertEqual(self.speaker._human_connections,0)

    async def test_abort_during_gate_never_opens_rtsp(self):
        ready=asyncio.Event()
        async def gate():ready.set();await asyncio.Event().wait()
        self.speaker.admission.async_check.side_effect=gate
        task=asyncio.create_task(self.speaker.async_play_pcm(self.source(b'\0\0'*320)))
        await ready.wait();await self.speaker.async_abort();await task
        self.factory.assert_not_called()


    async def test_human_audio_skips_busy_sdk(self):
        self.speaker.admission.async_check.side_effect=TalkChannelBusy('external_channel_busy')
        class Session:
            tan_so=8000
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def send_pcm(self,pcm,abort):return len(pcm)
        self.factory.return_value=Session()
        await self.speaker.async_play_pcm(self.source((0,struct.pack('<h',1000)*320)),song=True)
        self.speaker.admission.async_check.assert_not_awaited()
        self.factory.assert_called_once()

    async def test_unknown_admission_also_opens_no_rtsp(self):
        self.speaker.admission.async_check.side_effect=TalkChannelUnavailable('baichuan_admission_failed')
        with self.assertRaises(TalkChannelUnavailable):
            await self.speaker.async_play_pcm(self.source(b'\0\0'*320))
        self.factory.assert_not_called()
        self.assertEqual(self.speaker.playback_diagnostics['baichuan_admission'],'unknown')


class EntityGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_media_player_busy_is_not_finished_or_retried(self):
        from custom_components.dahua_talk import DahuaTalkData
        from custom_components.dahua_talk.media_player import DahuaTalkPlayer
        data=DahuaTalkData(speaker=SimpleNamespace(async_play_url=mock.AsyncMock(
            side_effect=TalkChannelBusy('external_channel_busy'))),mic_url='')
        entry=SimpleNamespace(entry_id='fixture',title='Fixture',runtime_data=data)
        player=DahuaTalkPlayer(entry)
        player.async_write_ha_state=mock.Mock()
        abort=threading.Event();player._huy=abort
        player._url='fixture'
        await player._phat('fixture',abort)
        self.assertEqual(player._ly_do_idle,'channel_busy')
        data.speaker.async_play_url.assert_awaited_once()

    async def test_satellite_priority_event_keeps_origin(self):
        from custom_components.dahua_talk.assist_satellite import DahuaTalkSatellite
        satellite=object.__new__(DahuaTalkSatellite)
        satellite._active_abort=threading.Event()
        satellite._emit_session_event=mock.Mock()
        satellite.async_write_ha_state=mock.Mock()
        satellite.request_human_priority('external_channel_busy',9,'visit','session')
        self.assertTrue(satellite._active_abort.is_set())
        satellite._emit_session_event.assert_called_once_with('aborted',reason='external_channel_busy',
            generation=9,correlation_id='visit',session_id='session')


class ReolinkTransportTests(unittest.TestCase):
    def test_negotiated_channel_and_no_range(self):
        session=RtspTalkSession('fixture','','',profile=RTSP_PROFILE_REOLINK_PCMU)
        sdp='v=0\r\nm=audio 0 RTP/AVP 0\r\na=sendonly\r\na=control:track3\r\n'
        sock=mock.Mock()
        responses=[(200,'',sdp),(200,'Session: own\r\nTransport: RTP/AVP/TCP;interleaved=4-5',''),(200,'','')]
        with mock.patch('custom_components.dahua_talk.rtsp_talk.socket.create_connection',return_value=sock), \
             mock.patch.object(session,'_yeu_cau',side_effect=responses) as request, \
             mock.patch('custom_components.dahua_talk.rtsp_talk.threading.Thread'):
            session._mo()
        self.assertNotIn('Range:',request.call_args.args[2])
        with mock.patch.object(session._abort,'wait',return_value=False):
            session.send_pcm(struct.pack('<h',1000)*1024)
            session.finish_pcm()
        packet=sock.sendall.call_args.args[0]
        self.assertEqual(packet[:2],b'$\x04')

    def test_natural_drain_waits_once_and_abort_skips_it(self):
        session=RtspTalkSession('fixture','','',profile=RTSP_PROFILE_REOLINK_PCMU)
        session.rtp_packets_sent=1
        with mock.patch.object(session._abort,'wait',return_value=False) as wait:
            session.finish_pcm()
            wait.assert_called_once_with(3.0)
        session._abort.set()
        with mock.patch.object(session._abort,'wait') as wait:
            session.finish_pcm();wait.assert_not_called()
