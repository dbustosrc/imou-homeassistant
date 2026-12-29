# Vietnamese Wake Word «Trợ lý» for openWakeWord

Custom **«Trợ lý»** (and «Trợ lý ơi») wake word models for [wyoming-openwakeword](https://github.com/rhasspy/wyoming-openwakeword) 2.x, usable with this integration's Assist satellite or any Home Assistant voice satellite.

Built-in models like «Okay Nabu» are trained on English pronunciation and often miss Vietnamese speakers, especially over distant camera microphones.

## Choosing a Model (v2 — 2026-09-28)

| File | Sensitivity | True positives | False wakes (ordinary speech) | False wakes (near-homophones) |
|---|---|---|---|---|
| `tro_ly_v2.tflite` | **Balanced — recommended** | 170/171 unseen TTS voices, 4/4 real speakers | 1/114 (0.9%) | 13–30% |
| `tro_ly_v2_nhay.tflite` | High — far-field / quiet voice | 171/171, 4/4 | 5/114 (4.4%) | 16–31% |
| `tro_ly_v2_it_nhay.tflite` | Low — noisy rooms / loud speech | 155/171, 3/4 | 0/114 | 9–15% |

All three variants are calibrated for the container's **default 0.5 threshold** (sensitivity is baked into the final layer bias). Because `openWakeWord` exposes only a single global `--threshold`, per-room sensitivity is achieved by assigning different `.tflite` files per pipeline.

**Do not use the legacy `tro_ly.tflite` model.** Streaming evaluation showed an 11% false-wake rate on ordinary speech because positive training clips always ended at the right edge of the 2 s window while negative clips were randomly aligned. Version 2 aligns 70% of negative speech clips to the window edge as well.

## Installation

1. Copy the chosen `.tflite` file into your `openWakeWord` custom model directory (`--custom-model-dir`), for example:
   ```bash
   cd <custom-model-dir>
   wget https://raw.githubusercontent.com/dbustosrc/imou-homeassistant/main/wakeword/tro_ly_v2.tflite
   ```
2. Restart the `openWakeWord` container.
3. In Home Assistant: **Settings → Voice assistants** → select your pipeline → **Wake word** → `tro_ly_v2`.

## Evaluation Notes

Evaluated continuously with `pyopen_wakeword` (matching `wyoming-openwakeword` 2.x): utterances are concatenated into a continuous audio stream separated by 1.5 s of background noise, recording the peak score per utterance. "Unseen TTS voices" are two held-out voice families excluded from training; "real speakers" are 4 recorded voice clips. Near-homophone phrases remain the hardest negative class across all variants.

Trained on ~100 synthetic Vietnamese voices (wake phrases, near-homophones, ordinary speech) plus real recordings augmented with room reverb, camera mic frequency response, gain shifts, and speed perturbations, using `openWakeWord`'s standard embedding extractor (`[1, 16, 96]` input). The three variants differ only in the final layer bias shift so a container threshold of 0.5 corresponds to raw thresholds of 0.7 / 0.5 / 0.9.

## Testing Against Your Own Recordings

```bash
pip install pyopen-wakeword numpy
python cham_tu_goi.py tro_ly_v2.tflite recording.wav    # 16 kHz mono WAV or raw PCM16 .pcm
```

Prints the peak score and every timestamp (in seconds) exceeding 0.95. Short clips are padded with background audio before and after.
