"""Constants for the Assist Camera integration."""

DOMAIN = "dahua_talk"

CONF_MIC_URL = "mic_url"
DEFAULT_PORT = 37777

#: How to speak to the camera speaker: Dahua protocol on port 37777 (Imou/Dahua), or
#: RTSP/ONVIF backchannel (EZVIZ, Hikvision, ONVIF cameras with speaker).
CONF_TALK = "talk_protocol"
TALK_DAHUA = "dahua"
TALK_RTSP = "rtsp"
#: Hikvision / EZVIZ via HCNetSDK on port 8000 (libraries copied to /config/hcnetsdk/lib).
TALK_HIK = "hik"
HIK_SDK_DIR = "hcnetsdk/lib"
CONF_RTSP_PATH = "rtsp_path"
CONF_RTSP_PROFILE = "rtsp_profile"
RTSP_PROFILE_GENERIC = "generic"
RTSP_PROFILE_REOLINK_PCMU = "reolink_pcmu"
RTSP_PROFILE_REOLINK_HYBRID = "reolink_hybrid"
#: Camera type chosen during setup — determines form fields and talkback protocol.
CONF_LOAI = "camera_type"
LOAI_IMOU = "imou"
LOAI_EZVIZ = "ezviz"
LOAI_ONVIF = "onvif"
#: EZVIZ: enable "listen to camera mic" — builds mic URL from IP + password (substream 102).
CONF_NGHE_MIC = "nghe_mic"
DEFAULT_RTSP_PORT = 554
DEFAULT_RTSP_PATH = "/Streaming/Channels/101"

#: Mic audio fed to the pipeline: PCM16 mono 16 kHz — required by Assist.
MIC_RATE = 16000
MIC_CHUNK = 2048

#: Maximum mic gain (dB). Higher values also amplify background noise.
MIC_GAIN_MAX = 30

#: Bus event emitted for session lifecycle, silence windows, and cancellation telemetry.
EVENT_SESSION = "dahua_talk_session_event"
EVENT_ENTRY_LOADED = "dahua_talk_entry_loaded"

#: Maximum time to wait for a speaker executor thread to exit after abort.
ABORT_WAIT_SECONDS = 2.0
