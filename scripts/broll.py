#!/usr/bin/env python3
"""broll.py — generate B-roll stills on the free Hugging Face imagegen Space.

Same Space the daily-horror pipeline uses (RealVisXL V5 on ZeroGPU A10G).
Failures degrade gracefully: if quota is out or a prompt 404s, the video
still renders — it just has fewer B-roll shots.
"""

import json
import os
import pathlib
import time
import urllib.request

DEFAULT_SPACE = os.environ.get("IMAGE_SPACE", "https://asrithreddi-imagegen.hf.space")

NEGATIVE = (
    "cartoon, anime, illustration, painting, 3d, cgi, text, watermark, logo, "
    "signature, lowres, blurry, deformed, disfigured, extra limbs, bad "
    "anatomy, ugly, duplicate face, two faces, split screen, collage, "
    "gibberish letters, subtitles, small typed text"
)


def hf_token() -> str:
    if os.environ.get("HF_TOKEN"):
        return os.environ["HF_TOKEN"]
    for p in (pathlib.Path.home() / ".cache/huggingface/token",):
        try:
            return p.read_text().strip()
        except OSError:
            pass
    return ""


def _call_gen(space, token, payload, timeout=180):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        space + "/gradio_api/call/gen",
        data=json.dumps({"data": payload}).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=60) as r:
        event_id = json.loads(r.read()).get("event_id")
    if not event_id:
        raise RuntimeError("no event_id returned")
    req2 = urllib.request.Request(
        f"{space}/gradio_api/call/gen/{event_id}", headers=headers)
    with urllib.request.urlopen(req2, timeout=timeout) as r:
        raw = r.read().decode()
    data_lines = [l[6:] for l in raw.splitlines() if l.startswith("data: ")]
    if not data_lines:
        raise RuntimeError("no SSE data lines")
    result = json.loads(data_lines[-1])
    if isinstance(result, dict) and result.get("error"):
        raise RuntimeError(str(result["error"]))
    img = result[0] if isinstance(result, list) else None
    status = result[1] if isinstance(result, list) and len(result) > 1 else ""
    if not img:
        raise RuntimeError(f"generation failed: {status}")
    url = img.get("url") if isinstance(img, dict) else None
    if not url:
        raise RuntimeError(f"no url in FileData: {str(img)[:200]}")
    if url.startswith("/"):
        url = space + url
    img_headers = {"Authorization": "Bearer " + token} if token else {}
    with urllib.request.urlopen(
            urllib.request.Request(url, headers=img_headers), timeout=60) as r:
        return r.read()


def generate(items: list, workdir: pathlib.Path,
             width: int = 1024, height: int = 1792) -> dict:
    """items = plan['broll'] entries. Returns {index: image_path} for successes."""
    if not items:
        return {}
    outdir = workdir / "broll"
    outdir.mkdir(parents=True, exist_ok=True)
    token = hf_token()
    ok = {}
    for i, item in enumerate(items):
        out = outdir / f"{i}.jpg"
        if out.exists() and out.stat().st_size > 10_000:
            ok[i] = str(out)
            continue
        prompt = (item["prompt"]
                  + ", photorealistic, cinematic, vertical 9:16 composition, "
                    "film grain, well lit subject, clear focal point")
        seed = 7000 + i * 137
        last_err = None
        for attempt in range(3):
            try:
                data = _call_gen(DEFAULT_SPACE, token,
                                 [prompt, NEGATIVE, seed + attempt * 91,
                                  width, height, 40, 7.5])
                if not (data[:2] == b"\xff\xd8" or data[:8] == b"\x89PNG\r\n\x1a\n"
                        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")):
                    raise RuntimeError(f"not an image: {data[:60]!r}")
                out.write_bytes(data)
                ok[i] = str(out)
                last_err = None
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                msg = str(e).lower()
                if "quota" in msg and "try again" in msg:
                    print(f"broll {i}: HF quota out ({e}) — skipping remaining")
                    return ok
                time.sleep(10 * (attempt + 1))
        if last_err is not None:
            print(f"WARN broll {i} failed: {str(last_err)[:160]}")
    return ok
