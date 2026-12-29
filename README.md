# Assist Camera — Speaker, Intercom, and Assist Satellite for Imou / Dahua / EZVIZ / ONVIF Cameras

TTS requests preserve the provider's native WAV sample rate, channel count and sample width. With compatible Wyoming/Piper output, Home Assistant does not need an intermediate FFmpeg conversion. The incremental WAV reader discovers the actual format; the required camera sample rate and G.711 encoding are handled at the transport boundary.

Reolink users can opt into [Baichuan admission with RTSP playback](docs/REOLINK-HYBRID.md).
It uses the Reolink SDK version supplied by Home Assistant and yields on a busy
speaker before each automated turn, without an experimental audio library.

### Reolink PCMU backchannel profile

For firmware advertising an 8 kHz PCMU backchannel, choose **Reolink PCMU (1024-byte frames)** in the ONVIF setup or **Reconfigure** form. This sends full 1024-byte frames with increasing RTP timestamps, interruptible pacing, and at most 127.875 ms of final silence padding. It rejects a PCMA-only backchannel. Existing entries retain **Generic RTSP** until explicitly changed.

Model and firmware differences require a listening test. `finished` means local playback completed; it does not prove the device emitted sound. The speaker's `playback_diagnostics` attribute reports PCM bytes, RTP packets/payload/padding, the RTSP profile, and safe decoder failure codes. Invalid or empty sources report `idle_reason: error`; the talk channel opens only after PCM exists. No signed source URL, raw decoder stderr, or credentials are included.

Turn your camera's microphone and speaker into a **speaker**, **two-way intercom** (speak through the camera using your phone's mic), and **native Assist satellite** directly inside Home Assistant — no add-ons, no cloud required.

> Fork of [TriTue2011/imou-homeassistant](https://github.com/TriTue2011/imou-homeassistant) (`v0.9.6`) with cooperative audio cancellation, on-demand microphone mode, progressive TTS and generic one-turn Assist actions. Application policy belongs to Home Assistant automations.
>
> **EZVIZ / Hikvision / ONVIF cameras with a speaker:** see **[README_EZVIZ.md](README_EZVIZ.md)**.

Each configured camera creates:

| Entity | Purpose |
|---|---|
| `media_player.<camera>_speaker` | `tts.speak` and `media_player.play_media` to the camera speaker; background music with `media_stop`, `pause`/`play`/`seek`, per-camera volume (50% = original camera level), queued `announce=true` playback with explicit cancellation, and inhibition awareness |
| `assist_satellite.<camera>` | Reads live microphone audio, runs native Assist and plays replies; supports announcements, progressive WAV TTS and explicit single-turn audio sessions |
| `number.<camera>_microphone_gain` | Software mic gain 0–30 dB (start at **0 dB**) |
| `number.<camera>_mute_after_speaking` | Post-speech mic mute window (seconds) to prevent self-echo |
| `switch.<camera>_wake_sound` | Plays a short two-tone chime when the wake word is detected |
| `switch.<camera>_mute_microphone` | Mutes microphone listening (speaker and intercom keep working) |
| `switch.<camera>_on_demand_microphone_mode` | Keeps mic FFmpeg closed while idle; opens capture only during explicit sessions |
| `switch.<camera>_auto_resume_playback` | Auto-resumes long background playback on talk-channel drop; disable for doorbell/concierge use |
| `select.<camera>_assistant` / `_finished_speaking_detection` | Selects Assist pipeline and VAD sensitivity |

Domain actions (`dahua_talk`):
- `dahua_talk.get_intercom_source` — returns the `go2rtc` stream line for two-way intercom.
- `dahua_talk.abort_session` — immediately aborts active audio/TTS/announcements/mic capture and optionally activates a bounded inhibition window (`v0.10.0`).
- `dahua_talk.release_inhibit` / `dahua_talk.restore_inhibit` — clears or restores a persisted UTC inhibition deadline (`v0.10.0`).
- `dahua_talk.begin_audio_session` — acquires a generation-fenced, cancellable audio lease.
- `dahua_talk.listen_and_respond` — runs one native Assist STT/intent/TTS turn using the caller's optional conversation ID and returns raw STT/intent output.
- `dahua_talk.end_audio_session` — releases the caller's current lease. Stale callers cannot release another session.

Since `v0.13.0`, automations and their selected conversation tool provider own visitor identity, presence interpretation, greeting/farewell clips, silence follow-ups, turn limits, visit-to-conversation mapping, transcripts, summaries, To-Do persistence and notifications. The integration does not save microphone recordings or visit transcripts. Home Assistant retains its native conversation lifetime; the integration does not replace Core's memory policy. The former `start_visit_conversation` and `notify_message` actions have been removed; migrate consumers to the generic audio actions before enabling them. Generic lifecycle events contain opaque `correlation_id`, `session_id` and originating `audio_generation` fields; the integration does not interpret the correlation ID as a visitor identity.

Since `v0.14.1`, each entry restores its own technical inhibition deadline from native Home Assistant storage before audio entities are loaded. On-demand mode works without an external coordinator; switching microphone mode never clears a human-takeover window. The optional restore/release actions remain available for coordinating automations. Unreadable inhibition metadata prevents entry setup and logs the original error rather than admitting automated audio. No visitor data, recordings or transcripts are stored here.

Progressive WAV replies have a 90-second overall budget and a separate 30-second wait for the next producer chunk. Time spent playing a chunk does not count as producer inactivity. Concurrent media-player announcements queue in order; human abort invalidates waiting generations. Empty live-intercom sessions end normally, while empty files/TTS remain errors. Optional background-music resume can recover a decoder read timeout after valid PCM and at least five seconds of playback; it does not retry an invalid source or a busy/unknown Reolink channel.

**Contents:** [Installation](#installation) · [Imou Camera Setup](#imou-camera-setup) · [Speaker & Automations](#speaker--automations) · [Assist Satellite](#assist-satellite) · [Intercom](#intercom) · [Remote Talk (4G / Cellular)](#remote-talk-4g--cellular) · [Security](#security) · [Troubleshooting](#troubleshooting)

---

## Installation

**Home Assistant Marketplace / HACS:** Add custom repository `https://github.com/dbustosrc/imou-homeassistant` (category **Integration**) → install **Assist Camera** → restart Home Assistant. (Manual install: copy `custom_components/dahua_talk` into `/config/custom_components/`.)

Then go to **Settings → Devices & services → Add integration → Assist Camera** once per camera and choose the camera type:

| Type | Required fields |
|---|---|
| **Imou / Dahua** | Name, IP, username (`admin`), password (safety code on the label), optional mic URL |
| **EZVIZ** | Name, IP, **verification code** — see [README_EZVIZ.md](README_EZVIZ.md) |
| **Hikvision / other ONVIF** | Name, IP, RTSP port, stream path, username, password, optional mic URL |

- **Mic audio URL** — optional. With `go2rtc`:
  `http://GO2RTC_IP:1984/api/stream.mp4?src=SUBSTREAM_NAME&video=none&audio=all`, or the camera's sub-stream RTSP URL. **Leave empty** if you only need speaker + intercom, or if Home Assistant does not yet have a full Assist pipeline (**wake word + STT + TTS**).
- Imou cameras talk over port **8086** (16 kHz AAC) and automatically fall back to port **37777** (8 kHz PCM) if 8086 is unavailable. Home Assistant must be able to reach those ports on the LAN.
- To change IP, credentials, or mic URL later: click **⋮ → Reconfigure** next to the camera (the intercom key is preserved).

## Imou Camera Setup

In **SmartPSS** (Device CFG → camera):

- **Main stream H.264** (browsers handle H.265 poorly); **disable Smart Codec / H.264+**.
- **Enable AAC audio on both main and sub streams** — the Assist satellite reads the microphone from the sub stream.
- **Disable Noise Filter** — real measurements show that enabling it zeroes out audio 35–94% of the time, breaking wake word detection and STT.
- Assign a **static IP** (or DHCP reservation). Hardware speaker volume is controlled on the camera itself (in addition to the software gain slider in HA).
- Multiple failed logins temporarily lock the camera — the integration attempts authentication only once per action.

## Speaker & Automations

```yaml
action: tts.speak
target: {entity_id: tts.piper}
data:
  media_player_entity_id: media_player.front_door_speaker
  message: "Someone is at the front door"
---
action: assist_satellite.announce          # waits until playback completes
target: {entity_id: assist_satellite.front_door}
data: {message: "The front door was just opened", preannounce: false}
```

Speaker playback, announcements, Assist replies, and intercom share a single talk session per camera (serialized by `asyncio.Lock`).

## Assist Satellite

- **Wake word** is configured on the selected Assist pipeline (**Settings → Voice assistants**) via `select.<camera>_assistant`. For a Vietnamese wake word («Trợ lý»), see [wakeword/README.md](wakeword/README.md).
- **On-demand mode:** turn on `switch.<camera>_on_demand_microphone_mode` so microphone FFmpeg stays closed while idle and opens only during an explicit `dahua_talk.listen_and_respond` call. Microphone audio is streamed to Assist, not recorded to a file.
- **Microphone gain starts at 0 dB**; increase gradually (+12 to +18 dB) only when distant speech fails to register. Excessive gain clips close speech and degrades detection.
- ⚠️ **Do not leave continuous wake-word listening active on outdoor-facing cameras** — passersby could speak the wake word and issue home commands. Use speaker-only, intercom, or on-demand mode with a tool-free conversation agent (`llm_hass_api: []`).

---

## Intercom

Open the camera card on your phone: listen to the camera, tap 🎙️ to speak — your voice plays through the camera speaker.

```
Phone (WebRTC Camera card) ──WebRTC 8555, Opus──► go2rtc
go2rtc ──RTSP backchannel, raw Opus packets──► HA port 8557 (built-in server)
HA ──16 kHz AAC / 8 kHz G.711──► camera speaker (Imou 8086 / EZVIZ HCNetSDK 8000 / RTSP 554)
```

**Requirements:** `go2rtc ≥ 1.9.10`, [WebRTC Camera](https://github.com/AlexxIT/WebRTC) card, and Home Assistant accessed over **HTTPS** (browsers require HTTPS for microphone access).

### 1. Get the `go2rtc` source line

In **Developer Tools → Actions**:

```yaml
action: dahua_talk.get_intercom_source
data:
  entity_id: media_player.front_door_speaker
  # ha_url: http://192.168.1.10:8123    # only when go2rtc is NOT on the same host/network as HA
```

Copy the returned `source` line: `rtsp://127.0.0.1:8557/<camera_id>/<key>#backchannel=1`.

- Leave `ha_url` **empty** if `go2rtc` runs as a HA OS add-on, inside the WebRTC Camera integration, or in a `network_mode: host` container on the same machine. If `go2rtc` runs on another host/VM, bridged container, or inside Frigate, set `ha_url` to **HA's LAN IP** and ensure port **8557** is reachable.
- Keep `#backchannel=1` (omitting it disables the backchannel in `go2rtc`).
- `exec_source` provides the legacy 8 kHz `exec:` line when `go2rtc` cannot reach port 8557. Prefer `rtsp://` whenever possible for much clearer 16 kHz audio.

### 2. Add it to `go2rtc`

Append the line at the **end** of the camera stream's sources:

```yaml
streams:
  front_door:
    - rtsp://admin:PASSWORD@192.168.1.64:554/cam/realmonitor?channel=1&subtype=0
    - ffmpeg:front_door#audio=opus      # camera audio for WebRTC
    - "rtsp://127.0.0.1:8557/<camera_id>/<key>#backchannel=1"
```

Use only **one** intercom line per stream, then restart `go2rtc`.

Verify from the `go2rtc` host:
```bash
printf 'DESCRIBE rtsp://HA_IP:8557/<camera_id>/<key> RTSP/1.0\r\nCSeq: 1\r\n\r\n' | nc HA_IP 8557
```
Expected response: `200 OK` including `opus/48000/2`. `404` means wrong key; connection refused means wrong IP or firewall.

### 3. WebRTC Camera Card

```yaml
type: custom:webrtc-camera
ui: true
streams:
  - url: front_door
    name: 🔇
    media: video,audio
  - url: front_door
    name: 🎙️
    media: video,audio,microphone
```

Tap the stream label in the corner to toggle 🔇 ↔ 🎙️. Make sure the HA Companion App / browser has **Microphone** permission.

### Usage Notes

- **Half-duplex push-to-talk behavior:** cameras **mute their own microphone while their speaker is active**, so the talk channel opens only when voice is detected and closes after **1.5 s of silence** — finish speaking, pause, and listen to the reply.
- Typical audio latency is ~0.1–0.4 s; when waiting for the camera to open the channel, delayed silence frames are dropped so live voice catches up.
- **EZVIZ / Hikvision (HCNetSDK):** pausing 1.5–3.5 s between sentences adds ~1.2 s delay to the next sentence while the camera releases the previous talk session. Speak continuously or pause >3.5 s to avoid this.

---

## Remote Talk (4G / Cellular)

**Nothing extra is needed on local Wi-Fi.** Away from home, the card still falls back to MSE for video/audio after ~30 s, but **microphone talkback requires WebRTC**. Choose one option:

1. **Forward TCP port 8555** on your router to the `go2rtc` host, and configure `go2rtc.yaml`:
   ```yaml
   webrtc:
     listen: ":8555/tcp"
     candidates:
       - stun:8555
   ```
   Requires a **real public IP** (no CGNAT) and direct WAN egress for the `go2rtc` host (not routed through an outbound VPN; on `172.16–31.x.x` LANs with Tailscale/VPN interfaces, add `filters: ips: [GO2RTC_LAN_IP]` under `webrtc:`).
2. **No port forwarding — ngrok** (built into `go2rtc`):
   `ngrok: {command: ngrok tcp 8555 --authtoken <token>}`
3. **No port forwarding — TURN:** configure `webrtc: ice_servers:` pointing to a TURN server (self-hosted `coturn`, Cloudflare Realtime TURN, etc.).
4. **Home VPN (WireGuard / Tailscale):** enable VPN on your phone to behave identically to local LAN.

Cloudflare Tunnel and Nabu Casa proxy the HA web UI only; they **do not carry `go2rtc` WebRTC media**.
⚠️ Never expose ports **1984** (`go2rtc` API — leaks camera credentials), **8554**, or **8557** to the public Internet.

---

## Security

- **Intercom key** (embedded in the `go2rtc` source line): anyone holding it can play audio to **that specific camera speaker**. Keep it private; if exposed, remove and re-add the camera to rotate the key.
- **`go2rtc` API (port 1984)** has no authentication by default and exposes camera RTSP credentials — configure `api: username / password` and keep it LAN-only.
- Redact `admin:…@` credentials and intercom keys before sharing any configuration logs.

## Troubleshooting

| Symptom | Resolution |
|---|---|
| No speaker audio at home | Access HA over **HTTPS**; grant Microphone permission; ensure the 🎙️ stream is active |
| Video/audio work on 4G, mic does not | WebRTC is not connected — see [Remote Talk (4G / Cellular)](#remote-talk-4g--cellular) |
| Browser console: `reading 'getUserMedia'` | HA opened over plain `http://` — browsers block mic access |
| `rtsp://…:8557` fails | Test with `nc` in [step 2](#2-add-it-to-go2rtc); set `ha_url` to HA's LAN IP if `go2rtc` is remote |
| `get_intercom_source` returns `exec:` | Port 8557 is in use by another process (check HA logs for `intercom RTSP:`) |
| `go2rtc` logs `exec: Stdin already set` | Card reopened before prior session closed — wait ~10 s |
| Soft speech does not trigger speaker | Below −45 dBFS threshold — speak closer to the phone |
| Cannot hear camera while speaking | Expected — cameras mute their mic while their speaker is active |
| Wake word misses / clipped STT | Disable camera **Noise Filter**; adjust mic gain gradually from 0 dB |
| Auth error despite correct password | Camera temporarily locked — wait a few minutes and retry **once** |
| Log `Assist pipeline error … retrying` | Selected pipeline lacks wake word/STT/TTS, or leave mic URL empty |
| No video in WebRTC | Camera stream uses H.265 — switch to H.264 |
| Stale TTS cache | Run `action: tts.clear_cache` |

## Development

### Assist audio timing

Each completed one-turn Assist response includes `audio_timing`; the satellite also exposes
`last_audio_timing` and emits `dahua_talk_audio_timing`. Records contain no text, audio or
camera credentials. UTC marks are paired with offsets measured by `monotonic_ns` for native
intent start/end, first text, TTS consumption, first decoded PCM, admission, transport
readiness and the first successful RTP socket write. `first_rtp_before_intent_end` and
`first_pcm_before_intent_end` are unknown until both corresponding marks exist.

These marks distinguish incremental production/transmission from complete-response
buffering. The first RTP mark identifies a successful sender-side write, not camera receipt
or audible playback. Missing marks remain absent rather than being inferred from entity
states. The last timing record is retained in normal state history; no recording is made.

Resource-safety rules are documented in [docs/QUY-TAC-TAI-NGUYEN.md](docs/QUY-TAC-TAI-NGUYEN.md) and enforced via AST checks in `tests/test_quy_tac_tai_nguyen.py`.

```bash
pip install pytest-homeassistant-custom-component
pytest
```

For a new release: bump `version` in `custom_components/dahua_talk/manifest.json`, document the changes in `CHANGELOG.md`, tag, and publish a GitHub Release.
