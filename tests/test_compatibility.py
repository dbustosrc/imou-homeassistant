"""Regression coverage for native transport, lifecycle and standalone usage."""
import asyncio
import builtins
import threading
import time
from unittest import mock

import pytest

from homeassistant.components.assist_satellite import AssistSatelliteAnnouncement

from custom_components.dahua_talk import assist_satellite as satellite_module
from custom_components.dahua_talk import config_flow
from custom_components.dahua_talk.baichuan_gate import BaichuanGate, TalkChannelUnavailable
from custom_components.dahua_talk.const import DOMAIN, CONF_RTSP_PROFILE, RTSP_PROFILE_GENERIC, RTSP_PROFILE_REOLINK_HYBRID
from custom_components.dahua_talk.session_control import SessionStateManager
from custom_components.dahua_talk.speaker import Speaker, AudioSourceError

from .test_doorbell_concierge import _entry, _setup_entry


async def test_tts_requests_native_wav_without_forcing_camera_pcm(hass):
    entry = _entry()
    _, _, satellite, _, _ = await _setup_entry(hass, entry)
    assert satellite.tts_options == {satellite_module.tts.ATTR_PREFERRED_FORMAT: "wav"}


async def test_continuous_loop_cancellation_collects_microphone(hass):
    entry=_entry()
    _,_,satellite,_,_ = await _setup_entry(hass,entry)
    started=asyncio.Event();stopped=asyncio.Event()
    async def mic(self):
        started.set()
        try:await asyncio.Event().wait()
        finally:stopped.set()
    async def pipeline(self,**kwargs):await asyncio.Event().wait()
    with mock.patch.object(type(satellite),'_doc_mic',mic), mock.patch.object(type(satellite),'async_accept_pipeline_from_satellite',pipeline):
        task=asyncio.create_task(satellite._chay())
        await asyncio.wait_for(started.wait(),1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await task
    assert stopped.is_set()


async def test_restored_on_demand_without_coordinator_can_play_and_announce(hass):
    entry=_entry()
    player,satid,satellite,_,_=await _setup_entry(hass,entry)
    entry.runtime_data.set_on_demand_mode(True,from_restore=True)
    assert not entry.runtime_data.session.is_inhibited()
    entry.runtime_data.set_on_demand_mode(False)
    assert not entry.runtime_data.session.is_inhibited()
    with mock.patch.object(entry.runtime_data.speaker,'async_play_url',new_callable=mock.AsyncMock,return_value=.2) as play:
        await hass.services.async_call('media_player','play_media',{'entity_id':player,
            'media_content_id':'http://example.test/test.wav','media_content_type':'music','announce':True},blocking=True)
        await satellite.async_announce(AssistSatelliteAnnouncement(message='test',
            media_id='http://example.test/test.wav',original_media_id='http://example.test/test.wav',
            tts_token=None,media_id_source='url'))
    assert play.await_count==2


async def test_human_inhibit_persisted_and_restored_before_playback(hass, hass_storage):
    entry=_entry()
    _,satid,satellite,_,_=await _setup_entry(hass,entry)
    until=time.time()+120
    await hass.services.async_call(DOMAIN,'restore_inhibit',{'entity_id':satid,'until_utc':until,
        'incident_id':'human-id','reason':'human_takeover'},blocking=True)
    await hass.config_entries.async_unload(entry.entry_id)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.session.is_inhibited()
    assert entry.runtime_data.session.inhibit_until_utc>=until
    entry.runtime_data.set_on_demand_mode(False)
    assert entry.runtime_data.session.is_inhibited()
    assert hass_storage[f'{DOMAIN}.{entry.entry_id}.inhibit']['data']['until_utc']>=until


async def test_progressive_playback_can_outlast_producer_idle_budget(hass):
    entry=_entry();_,_,satellite,_,_=await _setup_entry(hass,entry)
    completed=[]
    class Stream:
        extension='wav'
        async def async_stream_result(self):
            for _ in range(4):yield b'chunk'
    async def consume(chunks,**kwargs):
        async for _ in chunks:await asyncio.sleep(.025)
        completed.append(True)
    with mock.patch.object(satellite_module,'_TTS_GOM_TOI_DA',.02), \
         mock.patch.object(satellite_module,'_TTS_STREAM_TOI_DA',.5), \
         mock.patch.object(entry.runtime_data.speaker,'async_play_wav_stream',consume):
        await satellite._phat_tts(Stream())
    assert completed==[True]


async def test_stalled_tts_preserves_original_timeout_log(hass, caplog):
    entry=_entry();_,_,satellite,_,_=await _setup_entry(hass,entry)
    class Stream:
        extension='wav'
        async def async_stream_result(self):
            yield b'RIFF'
            await asyncio.Event().wait()
    with mock.patch.object(satellite_module,'_TTS_GOM_TOI_DA',.02):
        await satellite._phat_tts(Stream())
    assert satellite._tts_xong.is_set() and not satellite._dang_noi
    assert 'TimeoutError' in caplog.text and 'Traceback' in caplog.text


async def test_live_intercom_can_end_without_frames(hass):
    async def empty():
        if False:yield b''
    speaker=Speaker(hass,lambda:None)
    assert await speaker.async_play_pcm(empty(),8000,song=True)==0
    with pytest.raises(AudioSourceError):await speaker.async_play_pcm(empty(),8000)


async def test_missing_sdk_is_bounded_unavailable():
    original=builtins.__import__
    def no_sdk(name,*args,**kwargs):
        if name.startswith('reolink_aio'):raise ModuleNotFoundError('SDK unavailable')
        return original(name,*args,**kwargs)
    with mock.patch('builtins.__import__',side_effect=no_sdk):
        with pytest.raises(TalkChannelUnavailable) as exc:
            await BaichuanGate('not-connected','not-used','not-used').async_check()
    assert isinstance(exc.value.__cause__,ModuleNotFoundError)


async def test_announcements_queue_without_aborting_previous(hass):
    entry=_entry();player,_,_,_,_=await _setup_entry(hass,entry)
    started=asyncio.Event();release=asyncio.Event();played=[]
    async def play(url,*args,**kwargs):
        played.append(url)
        if len(played)==1:
            started.set();await release.wait()
        return .2
    async def announce(url):
        await hass.services.async_call('media_player','play_media',{'entity_id':player,
            'media_content_id':url,'media_content_type':'music','announce':True},blocking=True)
    with mock.patch.object(entry.runtime_data.speaker,'async_play_url',play), \
         mock.patch.object(entry.runtime_data.speaker,'async_abort',new_callable=mock.AsyncMock) as abort:
        first=asyncio.create_task(announce('http://example.test/one'))
        await started.wait()
        second=asyncio.create_task(announce('http://example.test/two'))
        await asyncio.sleep(.03)
        assert played==['http://example.test/one']
        abort.assert_not_awaited()
        release.set();await asyncio.gather(first,second)
    assert played==['http://example.test/one','http://example.test/two']


def test_completed_abort_normalizes_phase_without_releasing_human_window():
    session=SessionStateManager()
    session.claim_inhibit(0);session.complete_abort()
    assert session.phase=='idle'
    session.claim_inhibit(60);session.claim_inhibit(0);session.complete_abort()
    assert session.is_inhibited() and session.phase=='inhibited'


def test_profile_change_requires_revalidation():
    # Use the actual configuration key rather than depending on a literal alias.
    from custom_components.dahua_talk.const import CONF_TALK, TALK_RTSP
    base={CONF_TALK:TALK_RTSP,CONF_RTSP_PROFILE:RTSP_PROFILE_GENERIC}
    assert config_flow._ket_noi(base)!=config_flow._ket_noi({**base,CONF_RTSP_PROFILE:RTSP_PROFILE_REOLINK_HYBRID})


@pytest.mark.parametrize('recoverable,enabled,resume',[(True,True,True),(False,True,False),(True,False,False)])
async def test_background_resume_distinguishes_transient_source_failure(hass, caplog, recoverable, enabled, resume):
    from custom_components.dahua_talk import media_player as mp
    entry=_entry();_,_,_,_,_=await _setup_entry(hass,entry)
    player=entry.runtime_data.player_entity
    entry.runtime_data.auto_resume_playback=enabled
    abort=player._huy=threading.Event()
    with mock.patch.object(entry.runtime_data.speaker,'async_play_url',new_callable=mock.AsyncMock,
            side_effect=AudioSourceError('decoder_read_timeout',recoverable=recoverable)), \
         mock.patch.object(mp,'_NOI_LAI_KHI_DA_PHAT_GIAY',0), \
         mock.patch.object(player,'_bat_dau_bai') as restart:
        await player._phat('http://example.test/radio',abort)
    assert restart.called==resume
    assert 'decoder_read_timeout' in caplog.text and 'Traceback' in caplog.text


async def test_queued_announcement_rejected_after_human_abort(hass):
    entry=_entry();player,satid,_,_,_=await _setup_entry(hass,entry)
    started=asyncio.Event();played=[]
    async def play(url,abort,*args):
        played.append(url);started.set()
        while not abort.is_set():await asyncio.sleep(.001)
        return .1
    async def announce(n):
        await hass.services.async_call('media_player','play_media',{'entity_id':player,
            'media_content_id':f'http://example.test/{n}','media_content_type':'music','announce':True},blocking=True)
    with mock.patch.object(entry.runtime_data.speaker,'async_play_url',play):
        first=asyncio.create_task(announce(1));await started.wait()
        second=asyncio.create_task(announce(2));await asyncio.sleep(.01)
        await hass.services.async_call(DOMAIN,'abort_session',{'entity_id':satid,'inhibit_seconds':60},
            blocking=True,return_response=True)
        await asyncio.gather(first,second)
    assert played==['http://example.test/1']
    assert entry.runtime_data.session.is_inhibited()


async def test_corrupt_inhibition_fails_closed_with_full_error(hass,hass_storage,caplog):
    from homeassistant.setup import async_setup_component
    entry=_entry();entry.add_to_hass(hass)
    hass_storage[f'{DOMAIN}.{entry.entry_id}.inhibit']={'version':1,'data':{'until_utc':'invalid'}}
    assert await async_setup_component(hass,'homeassistant',{})
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.runtime_data.satellite_entity is None
    assert 'Invalid stored technical inhibition metadata' in caplog.text and 'Traceback' in caplog.text


@pytest.mark.parametrize('talk',['rtsp','hik','dahua'])
async def test_other_transports_never_enable_reolink_gate(hass,talk):
    from pytest_homeassistant_custom_component.common import MockConfigEntry
    from custom_components.dahua_talk.const import CONF_TALK
    base=_entry()
    entry=MockConfigEntry(domain=DOMAIN,title=base.title,
        data={**base.data,CONF_TALK:talk,CONF_RTSP_PROFILE:RTSP_PROFILE_GENERIC})
    await _setup_entry(hass,entry)
    data=entry.runtime_data
    assert data.speaker.admission is None and data.speaker.on_human_priority is None
    if talk=='rtsp':
        session=data.speaker._mo_phien()
        assert session.profile==RTSP_PROFILE_GENERIC


async def test_tts_global_budget_still_bounds_valid_but_endless_stream(hass,caplog):
    entry=_entry();_,_,satellite,_,_=await _setup_entry(hass,entry)
    class Stream:
        extension='wav'
        async def async_stream_result(self):
            while True:yield b'chunk'
    async def consume(chunks,**kwargs):
        async for _ in chunks:await asyncio.sleep(.01)
    with mock.patch.object(satellite_module,'_TTS_STREAM_TOI_DA',.04), \
         mock.patch.object(entry.runtime_data.speaker,'async_play_wav_stream',consume):
        await satellite._phat_tts(Stream())
    assert satellite._tts_xong.is_set() and 'TimeoutError' in caplog.text
