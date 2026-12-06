#!/usr/bin/env python3
"""captions.py — ASS captions + title + statement cards on the OUTPUT timeline.

Design (learned from the ai-video-editor skill + a real bug fix):
  * ASS [V4+ Styles] lines carry 23 comma-separated fields — an earlier
    version wrote only 21, which pushed the big margin into MarginL and
    dropped MarginV entirely (captions stuck in a corner). Everything below
    writes all 23, verified.
  * Captions run word-by-word: the whole chunk is visible, and the word
    currently being spoken lights up in the accent color (one Dialogue per
    word window — deterministic, no karaoke-tag guesswork).
  * Words-per-caption pacing comes from plan.captions.words (0 = AI pick).
  * Statement cards highlight the key phrase in accent color + bold.
  * Placement adapts: vertical (9:16) captions sit above the bottom UI zone,
    horizontal uses a tighter bottom margin.
"""

import pathlib
import re
import urllib.parse
import urllib.request

from timeline import removed_before  # noqa: E402  (scripts/ is on sys.path)

DEFAULT_FONT = "DejaVu Sans"
# Google Fonts serves TTF to clients with no/legacy UA (modern UAs get
# woff2, the IE UA gets EOT — neither works for libass). Verified: no
# User-Agent header -> plain .ttf with format('truetype').


def ensure_font(family: str, fonts_dir) -> str:
    """Download a Google Fonts family as TTF into fonts_dir.

    Returns the family name for the ASS styles, or "" when it can't be
    fetched (caller keeps the default font — a missing font never breaks a
    render). libass picks the file up through the subtitles filter's
    fontsdir option.
    """
    family = (family or "").strip()
    if not family:
        return ""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ]{0,40}", family):
        return ""
    fonts_dir = pathlib.Path(fonts_dir)
    fonts_dir.mkdir(parents=True, exist_ok=True)
    try:
        for weight in ("400", "700", "400"):     # Anton etc. have one weight
            url = ("https://fonts.googleapis.com/css?family=" +
                   urllib.parse.quote(family) + ":" + weight)
            req = urllib.request.Request(url)      # NO User-Agent -> TTF
            try:
                css = urllib.request.urlopen(req, timeout=20).read().decode()
            except Exception:  # noqa: BLE001 — weight unavailable, try next
                continue
            m = re.search(r"url\((https://[^)]+\.ttf)\)", css)
            if not m:
                continue
            data = urllib.request.urlopen(m.group(1), timeout=30).read()
            if len(data) < 2000 or data[:4] not in (b"\x00\x01\x00\x00",
                                                     b"OTTO", b"ttcf", b"true"):
                continue
            (fonts_dir / f"{family.replace(' ', '')}-{weight}.ttf").write_bytes(data)
        if list(fonts_dir.glob("*.ttf")):
            print(f"font installed: {family} -> {fonts_dir}")
            return family
    except Exception as e:  # noqa: BLE001
        print(f"WARN font {family!r}: {type(e).__name__}: {str(e)[:100]}")
    return ""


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


def _safe(text: str) -> str:
    """ASS override tags are braces — never let user text become markup."""
    return str(text).replace("{", "(").replace("}", ")").replace("\n", " ")


def _chunk(words, max_words=4, max_chars=22):
    if max_words is None or max_words < 1:
        max_words = 4
    chunks, cur = [], []
    for w in words:
        if cur:
            gap = w["s"] - cur[-1]["e"]
            text_len = sum(len(c["w"]) for c in cur) + len(w["w"]) + 1
            if len(cur) >= max_words or text_len > max_chars or gap > 0.45:
                chunks.append(cur)
                cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    return chunks


def build_ass(words_out: list, captions: dict, title: dict,
              width: int, height: int, duration: float,
              statements: list = None, callouts: list = None) -> str:
    """words_out: source words already mapped to output time (or raw if no cuts).

    title/statements/callouts must already be on the OUTPUT timeline
    (renderv maps them through the timeline.Mapper).
    callouts = [{"at","dur","text","sub"}] — big-number pop-ins, rendered
    through the ASS pipeline so they inherit the caption font stack (no
    fontconfig dependence, no drawtext surprises).
    """
    vertical = height >= width * 1.2
    base = round(min(width, height) * (0.078 if vertical else 0.070))
    outline = max(3, round(base / 11))
    margin_h = round(width * 0.04)
    # vertical: keep captions clear of the Shorts UI (bottom ~12%) + profile pic
    margin_v = round(height * (0.155 if vertical else 0.11))
    cap_color = _hex_to_ass((captions or {}).get("color", "#FFD54A"))
    WHITE = "&H00FFFFFF"
    # KARAOKE: one event per chunk with \\kf sweep tags — each word starts in
    # SecondaryColour (white) and FILL-SWEEPS to PrimaryColour (accent) as
    # it's spoken (libass \\kf semantics proven: secondary -> primary
    # progressive fill over the tag's duration, sequential per syllable).
    # Non-karaoke keeps Primary=white with explicit per-word \\c overrides.
    karaoke = bool((captions or {}).get("karaoke"))
    title_size = round(min(width, height) * 0.105)
    stmt_size = round(min(width, height) * 0.072)
    callout_size = round(min(width, height) * 0.145)
    # custom font only if renderv already downloaded it (style name must
    # match the TTF's family metadata — renderv passes it back via cap dict)
    font = str((captions or {}).get("_font") or "").strip() or DEFAULT_FONT

    # Every style line: exactly 23 fields ending ...,Alignment,MarginL,MarginR,MarginV,Encoding
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{font},{base},{cap_color if karaoke else WHITE},{WHITE if karaoke else cap_color},&H00000000,&H7F000000,-1,0,0,0,100,100,0,0,1,{outline},3,2,{margin_h},{margin_h},{margin_v},1
Style: Title,{font},{title_size},{WHITE},{WHITE},&H00000000,&H7F000000,-1,0,0,0,100,100,2,0,1,{max(4, title_size // 10)},4,8,{margin_h},{margin_h},{round(height * 0.055)},1
Style: Statement,{font},{stmt_size},{WHITE},{WHITE},&H00111111,&HA0000000,-1,0,0,0,100,100,1,0,1,{max(4, stmt_size // 14)},6,8,{margin_h},{margin_h},0,1
Style: Callout,{font},{callout_size},{WHITE},{cap_color},&H00111111,&H7F000000,-1,0,0,0,100,100,1,0,1,{max(5, callout_size // 9)},5,5,{margin_h},{margin_h},{round(height * 0.30)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []

    if title and str(title.get("text", "")).strip():
        t_s = float(title["at"])
        t_e = min(duration, t_s + title.get("dur", 2.5))
        text = _safe(title["text"]).upper()
        events.append(f"Dialogue: 1,{_fmt(t_s)},{_fmt(t_e)},Title,,0,0,0,,"
                      f"{{\\fad(180,220)}}{text}")

    for st in statements or []:
        text = _safe(st.get("text", "")).strip()
        if not text:
            continue
        s_s = float(st["at"])
        s_e = min(duration, s_s + st.get("dur", 5.0))
        if s_e - s_s < 0.5:
            continue
        # highlight the key phrase in accent color + bold, exactly as-is
        hl = str(st.get("highlight", "")).strip()
        if hl and hl in text:
            i = text.find(hl)
            text = (text[:i] + f"{{\\c{cap_color}\\b1}}" + _safe(hl) +
                    f"{{\\b0\\c{WHITE}}}" + text[i + len(hl):])
        src = str(st.get("source", "")).strip()
        if src:
            small = max(20, round(stmt_size * 0.45))
            text += (f"{{\\N\\fs{small}\\i1\\c&HCCCCCC&}}— {_safe(src)}"
                     f"{{\\i0\\fs{stmt_size}\\c{WHITE}}}")
        events.append(f"Dialogue: 3,{_fmt(s_s)},{_fmt(s_e)},Statement,,0,0,0,,"
                      f"{{\\fad(250,250)}}{text}")

    for co in callouts or []:
        text = _safe(co.get("text", "")).strip()
        if not text:
            continue
        c_s = float(co["at"])
        c_e = min(duration, c_s + max(0.8, float(co.get("dur", 2.5))))
        if c_e - c_s < 0.5:
            continue
        # pop-in: start small, scale up over 0.26s, fade at both ends
        tags = r"{\fscx65\fscy65\fad(160,240)"
        tags += r"\t(0,260,\fscx100\fscy100)}"
        body = text
        sub = _safe(co.get("sub", "")).strip()
        if sub:
            small = max(18, round(callout_size * 0.40))
            body += (f"{{\\N\\fs{small}\\c{cap_color}}}{sub}"
                     f"{{\\c{WHITE}\\fs{callout_size}}}")
        events.append(f"Dialogue: 4,{_fmt(c_s)},{_fmt(c_e)},Callout,,0,0,0,,"
                      f"{tags}{body}")

    if captions and captions.get("enabled") and words_out:
        raw_words = int(captions.get("words") or 0)
        chunks = _chunk(words_out, max_words=(raw_words or 4))
        upper = bool(captions.get("all_caps"))
        for ci, ch in enumerate(chunks):
            # hard ceiling: a chunk's events must never run into the next
            # chunk's first word (overlapping Dialogues stack as double rows)
            limit = chunks[ci + 1][0]["s"] if ci + 1 < len(chunks) else duration
            chunk_end = min(ch[-1]["e"] + 0.15, limit, duration)
            if karaoke:
                # ONE event per chunk: \\kf sweep per word — k_i covers the
                # gap after the previous word plus the word itself, so each
                # word fills with accent exactly while it's spoken and the
                # whole caption ends fully filled.
                start = float(ch[0]["s"])
                if start >= duration:
                    break
                prev_end = start
                parts = []
                for w in ch:
                    k = max(1, round((float(w["e"]) - prev_end) * 100))
                    prev_end = max(prev_end, float(w["e"]))
                    word = _safe(w["w"])
                    if upper:
                        word = word.upper()
                    parts.append(f"{{\\kf{k}}}{word}")
                events.append(
                    f"Dialogue: 2,{_fmt(start)},{_fmt(chunk_end)},Cap,,"
                    f"0,0,0,,{' '.join(parts)}")
                continue
            # one event per word window: full chunk shown, current word accent
            for i, w in enumerate(ch):
                start = w["s"]
                end = ch[i + 1]["s"] if i + 1 < len(ch) else chunk_end
                if end <= start:
                    end = min(start + 0.05, duration)
                parts = []
                for j, cw in enumerate(ch):
                    word = _safe(cw["w"])
                    if upper:
                        word = word.upper()
                    parts.append(f"{{\\c{cap_color}}}{word}" if j == i
                                 else f"{{\\c{WHITE}}}{word}")
                text = " ".join(parts)
                if start >= duration:
                    break
                events.append(f"Dialogue: 2,{_fmt(start)},{_fmt(min(end, duration))},Cap,,"
                              f"0,0,0,,{text}")

    return header + "\n".join(events) + "\n"


def _srt_ts(t: float) -> str:
    if t < 0:
        t = 0.0
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def build_srt(words_out: list, duration: float, max_words: int = 6) -> str:
    """OUTPUT-timeline subtitles file (/srt) — same chunking as captions."""
    chunks = [c for c in _chunk(words_out, max_words=max_words, max_chars=36)
              if c]
    out = []
    for i, ch in enumerate(chunks):
        start = float(ch[0]["s"])
        if start >= duration:
            break
        limit = chunks[i + 1][0]["s"] if i + 1 < len(chunks) else duration
        end = min(float(ch[-1]["e"]) + 0.15, limit, duration)
        if end <= start:
            end = min(start + 0.3, duration)
        text = " ".join(str(w["w"]) for w in ch).strip()
        if not text:
            continue
        out += [str(len(out) // 4 + 1), f"{_srt_ts(start)} --> {_srt_ts(end)}",
                text, ""]
    return "\n".join(out) + ("\n" if out else "")


def words_to_output(words: list, cuts: list, mapper=None) -> list:
    """Map source words to output time, dropping anything inside a cut.

    With a timeline.Mapper (cuts + speed ramps + xfade seams) the mapping
    also accounts for ramped speech and transition shifts — captions stay
    glued to the audio no matter how the timeline is squeezed.
    """
    out = []
    for w in words:
        s, e = w["s"], w["e"]
        if any(c["start"] < e and s < c["end"] for c in cuts):
            continue
        if mapper is not None:
            out.append({"w": w["w"], "s": round(mapper.map(s), 2),
                        "e": round(mapper.map(e), 2)})
            continue
        shift = removed_before(s, cuts)
        out.append({"w": w["w"], "s": round(s - shift, 2),
                    "e": round(e - shift, 2)})
    return out
