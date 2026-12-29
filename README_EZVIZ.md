# EZVIZ / Hikvision / ONVIF Cameras with Speaker

Provides the same Home Assistant entities as Imou cameras (speaker, Assist satellite, and two-way intercom), running fully locally on your LAN without the EZVIZ cloud. For shared documentation (Assist, intercom, 4G, security), see the [main README](README.md).

The integration talks to the camera speaker using one of two transports:

| Transport | When used |
|---|---|
| **HCNetSDK, port 8000** (16 kHz AAC) | **x86_64** Home Assistant hosts — the integration **auto-downloads the SDK** when adding an EZVIZ camera — **most reliable** (e.g., EZVIZ H6C has no ONVIF and no RTSP backchannel) |
| **RTSP/ONVIF backchannel, port 554** | Hosts without the SDK (e.g., Raspberry Pi) or standard ONVIF cameras (such as Reolink Doorbell). Many EZVIZ models lack a backchannel (`DESCRIBE failed (551)`) or advertise one that remains silent ([upstream issue #1](https://github.com/TriTue2011/imou-homeassistant/issues/1)) |

## HCNetSDK

When adding an EZVIZ camera (or running **⋮ → Reconfigure** on an existing one) on an `x86_64` host, the integration automatically downloads the Hikvision Linux SDK (~10 MB from [TriTue2011/hcnetsdk-linux](https://github.com/TriTue2011/hcnetsdk-linux)), verifies its pinned SHA-256 hash, and extracts it into `/config/hcnetsdk/lib`. If download fails, it falls back to RTSP backchannel and logs a warning.

For offline/manual installation: download Hikvision's [Device Network SDK (Linux 64-bit)](https://www.hikvision.com/en/support/tools/hitools/clf4633a00e385d6ea/), copy its **`lib`** directory (including `HCNetSDKCom`) to **`/config/hcnetsdk/lib`** (via Samba, File Editor, or SSH on HA OS), then click **⋮ → Reconfigure → Submit**.

Port **8000** must be reachable on the camera over the LAN (EZVIZ Studio → Network → *Device Port*).

## Camera Preparation

- Assign a **static IP**; set video codec to **H.264**; on some models enable **RTSP / LAN Live View** in the mobile app.
- Credentials: username `admin` + the **verification code** (6 uppercase letters printed on the camera label, or your custom password).
- Main stream `/Streaming/Channels/101`, sub stream `/Streaming/Channels/102`.

## Adding the Camera

Go to **Add integration → Assist Camera → EZVIZ**: enter Name, IP, and **verification code**; check **Listen to the camera mic** if using it as an Assist satellite (the mic URL is constructed automatically). The integration verifies login without playing audio. For Hikvision or other ONVIF cameras, choose **Hikvision / other ONVIF camera**.

EZVIZ microphones have low gain (quiet room ≈ −70 dBFS): set `number.<camera>_microphone_gain` around **+18 dB**.

## `go2rtc` and Intercom

```yaml
streams:
  cam_ezviz:
    - rtsp://admin:VERIFICATION_CODE@192.168.1.64:554/Streaming/Channels/101#backchannel=0
    - ffmpeg:cam_ezviz#audio=opus
    - "rtsp://127.0.0.1:8557/<camera_id>/<key>#backchannel=1"   # from dahua_talk.get_intercom_source
  cam_ezviz_sub:
    - rtsp://admin:VERIFICATION_CODE@192.168.1.64:554/Streaming/Channels/102
```

- Append `#backchannel=0` to the camera RTSP source so intercom routes through the integration (sharing the session lock with TTS/Assist) rather than having `go2rtc` open a competing camera backchannel.
- URL-encode `@` in passwords as `%40`.
- For `dahua_talk.get_intercom_source`, `ha_url`, and the WebRTC card, see [main README → Intercom](README.md#intercom).
- **HCNetSDK note:** pausing 1.5–3.5 s between sentences causes ~1.2 s delay on the next sentence while the camera releases the closed talk session; the camera mutes its microphone while the talk channel is open, so the channel cannot be held open continuously.

## Troubleshooting

| Symptom | Resolution |
|---|---|
| Setup reports "no backchannel" or speaker logs `DESCRIBE failed (551)` | Camera lacks RTSP backchannel: install HCNetSDK (`x86_64` — **⋮ → Reconfigure** to auto-download), or verify the RTSP stream path |
| Auth failure despite correct verification code | Camera temporarily locked — wait a few minutes and retry **once** |
| No intercom audio, `go2rtc` reports backchannel conflict | Add `#backchannel=0` to the camera's RTSP URL |
| Cannot connect to port 554 / 8000 | Enable RTSP / LAN view in EZVIZ app; check Device Port 8000 |
| No video in WebRTC | Switch camera stream codec to H.264 |
