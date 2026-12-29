"""Integration setup: all entities created, speaker plays URLs, mic mute, follow-up conversation."""

import asyncio
from unittest import mock

from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.assist_pipeline import PipelineEvent, PipelineEventType, PipelineStage
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.dahua_talk.const import DOMAIN


def _muc(mic=""):
    return MockConfigEntry(domain=DOMAIN, title="Cam cửa", data={
        "name": "Cam cửa", "host": "192.168.1.64", "port": 37777, "username": "admin",
        "password": "mk", "mic_url": mic})


async def _nap(hass, muc):
    assert await async_setup_component(hass, "homeassistant", {})
    muc.add_to_hass(hass)
    assert await hass.config_entries.async_setup(muc.entry_id)
    await hass.async_block_till_done()


async def test_du_thuc_the_cua_mot_camera(hass):
    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    loai = sorted(e.entity_id.split(".")[0] for e in er.async_entries_for_config_entry(reg, muc.entry_id))
    assert loai == ["assist_satellite", "media_player", "number", "number", "select", "select",
                    "switch", "switch", "switch", "switch"]


async def test_loa_phat_url_va_tat_mic(hass):
    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    sw = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "switch" and e.unique_id.endswith("-mute"))
    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", return_value=1.0) as phat:
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/a.mp3", "media_content_type": "music"},
            blocking=True)
        await hass.async_block_till_done()
    assert phat.await_args.args[0] == "http://x/a.mp3"
    await hass.services.async_call("switch", "turn_on", {"entity_id": sw}, blocking=True)
    assert muc.runtime_data.mic_muted and hass.states.get(sw).state == "on"


async def test_cau_tra_loi_hoi_lai_thi_luot_sau_nghe_thang(hass):
    """``continue_conversation`` -> next turn starts directly at STT without wake word."""
    muc = _muc(mic="http://mic")
    lan: list[PipelineStage] = []

    async def gia_accept(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        lan.append(start_stage)
        if len(lan) == 1:
            self.on_pipeline_event(PipelineEvent(PipelineEventType.INTENT_END,
                                                 {"intent_output": {"continue_conversation": True}}))
        elif len(lan) == 2:
            self.on_pipeline_event(PipelineEvent(PipelineEventType.INTENT_END,
                                                 {"intent_output": {"continue_conversation": False}}))
        await asyncio.sleep(0)

    async def mic_gia(self):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", gia_accept), \
            mock.patch.object(sat.DahuaTalkSatellite, "_doc_mic", mic_gia):
        await _nap(hass, muc)
        # Follow-up turn (STT) runs immediately; the subsequent normal turn waits at least 1 s.
        for _ in range(300):
            if len(lan) >= 3:
                break
            await asyncio.sleep(0.01)
        await hass.config_entries.async_unload(muc.entry_id)
    assert lan[:3] == [PipelineStage.WAKE_WORD, PipelineStage.STT, PipelineStage.WAKE_WORD]


async def test_tang_mic_ap_vao_ffmpeg_va_doi_la_mo_lai(hass):
    """Quiet camera mic: must support gain in HA (measured +18 dB needed at 3 m)."""
    from custom_components.dahua_talk.assist_satellite import loc_mic

    assert loc_mic(0) == "highpass=f=80"                 # always removes DC offset, no gain
    assert loc_mic(18).startswith("highpass=f=80,volume=18dB,alimiter=")

    muc = _muc(mic="http://mic")
    lenh_da_chay: list[list[str]] = []

    class ProcGia:
        def __init__(self):
            self.returncode = None
            self._dung = asyncio.Event()
            self.stdout = self

        async def readexactly(self, n):
            await self._dung.wait()
            raise asyncio.IncompleteReadError(b"", n)

        def kill(self):
            self.returncode = -9
            self._dung.set()

        async def wait(self):
            return self.returncode

    that = asyncio.create_subprocess_exec

    async def exec_gia(*lenh, **kw):
        if "-af" not in lenh:                 # not the mic reader command (e.g. HA's ffmpeg -version)
            return await that(*lenh, **kw)
        lenh_da_chay.append(list(lenh))
        return ProcGia()

    async def accept_gia(self, audio_stream, **_kw):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.asyncio, "create_subprocess_exec", exec_gia), \
            mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_gia):
        await _nap(hass, muc)
        so = next(e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), muc.entry_id)
                  if e.domain == "number")
        for _ in range(50):
            if lenh_da_chay:
                break
            await asyncio.sleep(0.01)
        assert "highpass=f=80" in lenh_da_chay[0]
        await hass.services.async_call("number", "set_value", {"entity_id": so, "value": 18},
                                       blocking=True)
        for _ in range(50):
            if len(lenh_da_chay) >= 2:
                break
            await asyncio.sleep(0.01)
        assert muc.runtime_data.mic_gain_db == 18
        await hass.config_entries.async_unload(muc.entry_id)
    assert any(a.startswith("highpass=f=80,volume=18dB") for a in lenh_da_chay[1])


async def test_pipeline_loi_ngay_khong_quay_vong_lam_treo_ha(hass, caplog):
    """Real incident: fresh HA install with no wake-word engine -> pipeline fails in milliseconds
    and the loop restarted immediately at thousands of runs/s, freezing HA. Now backs off (5 s,
    exponential) and logs a throttled warning."""
    muc = _muc(mic="http://mic")
    lan = []

    async def accept_loi(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        lan.append(start_stage)
        self.on_pipeline_event(PipelineEvent(PipelineEventType.ERROR,
                                             {"code": "wake-engine-missing",
                                              "message": "No wake word engine"}))

    async def mic_gia(self):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_loi), \
            mock.patch.object(sat.DahuaTalkSatellite, "_doc_mic", mic_gia):
        await _nap(hass, muc)
        await asyncio.sleep(0.5)
        so_lan = len(lan)
        await hass.config_entries.async_unload(muc.entry_id)
    assert so_lan == 1, f"{so_lan} lượt trong 0,5 s — vòng nghe đang quay vòng"
    canh_bao = [r for r in caplog.records if "Assist pipeline error" in r.getMessage()]
    # Preserve the original error payload and a separate throttled retry warning.
    errors = [r for r in canh_bao if r.levelname == "ERROR"]
    warnings = [r for r in canh_bao if r.levelname == "WARNING"]
    assert len(errors) == len(warnings) == 1
    assert all("No wake word engine" in r.getMessage() for r in canh_bao)


async def test_pipeline_ket_thuc_ngay_khong_loi_van_cach_toi_thieu(hass):
    """Even if a turn ends immediately without error, consecutive runs are spaced by at least 1 s."""
    muc = _muc(mic="http://mic")
    lan = []

    async def accept_ngay(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        lan.append(start_stage)

    async def mic_gia(self):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_ngay), \
            mock.patch.object(sat.DahuaTalkSatellite, "_doc_mic", mic_gia):
        await _nap(hass, muc)
        await asyncio.sleep(0.5)
        so_lan = len(lan)
        await hass.config_entries.async_unload(muc.entry_id)
    assert so_lan == 1


async def test_pipeline_loi_thi_dung_doc_mic_trong_luc_nghi(hass):
    """Measured on ARM: during pipeline errors ffmpeg kept streaming mic audio continuously (2.3% CPU
    + bandwidth) for nobody. Stop ffmpeg during error backoff and reopen afterward."""
    muc = _muc(mic="http://mic")
    tien_trinh = []

    class ProcGia:
        def __init__(self):
            self.returncode = None
            self._dung = asyncio.Event()
            self.stdout = self

        async def readexactly(self, n):
            await self._dung.wait()
            raise asyncio.IncompleteReadError(b"", n)

        def kill(self):
            self.returncode = -9
            self._dung.set()

        async def wait(self):
            return self.returncode

    that = asyncio.create_subprocess_exec

    async def exec_gia(*lenh, **kw):
        if "-af" not in lenh:
            return await that(*lenh, **kw)
        p = ProcGia()
        tien_trinh.append(p)
        return p

    async def accept_loi(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        await asyncio.sleep(0.05)          # let ffmpeg start just like in production
        self.on_pipeline_event(PipelineEvent(PipelineEventType.ERROR,
                                             {"code": "x", "message": "no stt"}))

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.asyncio, "create_subprocess_exec", exec_gia), \
            mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_loi):
        await _nap(hass, muc)
        await asyncio.sleep(0.5)
        con_chay = [p for p in tien_trinh if p.returncode is None]
        so_mo = len(tien_trinh)
        await hass.config_entries.async_unload(muc.entry_id)
    assert so_mo == 1, f"mở ffmpeg {so_mo} lần trong lúc nghỉ"
    assert con_chay == [], "đang nghỉ vì pipeline lỗi mà ffmpeg vẫn đọc mic"


async def test_o_chon_chua_san_sang_thi_ha_dung_mac_dinh(hass):
    """Real incident 2026-09-26: on reload, the first turn read selector state "unavailable" and HA
    raised "'unavailable' is not a valid VadSensitivity", pushing the satellite into error backoff."""
    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    sat_id = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
                  if e.domain == "assist_satellite")
    vad = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
               if e.unique_id.endswith("-vad_sensitivity"))
    sat = hass.data["entity_components"]["assist_satellite"].get_entity(sat_id)
    assert sat.vad_sensitivity_entity_id == vad
    hass.states.async_set(vad, "unavailable")
    assert sat.vad_sensitivity_entity_id is None
    assert sat._resolve_vad_sensitivity() > 0          # HA falls back to default without raising


async def test_selected_pipeline_resolves_through_native_entry_without_camera_audio(hass):
    """Regression: valid pipeline selectors must not raise missing-state NameError."""
    from homeassistant.components.assist_satellite import entity as native_satellite

    entry = _muc()
    await _nap(hass, entry)
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    satellite_id = next(e.entity_id for e in entities if e.domain == "assist_satellite")
    satellite = hass.data["entity_components"]["assist_satellite"].get_entity(satellite_id)
    pipeline_selector = next(e.entity_id for e in entities if e.unique_id.endswith("-pipeline"))
    vad_selector = next(e.entity_id for e in entities if e.unique_id.endswith("-vad_sensitivity"))
    selected = mock.Mock(name="selected_pipeline")
    selected.name = "Doorbell test"
    selected.id = "doorbell-test-pipeline"
    accepted = []

    async def audio():
        yield b"\0\0" * 160

    async def native_provider_sink(_hass, **kwargs):
        chunks = [chunk async for chunk in kwargs["stt_stream"]]
        accepted.append((kwargs["pipeline_id"], sum(map(len, chunks))))

    with mock.patch.object(native_satellite, "async_get_pipelines", return_value=[selected]):
        for state in ("unknown", "unavailable"):
            hass.states.async_set(pipeline_selector, state)
            hass.states.async_set(vad_selector, state)
            assert satellite._resolve_pipeline() is None
            assert satellite._resolve_vad_sensitivity() > 0
        hass.states.async_set(pipeline_selector, selected.name)
        hass.states.async_set(vad_selector, "default")
        assert satellite._resolve_pipeline() == selected.id
        with mock.patch.object(native_satellite, "async_pipeline_from_audio_stream", native_provider_sink):
            await satellite.async_accept_pipeline_from_satellite(audio_stream=audio(), start_stage=PipelineStage.STT)
    assert accepted == [(selected.id, 320)]


async def test_mic_dung_im_thi_mo_lai(hass, caplog):
    """Real incident 2026-09-26: ffmpeg connected but emitted zero bytes — satellite went deaf for
    hours with empty logs. After ``_MIC_IM_GIAY`` without audio, reopen and log a warning."""
    muc = _muc(mic="http://mic")
    lenh_da_chay: list[list[str]] = []

    class ProcDung:
        def __init__(self):
            self.returncode = None
            self.stdout = self

        async def readexactly(self, n):
            await asyncio.Event().wait()                  # stalled: neither bytes nor EOF

        def kill(self):
            self.returncode = -9

        async def wait(self):
            return self.returncode

    that = asyncio.create_subprocess_exec

    async def exec_gia(*lenh, **kw):
        if "-af" not in lenh:
            return await that(*lenh, **kw)
        lenh_da_chay.append(list(lenh))
        return ProcDung()

    async def accept_gia(self, audio_stream, **_kw):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.asyncio, "create_subprocess_exec", exec_gia), \
            mock.patch.object(sat, "_MIC_IM_GIAY", 0.05), \
            mock.patch.object(sat.asyncio, "sleep", _ngu_nhanh(asyncio.sleep)), \
            mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_gia):
        await _nap(hass, muc)
        for _ in range(200):
            if len(lenh_da_chay) >= 2:
                break
            await asyncio.sleep(0.01)
        await hass.config_entries.async_unload(muc.entry_id)
    assert len(lenh_da_chay) >= 2, "luồng đứng phải được mở lại"
    assert "no audio from mic" in caplog.text


def _ngu_nhanh(ngu_that):
    """Shorten asyncio.sleep for the 2 s mic reopen delay without altering sleeps <= 0.05 s."""
    async def ngu(giay, *a, **k):
        return await ngu_that(min(giay, 0.01), *a, **k)
    return ngu


async def test_bat_duoc_tu_goi_thi_loa_keu_ting(hass):
    """Play a chime when wake word is detected so users know it is listening. Switch off = silent;
    no wake-word match = silent. Mask mic from detection until the chime ends (not session close):
    without masking, STT hallucinated speech from the chime itself."""
    import time
    from custom_components.dahua_talk import assist_satellite as sat

    pcm = sat.tieng_ting(16000)                 # Imou speaker over port 8086: 16 kHz
    assert 0.25 < len(pcm) / 2 / 16000 < 0.4, "ngắn: camera tắt mic lúc loa phát"
    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    ma = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "assist_satellite")
    ting = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
                if e.unique_id.endswith("-wake_sound"))
    assert hass.states.get(ting).state == "on", "mặc định bật"
    ve_tinh = hass.data["entity_components"]["assist_satellite"].get_entity(ma)
    phat: list[bytes] = []

    loa = muc.runtime_data.speaker
    dong_phien = asyncio.Event()

    async def play_gia(chunks, tan_so=8000):
        assert tan_so == 16000, "ting sinh đúng tần số loa"
        phat.append(b"".join([c async for c in chunks]))
        assert ve_tinh._chan_ting, "đang kêu ting thì bỏ tiếng mic"
        loa.het_tieng = time.monotonic()            # last audio packet just sent
        await dong_phien.wait()                     # session teardown takes much longer
        return 0.3

    with mock.patch.object(muc.runtime_data.speaker, "async_play_pcm", play_gia):
        ve_tinh.on_pipeline_event(PipelineEvent(PipelineEventType.WAKE_WORD_END, {"wake_word_output": {}}))
        await hass.async_block_till_done()
        assert phat == [], "không bắt được thì không kêu"
        ve_tinh.on_pipeline_event(PipelineEvent(
            PipelineEventType.WAKE_WORD_END, {"wake_word_output": {"wake_word_id": "okay_nabu"}}))
        assert ve_tinh._chan_ting, "chặn ngay lúc bắt được — phủ cả đuôi từ gọi"
        await asyncio.sleep(sat._TING_DEM + 0.2)
        assert phat == [pcm] and not ve_tinh._chan_ting, "ting dứt thì mở mic, KHÔNG chờ đóng phiên"
        dong_phien.set()
        await hass.async_block_till_done()
        assert not ve_tinh._dang_noi
        await hass.services.async_call("switch", "turn_off", {"entity_id": ting}, blocking=True)
        ve_tinh.on_pipeline_event(PipelineEvent(
            PipelineEventType.WAKE_WORD_END, {"wake_word_output": {"wake_word_id": "okay_nabu"}}))
        await hass.async_block_till_done()
        assert len(phat) == 1


async def test_hong_sau_khi_da_nghe_thi_nghe_lai_ngay(hass):
    """Wake word followed by silence -> STT fails after a few seconds: must NOT enter 5-60 s error
    backoff (users often retry right away). Only immediate failures trigger backoff."""
    muc = _muc(mic="http://mic")
    lan: list[float] = []

    async def accept_hong_muon(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        lan.append(self.hass.loop.time())
        await asyncio.sleep(0.2)                       # "listened" longer than shortened _LUOT_LOI_NHANH
        self.on_pipeline_event(PipelineEvent(PipelineEventType.ERROR,
                                             {"code": "stt-no-text-recognized", "message": "No text"}))

    async def mic_gia(self):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_hong_muon), \
            mock.patch.object(sat.DahuaTalkSatellite, "_doc_mic", mic_gia), \
            mock.patch.object(sat, "_LUOT_LOI_NHANH", 0.1), mock.patch.object(sat, "_LUOT_TOI_THIEU", 0.05):
        await _nap(hass, muc)
        for _ in range(300):
            if len(lan) >= 3:
                break
            await asyncio.sleep(0.01)
        await hass.config_entries.async_unload(muc.entry_id)
    assert len(lan) >= 3, "phải nghe lại ngay, không nghỉ ≥ 5 s"
    assert max(b - a for a, b in zip(lan, lan[1:])) < 1.0



async def test_tts_treo_khong_lam_ve_tinh_ket(hass):
    """Real incident 2026-09-26: stuck in "Responding" for 13 min when the TTS stream never closed."""
    from custom_components.dahua_talk import assist_satellite as sat

    muc = _muc()
    await _nap(hass, muc)
    ma = next(e.entity_id for e in er.async_entries_for_config_entry(er.async_get(hass), muc.entry_id)
              if e.domain == "assist_satellite")
    ve_tinh = hass.data["entity_components"]["assist_satellite"].get_entity(ma)

    class LuongTreo:
        async def async_stream_result(self):
            yield b"RIFF"
            await asyncio.Event().wait()

    xong: list[int] = []
    with mock.patch.object(sat, "_TTS_GOM_TOI_DA", 0.05), \
            mock.patch.object(ve_tinh, "tts_response_finished", lambda: xong.append(1)):
        await ve_tinh._phat_tts(LuongTreo())
    assert xong == [1] and not ve_tinh._dang_noi and ve_tinh._tts_xong.is_set()


async def test_tra_loi_khong_lay_duoc_luong_tieng_van_ve_cho(hass):
    """Real incident 2026-09-27: reply had TTS but ``tts.async_get_stream`` returned None -> satellite
    stayed stuck in "Responding" for 18 h because only ``_phat_tts`` called ``tts_response_finished``.
    Every turn must return to idle."""
    muc = _muc(mic="http://mic")
    lan = []

    async def accept_co_tts(self, audio_stream, start_stage=PipelineStage.STT, **_kw):
        lan.append(start_stage)
        if len(lan) == 1:
            for loai, du_lieu in ((PipelineEventType.TTS_START, {}),
                                  (PipelineEventType.TTS_END, {"tts_output": {"token": "khong-co.wav"}}),
                                  (PipelineEventType.RUN_END, {})):
                self._internal_on_pipeline_event(PipelineEvent(loai, du_lieu))
        else:
            await asyncio.Event().wait()

    async def mic_gia(self):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_co_tts), \
            mock.patch.object(sat.DahuaTalkSatellite, "_doc_mic", mic_gia), \
            mock.patch.object(sat.tts, "async_get_stream", return_value=None):
        await _nap(hass, muc)
        for _ in range(300):
            if len(lan) >= 2:
                break
            await asyncio.sleep(0.01)
        reg = er.async_get(hass)
        ve_tinh = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
                       if e.domain == "assist_satellite")
        trang_thai = hass.states.get(ve_tinh).state
        await hass.config_entries.async_unload(muc.entry_id)
    assert len(lan) >= 2
    assert trang_thai == "idle", f"vệ tinh kẹt ở «{trang_thai}» sau lượt có TTS"


async def test_thong_bao_url_treo_thi_co_han_va_mic_nghe_lai(hass):
    """URL announcements must have a timeout: if the speaker hangs, ``_dang_noi`` would stay True
    forever, muting the mic permanently without logging."""
    from homeassistant.components.assist_satellite import AssistSatelliteAnnouncement

    muc = _muc()
    await _nap(hass, muc)
    from custom_components.dahua_talk import assist_satellite as sat
    reg = er.async_get(hass)
    eid = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
               if e.domain == "assist_satellite")
    ve_tinh = hass.data["entity_components"]["assist_satellite"].get_entity(eid)

    async def treo(_url):
        await asyncio.Event().wait()

    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", treo), \
            mock.patch.object(sat, "_THONG_BAO_TOI_DA", 0.2):
        await ve_tinh.async_announce(AssistSatelliteAnnouncement(
            message="a", media_id="http://x/a.mp3", original_media_id="http://x/a.mp3",
            tts_token=None, media_id_source="url"))
    assert ve_tinh._dang_noi is False
    await hass.config_entries.async_unload(muc.entry_id)


async def test_nhac_phat_nen_stop_duoc_bai_moi_thay_bai_cu(hass):
    """Measured 2026-09-30: YouTube playback previously blocked for the full track with no Stop
    button. Music must play in the background, support Stop, and replace the active track cleanly."""
    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    dang: dict[str, object] = {}

    async def phat_mai(url, huy=None, tu_giay=0.0):   # a "track" that only ends when stopped
        dang[url] = huy
        while not huy.is_set():
            await asyncio.sleep(0.01)
        return 1.0

    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", phat_mai):
        await asyncio.wait_for(hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/a.mp3", "media_content_type": "music"},
            blocking=True), timeout=2)
        await asyncio.sleep(0.05)
        assert hass.states.get(mp).state == "playing"
        assert hass.states.get(mp).attributes["supported_features"] & 4096      # STOP
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/b.mp3", "media_content_type": "music"},
            blocking=True)
        await asyncio.sleep(0.05)
        assert dang["http://x/a.mp3"].is_set() and not dang["http://x/b.mp3"].is_set()
        assert hass.states.get(mp).state == "playing", "bài cũ dứt không được kéo trạng thái bài mới về idle"
        await hass.services.async_call("media_player", "media_stop", {"entity_id": mp}, blocking=True)
        assert dang["http://x/b.mp3"].is_set() and hass.states.get(mp).state == "idle"


async def test_thong_bao_van_cho_phat_xong(hass):
    """``announce`` (tts.speak, notifications) still waits for completion so announcements play sequentially."""
    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    xong: list[str] = []

    async def phat(url, huy=None, tu_giay=0.0):
        await asyncio.sleep(0.05)
        xong.append(url)
        return 0.05

    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", phat):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/tb.mp3", "media_content_type": "music",
            "announce": True}, blocking=True)
    assert xong == ["http://x/tb.mp3"] and hass.states.get(mp).state == "idle"


async def test_am_luong_tung_camera_va_nho_qua_khoi_dong_lai(hass):
    """Per-camera software volume persisted across restarts — 50% = unity gain, 100% = +6 dB."""
    from homeassistant.core import State
    from pytest_homeassistant_custom_component.common import mock_restore_cache

    muc = _muc()
    mock_restore_cache(hass, [State("media_player.cam_cua_speaker", "idle", {"volume_level": 0.25})])
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    loa = muc.runtime_data.speaker
    assert mp == "media_player.cam_cua_speaker"
    assert hass.states.get(mp).attributes["volume_level"] == 0.25 and loa.he_so == 0.5, "nhớ mức cũ"
    await hass.services.async_call("media_player", "volume_set", {"entity_id": mp, "volume_level": 1.0},
                                   blocking=True)
    assert hass.states.get(mp).attributes["volume_level"] == 1.0 and loa.he_so == 2.0
    assert hass.states.get(mp).attributes["supported_features"] & 4    # VOLUME_SET


async def test_tam_dung_phat_tiep_va_thong_bao_chen_ngang(hass):
    """Pause/Play resume from the saved offset; interrupting announcements pause music and resume afterward."""
    from types import SimpleNamespace

    from custom_components.dahua_talk import media_player as mpmod

    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    lan: list[tuple[str, float]] = []

    async def phat(url, huy=None, tu_giay=0.0):
        lan.append((url, tu_giay))
        if url.endswith("tb.mp3"):
            await asyncio.sleep(0.02)
            return 0.02
        while not huy.is_set():
            await asyncio.sleep(0.01)
        return 1.0

    gio = [100.0]
    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", phat), \
            mock.patch.object(mpmod, "time", SimpleNamespace(monotonic=lambda: gio[0])):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/nhac.mp3", "media_content_type": "music"}, blocking=True)
        await asyncio.sleep(0.03)
        assert hass.states.get(mp).attributes["supported_features"] & (1 | 16384) == 1 | 16384   # PAUSE | PLAY
        gio[0] = 130.0
        await hass.services.async_call("media_player", "media_pause", {"entity_id": mp}, blocking=True)
        assert hass.states.get(mp).state == "paused"
        await hass.services.async_call("media_player", "media_play", {"entity_id": mp}, blocking=True)
        await asyncio.sleep(0.03)
        assert hass.states.get(mp).state == "playing" and lan[-1] == ("http://x/nhac.mp3", 30.0)
        gio[0] = 140.0
        trang_thai: list = []
        huy_nghe = hass.bus.async_listen("state_changed", lambda e: trang_thai.append(e.data["new_state"])
                                         if e.data["entity_id"] == mp else None)
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/tb.mp3", "media_content_type": "music",
            "announce": True}, blocking=True)
        huy_nghe()
        await asyncio.sleep(0.03)
        assert lan[-2:] == [("http://x/tb.mp3", 0.0), ("http://x/nhac.mp3", 40.0)], "đọc xong phát tiếp đúng chỗ"
        assert "idle" not in [s.state for s in trang_thai], "không «idle» giữa thông báo và phát tiếp (YouTube đọc là hết bài)"
        assert hass.states.get(mp).state == "playing"
        await hass.services.async_call("media_player", "media_stop", {"entity_id": mp}, blocking=True)
        assert hass.states.get(mp).state == "idle"
        await hass.services.async_call("media_player", "media_play", {"entity_id": mp}, blocking=True)
        assert hass.states.get(mp).state == "idle", "Stop là dừng hẳn — Play không phát lại bài đã dừng"


async def test_stop_khong_treo_khi_luong_phat_ket(hass):
    """When playback hangs (measured 2026-09-30: stuck "playing" for 3 h), Stop still returns and resets to idle."""
    from custom_components.dahua_talk import media_player as mpmod

    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")

    async def ket(url, huy=None, tu_giay=0.0):
        await asyncio.sleep(3600)           # ignores abort flag

    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", ket), \
            mock.patch.object(mpmod, "_CHO_DUNG_GIAY", 0.1):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/a.mp3", "media_content_type": "music"}, blocking=True)
        await asyncio.sleep(0.02)
        await asyncio.wait_for(hass.services.async_call("media_player", "media_stop", {"entity_id": mp},
                                                        blocking=True), timeout=2)
    assert hass.states.get(mp).state == "idle"


async def test_camera_cat_giua_bai_thi_noi_lai_phat_tiep(hass):
    """Measured 2026-09-30: Imou dropped port 8086 after ~70 s ("Broken pipe") and music stopped.
    Reconnect and resume from the exact offset; stop immediately if the camera refuses right away."""
    from types import SimpleNamespace

    from custom_components.dahua_talk import media_player as mpmod
    from custom_components.dahua_talk.talk import TalkError

    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    lan: list[float] = []
    gio = [0.0]

    async def phat(url, huy=None, tu_giay=0.0):
        lan.append(tu_giay)
        if len(lan) == 1:
            gio[0] += 70.0                     # played 70 s before camera dropped channel
            raise TalkError("camera stopped taking audio on port 8086 (Broken pipe)")
        raise TalkError("camera refused talk on port 8086 (code 503)")     # immediate refusal

    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", phat), \
            mock.patch.object(mpmod, "time", SimpleNamespace(monotonic=lambda: gio[0])):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/nhac.mp3", "media_content_type": "music"}, blocking=True)
        for _ in range(20):
            await asyncio.sleep(0.01)
    assert lan == [0.0, 70.0], "nối lại đúng một lần, phát tiếp từ giây 70"
    assert hass.states.get(mp).state == "idle"


async def test_bao_vi_tri_va_tua(hass):
    """Report media_position and media_content_id and support SEEK so player cards render a seek bar."""
    from types import SimpleNamespace

    from custom_components.dahua_talk import media_player as mpmod

    muc = _muc()
    await _nap(hass, muc)
    reg = er.async_get(hass)
    mp = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.domain == "media_player")
    lan: list[float] = []

    async def phat(url, huy=None, tu_giay=0.0):
        lan.append(tu_giay)
        while not huy.is_set():
            await asyncio.sleep(0.01)
        return 1.0

    with mock.patch.object(muc.runtime_data.speaker, "async_play_url", phat), \
            mock.patch.object(mpmod, "time", SimpleNamespace(monotonic=lambda: 0.0)):
        await hass.services.async_call("media_player", "play_media", {
            "entity_id": mp, "media_content_id": "http://x/nhac.mp3", "media_content_type": "music"}, blocking=True)
        await asyncio.sleep(0.03)
        st = hass.states.get(mp)
        assert st.attributes["supported_features"] & 2, "SEEK"
        assert st.attributes["media_content_id"] == "http://x/nhac.mp3" and st.attributes["media_position"] == 0
        await hass.services.async_call("media_player", "media_seek", {"entity_id": mp, "seek_position": 95},
                                       blocking=True)
        await asyncio.sleep(0.03)
        assert lan == [0.0, 95.0] and hass.states.get(mp).attributes["media_position"] == 95
        await hass.services.async_call("media_player", "media_stop", {"entity_id": mp}, blocking=True)
        assert "media_position" not in hass.states.get(mp).attributes


async def test_issue4_ffmpeg_khong_thoat_van_mo_lai_mic(hass, caplog):
    """Issue #4 (2026-09-29): after "no audio from mic ... reopening", ``proc.wait()`` hung forever and
    left the satellite deaf with no ffmpeg or logs. Now waits with a timeout, logs, and reopens the mic."""
    muc = _muc(mic="http://mic")
    lenh_da_chay: list[list[str]] = []

    class ProcKhongThoat:
        def __init__(self):
            self.returncode = None
            self.stdout = self

        async def readexactly(self, n):
            await asyncio.Event().wait()

        def kill(self):
            pass                                          # killed, but pipe stays open

        async def wait(self):
            await asyncio.Event().wait()                  # never completes

    that = asyncio.create_subprocess_exec

    async def exec_gia(*lenh, **kw):
        if "-af" not in lenh:
            return await that(*lenh, **kw)
        lenh_da_chay.append(list(lenh))
        return ProcKhongThoat()

    async def accept_gia(self, audio_stream, **_kw):
        await asyncio.Event().wait()

    from custom_components.dahua_talk import assist_satellite as sat
    with mock.patch.object(sat.asyncio, "create_subprocess_exec", exec_gia), \
            mock.patch.object(sat, "_MIC_IM_GIAY", 0.05), mock.patch.object(sat, "_CHO_FFMPEG_THOAT", 0.05), \
            mock.patch.object(sat, "_CHO_GO_GIAY", 0.5), \
            mock.patch.object(sat.asyncio, "sleep", _ngu_nhanh(asyncio.sleep)), \
            mock.patch.object(sat.DahuaTalkSatellite, "async_accept_pipeline_from_satellite", accept_gia):
        await _nap(hass, muc)
        for _ in range(300):
            if len(lenh_da_chay) >= 2:
                break
            await asyncio.sleep(0.01)
        await asyncio.wait_for(hass.config_entries.async_unload(muc.entry_id), 10)
    assert len(lenh_da_chay) >= 2, "ffmpeg không thoát vẫn phải mở lại mic"
    assert "did not exit" in caplog.text


async def test_issue3_che_mic_theo_trang_thai_loa(hass):
    """Issue #3: reply tail leaked into the mic because the mic resumed before speaker playback ended,
    and media_player playback did not mask the mic at all. Now masks while playing plus ``che_mic_giay``."""
    import time as _t

    from custom_components.dahua_talk import che_mic_mac_dinh
    from custom_components.dahua_talk.const import CONF_TALK, TALK_HIK

    assert che_mic_mac_dinh({CONF_TALK: TALK_HIK}) == 1.8 and che_mic_mac_dinh({}) == 0.5
    muc = _muc(mic="http://mic")
    await _nap(hass, muc)
    reg = er.async_get(hass)
    sat_id = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
                  if e.domain == "assist_satellite")
    so = next(e.entity_id for e in er.async_entries_for_config_entry(reg, muc.entry_id)
              if e.unique_id.endswith("-mute_after_speaking"))
    ve_tinh = hass.data["entity_components"]["assist_satellite"].get_entity(sat_id)
    loa, d = muc.runtime_data.speaker, muc.runtime_data
    await hass.services.async_call("number", "set_value", {"entity_id": so, "value": 1.5}, blocking=True)
    assert d.che_mic_giay == 1.5
    loa.playing, loa.het_tieng = True, 0.0
    assert ve_tinh._loa_con_vang(), "loa đang phát (kể cả qua media_player) → bỏ tiếng mic"
    loa.playing, loa.het_tieng = False, _t.monotonic() - 1.0
    assert ve_tinh._loa_con_vang(), "mới dứt 1 s < 1,5 s → vẫn che"
    loa.het_tieng = _t.monotonic() - 2.0
    assert not ve_tinh._loa_con_vang()
    await hass.config_entries.async_unload(muc.entry_id)
