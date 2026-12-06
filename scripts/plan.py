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
  "captions":   {"enabled": true, "all_caps": false, "color": "#FFD54A",
                 "karaoke": true} | null,
  "title":      {"text": "...", "at": 0.0, "dur": 2.5} | null,
  "broll":      [{"at": 30.0, "dur": 4.0, "prompt": "..."}],
  "statements": [{"at": 40.0, "dur": 5.0, "text": "...", "source": "Name"}],
  "music":      {"track": "ambient"|"none", "volume": 0.15}
}
validate() clamps everything — the renderer never sees junk.
"""

import ast
import base64
import json
import os
import pathlib
import re
import subprocess
import time
import timeline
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
# (Cloudflare 1010s urllib's default UA — _post always sends a browser UA)
GROQ_MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")
GROQ_VISION_MODEL = os.environ.get("GROQ_VISION_MODEL", "qwen/qwen3.8-27b")
# GitHub Models (models.github.ai) — free inference on the Actions PAT: the
# "free tokens" everyone quotes. Text+vision, rate-limited per account.
GH_MODELS_URL = "https://models.github.ai/inference/chat/completions"
# Cloudflare Workers AI — free 10,000 neurons/day reserve (6th ring member).
# CLOUDFLARE_AI_KEYS = "account_id:api_token" (comma-separate to stack).
CF_URL = "https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{model}"
CF_KEYS = [k.strip() for k in
           os.environ.get("CLOUDFLARE_AI_KEYS", "").split(",") if k.strip()]
CF_TEXT_MODELS = [m for m in re.split(r"[,\s]+", os.environ.get(
    "CF_MODELS",
    "@cf/meta/llama-3.3-70b-instruct-fp8-fast,"
    "@cf/openai/gpt-oss-120b,"
    "@cf/meta/llama-3.1-8b-instruct")) if m]
# Verified working vision model on Workers AI (no license click needed —
# llama-3.2-vision requires accepting Meta's license, this doesn't).
CF_VISION_MODEL = os.environ.get("CF_VISION_MODEL",
                                 "@cf/mistralai/mistral-small-3.1-24b-instruct")
GH_MODELS_TOKEN = os.environ.get("GH_MODELS_TOKEN",
                                 os.environ.get("GITHUB_TOKEN", ""))
GH_MODELS_MODEL = os.environ.get("GH_MODELS_MODEL", "openai/gpt-4o-mini")
MAX_VIDEO_MB = 300          # Gemini upload cap (bigger -> frames instead)
BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")

SYSTEM = """You are a professional short-form video editor working from a transcript.
You produce an EDIT PLAN as ONE minified JSON object, nothing else.

Schema (all times are SOURCE seconds, floats):
{"summary":"<one line>","cuts":[{"start":0.0,"end":0.0,"why":"<short reason>"}],
 "captions":{"enabled":true,"all_caps":false,"color":"#FFD54A","words":0,
             "karaoke":true,
             "font":"GoogleFontFamily"} or null,
 "title":{"text":"<=30 chars","at":0.0,"dur":2.5} or null,
 "broll":[{"at":0.0,"dur":6.0,"prompt":"3-8 word REAL search phrase",
           "type":"footage" or "page","url":"https://..."}],
 "statements":[{"at":0.0,"dur":5.0,"text":"<=24 words","source":"name",
                "highlight":"2-5 words","url":"verbatim"}],
 "music":{"track":"ambient" or "none","volume":0.15},
 "format":"source" or "9:16" or "16:9",
 "ramps":[{"start":0.0,"end":0.0,"rate":1.5}] or [],
 "zooms":[{"at":0.0,"dur":2.0,"amount":1.15}] or [],
 "freezes":[{"at":0.0,"dur":1.5}] or [],
 "bw":[{"at":0.0,"dur":3.0}] or [],
 "callouts":[{"at":0.0,"dur":2.5,"text":"<=14 chars","sub":"<=18 chars"}] or [],
 "transition":"none" or "fade" or "wipe" or "flash",
 "sfx":false,
 "grain":false,"vignette":false,"progress":false}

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
  not overlap, must be inside [0, duration], each 0.3-45s, max 14 total.
  CUT SAFETY: every cut must fall entirely inside a silence you can SEE in
  the timestamped transcript (the gap between line times), or remove a
  clearly duplicated take/filler that the transcript shows twice. If a cut's
  span covers words the transcript shows as unique content, IT IS INVALID —
  shrink it to the silent gap or drop it. The pipeline re-checks every cut
  against the transcript and silently drops any cut that swallows real
  speech, so proposing one wastes a round trip.
  The remaining material must still flow as one continuous piece.
- captions: default ON for speech videos: {"enabled":true,"all_caps":false,
  "color":"#FFD54A","karaoke":true}. Use null only if the user asked for
  none. "karaoke" sweeps each word with the accent color as it's spoken —
  keep it true for punchy/energetic pieces, false for calm documentary
  narration. "words" is
  words-per-caption pacing: 3, 4, 5, 6, 7 or 0 = your recommended choice
  for this footage (default 0 unless the user said otherwise). "font" is a
  Google Fonts family name (e.g. "Anton", "Bebas Neue", "Montserrat") when
  the user names one — otherwise omit it.
- sfx: "sfx":true adds real WHOOSHES at cut seams and soft HITS on
  callout/quote pop-ins (public-domain sound effects, mixed low under the
  voice). Default true for high-energy topics (sports, tech hype, listicles,
  dramatic reveals); false for calm/serious/sad material or when the user
  says "no sound effects".
- title: DEFAULT null — do NOT add a title card unless the user explicitly
  asked for one. When they do: <=30 chars at a natural opening beat
  (at:0-3s, dur 2.0-3.5s).
- b-roll: the shot must be a LITERAL visualization of the words spoken at
  that timestamp — narration says "car" -> show cars; names a place,
  person, object or process -> show exactly that. Search phrases must reuse
  the spoken nouns. Unrelated stock filler is forbidden.
  When a shot is about a FACT, a claim, a statistic, history or an
  institution, prefer a PAGE SHOT: set "type":"page" and "url" to a public
  page that proves it (en.wikipedia.org/wiki/..., nasa.gov, fbi.gov,
  cdc.gov, nist.gov, reputable encyclopedias). The pipeline screenshots
  the real page, crops it to frame and plays it with the speaker shrunk
  into a rounded corner box. Only URLs you are confident exist — when
  unsure use "type":"footage" (the default).
  Footage/photos: only REAL sources (Pexels, Pixabay, Wikimedia Commons,
  Internet Archive, NASA, Openverse) — AI imagery is forbidden; for
  archival claims write an archival-style phrase ("1960s archive street").
  NEWS & DOCUMENTARY beats (history, scandal, "the media reported",
  court/politics events): ask for the era's real material in the prompt —
  "1960s newsreel crowd", "vintage newspaper headline press", "news studio
  anchor desk", "1950s press conference" — the fetcher prefers genuine
  PUBLIC-DOMAIN Universal Newsreels/Prelinger footage for such phrases,
  newspaper/press-photo scans from Commons for headline beats, and
  broadcast-studio stock for "the channel reported" lines.
  Prompt = literal 3-8 word search phrase made of spoken nouns. Light
  cadence: keep the motion GOING — roughly ONE shot every 8-15 seconds so
  most of the video has fresh imagery (denser for short pieces: a 60-90s
  video wants 5-8 shots; longer pieces one per 15-25s), spaced at least
  6s apart; leave personal/emotional lines plain; each
  shot 5-9s (6 typical) — shots must feel like they LAST, never 2-3s blips;
  never cover the hook (first 4s) or emotional peaks. If nothing real can
  match, drop the shot — a
  smaller broll list beats filler.
- statements: if a QUOTES list was provided, place 1-3 of them as on-screen
  cards reinforcing the spoken idea at non-hook moments (only if the quotes
  fit; else []). Keep wording EXACT, keep "source", and when the quote has a
  "url" pass it through VERBATIM (the renderer screenshots that exact page
  and zooms to the quote). Also add
  "highlight":"<2-5 exact words from the quote>" — the key phrase that
  should pop in accent color on the card. NEVER invent a statement that is
  not in the provided QUOTES list, never paraphrase the transcript into a
  quote, and never write placeholder attributions like "Speaker", "Unknown"
  or "Anonymous" — if no provided quote fits, return [].
- format: DEFAULT "source" (match input dimensions). Only choose "9:16"
  (vertical, blurred padding) or "16:9" (landscape) when the user explicitly
  asks for that shape.
- FRAMES/VIDEO: you may receive evenly spaced stills, or the actual video
  file. Use them to (a) place b-roll where the picture is static or
  repetitive, (b) pick stock-search phrases matching the real location and
  lighting you see, (c) avoid shots that clash with what's on screen, (d) fit
  the title to the opening shot. All timestamps still come from the
  transcript — never invent times from visuals.
- music: ambient at 0.10-0.20 volume unless the user says otherwise.
- MOTION & LOOK TOOLS (craft, not confetti — an edit that moves in every
  shot feels cheap; most plans should use only ONE or TWO of these):
  * "ramps": speed up a baggy or repetitive stretch of TALKING — rate
    1.1-1.6 (never above 1.8: speech must stay intelligible), window
    1.5-8s, NEVER the hook, never an emotional beat, max 2 total.
  * "zooms": instant punch-in (amount 1.1-1.22, dur 1-3s) landing exactly
    on an emphasized fact or the punchline — max 3, never mid-list.
  * "freezes": hold the picture 1-2s when a line LANDS (reveal,
    punchline, drop) while the voice keeps going — max 2.
  * "bw": dip the frame to black & white for one solemn/archival line
    (2-5s) — pairs with grain+vignette — max 2.
  * "callouts": BIG NUMBERS ONLY — a real figure or year ("$4.2B",
    "1958", "66%") popped in center-screen for 2-3.5s, optional short
    "sub" line under it ("today"), max 2, never on the hook, never a
    full sentence (that's what captions/cards are for).
  * "transition": DEFAULT "none" — hard cuts are the professional
    default. Use "fade" for a chapter change, "flash" for a shock beat,
    "wipe" for archival->modern shifts. Only when the cut list has
    something to transition between.
  * "grain" + "vignette": true together ONLY for archival/documentary
    mood (newsreel material, history) — false for clean modern content.
  * "progress": thin accent bar at the very bottom — true for videos
    over ~40s only.
- TASTE (professional editing craft — always on):
  * The cold open (first ~4s) stays clean: no B-roll, no cards — the face
    and the first line carry the hook.
  * Captions must never open on pure filler ("okay", "so", "yeah", "um"):
    cut it as an edge filler instead of captioning it.
  * Change the picture on SEMANTIC beats (a new idea, a named thing, a
    number, a comparison), never on a timer; when unsure, hold the shot.
  * Prefer FEWER, LONGER, better-matched shots over many quick ones.
  * One idea per shot/card. Personal or emotional lines get plain footage —
    not everything needs graphics.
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


def _post(url, payload, headers=None, timeout=180, raw=False):
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "User-Agent": BROWSER_UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read() or b"{}"
    if raw:
        return body.decode("utf-8", "replace")     # GitHub Models may be plain
    return json.loads(body)


def _get(url, headers=None, timeout=60):
    req = urllib.request.Request(
        url, headers={"User-Agent": BROWSER_UA, **(headers or {})})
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


# ── 4. GitHub Models: free inference on the Actions PAT ──────────────────────
def _ghmodels(system, text, frames, temperature) -> str:
    """GitHub Models marketplace — free tokens, rate-limited per account.
    Response may be OpenAI JSON or (for some deployments) plain text."""
    if not GH_MODELS_TOKEN:
        raise RuntimeError("no GH_MODELS_TOKEN/GITHUB_TOKEN")
    if frames:
        content = [{"type": "text", "text": text}]
        content += [{"type": "image_url",
                     "image_url": {"url": "data:image/jpeg;base64," + b}}
                    for b in frames[:6]]
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": content}]
    else:
        msgs = [{"role": "system", "content": system},
                {"role": "user", "content": text}]
    raw = _post(GH_MODELS_URL,
                {"model": GH_MODELS_MODEL, "messages": msgs,
                 "temperature": temperature, "max_tokens": 4096},
                {"Authorization": f"Bearer {GH_MODELS_TOKEN}",
                 "X-GitHub-Api-Version": "2025-04-01"},
                timeout=180, raw=True)
    raw = (raw or "").strip()
    try:
        data = json.loads(raw)
        txt = (data.get("choices") or [{}])[0].get(
            "message", {}).get("content") or ""
    except (ValueError, AttributeError, TypeError):
        txt = raw                      # plain-text reply is still a reply
    if not txt.strip():
        raise RuntimeError(f"empty reply: {raw[:160]}")
    return txt


# ── 5. pollinations: keyless fallback ───────────────────────────────────────
def _pollinations(system, text, temperature) -> str:
    data = _post(POLLINATIONS,
                 {"model": "gpt-oss-20b",
                  "messages": [{"role": "system", "content": system},
                               {"role": "user", "content": text}],
                  "temperature": temperature}, timeout=180)
    return data["choices"][0]["message"]["content"]


# ── 6. Cloudflare Workers AI: free 10k neurons/day reserve ──────────────────
def _cf(system, text, frames, temperature) -> str:
    """Workers AI REST: POST /accounts/{acct}/ai/run/{model}.

    The one key in CLOUDFLARE_AI_KEYS is tried with each model in turn;
    vision keyframes go to the vision model when present (frames ride along
    only if a vision model exists — text-only models ignore them)."""
    if not CF_KEYS:
        raise RuntimeError("CLOUDFLARE_AI_KEYS not set")
    models = ([CF_VISION_MODEL] if frames else []) + [
        m for m in CF_TEXT_MODELS if not frames or m != CF_VISION_MODEL]
    last = None
    for key in CF_KEYS:
        acct, sep, tok = key.partition(":")
        if not (sep and acct and tok):
            continue
        for model in models:
            if frames and model == CF_VISION_MODEL:
                content = ([{"type": "text", "text": text}] +
                           [{"type": "image_url",
                             "image_url": {"url": "data:image/jpeg;base64," + b}}
                            for b in frames[:6]])
            else:
                content = text
            try:
                data = _post(CF_URL.format(acct=acct, model=model),
                             {"messages": [
                                 {"role": "system", "content": system},
                                 {"role": "user", "content": content}],
                              "temperature": temperature,
                              "max_tokens": 4096},
                             headers={"Authorization": f"Bearer {tok}"},
                             timeout=180)
                out = (((data or {}).get("result") or {}).get("response")
                       or "")
                if str(out).strip():
                    return str(out)
                last = RuntimeError("empty response")
            except Exception as e:  # noqa: BLE001 — next model/key
                last = e
    raise last or RuntimeError("cloudflare unusable")


def complete(system, text, frames=None, video=None, temperature=0.4,
             vision=False) -> str:
    """Provider chain with SHARED LOAD: every provider with keys is in the
    ring; the starting point rotates per call so no single quota absorbs
    all the work. First success wins, every failure logged, and a provider
    that fails keeps rotating to the next one in this call.
    vision=True drops text-only providers — a blind model must never answer
    a question about pixels (it would hallucinate defects)."""
    chain = [
        ("gemini", lambda: _gemini(system, text, frames, video, temperature)),
        ("openrouter", lambda: _openrouter(system, text, frames, temperature)),
        ("groq", lambda: _groq(system, text, frames, temperature)),
        ("github", lambda: _ghmodels(system, text, frames, temperature)),
        ("cloudflare", lambda: _cf(system, text, frames, temperature)),
        ("pollinations", lambda: _pollinations(system, text, temperature)),
    ]
    if vision:
        chain = [c for c in chain if c[0] != "pollinations"]
    # rotate starting index: 1 call to each in turn -> quotas deplete evenly
    start = complete._rr % len(chain)
    complete._rr += 1
    ring = chain[start:] + chain[:start]
    tried = []
    for name, fn in ring:
        try:
            out = fn()
            if out and out.strip():
                # JUNK GATE: every caller here expects JSON — a member
                # answering a bare 'OK'/'yes' (seen live: an endpoint
                # returning plain-text 200s) is broken, not done. Push on
                # to the next ring member instead of shipping garbage.
                if len(out) < 12 and "{" not in out and "[" not in out:
                    raise RuntimeError(f"junk response {out.strip()[:12]!r}")
                if tried:
                    print(f"plan via {name} (after: {', '.join(tried)})")
                return out
            raise RuntimeError("empty response")
        except Exception as e:  # noqa: BLE001
            tried.append(name)
            print(f"planner {name} failed -> next: {_err(e)}")
    raise RuntimeError("all planners failed: " + " | ".join(tried))


complete._rr = int(time.time()) % 6   # spread load across days too


# ── post-render visual QA ─────────────────────────────────────────────────────
_QA_SYSTEM = (
    "You are a strict video QC inspector for short-form video. You get "
    "frames sampled from a FINISHED render, each labelled with its timestamp "
    "and what MUST be visible there. Report only concrete, visible defects — "
    "never taste, never suggestions. Answer EXACTLY as JSON: "
    '{"issues":["defect", ...]} with at most 4 entries, each under 90 '
    'characters; use {"issues":[]} when everything looks right. Look for: '
    "black or near-black frames where content is expected; a quote/statement "
    "frame that does NOT show a source-page screenshot with visible quoted "
    "text; captions missing, unreadable, cut off at the edges, or overlapping "
    "the bottom-right video box; any burned-in watermark/promo text (URL, "
    "@handle, site name); garbled or doubled text; unrelated or nonsense "
    "imagery for the labelled content.")


def _out_time(t: float, cuts: list) -> float:
    """Source-timeline second -> output-timeline second (cuts removed)."""
    removed = 0.0
    for c in cuts or []:
        if float(c["start"]) >= t:
            continue
        removed += min(t, float(c["end"])) - float(c["start"])
    return max(0.0, t - removed)


def _qa_samples(plan: dict, out_dur: float, limit: int = 6) -> list:
    """(t, role) pairs covering every layer the render composes."""
    cuts = plan.get("cuts") or []
    picks = [(0.5, "opening (hook): plain captions over your video, "
                   "no overlays yet")]
    for st in (plan.get("statements") or [])[:2]:
        t = float(st.get("at", 0)) + min(2.0, float(st.get("dur", 5)) * 0.6)
        picks.append((_out_time(t, cuts),
                      "statement/quote canvas: a REAL source-page screenshot "
                      "fills the frame with the quoted sentence visible and a "
                      "yellow highlighter on it"))
    for b in (plan.get("broll") or [])[:2]:
        t = float(b.get("at", 0)) + float(b.get("dur", 6)) * 0.5
        role = ("page shot: real webpage screenshot filling the frame"
                if b.get("type") == "page" else
                f"B-roll footage (search: {str(b.get('prompt', ''))[:50]})")
        picks.append((_out_time(t, cuts),
                      role + "; your video stays visible in a rounded "
                              "bottom-right box"))
    picks.append((out_dur * 0.5, "middle: burned-in captions legible, "
                                 "clear of the bottom-right box"))
    picks.append((max(0.0, out_dur - 0.7), "final second: ending frame, "
                                           "captions still readable"))
    # map to output time, clamp, dedupe (>=0.4s apart), cap
    out = []
    for t, role in sorted(picks):
        t = min(max(t, 0.3), max(0.3, out_dur - 0.3))
        if out and t - out[-1][0] < 0.4:
            continue
        out.append((round(t, 2), role))
        if len(out) >= limit:
            break
    return out


def qa_frames(path, plan: dict, out_dur: float) -> list:
    """Sample the finished render and return visible defects (may be []).

    Two independent checks: deterministic signalstats luma on every sample
    (catches the frozen-black / broken-overlay class of bug without any
    model), then a VISION-ONLY ring pass that judges composition against
    what the plan promised. Never raises — QA must not fail a good render."""
    issues = []
    try:
        if not out_dur or out_dur < 1:
            return []
        samples = _qa_samples(plan or {}, float(out_dur))
        if not samples:
            return []
        wd = pathlib.Path(path).resolve().parent / "qa"
        wd.mkdir(exist_ok=True)
        for old in wd.glob("*.jpg"):
            old.unlink()
        imgs = []
        for i, (t, role) in enumerate(samples):
            jpg = wd / f"qa{i:02d}.jpg"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}",
                     "-i", str(path), "-frames:v", "1",
                     "-vf", "scale=512:-2", "-q:v", "6", str(jpg)],
                    capture_output=True, text=True, timeout=30, check=True)
            except Exception:                      # noqa: BLE001
                continue
            if not jpg.exists() or not jpg.stat().st_size:
                continue
            # deterministic black-frame check — no model needed
            # (loglevel must stay >= info: metadata=print IS info-level,
            #  and studio-range pure black reads YAVG=16.0)
            try:
                r = subprocess.run(
                    ["ffmpeg", "-ss", f"{t:.2f}",
                     "-i", str(path), "-frames:v", "1",
                     "-vf", "signalstats,metadata=print", "-f", "null", "-"],
                    capture_output=True, text=True, timeout=30)
                m = re.search(r"lavfi\.signalstats\.YAVG=([\d.]+)",
                              r.stdout + r.stderr)
                if m and float(m.group(1)) <= 17.5:
                    issues.append(f"black frame at {t:.1f}s ({role[:40]})")
                    continue
            except Exception:                      # noqa: BLE001
                pass
            imgs.append((t, role, base64.b64encode(jpg.read_bytes()).decode()))
        if not imgs:
            return issues[:4]
        body = [f"Finished render, {float(out_dur):.1f}s. Frames below:"]
        for i, (t, role, _) in enumerate(imgs, 1):
            body.append(f"Frame {i} @ {t:.1f}s — MUST show: {role}")
        body.append("List visible defects only.")
        try:
            raw = complete(_QA_SYSTEM, "\n".join(body),
                           frames=[b for _, _, b in imgs],
                           temperature=0.1, vision=True)
        except Exception as e:                     # noqa: BLE001
            print(f"QA vision unavailable, local checks only: "
                  f"{str(e)[:120]}")
            return issues[:4]
        data = _parse_json(raw)
        got = data.get("issues") if isinstance(data, dict) else None
        if isinstance(got, list):
            for s in got[:4]:
                s = str(s).strip().strip('".,; ')
                if s and len(s) >= 8 and s.lower() not in \
                        [i.lower() for i in issues]:
                    issues.append(s[:110])
        else:
            print(f"QA: unparsed verdict: {raw[:160]!r}")
        return issues[:5]
    except Exception as e:                         # noqa: BLE001
        print(f"QA skipped: {type(e).__name__}: {str(e)[:160]}")
        return issues[:4]


# ── plan building ───────────────────────────────────────────────────────────
def build_plan(transcript: dict, duration: float, instructions: list,
               prev_plan: dict = None, frames: list = None,
               quotes: list = None, video: dict = None,
               words: list = None) -> dict:
    """frames = base64 JPEGs; quotes = [{"text","source"}]; video = Gemini uri;
    words = Whisper word timings (fuels the cut safety net)."""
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
    # a member can return prose/quote-broken JSON — rotate the ring twice
    # more before giving up, instead of crashing the update loop
    for attempt in range(3):
        try:
            parsed = _parse_json(raw)
            break
        except Exception as e:                        # noqa: BLE001
            if attempt == 2:
                tg_err = f"planner JSON failed 3x: {str(e)[:160]}"
                print(tg_err)
                raise RuntimeError(tg_err) from None
            print(f"plan JSON attempt {attempt + 1}: {str(e)[:120]} — "
                  "retrying ring")
            raw = complete(SYSTEM, "\n\n".join(user), frames=frames,
                           video=video, temperature=0.55)
    # "no cuts" style orders must survive validation's auto-silence fallback
    no_cuts = any(re.search(r"\b(no|don'?t|without|never)\s+cuts?\b"
                             r"|\bkeep\s+(all|every|the full)", str(i), re.I)
                  for i in instructions)
    out = validate(parsed, duration, words=words,
                   auto_cuts=not no_cuts)
    out["statements"] = _snap_statements(out["statements"], quotes)
    if quotes and not out["statements"]:
        # STATEMENT AUTO-INJECTION: real sourced quotes exist but the
        # planner (a weak fallback, say) dropped them — place the best 1-2
        # ourselves at non-hook beats rather than showing zero proof cards.
        _inject_statements(out, quotes, duration)
        print(f"statements auto-injected: {len(out['statements'])}")
    return out


def _content_words(t) -> set:
    stop = {"the", "a", "an", "of", "and", "or", "to", "in", "is", "it",
            "that", "this", "with", "for", "on", "as", "are", "was", "be",
            "by", "at", "from", "its", "his", "her", "their", "was", "were"}
    return {w for w in re.findall(r"[a-z0-9']+", str(t).lower())
            if len(w) > 2 and w not in stop}


def _snap_statements(stmts: list, quotes: list) -> list:
    """Drop invented 'statements' and snap real ones to the canonical quote.

    A weak planner once turned a transcript line into a card attributed to
    'Speaker' with no source. Anything that doesn't substantially match a
    provided quote is discarded; matches are REPLACED with the quote
    verbatim (text/source/url) so the canvas always shows a real, sourced
    quote — never a text card built from the narration."""
    if not stmts:
        return stmts
    kept = []
    for s in stmts:
        text = str(s.get("text", "")).strip()
        if not text:
            continue
        if not quotes:
            # no quote pool: only a statement with a real URL may show
            if s.get("url"):
                kept.append(s)
            else:
                print(f"plan: statement dropped (unsourced): {text[:60]!r}")
            continue
        sw = _content_words(text)
        best, score = None, 0.0
        for q in quotes:
            qw = _content_words(q.get("text", ""))
            if not sw or not qw:
                continue
            sc = len(sw & qw) / min(len(sw), len(qw))
            if sc > score:
                best, score = q, sc
        if not best or score < 0.6:
            print(f"plan: statement dropped (not in quote pool): "
                  f"{text[:60]!r}")
            continue
        s2 = dict(s)
        qtext = str(best.get("text", "")).strip()[:220]
        if qtext:
            s2["text"] = qtext
        if best.get("source"):
            s2["source"] = str(best["source"])[:60]
        u = str(best.get("url", "")).strip()
        if re.match(r"^https://(en\.(?:wikipedia|wikiquote)\.org|"
                    r"[^/]*\.(?:gov|mil))/", u):
            s2["url"] = u
        hl = str(s2.get("highlight", "")).strip()
        if hl and hl.lower() not in s2["text"].lower():
            s2["highlight"] = ""
        kept.append(s2)
    return kept[:3]


def _inject_statements(plan: dict, quotes: list, duration: float) -> None:
    """Place 1-2 quotes as cards when the planner returned none."""
    if duration < 25:
        return
    beats = [duration * 0.55, duration * 0.75]
    for q, at in zip(quotes[:2], beats):
        dur = 5.0
        if at + dur > duration:
            at = max(8.0, duration - dur - 2.0)
        # never cover the hook (first 8s) or an existing card
        if at < 8.0 or any(abs(at - s["at"]) < 6 for s in plan["statements"]):
            continue
        plan["statements"].append({
            "at": round(at, 2), "dur": dur,
            "text": str(q.get("text", ""))[:220],
            "source": str(q.get("source", ""))[:60],
            "highlight": str(q.get("highlight", ""))[:80],
            **({"url": str(q["url"])[:220]} if q.get("url") else {})})


def _parse_json(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-z]*\n?|\n?```$", "", raw)
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        raise RuntimeError(f"planner returned no JSON: {raw[:200]}")
    seg = raw[start:end + 1]
    try:
        return json.loads(seg)
    except ValueError:
        pass
    # MODEL-QUOTED JSON: a ring member occasionally returns Python repr
    # (single quotes) — json dies with "Expecting property name enclosed
    # in double quotes: line 1 column 2". Same data, recoverable.
    try:
        obj = ast.literal_eval(seg)
        if isinstance(obj, dict):
            print(f"plan: repaired single-quoted JSON ({seg[:60]!r})")
            return obj
    except Exception:                                  # noqa: BLE001
        pass
    # last resort: swap quote styles where quotes are clearly delimiters
    # (keys and values) — only if nothing better worked
    fixed = re.sub(r"(?<![A-Za-z0-9])'([^'\n]*)'\s*([,:}\]])",
                   lambda m: f'"{m.group(1)}"{m.group(2)}', seg)
    fixed = re.sub(r"(?<=[{,\[])'([^'\n]*)'\s*:", lambda m:
                   f'"{m.group(1)}":', fixed)
    return json.loads(fixed)   # raises the original error if still broken


def _num(v, lo, hi, default=0.0) -> float:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _speech_inside(c: dict, words: list) -> tuple:
    """(spoken_seconds, word_count) overlapping a cut window."""
    s, e = c["start"], c["end"]
    spoke, n = 0.0, 0
    for w in words:
        ws, we = float(w["s"]), float(w["e"])
        ov = min(we, e) - max(ws, s)
        if ov > 0:
            spoke += ov
            n += 1
    return spoke, n


def guard_cuts(cuts: list, words: list, duration: float) -> list:
    """CUT SAFETY NET: a cut may only remove silence or duplicated speech.

    For every cut we measure how much unique speech it would swallow:
      * >60% of the cut is spoken AND it isn't an obvious retake window
        (the transcript shows those words once, not twice) -> DROP it.
      * partially guilty -> shrink the cut inward to the biggest silent
        gap inside it; drop if what remains is < 0.3s.
    Retakes/fillers (why text mentioning them) keep higher trust because
    removing repeated words is exactly the job — but they still can't eat
    more than 60% speech over 3 continuous seconds.
    """
    if not words:
        return cuts
    out = []
    dropped = []
    for c in cuts:
        spoke, nwords = _speech_inside(c, words)
        span = c["end"] - c["start"]
        if span <= 0:
            continue
        retake = re.search(r"retake|redo|repeat|again|duplicate|filler|"
                           r"false start|restart|stumble|um|uh", c.get("why", ""),
                           re.I)
        # speech-heavy cut: trusted only if small, or clearly a retake
        if spoke / span > 0.60:
            if retake and spoke <= 3.0 and nwords <= 14:
                out.append(c)                     # plausible removed take
                continue
            dropped.append(f"{c['start']:.1f}-{c['end']:.1f} "
                           f"({int(spoke / span * 100)}% speech): {c['why']}")
            continue
        # partially speech: shrink to the largest silent gap inside
        if nwords:
            gaps, pos = [], c["start"]
            for w in sorted((w for w in words
                             if float(w["e"]) > c["start"]
                             and float(w["s"]) < c["end"]),
                            key=lambda w: float(w["s"])):
                ws = max(float(w["s"]), c["start"])
                if ws - pos >= 0.3:
                    gaps.append((pos, ws))
                pos = max(pos, float(w["e"]))
            if c["end"] - pos >= 0.3:
                gaps.append((pos, c["end"]))
            if not gaps:
                dropped.append(f"{c['start']:.1f}-{c['end']:.1f} "
                               f"(no silence inside): {c['why']}")
                continue
            a, b = max(gaps, key=lambda g: g[1] - g[0])
            if b - a < 0.3:
                dropped.append(f"{c['start']:.1f}-{c['end']:.1f} "
                               f"(gap too small): {c['why']}")
                continue
            out.append({**c, "start": round(a, 2), "end": round(b, 2),
                        "why": (c["why"] + " ·trimmed").strip()})
            continue
        out.append(c)
    if dropped:
        print("cut safety net dropped/shrunk: " + " | ".join(dropped))
    return out


def _auto_cuts(words: list, duration: float) -> list:
    """Deterministic dead-air cuts from Whisper word timings.

    Weak planners sometimes return zero cuts (or garbage that the safety
    net drops) — then the video keeps every pause AND the opening filler
    ends up captioned. Cut gaps >= 0.9s, keeping ~0.25s breath at each edge
    (the skill's natural pace), never slicing a word."""
    cuts = []
    if not words or len(words) < 8:
        return cuts
    ws = sorted(({"s": float(w["s"]), "e": float(w["e"])} for w in words
                 if "s" in w and "e" in w), key=lambda w: w["s"])
    for a, b in zip(ws, ws[1:]):
        gap = b["s"] - a["e"]
        if gap < 0.9:
            continue
        s = max(0.0, a["e"] + 0.25)
        e = min(duration, b["s"] - 0.25)
        if e - s < 0.35:
            continue
        if cuts and s < cuts[-1]["end"] + 0.3:
            cuts[-1]["end"] = round(e, 2)
        else:
            cuts.append({"start": round(s, 2), "end": round(e, 2),
                         "why": "dead air"})
    return cuts[:14]


def validate(plan: dict, duration: float, words: list = None,
             auto_cuts: bool = True) -> dict:
    """Clamp every field — the renderer only ever sees safe values.

    `words` (Whisper word timings) enables the CUT SAFETY NET: any cut that
    swallows unique spoken words is shrunk to the silent gap inside it, or
    dropped entirely — a planner can no longer delete real speech.
    """
    out = {
        "summary": str(plan.get("summary", ""))[:400],
        "cuts": [],
        "captions": None,
        "title": None,
        "broll": [],
        "statements": [],
        "music": {"track": "none", "volume": 0.15},
        "format": "source",
    }
    # FORMAT: user's standing choice is "source" (their tap of `orig` is the
    # real control). The planner may only change it via the format buttons
    # afterwards — ignore whatever shape the planner guesses here.
    out["format"] = "source"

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
    if words:
        out["cuts"] = guard_cuts(out["cuts"], words, duration)
        if auto_cuts and not out["cuts"]:
            out["cuts"] = guard_cuts(_auto_cuts(words, duration), words,
                                     duration)
            if out["cuts"]:
                print(f"plan: auto silence cuts: {len(out['cuts'])}")

    cap = plan.get("captions")
    if isinstance(cap, dict) and cap.get("enabled", True):
        color = str(cap.get("color", "#FFD54A"))
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
            color = "#FFD54A"
        words_pc = int(_num(cap.get("words"), 0, 7, 0))
        font = str(cap.get("font", "")).strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ]{0,40}", font):
            font = ""
        out["captions"] = {"enabled": True,
                           "all_caps": bool(cap.get("all_caps", False)),
                           "color": color,
                           "words": words_pc,
                           "karaoke": bool(cap.get("karaoke", True)),
                           "font": font}

    # Title cards OFF by default (user decision: they covered the hook and
    # added nothing). Kept in the schema so a future "add a title" request
    # can turn it back on with one line here.
    if plan.get("title"):
        print(f"plan: title card dropped: {plan['title']!r}"[:120])

    for b in plan.get("broll") or []:
        if not isinstance(b, dict):
            continue
        # page shot: only allow confirmed public-encyclopedia/institution URLs
        btype = "footage"
        url = ""
        if str(b.get("type", "")).strip() == "page":
            u = str(b.get("url", "")).strip()
            if re.match(r"^https://(en\.(?:wikipedia|wikiquote)\.org|"
                        r"[^/]*\.(?:gov|mil))/", u) or re.match(
                        r"^https://(www\.)?(nasa|fbi|cdc|nist|nsa|noaa)\.gov/",
                        u):
                btype, url = "page", u
        if btype != "page" and not str(b.get("prompt", "")).strip():
            continue
        at = _num(b.get("at"), 0, duration)
        # longer shots (user: "b-rolls should last longer") — 5-10s, 6 default
        dur = _num(b.get("dur"), 4.0, 10.0, 6.0)
        if dur < 5.0:
            dur = 6.0
        if at + dur > duration:
            at = max(0, duration - dur)
        item = {"at": round(at, 2), "dur": round(dur, 2),
                "prompt": str(b.get("prompt", "")).strip()[:600],
                "type": btype}
        if url:
            item["url"] = url
        out["broll"].append(item)
        if len(out["broll"]) >= 8:
            break

    # PLACEMENT REPAIR: weak planners hand back fractional timestamps or
    # cluster every shot in the first second (seen: 0.09 / 0.58 / 1.06).
    # Sort, hold the hook (first 3s), and space shots so each can breathe.
    out["broll"].sort(key=lambda x: x["at"])
    cursor = 0.0
    for item in out["broll"]:
        hi = max(3.0, duration - item["dur"] - 0.5)
        item["at"] = round(min(max(item["at"], cursor, 3.0), hi), 2)
        cursor = item["at"] + item["dur"] + 3.0

    for s in plan.get("statements") or []:
        if not isinstance(s, dict) or not str(s.get("text", "")).strip():
            continue
        at = _num(s.get("at"), 0, duration)
        dur = _num(s.get("dur"), 3.0, 8.0, 5.0)
        if at + dur > duration:
            at = max(0, duration - dur)
        text = str(s["text"]).strip()[:220]
        hl = str(s.get("highlight", "")).strip()[:80]
        if hl and hl.lower() not in text.lower():
            hl = ""
        rec = {"at": round(at, 2), "dur": round(dur, 2),
               "text": text, "source": str(s.get("source", "")).strip()[:60],
               "highlight": hl}
        # real page URL (allowlisted) -> renderer screenshots + zooms the quote
        u = str(s.get("url", "")).strip()
        if re.match(r"^https://(en\.(?:wikipedia|wikiquote)\.org|"
                    r"[^/]*\.(?:gov|mil))/", u):
            rec["url"] = u
        out["statements"].append(rec)
        if len(out["statements"]) >= 3:
            break

    m = plan.get("music")
    if isinstance(m, dict):
        track = str(m.get("track", "none"))
        out["music"] = {"track": track if track in ("ambient", "none") else "none",
                        "volume": round(_num(m.get("volume"), 0.05, 0.35, 0.15), 2)}

    # ── MOTION TOOLS (Batch 4) — every new field clamped before the renderer
    #    ever sees it: bad planner output degrades to "off", never to a crash
    out["ramps"] = timeline.normalize_ramps(plan.get("ramps"), duration,
                                            out["cuts"])
    zooms = []
    for z in plan.get("zooms") or []:
        if not isinstance(z, dict):
            continue
        at = _num(z.get("at"), 0, duration)
        zd = _num(z.get("dur"), 0.6, 6.0, 2.0)
        amt = round(_num(z.get("amount"), 1.06, 1.30, 1.15), 3)
        if at + zd > duration:
            zd = max(0.6, duration - at)
        if zd < 0.4 or at >= duration:
            continue
        if any(o["at"] < at + zd and at < o["at"] + o["dur"]
               for o in zooms):
            continue
        zooms.append({"at": round(at, 2), "dur": round(zd, 2),
                      "amount": amt})
    out["zooms"] = zooms[:4]

    freezes = []
    for f in plan.get("freezes") or []:
        if not isinstance(f, dict):
            continue
        at = _num(f.get("at"), 0, duration)
        fd = _num(f.get("dur"), 0.5, 4.0, 1.5)
        if at < 1.0 or at > duration - 1.0:
            continue
        if any(abs(at - o["at"]) < fd + 1.0 for o in freezes):
            continue
        freezes.append({"at": round(at, 2), "dur": round(fd, 2)})
    out["freezes"] = freezes[:3]

    bw = []
    for b in plan.get("bw") or []:
        if not isinstance(b, dict):
            continue
        at = _num(b.get("at"), 0, duration)
        bd = _num(b.get("dur"), 0.5, 8.0, 3.0)
        if at + bd > duration:
            bd = max(0.5, duration - at)
        if bd < 0.4:
            continue
        bw.append({"at": round(at, 2), "dur": round(bd, 2)})
    out["bw"] = bw[:4]

    cos = []
    for c in plan.get("callouts") or []:
        if not isinstance(c, dict):
            continue
        txt = str(c.get("text", "")).strip()[:18]
        if not txt:
            continue
        at = _num(c.get("at"), 0, duration)
        cd = _num(c.get("dur"), 0.8, 5.0, 2.5)
        if at + cd > duration:
            cd = max(0.8, duration - at)
        if cd < 0.5:
            continue
        cos.append({"at": round(at, 2), "dur": round(cd, 2), "text": txt,
                    "sub": str(c.get("sub", "")).strip()[:20]})
    out["callouts"] = cos[:3]

    out["transition"] = (str(plan.get("transition") or "none").lower()
                         if str(plan.get("transition") or "none").lower()
                         in ("fade", "wipe", "flash") else "none")
    out["sfx"] = bool(plan.get("sfx"))
    out["grain"] = bool(plan.get("grain"))
    out["vignette"] = bool(plan.get("vignette"))
    out["progress"] = bool(plan.get("progress"))
    return out
