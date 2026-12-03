#!/usr/bin/env python3
"""transcribe.py — local Whisper word timings for the uploaded video.

faster-whisper (CTranslate2, int8) on the runner's CPU. Model is cached
across runs by actions/cache. Output: words.json with SOURCE-timeline
word timings, plus the plain transcript for the planner.

Usage: transcribe.py <video> <out_words.json> [model]
"""

import json
import os
import sys


def transcribe(video: str, out_path: str, model_name: str = None) -> dict:
    from faster_whisper import WhisperModel

    model_name = model_name or os.environ.get("WHISPER_MODEL", "small")
    model = WhisperModel(model_name, device="cpu", compute_type="int8")

    segments, info = model.transcribe(
        video,
        word_timestamps=True,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 400},
    )

    words, transcript_lines = [], []
    t0 = None
    for seg in segments:
        t = seg.text.strip()
        if t:
            transcript_lines.append((seg.start, seg.end, t))
        for w in (seg.words or []):
            wt = w.word.strip()
            if not wt:
                continue
            words.append({"w": wt,
                          "s": round(float(w.start), 2),
                          "e": round(float(w.end), 2)})
        if t0 is None:
            t0 = seg.start

    if not words:
        raise RuntimeError("no speech detected in this video (silent?)")

    result = {
        "language": info.language,
        "duration": round(float(info.duration or 0.0), 2),
        "words": words,
        "text": " ".join(t[2] for t in transcript_lines),
        # transcript in ~4s lines with source timestamps the planner reads
        "lines": [
            {"t": round(s, 1), "text": tx} for s, e, tx in transcript_lines
        ],
    }
    with open(out_path, "w") as f:
        json.dump(result, f, ensure_ascii=False)
    return result


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    r = transcribe(sys.argv[1], sys.argv[2],
                   sys.argv[3] if len(sys.argv) > 3 else None)
    print(f"transcript: {len(r['words'])} words, lang={r['language']}")
