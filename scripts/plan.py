#!/usr/bin/env python3
"""plan.py — the AI editor: transcript + frames/video + instructions -> edit plan.

PROVIDER CHAIN (all free, each optional, first success wins):

  1. Gemini  `gemini-3.6-flash`  — TRUE VIDEO: the source video itself is
     uploaded to the Gemini Files API, so the planner *watches* the footage.
     Free tier; GEMINI_API_KEYS accepts a COMMA-SEPARATED list — Gemini
     quotas are per-project, so keys from several Google accounts stack.
  2. OpenRouter — free `:free` multimodal models that take video/images
     (nemotron-3.5-super-vl, gemma-4-26b, nemotron-3-nano-omni). Same
     multi-key trick: OPENROUTER_API_KEYS, comma-separated, rotated.
  3. Groq — llama-4-scout vision over keyframes. GROQ_API_KEYS, rotated.
  4. pollinations gpt-oss-20b — keyless text fallback (always works).

Every provider failure logs and falls through to the next; 429s rotate to
the next key. Frames (base64 JPEGs) ride along for anything that sees
images; `video` = {"uri","mime"} rides along for Gemini.

Plan schema (all times in SOURCE seconds):
{
  "summary":    "one line a human can read",
  "cuts":       [{"start": 4.2, "end": 7.9, "why": "dead air"}],
  "captions":   {"enabled": true, "all_caps": false, "color": "#FFD54A"} | null,
  "title":      {"text": "...", "at": 0.0, "dur": 2.5} | null,
  "broll":      [{"at": 30.0, "dur": 4.0, "prompt": "..."}],
  "statements": [{"at": 40.0, "dur": 5.0, "text": "...", "source": "Name"}],
  "music":      {"track": "ambient"|"none", "volume": 0.15}
}
validate() clamps everything — the renderer never sees junk.
"""

import json
import os
import pathlib
import re
import time
import urllib.error
import urllib.request

# ── endpoints & defaults ─────────────────────────────────────────────────────
POLLINATIONS = "https://text.pollinations.ai/openai"
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Free multimodal models confirmed to accept video/image input (Jan 2026):
OPENROUTER_MODELS = [m for m in re.split(
    r"[,\s]+", os.environ.get(
        "OPENROUTER_MODELS",
        "nvidia/nemotron-3.5-super-vl:free,"
        "google/gemma-4-26b-a4b-it:free,"
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free")) if m]
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
GROQ_VISION_MODEL = os.environ.get("GROQ_VISION_MODEL",
                                   "meta-llama/llama-4-scout-17b-16e-instruct")
MAX_VIDEO_MB = 300          # Gemini upload cap (bigger -> frames instead)

SYSTEM = """You are a professional short-form video editor working from a transcript.
You produce an EDIT PLAN as ONE minified JSON object, nothing else.

Schema (all times are SOURCE seconds, floats):
{"summary":"<one line>","cuts":[{"start":0.0,"end":0.0,"why":"<short reason>"}],
 "captions":{"enabled":true,"all_caps":false,"color":"#FFD54A"} or null,
 "title":{"text":"<=30 chars","at":0.0,"dur":2.5} or null,
 "broll":[{"at":0.0,"dur":4.0,"prompt":"3-8 word REAL footage search phrase"}],
 "statements":[{"at":0.0,"dur":5.0,"text":"<=24 words","source":"name"}],
 "music":{"track":"ambient" or "none","volume":0.15}}

EDITING RULES (talking-head craft — these override your instincts):
- Silence: remove dead air longer than 0.7s; leave short natural pauses
  (0.3-0.6s) alone — an edit with every breath removed sounds robotic.
- Retakes: the same sentence (or its opening) said twice keeps ONLY the last
  complete take; cut every earlier attempt, including half-finished words.
- False starts: a phrase that stops mid-thought and restarts ("so the main,
  the key thing is") — remove the abandoned part.
- Redo cues: "let me say that again", "cut that", "one more time", "wait",
  "sorry" — remove the cue AND the take it refers to.
- Edge fillers: "okay, recording", "is this on", trailing "and, um, yeah" —
  remove. Fillers INSIDE sentences: only clusters or long ones; a single "um"
  sounds natural, don't over-cut.
- NEVER reorder or rewrite content, and NEVER cut story content. Cuts must
  not overlap, must be inside [0, duration], each 0.3-45s, max 14 total. The
  remaining material must still flow as one continuous piece.
- captions: default ON for speech videos: {"enabled":true,"all_caps":false,
  "color":"#FFD54A"}. Use null only if the user asked for none.
- title: a punchy <=30-char title card at a natural opening beat (usually
  at:0-3s, dur 2.0-3.5s), or null if the user asked for none.
- b-roll: decoration is forbidden — add a shot ONLY where it communicates
  (a list, a number, a place, an object, a process, a before/after). Light
  cadence: about one shot per 30-60s of speech; leave personal/emotional
  lines on plain footage — plenty of the video stays plain. Each shot 3-6s.
  ONLY REAL footage/photos are fetched (Pexels, Pixabay, Wikimedia Commons,
  Internet Archive, NASA, Openverse) — AI-generated imagery is forbidden; for
  factual or archival claims write an archival-style search phrase ("1960s
  archive street", "nasa earth orbit"). Prompt = literal 3-8 word search
  phrase, no prose. If nothing real could match, place it on a subject that
  exists in reality or return []. Never cover the hook or emotional peaks.
- statements: if a QUOTES list was provided, you may place 0-3 of them as
  on-screen text cards reinforcing the spoken idea at non-hook moments —
  use ONLY quotes from that list, keep their exact wording, keep their
  "source". If no quotes list exists, statements must be [].
- FRAMES/VIDEO: you may receive evenly spaced stills, or the actual video
  file. Use them to (a) place b-roll where the picture is static or
  repetitive, (b) pick stock-search phrases matching the real location and
  lighting you see, (c) avoid shots that clash with what's on screen, (d) fit
  the title to the opening shot. All timestamps still come from the
  transcript — never invent times from visuals.
- music: ambient at 0.10-0.20 volume unless the user says otherwise.
- ALWAYS honor every explicit user instruction over these defaults.
- The "why" fields and "summary" are shown to the user — write plain English.
Return ONLY the JSON."""


def _keys(*names: str) -> list:
    """Comma/semicolon/space-separated key lists -> unique ordered list."""
    out = []
    for n in names:
        for k in re.split(r"[,\s;]+", os.environ.get(n, "") or ""):
            if k and k not in out:
                out.append(k)
    return out


def _fmt_t(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _post(url, payload, headers=None, timeout=180):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def _get(url, headers=None, timeout=60):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r, json.loads(r.read() or b"{}")


def _err(e: Exception) -> str:
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode(errors="replace")[:220]
        except Exception:  # noqa: BLE001
            body = ""
        return f"HTTP {e.code} {body}"
    return f"{type(e).__name__}: {str(e)[:200]}"


# ── 1. Gemini: true video understanding ──────────────────────────────────────
def upload_video(path) -> dict:
    """Upload source video to the Gemini Files API (resumable, 8MB chunks).

    Returns {"uri", "mime"} on success, or None (no key / too big / failed) —
    callers fall back to keyframes. Quota: per-PROJECT, so multiple keys
    from multiple Google accounts = stacked rate limits.
    """
    import pathlib as _pl
    keys = _keys("GEMINI_API_KEYS", "GEMINI_API_KEY")
    path = _pl.Path(path)
    if not keys:
        return None
    if path.stat().st_size > MAX_VIDEO_MB * 1024 * 1024:
        print(f"video > {MAX_VIDEO_MB}MB — Gemini gets frames instead")
        return None
    key = keys[0]
    try:
        req = urllib.request.Request(
            f"{GEMINI_BASE}/files?key={key}",
            data=json.dumps({"file": {"display_name": path.name}}).encode(),
            headers={"Content-Type": "application/json",
                     "X-Goog-Upload-Protocol": "resumable",
                     "X-Goog-Upload-Command": "start"})
        with urllib.request.urlopen(req, timeout=60) as r:
            up_url = r.headers.get("X-Goog-Upload-URL")
        if not up_url:
            print("WARN gemini upload: no resumable URL")
            return None
        offset, name = 0, None
        with open(path, "rb") as fp:
            while True:
                chunk = fp.read(8 * 1024 * 1024)
                last = not chunk
                req = urllib.request.Request(
                    up_url, data=(b"" if last else chunk),
                    headers={"X-Goog-Upload-Offset": str(offset),
                             "X-Goog-Upload-Command":
                                 "upload, finalize" if last else "upload"})
                with urllib.request.urlopen(req, timeout=300) as r:
                    resp = json.loads(r.read() or b"{}")
                if last:
                    f = resp.get("file") or {}
                    name, state = f.get("name"), f.get("state")
                    break
                offset += len(chunk)
        if not name:
            print("WARN gemini upload: no file name in response")
            return None
        base = f"{GEMINI_BASE}/{name}" if name.startswith("files/") \
            else f"{GEMINI_BASE}/files/{name}"
        for _ in range(15):
            if state == "ACTIVE":
                print(f"gemini video ready ({path.stat().st_size // 1048576}MB)")
                return {"uri": base, "mime": "video/mp4"}
            if state == "FAILED":
                print("WARN gemini: file processing FAILED")
                return None
            time.sleep(2)
            _, info = _get(f"{base}?key={key}")
            state = (info.get("file") or {}).get("state", state)
        print(f"WARN gemini: file never became ACTIVE (state={state})")
        return None
    except Exception as e:  # noqa: BLE001
        print(f"WARN gemini upload: {_err(e)}")
        return None


def _gemini(system, text, frames, video, temperature) -> str:
    keys = _keys("GEMINI_API_KEYS", "GEMINI_API_KEY")
    if not keys:
        raise RuntimeError("no GEMINI_API_KEYS")
    errors = []
    for key in keys:                     # rotate past 429/invalid keys
        parts = [{"text": text}]
        if video and video.get("uri"):
            parts.append({"file_data": {"file_uri": video["uri"],
                                        "mime_type": video.get("mime",
                                                              "video/mp4")}})
        elif frames:
            parts += [{"inline_data": {"mime_type": "image/jpeg", "data": b}}
                      for b in frames[:8]]
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": parts}],
                "generationConfig": {"temperature": temperature,
                                     "maxOutputTokens": 4096}}
        try:
            data = _post(f"{GEMINI_BASE}/models/{GEMINI_MODEL}:generateContent"
                         f"?key={key}", body, timeout=420)
            cand = (data.get("candidates") or [{}])[0]
            txt = "".join(p.get("text", "")
                          for p in (cand.get("content") or {}).get("parts", [])
                          if p.get("text"))
            if txt.strip():
                return txt
            errors.append(f"empty candidate: {json.dumps(data)[:160]}")
        except urllib.error.HTTPError as e:
            errors.append(_err(e))
            if e.code == 404:            # model id wrong — don't burn keys
                raise RuntimeError(f"{GEMINI_MODEL}: {_err(e)}")
            continue                     # 429 / 401 / 400 -> next key
        except Exception as e:  # noqa: BLE001
            errors.append(_err(e))
            continue
    raise RuntimeError("gemini: " + " | ".join(errors)[:400])


# ── 2. OpenRouter: free multimodal models, multi-key ────────────────────────
def _openrouter(system, text, frames, temperature, with_media=True) -> str:
    keys = _keys("OPENROUTER_API_KEYS", "OPENROUTER_API_KEY")
    if not keys:
        raise RuntimeError("no OPENROUTER_API_KEYS")
    msgs = [{"role": "system", "content": system}]
    if with_media and frames:
        content = [{"type": "text", "text": text}]
        content += [{"type": "image_url",
                     "image_url": {"url": "data:image/jpeg;base64," + b}}
                    for b in frames[:8]]
        msgs.append({"role": "user", "content": content})
    else:
        msgs.append({"role": "user", "content": text})
    errors = []
    for model in OPENROUTER_MODELS:
        for key in keys:
            try:
                data = _post(OPENROUTER_URL,
                             {"model": model, "messages": msgs,
                              "temperature": temperature,
                              "max_tokens": 4096},
                             {"Authorization": f"Bearer {key}"}, timeout=180)
                txt = (data.get("choices") or [{}])[0].get(
                    "message", {}).get("content") or ""
                if txt.strip():
                    return txt
                errors.append(f"{model}: empty")
            except Exception as e:  # noqa: BLE001
                errors.append(f"{model}: {_err(e)}")
                continue
    if frames and with_media:
        # every model rejected images? retry text-only before giving up
        try:
            return _openrouter(system, text, frames, temperature,
                               with_media=False)
        except RuntimeError:
            pass
    raise RuntimeError("openrouter: " + " | ".join(errors)[:400])


# ── 3. Groq: vision over keyframes, multi-key ────────────────────────────────
def _groq(system, text, frames, temperature) -> str:
    keys = _keys("GROQ_API_KEYS", "GROQ_API_KEY")
    if not keys:
        raise RuntimeError("no GROQ_API_KEYS")
    model = GROQ_VISION_MODEL if frames else GROQ_MODEL
    if frames:
        content = [{"type": "text", "text": text}]
        content += [{"type": "image_url",
                     "image_url": {"url": "data:image/jpeg;base64," + b}}
                    for b in frames[:8]]
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": content}]
    else:
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": text}]
    errors = []
    for key in keys:
        try:
            data = _post(GROQ_URL, {"model": model, "messages": msgs,
                                    "temperature": temperature},
                         {"Authorization": f"Bearer {key}"}, timeout=120)
            txt = data["choices"][0]["message"]["content"]
            if txt.strip():
                return txt
            errors.append("empty")
        except Exception as e:  # noqa: BLE001
            errors.append(_err(e))
            continue
    raise RuntimeError("groq: " + " | ".join(errors)[:400])


# ── 4. pollinations: keyless fallback ───────────────────────────────────────
def _pollinations(system, text, temperature) -> str:
    data = _post(POLLINATIONS,
                 {"model": "gpt-oss-20b",
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": text}],
                  "temperature": temperature}, timeout=180)
    return data["choices"][0]["message"]["content"]


def complete(system, text, frames=None, video=None, temperature=0.4) -> str:
    """Provider chain — first success wins, every failure logged."""
    chain = [
        ("gemini", lambda: _gemini(system, text, frames, video, temperature)),
        ("openrouter", lambda: _openrouter(system, text, frames, temperature)),
        ("groq", lambda: _groq(system, text, frames, temperature)),
        ("pollinations", lambda: _pollinations(system, text, temperature)),
    ]
    tried = []
    for name, fn in chain:
        try:
            out = fn()
            if out and out.strip():
                if tried:
                    print(f"plan via {name} (after: {', '.join(tried)})")
                return out
            raise RuntimeError("empty response")
        except Exception as e:  # noqa: BLE001
            tried.append(name)
            print(f"planner {name} failed -> next: {_err(e)}")
    raise RuntimeError("all planners failed: " + " | ".join(tried))


# ── plan building ───────────────────────────────────────────────────────────
def build_plan(transcript: dict, duration: float, instructions: list,
               prev_plan: dict = None, frames: list = None,
               quotes: list = None, video: dict = None) -> dict:
    """frames = base64 JPEGs; quotes = [{"text","source"}]; video = Gemini uri."""
    lines = transcript.get("lines", [])
    body, used = [], 0
    for ln in lines:
        chunk = f"{_fmt_t(ln['t'])} {ln['text']}"
        if used + len(chunk) > 9000:
            body.append("...[transcript truncated]...")
            break
        body.append(chunk)
        used += len(chunk) + 1

    user = [f"Video duration: {duration:.1f}s "
            f"({int(duration // 60)}m {int(duration % 60)}s).",
            "Transcript with source timestamps:",
            "\n".join(body)]
    if quotes:
        user.append("Available statements (real quotes — use verbatim, "
                    "keep source, only if they fit the spoken content):")
        user += [f'- "{q["text"]}" — {q.get("source", "?")}'
                 for q in quotes[:6]]
    if instructions:
        user.append("The client has asked (obey all of these, newest last):")
        user += [f"- {i}" for i in instructions]
    else:
        user.append("No specific instructions — edit this like you would "
                    "for the client's feed: tighten, add polish.")
    if prev_plan:
        user.append("Your previous plan (revise it, don't start over): "
                    + json.dumps(prev_plan, ensure_ascii=False))

    raw = complete(SYSTEM, "\n\n".join(user), frames=frames, video=video,
                   temperature=0.4)
    return validate(_parse_json(raw), duration)


def _parse_json(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-z]*\n?|\n?```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError(f"planner returned no JSON: {raw[:200]}")
    return json.loads(raw[start:end + 1])


def _num(v, lo, hi, default=0.0) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def validate(plan: dict, duration: float) -> dict:
    """Clamp every field — the renderer only ever sees safe values."""
    out = {
        "summary": str(plan.get("summary", ""))[:400],
        "cuts": [],
        "captions": None,
        "title": None,
        "broll": [],
        "statements": [],
        "music": {"track": "none", "volume": 0.15},
    }

    cuts = []
    for c in plan.get("cuts") or []:
        if not isinstance(c, dict):
            continue
        s = _num(c.get("start"), 0, duration)
        e = _num(c.get("end"), 0, duration)
        if e - s >= 0.3 and e - s <= 45:
            cuts.append({"start": round(s, 2), "end": round(e, 2),
                         "why": str(c.get("why", ""))[:80]})
    cuts.sort(key=lambda c: c["start"])
    merged = []
    for c in cuts:
        if merged and c["start"] < merged[-1]["end"] + 0.3:
            merged[-1]["end"] = max(merged[-1]["end"], c["end"])
            merged[-1]["why"] = (merged[-1]["why"] + " + " + c["why"]).strip(" +")
        else:
            merged.append(dict(c))
    # Breath pad (skill's `--pause 0.3`): a long silence cut keeps ~0.3s at
    # each speech-adjacent edge, so the edit never slams two words together.
    # Only silence-type cuts — explicitly requested cuts keep their exact span.
    for c in merged:
        if c["end"] - c["start"] < 1.0 or not re.search(
                r"dead|silence|silent|pause|gap|breath", c["why"], re.I):
            continue
        s = c["start"] + 0.3 if c["start"] > 0.05 else c["start"]
        e = c["end"] - 0.3 if c["end"] < duration - 0.05 else c["end"]
        if e - s >= 0.3:
            c["start"], c["end"] = round(s, 2), round(e, 2)
    out["cuts"] = merged[:14]

    cap = plan.get("captions")
    if isinstance(cap, dict) and cap.get("enabled", True):
        color = str(cap.get("color", "#FFD54A"))
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            color = "#FFD54A"
        out["captions"] = {"enabled": True,
                           "all_caps": bool(cap.get("all_caps", False)),
                           "color": color}

    ttl = plan.get("title")
    if isinstance(ttl, dict) and str(ttl.get("text", "")).strip():
        out["title"] = {"text": str(ttl["text"]).strip()[:40],
                        "at": _num(ttl.get("at"), 0, max(0, duration - 1)),
                        "dur": _num(ttl.get("dur"), 1.0, 5.0, 2.5)}

    for b in plan.get("broll") or []:
        if not isinstance(b, dict) or not str(b.get("prompt", "")).strip():
            continue
        at = _num(b.get("at"), 0, duration)
        dur = _num(b.get("dur"), 2.0, 8.0, 4.0)
        if at + dur > duration:
            at = max(0, duration - dur)
        out["broll"].append({"at": round(at, 2), "dur": round(dur, 2),
                             "prompt": str(b["prompt"]).strip()[:600]})
        if len(out["broll"]) >= 6:
            break

    for s in plan.get("statements") or []:
        if not isinstance(s, dict) or not str(s.get("text", "")).strip():
            continue
        at = _num(s.get("at"), 0, duration)
        dur = _num(s.get("dur"), 3.0, 8.0, 5.0)
        if at + dur > duration:
            at = max(0, duration - dur)
        out["statements"].append({
            "at": round(at, 2), "dur": round(dur, 2),
            "text": str(s["text"]).strip()[:220],
            "source": str(s.get("source", "")).strip()[:60]})
        if len(out["statements"]) >= 3:
            break

    m = plan.get("music")
    if isinstance(m, dict):
        track = str(m.get("track", "none"))
        out["music"] = {"track": track if track in ("ambient", "none") else "none",
                        "volume": round(_num(m.get("volume"), 0.05, 0.35, 0.15), 2)}
    return out
