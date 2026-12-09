#!/usr/bin/env python3
"""Voice Studio — OmniVoice voice-clone Space (rebuilt 2026-12-09).

Drop-in replacement for the deleted asrithreddi/voicestudio Space: exposes the
`studio` API endpoint with the exact 12-input contract that the pipelines'
scripts/voice.py calls:

  [text, language, ref_audio, ref_text, instruct, steps, guidance_scale,
   denoise, speed, duration, preprocess_prompt, postprocess_output]

Model + package vendored from the k2-fsa/OmniVoice Space (Apache-2.0,
Xiaomi AI Lab / Next-gen Kaldi). Synced by
video-editor/.github/workflows/space-sync.yml.
"""

import logging
import os

logging.basicConfig(level=logging.WARNING)
logging.getLogger("omnivoice").setLevel(logging.DEBUG)

import gradio as gr
import numpy as np
import spaces
import torch

from omnivoice import OmniVoice, OmniVoiceGenerationConfig
from omnivoice.cli.demo import _ALL_LANGUAGES

CHECKPOINT = os.environ.get("OMNIVOICE_MODEL", "k2-fsa/OmniVoice")

print(f"Loading model from {CHECKPOINT} to cuda ...", flush=True)
model = OmniVoice.from_pretrained(
    CHECKPOINT, device_map="cuda", dtype=torch.float16, load_asr=True
)
sampling_rate = model.sampling_rate
print("Model loaded successfully!", flush=True)


@spaces.GPU(duration=60)
def studio_fn(text, language, ref_audio, ref_text, instruct,
              steps, guidance_scale, denoise, speed, duration,
              preprocess_prompt, postprocess_output):
    """Clone-mode synthesis — the API contract voice.py depends on."""
    if not text or not text.strip():
        return None, "Please enter the text to synthesize."

    gen_config = OmniVoiceGenerationConfig(
        num_step=int(steps or 32),
        guidance_scale=float(guidance_scale) if guidance_scale is not None else 2.0,
        denoise=bool(denoise) if denoise is not None else True,
        preprocess_prompt=bool(preprocess_prompt),
        postprocess_output=bool(postprocess_output),
    )
    lang = language if (language and language != "Auto") else None
    kw = dict(text=text.strip(), language=lang, generation_config=gen_config)
    if speed is not None and float(speed) != 1.0:
        kw["speed"] = float(speed)
    if duration is not None and float(duration) > 0:
        kw["duration"] = float(duration)
    if ref_audio:
        kw["voice_clone_prompt"] = model.create_voice_clone_prompt(
            ref_audio=ref_audio, ref_text=ref_text or None
        )
    if instruct and instruct.strip():
        kw["instruct"] = instruct.strip()
    try:
        audio = model.generate(**kw)
    except Exception as e:  # surfaced to client; voice.py then falls back to Kokoro
        return None, f"Error: {type(e).__name__}: {e}"
    return (sampling_rate, (audio[0] * 32767).astype(np.int16)), "Done."


with gr.Blocks(title="Voice Studio") as demo:
    gr.Markdown(
        "# 🎙️ Voice Studio\n"
        "OmniVoice voice cloning — channel narrator engine. "
        "API: `POST /gradio_api/call/studio` (used by the video pipelines)."
    )
    with gr.Row():
        with gr.Column(scale=1):
            text = gr.Textbox(label="Text to synthesize", lines=4)
            ref_audio = gr.Audio(label="Reference audio (3–10 s)", type="filepath")
            ref_text = gr.Textbox(
                label="Reference transcript", lines=2,
                placeholder="The average blue whale is bigger than a school bus.")
            language = gr.Dropdown(choices=_ALL_LANGUAGES, value="Auto",
                                   label="Language", allow_custom_value=False)
            instruct = gr.Textbox(label="Instruct (optional)", lines=2)
            steps = gr.Slider(4, 64, value=32, step=1, label="Inference steps")
            guidance_scale = gr.Slider(0.0, 4.0, value=2.0, step=0.1,
                                       label="Guidance scale")
            denoise = gr.Checkbox(value=True, label="Denoise")
            speed = gr.Slider(0.5, 1.5, value=1.0, step=0.05, label="Speed")
            duration = gr.Number(value=None, label="Duration (s, optional)")
            preprocess_prompt = gr.Checkbox(value=True, label="Preprocess prompt")
            postprocess_output = gr.Checkbox(value=True, label="Postprocess output")
            btn = gr.Button("Generate", variant="primary")
        with gr.Column(scale=1):
            out = gr.Audio(label="Output", type="numpy")
            status = gr.Textbox(label="Status", lines=2)
    # inputs order MUST stay = voice.py's payload order (see module docstring)
    btn.click(
        studio_fn,
        inputs=[text, language, ref_audio, ref_text, instruct, steps,
                guidance_scale, denoise, speed, duration,
                preprocess_prompt, postprocess_output],
        outputs=[out, status],
        api_name="studio",
    )

if __name__ == "__main__":
    demo.queue().launch()
