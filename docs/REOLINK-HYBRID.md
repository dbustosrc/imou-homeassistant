# Reolink hybrid speaker admission

Choose **Reolink: Baichuan busy check + RTSP PCMU** in the ONVIF camera setup or reconfigure form. Use the device's local address, RTSP port/path and credentials with permission to talk. Baichuan control uses the device's standard TCP 9000 port. Other profiles retain their existing admission behavior.

Home Assistant's native `reolink` integration owns the `reolink-aio` requirement. This integration declares `after_dependencies: [reolink]` so Home Assistant provides its chosen compatible SDK. Assist Camera does not specify a competing SDK version, download an experimental two-way-audio proposal, or use Baichuan to transmit audio.

Before the first PCM of each automated playback, a short-lived independent SDK connection reads TalkAbility and sends TalkConfig. A busy response (421/422) cancels that automated visit without resetting or retrying the other caller. A successful acquisition is released with TalkReset on the same connection before RTSP starts. Errors or an unconfirmed release block audio. Cancellation finishes bounded acquisition/release cleanup before discarding the source. No background occupancy polling runs while idle.

The check runs once for the complete PCM/WAV/URL or progressive TTS stream, not once per network fragment. The speaker lock covers admission and playback. The output channel is released at the end of each turn, including its interruptible three-second natural drain. Reolink PCM uses 1024-sample PCMU packets, the negotiated TCP interleaved channel and the audio sample clock.

When a caller opens the normal authenticated Home Assistant intercom endpoint, the automated visit is invalidated and the existing speaker worker is stopped before human audio starts. The human connection bypasses the automatic gate and prevents new automated output until it closes. This applies to both supported intercom transports. It does not bypass the camera's physical channel arbitration against an unrelated native app call.

`baichuan_gate_enabled` reports configuration, not live occupancy. `playback_diagnostics.baichuan_admission` records `available`, `busy` or `unknown` at the last admission. `media_player` reports `idle_reason: channel_busy` or `channel_unknown` on rejection, rather than claiming successful playback. Satellite termination events retain the originating visit/session/generation so a coordinator can latch the visit as attended. No credentials or protocol payloads are exposed.

## Limits

The camera does not expose a verified passive occupancy indicator here. TalkConfig is a real, brief acquisition. Releasing it and opening RTSP are separate operations; a caller can enter between them. RTSP can accept packets without producing sound when another call owns the speaker. The Reolink app can reject an attempt made during an automated turn; the caller may need to press Talk again once that turn finishes. Immediate takeover or a queued native app attempt is not promised.

The accepted policy is to allow the current automated turn to finish, then yield if a human has acquired the channel. No helper button in Home Assistant is required for its normal intercom. End-to-end physical acceptance of an installed release must still be coordinated with a listener; local transmission counters alone do not prove acoustic output.
