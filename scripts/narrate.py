#!/usr/bin/env python3
"""narrate.py — /make narration: the Kokoro → edge-tts → Piper voice ring.

Turns a script (list of spoken lines) into ONE narration WAV with real
lead-in/pause/outro silence, and reports which engine spoke. $0 forever:
Kokoro is a local open model (files cached across runs), edge-tts is
Microsoft's free neural endpoint (no key), Piper is a local open model
last resort. The ring never raises — it returns None and the caller
reports the failure to chat.

Usage:
    narrate.py <script.json> <out.wav>     # {"voice":"male"|"female",
                                           #  "lines":["...","..."]}
    narrate.py --text "one line" <out.wav>

Voice defaults (locked): male am_fenrir / female af_heart on Kokoro;
en-US-GuyNeural / en-US-JennyNeural on edge-tts; en_US-lessac-medium /
en_US-amy-medium on Piper. An explicit kokoro voice name ("am_onyx")
also works — gender is guessed from the prefix for the other engines.

stdout: one JSON object {"path","duration","engine","voice"} or
{"error": "..."} — exit code 0 either way (never fails a run).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave

SR = 24000
LEAD, GAP, OUTRO = 0.40, 0.30, 0.85
HOME = pathlib.Path.home()

KOKORO_FILES = {
    "kokoro-v1.0.onnx":
        "https://github.com/thewh1teagle/kokoro-onnx/releases/"
        "download/model-files-v1.0/kokoro-v1.0.onnx",
    "voices-v1.0.bin":
        "https://github.com/thewh1teagle/kokoro-onnx/releases/"
        "download/model-files-v1.0/voices-v1.0.bin",
}
# ring voices, locked with the user's bake-off picks
VOICES = {
    "male": {"kokoro": "am_fenrir", "edge": "en-US-GuyNeural",
             "piper": "en_US-lessac-medium"},
    "female": {"kokoro": "af_heart", "edge": "en-US-JennyNeural",
               "piper": "en_US-amy-medium"},
}

_K = {}                              # one Kokoro instance per process


def _sil(sec: float) -> bytes:
    return b"\x00\x00" * int(sec * SR)


def _i16(a) -> bytes:
    """Any engine output (float -1..1, float PCM-scale, or int16) -> s16le."""
    import numpy as np
    x = np.asarray(a)
    if x.dtype == np.int16:
        return x.tobytes()
    x = x.astype("float32")
    if x.size and float(np.max(np.abs(x))) > 2.0:      # already PCM scale
        x = x / 32768.0
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype("int16").tobytes()


def _wav_i16(path: str) -> bytes | None:
    """Read audio as raw s16le mono 24 kHz — wav direct, anything else
    (mp3 from edge-tts) through ffmpeg."""
    try:
        with wave.open(path, "rb") as w:
            if w.getframerate() == SR and w.getnchannels() == 1 \
                    and w.getsampwidth() == 2:
                return w.readframes(w.getnframes())
    except Exception:                                   # noqa: BLE001
        pass                                             # not a wav → ffmpeg
    try:
        fixed = path + ".24k.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path,
                        "-ar", str(SR), "-ac", "1", "-c:a", "pcm_s16le",
                        fixed], capture_output=True, timeout=60, check=True)
        with wave.open(fixed, "rb") as w:
            return w.readframes(w.getnframes())
    except Exception as e:                              # noqa: BLE001
        print(f"narrate: wav read failed: {str(e)[:120]}")
        return None


# ── stage 1: Kokoro (local, the locked default voices) ───────────────────────
def _kokoro_dir():
    """First dir already holding the model files; else download to ~/kokoro
    (the path the CI cache saves)."""
    cands = []
    if os.environ.get("KOKORO_DIR"):
        cands.append(pathlib.Path(os.environ["KOKORO_DIR"]))
    cands += [HOME / ".faceless-shorts" / "kokoro", HOME / "kokoro"]
    for d in cands:
        if all((d / n).exists() for n in KOKORO_FILES):
            return d
    d = HOME / "kokoro"
    d.mkdir(parents=True, exist_ok=True)
    for name, url in KOKORO_FILES.items():
        dest = d / name
        if dest.exists() and dest.stat().st_size > 1048576:
            continue
        print(f"narrate: downloading {name} (~340 MB, once)…", flush=True)
        part = dest.with_name(dest.name + ".part")
        t0 = time.time()
        req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
        with urllib.request.urlopen(req, timeout=600) as r, \
                open(part, "wb") as f:
            shutil.copyfileobj(r, f, length=1 << 20)
        part.rename(dest)
        print(f"narrate: {name} in {time.time() - t0:.0f}s", flush=True)
    return d if all((d / n).exists() for n in KOKORO_FILES) else None


def _kokoro(lines: list, voice: str):
    try:
        from kokoro_onnx import Kokoro
    except Exception as e:                              # noqa: BLE001
        print(f"narrate: kokoro unavailable ({str(e)[:80]})")
        return None
    try:
        d = _kokoro_dir()
        if d is None:
            return None
        kk = _K.get("v")
        if kk is None:
            kk = Kokoro(str(d / "kokoro-v1.0.onnx"),
                        str(d / "voices-v1.0.bin"))
            _K["v"] = kk
        out = []
        for ln in lines:
            a = kk.create(ln, voice=voice, speed=1.05, lang="en-us")
            out.append(_i16(a[0] if isinstance(a, (tuple, list)) else a))
        return out
    except Exception as e:                              # noqa: BLE001
        print(f"narrate: kokoro failed: {str(e)[:160]}")
        return None


# ── stage 2: edge-tts (free Microsoft neural, network, no key) ───────────────
def _edge(lines: list, voice: str):
    try:
        import edge_tts
    except Exception as e:                              # noqa: BLE001
        print(f"narrate: edge-tts unavailable ({str(e)[:80]})")
        return None
    tmpd = tempfile.mkdtemp(prefix="narrate_")
    try:
        async def one(text: str, path: str) -> None:
            await edge_tts.Communicate(text, voice).save(path)

        out = []
        for i, ln in enumerate(lines):
            mp3 = os.path.join(tmpd, f"{i}.mp3")
            ok = False
            for attempt in (1, 2, 3):                   # transient 429s etc.
                try:
                    asyncio.run(one(ln, mp3))
                    ok = os.path.exists(mp3) and \
                        os.path.getsize(mp3) > 200
                    if ok:
                        break
                except Exception as e:                  # noqa: BLE001
                    print(f"narrate: edge line {i} try {attempt}: "
                          f"{str(e)[:100]}")
                time.sleep(2.0 * attempt)
            if not ok:
                print("narrate: edge-tts gave up on a line")
                return None
            pcm = _wav_i16(mp3)                          # mp3 -> 24k mono
            if not pcm:
                return None
            out.append(pcm)
        return out
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


# ── stage 3: Piper (local open model, last resort) ────────────────────────────
def _piper(lines: list, voice: str):
    try:
        from piper_tts import PiperVoice               # piper-tts ≥1.3
    except Exception:                                  # noqa: BLE001
        try:
            from piper import PiperVoice               # deprecated alias
        except Exception as e:                        # noqa: BLE001
            print(f"narrate: piper unavailable ({str(e)[:80]})")
            return None
    try:
        d = pathlib.Path(os.environ.get("PIPER_DIR", str(HOME / "piper")))
        d.mkdir(parents=True, exist_ok=True)
        model = d / f"{voice}.onnx"
        if not model.exists():
            print(f"narrate: downloading piper voice {voice}…", flush=True)
            subprocess.run([sys.executable, "-m", "piper.download_voices",
                            voice, "--data-dir", str(d)],
                           capture_output=True, timeout=600, check=True)
        v = PiperVoice.load(str(model))
        tmpd = tempfile.mkdtemp(prefix="narrate_p_")
        try:
            out = []
            for i, ln in enumerate(lines):
                f = os.path.join(tmpd, f"{i}.wav")
                w = wave.open(f, "wb")
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(SR)
                try:
                    synth = getattr(v, "synthesize_wav", None) \
                        or getattr(v, "synthesize", None)
                    if synth is None:
                        return None
                    synth(ln, w)
                finally:
                    w.close()
                pcm = _wav_i16(f)
                if not pcm:
                    return None
                out.append(pcm)
            return out
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
    except Exception as e:                              # noqa: BLE001
        print(f"narrate: piper failed: {str(e)[:160]}")
        return None


def narrate(script: dict, out_path) -> dict | None:
    """Run the ring. Returns {path, duration, engine, voice} or None."""
    lines = [str(l).strip() for l in (script.get("lines") or [])
             if str(l).strip()]
    if not lines:
        return None
    g = str(script.get("voice") or "male").strip().lower()
    female = g[:1] == "f" or g[:2] in ("af", "bf", "ef", "zf")
    vset = dict(VOICES["female" if female else "male"])
    # an explicit kokoro voice name ("am_onyx") replaces the kokoro pick
    if g.startswith(("am_", "bm_", "em_", "zm_", "af_", "bf_", "ef_",
                     "zf_")):
        vset["kokoro"] = g
    out_path = str(out_path)
    pathlib.Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    for engine, fn in (("kokoro", _kokoro), ("edge-tts", _edge),
                       ("piper", _piper)):
        t0 = time.time()
        vkey = {"kokoro": "kokoro", "edge-tts": "edge",
                "piper": "piper"}[engine]
        parts = fn(lines, vset[vkey])
        if not parts:
            continue
        payload = [_sil(LEAD)]
        for i, p in enumerate(parts):
            if i:
                payload.append(_sil(GAP))
            payload.append(p)
        payload.append(_sil(OUTRO))
        with wave.open(out_path, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(SR)
            for chunk in payload:
                w.writeframes(chunk)
        dur = os.path.getsize(out_path) / 2 / SR
        print(f"narrate: {engine}/{vset[vkey]} {dur:.1f}s "
              f"({len(lines)} lines, {time.time() - t0:.0f}s)",
              flush=True)
        return {"path": out_path, "duration": round(dur, 2),
                "engine": engine, "voice": vset[vkey], "sr": SR}
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("script", nargs="?", help="script.json")
    ap.add_argument("out", nargs="?", help="out.wav")
    ap.add_argument("--text", help="single-line narration")
    a = ap.parse_args()
    # with --text the single positional lands in `script` — treat it as out
    if a.text:
        script, out = None, a.out or a.script
    else:
        script, out = a.script, a.out
    if not out or not (script or a.text):
        print("usage: narrate.py <script.json> <out.wav> | "
              "--text '...' <out.wav>")
        return 2
    if a.text:
        sc = {"lines": [a.text], "voice": "male"}
    else:
        sc = json.loads(pathlib.Path(script).read_text())
    res = narrate(sc, out)
    print(json.dumps(res or {"error": "no voice engine available"}))
    return 0 if res else 1


if __name__ == "__main__":
    sys.exit(main())
