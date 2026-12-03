#!/usr/bin/env python3
"""captions.py — ASS captions + title card on the OUTPUT timeline.

Chunked 2-4-word captions (Shorts style) with the plan's colour/caps, plus
an optional big title card. Built for ffmpeg's subtitles filter — the same
approach the daily-horror pipeline has burned into hundreds of frames.
"""

from timeline import removed_before  # noqa: E402  (scripts/ is on sys.path)


def _fmt(t: float) -> str:
    if t < 0:
        t = 0.0
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _hex_to_ass(hex_color: str) -> str:
    """#RRGGBB -> &H00BBGGRR (ASS is little-endian BGR with alpha 00)."""
    r, g, b = hex_color[1:3], hex_color[3:5], hex_color[5:7]
    return f"&H00{b.upper()}{g.upper()}{r.upper()}"


def _chunk(words, max_words=4, max_chars=20):
    chunks, cur = [], []
    for w in words:
        if cur:
            gap = w["s"] - cur[-1]["e"]
            text_len = sum(len(c["w"]) for c in cur) + len(w["w"]) + 1
            if len(cur) >= max_words or text_len > max_chars or gap > 0.4:
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def build_ass(words_out: list, captions: dict, title: dict,
              width: int, height: int, duration: float,
              statements: list = None) -> str:
    """words_out: source words already mapped to output time (or raw if no cuts).

    title/statements must already be on the OUTPUT timeline (renderv maps them).
    """
    base = round(min(width, height) * 0.072)
    outline = max(3, round(base / 11))
    margin_v = round(height * 0.24)
    cap_color = _hex_to_ass((captions or {}).get("color", "#FFD54A"))
    title_size = round(min(width, height) * 0.105)

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,DejaVu Sans,{base},&H00FFFFFF,{cap_color},&H00000000,&H7F000000,-1,0,0,0,100,100,0,0,1,{outline},2,2,{margin_v},1
Style: CapHL,DejaVu Sans,{base},{cap_color},{cap_color},&H00000000,&H7F000000,-1,0,0,0,100,100,0,0,1,{outline},2,2,{margin_v},1
Style: Title,DejaVu Sans,{title_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H7F000000,-1,0,0,0,100,100,2,0,1,{max(4, title_size // 10)},4,8,{round(height * 0.06)},1
Style: Statement,DejaVu Sans,{round(title_size * 0.72)},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,1,0,1,{max(4, title_size // 14)},6,8,{round(height * 0.16)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []

    if title and str(title.get("text", "")).strip():
        t_s = title["at"]
        t_e = min(duration, t_s + title.get("dur", 2.5))
        text = str(title["text"]).strip().upper()
        events.append(f"Dialogue: 1,{_fmt(t_s)},{_fmt(t_e)},Title,,0,0,0,,{text}")

    for st in statements or []:
        text = str(st.get("text", "")).strip()
        if not text:
            continue
        s_s = float(st["at"])
        s_e = min(duration, s_s + st.get("dur", 5.0))
        if s_e - s_s < 0.5:
            continue
        src = str(st.get("source", "")).strip()
        if src:
            small = max(18, round(title_size * 0.42))
            normal = round(title_size * 0.72)
            body = (text +
                    f"{{\\fs{small}\\i1}}\\N— {src}"
                    f"{{\\i0\\fs{normal}}}")
        else:
            body = text
        body = "{\\fad(250,250)}" + body
        events.append(f"Dialogue: 3,{_fmt(s_s)},{_fmt(s_e)},Statement,,0,0,0,,{body}")

    if captions and captions.get("enabled") and words_out:
        chunks = _chunk(words_out)
        for i, ch in enumerate(chunks):
            start = ch[0]["s"]
            end = ch[-1]["e"] + 0.12
            text = " ".join(w["w"] for w in ch).strip()
            if captions.get("all_caps"):
                text = text.upper()
            if not text:
                continue
            style = "CapHL" if i % 2 else "Cap"
            events.append(f"Dialogue: 2,{_fmt(start)},{_fmt(end)},{style},,0,0,0,,{text}")

    return header + "\n".join(events) + "\n"


def words_to_output(words: list, cuts: list) -> list:
    """Map source words to output time, dropping anything inside a cut."""
    out = []
    for w in words:
        s, e = w["s"], w["e"]
        if any(c["start"] < e and s < c["end"] for c in cuts):
            continue
        shift = removed_before(s, cuts)
        out.append({"w": w["w"], "s": round(s - shift, 2),
                    "e": round(e - shift, 2)})
    return out
