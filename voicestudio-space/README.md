---
title: Voice Studio
emoji: 🎙️
colorFrom: purple
colorTo: indigo
sdk: gradio
sdk_version: 6.10.0
app_file: app.py
pinned: false
license: apache-2.0
short_description: OmniVoice voice cloning API for the channel narrator (private)
---

# 🎙️ Voice Studio (rebuilt 2026-12-09)

Rebuild of the deleted `asrithreddi/voicestudio` Space. Exposes the `studio`
API consumed by `scripts/voice.py` in the video pipelines (faceless-shorts,
horror-shorts, video-editor).

- Model: [OmniVoice](https://huggingface.co/spaces/k2-fsa/OmniVoice) by
  k2-fsa / Next-gen Kaldi (Apache-2.0) — `omnivoice/` package vendored from
  that Space
- Voice: caller uploads `narrator-reference.wav` per run and pins the clone via
  `ref_text` (channel voice, not a design prompt)
- Source of truth: `asrithreddi7/video-editor` → `voicestudio-space/`,
  synced by `.github/workflows/space-sync.yml`
