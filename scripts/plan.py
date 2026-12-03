#!/usr/bin/env python3
"""plan.py — the AI editor: transcript + your instructions -> a JSON edit plan.

Free LLM (text.pollinations.ai, gpt-oss-20B) — same service the daily-horror
pipeline uses. Every message you send in the chat is appended to the
instruction history and the plan is regenerated, so the conversation IS the
"editor tab".

Plan schema (all times in SOURCE seconds):
{
  "summary":  "one line a human can read",
  "cuts":     [{"start": 4.2, "end": 7.9, "why": "dead air"}],
  "captions": {"enabled": true, "all_caps": false, "color": "#FFD54A"} | null,
  "title":    {"text": "...", "at": 0.0, "dur": 2.5} | null,
  "broll":    [{"at": 30.0, "dur": 4.0, "prompt": "..."}],
  "music":    {"track": "ambient"|"none", "volume": 0.15}
}
validate() clamps everything to safe bounds — the renderer never sees junk.
"""

import json
import os
import re
import urllib.request

API = "https://text.pollinations.ai/openai"
# Optional upgrade: Groq free tier (no card) — ~30 req/min vs the anonymous
# pollinations endpoint's burst throttling. Set GROQ_API_KEY as a repo secret;
# without it everything still works on pollinations.
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")

SYSTEM = """You are a professional short-form video editor working from a transcript.
You produce an EDIT PLAN as ONE minified JSON object, nothing else.

Schema (all times are SOURCE seconds, floats):
{"summary":"<one line>","cuts":[{"start":0.0,"end":0.0,"why":"<short reason>"}],
 "captions":{"enabled":true,"all_caps":false,"color":"#FFD54A"} or null,
 "title":{"text":"<=30 chars","at":0.0,"dur":2.5} or null,
 "broll":[{"at":0.0,"dur":4.0,"prompt":"photoreal vertical b-roll shot"}],
 "music":{"track":"ambient" or "none","volume":0.15}}

EDITING RULES:
- cuts: remove ONLY dead air >0.7s, stumbles, false starts ("I, I, I went"),
  throat-clearing, and obvious repetition. NEVER cut story content. Cuts must
  not overlap, must be inside [0, duration], each 0.3-45s, max 14 total. The
  remaining material must still flow as one continuous piece.
- captions: default ON for speech videos: {"enabled":true,"all_caps":false,
  "color":"#FFD54A"}. Use null only if the user asked for none.
- title: a punchy <=30-char title card at a natural opening beat (usually
  at:0-3s, dur 2.0-3.5s), or null if the user asked for none.
- b-roll: 0-6 shots placed where the visuals add something (description-heavy
  passages, lists, places, objects) — each 3-6s, prompt = a photorealistic
  shot that illustrates THAT part of the speech, vertical-friendly composition,
  named light source, no text, no people's faces close-up. Do not cover the
  hook or emotional peaks. Leave broll empty [] if the video is fast/talking.
- music: ambient at 0.10-0.20 volume unless the user says otherwise.
- ALWAYS honor every explicit user instruction over these defaults.
- The "why" fields and "summary" are shown to the user — write plain English.
Return ONLY the JSON."""


def _fmt_t(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def _chat(messages, temperature=0.4) -> str:
    """One chat completion: Groq free tier if a key exists, else pollinations."""
    key = os.environ.get("GROQ_API_KEY", "")
    if key:
        body = json.dumps({"model": GROQ_MODEL, "messages": messages,
                           "temperature": temperature}).encode()
        req = urllib.request.Request(
            GROQ_URL, data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": f"Bearer {key}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())["choices"][0]["message"]["content"]
    body = json.dumps({"model": "gpt-oss-20b", "messages": messages,
                       "temperature": temperature}).encode()
    req = urllib.request.Request(API, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]


def build_plan(transcript: dict, duration: float, instructions: list,
               prev_plan: dict = None) -> dict:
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
    if instructions:
        user.append("The client has asked (obey all of these, newest last):")
        user += [f"- {i}" for i in instructions]
    else:
        user.append("No specific instructions — edit this like you would "
                    "for the client's feed: tighten, add polish.")
    if prev_plan:
        user.append("Your previous plan (revise it, don't start over): "
                    + json.dumps(prev_plan, ensure_ascii=False))

    raw = _chat([
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "\n\n".join(user)},
    ], temperature=0.4)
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

    m = plan.get("music")
    if isinstance(m, dict):
        track = str(m.get("track", "none"))
        out["music"] = {"track": track if track in ("ambient", "none") else "none",
                        "volume": round(_num(m.get("volume"), 0.05, 0.35, 0.15), 2)}
    return out
