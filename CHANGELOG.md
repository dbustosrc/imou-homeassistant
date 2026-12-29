# Changelog

## 0.16.0 - 2026-12-29

- Add content-free per-turn audio timing: first decoded PCM, admission start/end, transport readiness and first successfully written RTP packet, correlated with native Assist intent and text events using a monotonic clock.
- Expose the completed timing record in the one-turn service response, satellite state and `dahua_talk_audio_timing` event. A sender RTP timestamp does not assert camera receipt or acoustic playback.
- Preserve native WAV TTS, conversation-provider settings, playback cancellation, human priority and existing transport behavior. No conversation policy, recordings or request limits are added.

## 0.15.1 - 2026-12-29

- Request native WAV audio without forcing the camera sample rate, channel count or sample width on the TTS provider. Compatible Wyoming/Piper output can pass through Home Assistant without an intermediate FFmpeg conversion. The existing incremental WAV reader discovers its format and Speaker performs the required adaptation at the camera transport boundary.
- Preserve native conversation-provider settings, audio cancellation, human-priority admission and existing playback behavior. No new configuration parameters or request limits are introduced.

## 0.15.0 - 2026-12-28

Consolidated release on `main` built on top of upstream `v0.9.6`, preserving full backwards compatibility with Imou/Dahua (ports 8086/37777), EZVIZ (HCNetSDK port 8000 and RTSP), and generic ONVIF cameras while adding opt-in Reolink support, cooperative audio cancellation, progressive TTS streaming, and generic one-turn Assist audio leases.

### Reolink support (opt-in ONVIF profiles)
- **Reolink PCMU profile (`reolink_pcmu`):** Full 1024-byte PCMU frames with continuous sample timestamps, negotiated interleaved RTP channel, omitted optional PLAY `Range`, interruptible pacing, and a silence-padded final frame with an interruptible 3-second playout drain on natural completion. Generic RTSP (`generic`) remains the default for all existing ONVIF/EZVIZ/Hikvision entries.
- **Reolink Hybrid profile (`reolink_hybrid`):** Uses Home Assistant's built-in `reolink_aio` SDK (lazy import, no custom or pinned dependency) to perform a one-shot Baichuan speaker acquisition/release admission check before RTSP playback, yielding cleanly on `channel_busy`/`channel_unknown` without resetting another caller's session. Rejects missing SDK cleanly during configuration and runtime.
- **Human intercom priority:** Authenticated Home Assistant intercom sessions take priority over automated playback without an extra button, bypassing the automated admission gate and blocking automated turns until closed.

### Cooperative cancellation, session control & progressive TTS
- **Cooperative abort & honest worker exit tracking:** `RtspTalkSession` and `Speaker` support immediate cooperative cancellation across handshake, RTP pacing, sliced WAV playback, and streamed audio, tracking real OS executor thread exit via dedicated events and retaining the speaker lock until the prior worker exits cleanly.
- **Persistent per-entry technical inhibition:** Added `SessionStateManager` with synchronous generation fencing, native Home Assistant `Store` persistence restored before entity setup (fail-closed on unreadable metadata), and services `dahua_talk.abort_session`, `dahua_talk.release_inhibit`, and `dahua_talk.restore_inhibit`.
- **Generic one-turn audio lease API:** Added `dahua_talk.begin_audio_session`, `dahua_talk.listen_and_respond`, and `dahua_talk.end_audio_session` returning raw native Assist STT/intent output so automations own all visitor/concierge policy and persistence.
- **On-demand microphone mode & playback controls:** Added `on_demand_mode` (keeps mic FFmpeg closed while idle; standalone-safe without an external coordinator) and `auto_resume_playback` switches. Queued concurrent `announce=True` playback with generation-aware cancellation, empty-source rejection for non-live playback, recoverable decoder timeout resume after valid PCM, and privacy-safe `playback_diagnostics`.
- **Progressive WAV TTS streaming:** Added `IncrementalWavParser` and `Speaker.async_play_wav_stream`, starting TTS early on `INTENT_PROGRESS` (`tts_start_streaming`) with single fallback to `TTS_END`, a 90-second overall streaming budget, and a separate 30-second producer inactivity timeout.

### Observability, compatibility & documentation
- **Complete error logging with secret redaction:** Added `error_logging.py` to log full chained tracebacks and FFmpeg stderr while redacting credentials/tokens.
- **Cross-version Home Assistant & CI compatibility:** Resolved native Assist pipeline/VAD selectors cleanly across HA versions, fixed continuous-loop shutdown cleanup, removed obsolete HACS `render_readme`, completed English/Vietnamese translations, translated all documentation and source/test code comments to English, and expanded the automated test suite.

## 0.9.6 - 2026-10-28

### Speaker exposes `idle_reason`

Music integrations (such as YouTube) need to distinguish whether the camera speaker returned to `idle` because a track ended naturally, because the user pressed Stop, because a new track replaced it, or because of a playback error. The `media_player` entity now exposes `idle_reason` while `idle`: `finished`, `stopped`, `interrupted`, or `error`. Added 4 tests in `tests/test_idle_reason.py` (99 passing total).

## 0.9.5 - 2026-10-28

### Bounded intercom queue and AST resource-safety checks

- `intercom.py` previously pushed audio into an unbounded queue, risking RAM growth inside Home Assistant if the camera talk channel stalled. The queue is now capped at 400 chunks, dropping the oldest chunk when full while always preserving the end-of-stream sentinel (`hang_doi.day_bo_cu_nhat`).
- Added resource-safety documentation (`docs/QUY-TAC-TAI-NGUYEN.md`) and automated AST enforcement tests (`tests/test_quy_tac_tai_nguyen.py`, 4 tests).
- Verified all `ffmpeg` subprocesses call `kill()` + `wait()`, the Assist satellite queue is capped at 64, and pre-speech buffers are bounded by seconds.

## 0.9.4 - 2026-10-24

- Added custom integration brand icons (`brand/`: dome camera with speech bubble, light and dark variants) for Home Assistant's automatic `brand/` loader. No code changes.

## 0.9.3 - 2026-10-01

### EZVIZ (HCNetSDK): detect mid-playback camera disconnects (issue #2)
- `hik_noi` now checks `NET_DVR_VoiceComSendData` return values and listens for `EXCEPTION_AUDIOEXCHANGE` via `NET_DVR_SetExceptionCallBack_V30`, reporting errors mid-turn and closing the talk channel while preserving login.
- HA reads status non-blockingly during send (enabling 0.9.1 auto-resume for EZVIZ), terminates FFmpeg cleanly on stream failures, and reaps exited helpers immediately (no `<defunct>` processes). Rebuilt `hik_noi-x86_64` (glibc ≥ 2.34).

### Satellite no longer self-wakes from its own reply tail (issue #3)
- Microphone frames are now muted whenever the camera's own speaker is active plus a configurable post-speech window — driven by speaker state so `media_player` playback (`tts.speak`, music) is also masked.
- Added **Mute mic after speaking** number entity (defaults: 1.8 s for HCNetSDK/EZVIZ, 0.5 s otherwise).

### Prevent silent deafness and reload hangs (issue #4)
- Bounded FFmpeg exit wait after kill (5 s), bounded listen-loop shutdown on entity removal (10 s), and bounded lock acquisition in `Speaker.async_close` (10 s).
- Error logs now use `repr` (eliminating blank error messages) and log debug output whenever the microphone opens.

## 0.9.2 - 2026-09-30

### Fix: seek bar displayed without advancing
- On HA 2026.9 (Python 3.14), assigning `_attr_media_position` did not populate `media_position` in entity state. Switched to explicit `media_position` and `media_position_updated_at` properties so media cards track playback progress accurately.

## 0.9.1 - 2026-09-30

### Prevent mid-song cutoffs on long playback
- On real Imou cameras, port 8086 drops idle talk sessions after 71–115 s (`Broken pipe`). Added a 30 s keepalive refresh (verified 200 s continuous playback).
- Added automatic reconnect-and-resume from the last playback offset (up to 20 retries per track if at least 5 s played; immediate camera rejections are not retried).

### Playback position and seek support
- Exposed `media_content_id`, `media_position`, and `media_seek` (`ffmpeg -ss`) so media player cards display and control a working timeline.

## 0.9.0 - 2026-09-30

### Fix: speaker stuck in `playing` state and uninterruptible Stop
- Fixed a deadlock when a camera dropped port 8086 mid-track and the AAC encoder pipe filled indefinitely; port 37777 socket writes are also now bounded by a timeout, and Stop/Pause cancel cleanly within 8 s.
- Added regression test simulating mid-track camera disconnect.

### Pause / Play and announcement ducking
- Added **Pause** and **Play** remembering exact track offset.
- Announcements (`tts.speak`, `announce=true`) now pause active music and resume from the saved position afterward; Stop clears the track completely.

### Note on camera microphone during playback
- Dahua/Imou cameras mute their microphone while a talk session is open; properly closing sessions on completion or disconnect ensures recordings/Frigate resume audio promptly.

## 0.8.0 - 2026-09-30

### Per-camera software speaker volume
- Added `volume_set` / `volume_step` (**50% = original camera volume**, 100% = +6 dB with int16 peak limiting, 0% = mute), persisted across HA restarts via `RestoreEntity`.
- Applied in software prior to transmission so it works across all camera transports (Imou 8086, Dahua 37777, RTSP backchannel, HCNetSDK) for music, announcements, and Assist replies (intercom voice remains unmodified).

## 0.7.0 - 2026-09-30

### Background music playback and `media_stop`
- Non-announcement `play_media` now runs in the background so commands return immediately, new tracks replace the current track, and `media_player.media_stop` stops playback cleanly within ≤ 0.3 s without restarting HA.
- `announce=true` and `tts.speak` remain blocking so consecutive announcements play sequentially.
- Clean cancellation on HA shutdown or entry unload.

## 0.6.1 - 2026-09-29

### Fix: HCNetSDK auto-download SHA-256 mismatch
- Fixed partial `aiohttp` stream reads during SDK download by reading chunks until EOF.

## 0.6.0 - 2026-09-29

### EZVIZ: automatic HCNetSDK download
- On `x86_64` hosts without `/config/hcnetsdk/lib`, adding or reconfiguring an EZVIZ camera automatically downloads the pinned `lib` archive (~10 MB) from `TriTue2011/hcnetsdk-linux`, verifies its SHA-256 checksum, and atomically extracts it. Falls back to RTSP backchannel on failure.

## 0.5.0 - 2026-09-29

### 16 kHz Opus intercom server (port 8557)
- Added a lightweight built-in RTSP backchannel server on port 8557 accepting `opus/48000/2` packets from `go2rtc` and decoding via PyAV to match the camera speaker's native 16 kHz sample rate (Imou 8086 / EZVIZ HCNetSDK).
- `dahua_talk.get_intercom_source` returns both `source` (`rtsp://…:8557`) and legacy `exec_source` (8 kHz).

### Real-time intercom latency catch-up
- Tagged incoming intercom frames with arrival timestamps and dropped delayed silence frames (> 0.15 s lag) so live voice catches up cleanly after channel-open delays.

## 0.4.2 - 2026-09-29

### EZVIZ / Hikvision intercom retry on channel release (error 29)
- Added bounded retry (0.3 s intervals up to 3 s) when HCNetSDK returns error 29 while releasing a recently closed talk channel.

## 0.4.1 - 2026-09-29

### Persistent HCNetSDK login between talk turns
- Kept the helper logged in between consecutive talk turns (auto-logout after 60 s idle, automatic relogin on camera reboot, immediate logout on unload), cutting turn-open latency from ~1 s to ~30 ms.

## 0.4.0 - 2026-09-28

### EZVIZ / Hikvision speaker support via HCNetSDK (port 8000) on HA OS
- Added `hik/hik_noi-x86_64` helper with bundled Ubuntu 22.04 glibc runtime loader so HCNetSDK works inside Alpine/musl HA containers when `/config/hcnetsdk/lib` is present.

## 0.3.0 - 2026-09-28

### 16 kHz AAC talkback on Imou port 8086
- Added Imou's native HTTP talk channel on port 8086 (`visualtalk.xav`, WSSE auth, 16 kHz AAC via FFmpeg) with automatic fallback to port 37777 (8 kHz PCM) and hourly retry.

## 0.2.9 - 2026-09-28

### Eliminate stuck `responding` state on every exit path
- Ensured `tts_response_finished()` is always called when a pipeline turn finishes without active audio (including missing TTS streams), and added a 300 s timeout on URL announcements.

## 0.2.8 - 2026-09-26

### Prevent wake chime from leaking into STT
- Muted microphone frames from wake-word detection until 0.4 s after the final chime packet is transmitted.
- Added Vietnamese «Trợ lý» openWakeWord models (`wakeword/`).

## 0.2.7 - 2026-09-26

### Bounded TTS stream collection and shorter wake chime blocking
- Added a 30 s timeout when collecting TTS streams and a 5 s timeout on wake chime playback.

## 0.2.6 - 2026-09-26

### Do not back off after normal listening-phase errors
- Only rapid pipeline failures (< 3 s, indicating broken pipeline config) trigger exponential backoff; normal STT no-text errors after listening resume immediately.

## 0.2.5 - 2026-09-26

### Wake sound chime
- Added a 0.3 s ascending two-tone chime on wake-word detection, toggleable via `switch.<camera>_wake_sound`.

## 0.2.4 - 2026-09-26

### Prevent silent microphone stalls and reload races
- Reopen mic FFmpeg if no PCM bytes arrive for 10 s; wait up to 30 s for satellite select entities to initialize on reload before starting the first pipeline run.

## 0.2.3 - 2026-09-26

### Renamed display name to **Assist Camera**
- Updated integration title to **Assist Camera** while keeping domain `dahua_talk` for backwards compatibility.

## 0.2.2 - 2026-09-26

### EZVIZ automatic sub-stream mic URL
- Added a "Listen to the camera mic" checkbox for EZVIZ cameras that automatically constructs the URL-encoded sub-stream RTSP URL.

## 0.2.1 - 2026-09-26

### Camera-type selection menu in config flow
- Split setup into **Imou / Dahua**, **EZVIZ**, and **Hikvision / other ONVIF** steps asking only relevant fields.

## 0.2.0 - 2026-09-26

### RTSP/ONVIF audio backchannel support
- Added `RtspTalkSession` supporting `Require: www.onvif.org/ver20/backchannel`, Digest auth, `GET_PARAMETER` keepalives, and pure-Python G.711 PCMU/PCMA encoding (Python 3.13+ compatible without `audioop`).

## 0.1.3 - 2026-09-25

### Reconfigure flow preserving intercom key
- Added **Reconfigure** flow so IP, credentials, or mic URL can be edited without removing the device or changing its `go2rtc` intercom key.

## 0.1.2 - 2026-09-25

### Pause mic FFmpeg during pipeline error backoff
- Stopped mic FFmpeg while the satellite is sleeping during pipeline error backoff to save CPU and bandwidth.

## 0.1.1 - 2026-09-25

### Exponential backoff on immediate pipeline failures
- Added 5–60 s backoff and a 1 s minimum turn spacing to prevent tight-loop hangs when a pipeline lacks a wake-word/STT/TTS engine.

## 0.1.0 - 2026-09-25

Initial public release.

- **Camera speaker:** `media_player` for `tts.speak` and `play_media` over Dahua/Imou port 37777.
- **Assist satellite:** `assist_satellite` reading camera mic via FFmpeg with DC-offset highpass filter, configurable mic gain (0–30 dB), mute switch, pipeline & VAD selectors, and follow-up `continue_conversation` turns.
- **Intercom:** `dahua_talk.get_intercom_source` for two-way voice through the WebRTC Camera card and `go2rtc`.
