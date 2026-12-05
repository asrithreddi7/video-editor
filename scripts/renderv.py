#!/usr/bin/env python3
"""renderv.py — execute an edit plan with a single ffmpeg graph.

Pipeline:
  1. probe source (dims incl. rotation, fps, duration, audio presence)
  2. keep-segments → per-segment trim → concat   (the CUTS)
  3. B-roll stills → Ken-Burns clips → overlay with enable windows
     (B-roll times are planned on the source timeline, mapped to output)
  4. burn ASS captions + title card (output timeline)
  5. ducked music mix
  6. x264 encode, faststart

All plan fields are pre-validated by plan.validate() — this file treats them
as trusted but still clamps defensively.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

import timeline
from captions import build_ass, ensure_font, words_to_output

FPS_FALLBACK = 30


def _run(cmd, **kw):
    p = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if p.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed ({cmd[0]} rc={p.returncode}): "
            f"{(p.stderr or p.stdout)[-1500:]}")
    return p


def _read_out_seconds(progress_file: pathlib.Path) -> float:
    """ffmpeg -progress key/values -> encoded seconds so far (0 if unknown)."""
    try:
        us = None
        for line in progress_file.read_text().splitlines():
            if line.startswith("out_time_us="):
                us = int(line.split("=", 1)[1])
                break
            if line.startswith("out_time=") and us is None:  # HH:MM:SS.uu
                parts = line.split("=", 1)[1].split(":")
                if len(parts) == 3:
                    us = (float(parts[0]) * 3600 + float(parts[1]) * 60 +
                          float(parts[2])) * 1e6
        return (us or 0) / 1e6 if us and us >= 0 else 0.0
    except Exception:  # noqa: BLE001 — progress is advisory only
        return 0.0


def _run_progress(cmd, progress_file: pathlib.Path, err_file: pathlib.Path,
                  total: float, on_progress=None) -> None:
    """Run the encode while streaming % / ETA to on_progress(pct, elapsed, eta).

    Throttled: at most one call per 10% and per 15 seconds — enough to feel
    live, never a flood.
    """
    t0 = time.time()
    last_pct, last_send, sent_any = 0, 0.0, False
    with open(err_file, "w") as ef:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ef)
        while p.poll() is None:
            done = _read_out_seconds(progress_file)
            pct = min(99.0, (done / total * 100) if total > 0 else 0.0)
            now = time.time()
            if on_progress and pct - last_pct >= 10 and \
                    now - last_send >= 15 and pct >= 5 and now - t0 >= 5:
                el = now - t0
                eta = (el / pct) * (100 - pct) if pct >= 2 else 0
                try:
                    on_progress(int(pct), el, eta)
                except Exception:  # noqa: BLE001 — never kill the render
                    pass
                last_pct, last_send, sent_any = pct, now, True
            time.sleep(1)
    if p.returncode != 0:
        raise RuntimeError(
            f"ffmpeg failed (rc={p.returncode}): {err_file.read_text()[-1500:]}")


def probe(path: str) -> dict:
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json",
         path], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {p.stderr[-300:]}")
    d = json.loads(p.stdout)
    v = next(s for s in d["streams"] if s.get("codec_type") == "video")
    a = next((s for s in d["streams"] if s.get("codec_type") == "audio"), None)
    w, h = int(v["width"]), int(v["height"])
    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"])) % 360
    if rot in (90, 270):          # phone portrait footage: ffmpeg auto-rotates
        w, h = h, w                # on decode — probe the DISPLAY dims
    num, _, den = str(v.get("r_frame_rate", "30/1")).partition("/")
    try:
        fps = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        fps = FPS_FALLBACK
    if not (10 <= fps <= 120):
        fps = FPS_FALLBACK
    dur = float(d.get("format", {}).get("duration") or v.get("duration") or 0)
    if dur <= 0.5:
        raise RuntimeError("video is shorter than 0.5s")
    return {"w": w, "h": h, "fps": fps, "dur": dur, "has_audio": a is not None}


def _esc(p: str) -> str:
    return p.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


# B-roll prompts are written as stock-search phrases; strip style noise.
_STYLE_DROP = {
    "photorealistic", "photo", "realistic", "cinematic", "vertical",
    "composition", "film", "grain", "shot", "style", "no", "text",
    "watermark", "logo", "closeup", "close", "up", "faces", "face",
    "people", "lighting", "lit", "named", "source", "illustrating",
    "illustration", "clear", "focal", "point", "well", "subject",
    "subtitles", "gibberish", "letters", "typed", "aspect", "ratio"}

# narration glue words that match nothing in a stock library
_FILLER = {
    "the", "a", "an", "and", "or", "of", "to", "in", "on", "at", "is",
    "are", "was", "were", "be", "been", "he", "she", "it", "they", "we",
    "you", "i", "his", "her", "their", "this", "that", "with", "for",
    "from", "as", "by", "but", "not", "just", "then", "when", "into",
    "over", "out", "up", "down", "about", "like", "into", "very", "really",
    "walks", "walked", "says", "said", "talks", "talked", "looks", "looked",
    "sees", "saw", "goes", "went", "comes", "came", "turns", "turned",
    "starts", "started", "stops", "stopped", "gets", "got", "have", "has",
    "had", "will", "would", "could", "can", "may", "one", "two", "after",
    "before", "while", "because", "there", "here", "now", "still"}


def stock_query(prompt: str) -> str:
    """3-6 literal, concrete words for a stock-footage search.

    Tightened for SEMANTIC MATCH: keeps only the narration's concrete nouns
    (the thing you'd actually type into a stock library) in the order they
    were spoken, so 'a police car speeds past' -> 'police car speeds'
    instead of 'police car speeds past a a'. """
    import re
    raw = [w for w in re.sub(r"[^\w'\-]+", " ", str(prompt)).split()]
    words = [w for w in raw
             if w.lower() not in _STYLE_DROP and w.lower() not in _FILLER
             and len(w.lower()) > 2]
    if not words:
        words = [w for w in raw if w.lower() not in _STYLE_DROP][:6]
    return " ".join(words[:6]) or str(prompt)[:60]


def build_quote_clip(png: str, rect, d: float, info: dict,
                     out: pathlib.Path, delay: float = 0.7,
                     sweep: float = 1.6) -> None:
    """Quote-screenshot statement canvas: the page fills the frame and a
    YELLOW HIGHLIGHTER wipes left→right across the real quote (stepped
    drawbox slices, ~90 ms per slice — reads as a slow marker sweep), then
    stays lit. rect = (x, y, w, h) fractions of the screenshot image."""
    from PIL import Image
    tw, th, fps = info["w"], info["h"], info["fps"]
    iw, ih = Image.open(png).size
    s = max(tw / iw, th / ih)                       # cover-fit scale
    ox, oy = (iw * s - tw) / 2, (ih * s - th) / 2   # center crop offsets
    X = max(0.0, min(rect[0] * iw * s - ox, tw - 6))
    Y = max(0.0, min(rect[1] * ih * s - oy, th - 6))
    W = max(8.0, min(rect[2] * iw * s, tw - X))
    H = max(8.0, min(rect[3] * ih * s, th - Y))
    N = 16
    step = sweep / N
    sw = W / N
    boxes = []
    for i in range(N):
        x = X + i * sw
        w = sw + (1 if i == N - 1 else 0)
        t0 = delay + i * step
        boxes.append(f"drawbox=x={x:.1f}:y={Y:.1f}:w={w:.2f}:h={H:.1f}:"
                     f"color=0xFFE14D@0.72:t=fill:enable='gte(t,{t0:.3f})'")
    vf = (f"scale={tw}:{th}:force_original_aspect_ratio=increase,"
          f"crop={tw}:{th},setsar=1,fps={fps:.3f},format=yuv420p,"
          + ",".join(boxes)
          + f",fade=t=in:st=0:d=0.3,"
            f"fade=t=out:st={max(0.0, d - 0.3):.3f}:d=0.3")
    _run(["ffmpeg", "-y", "-loop", "1", "-framerate", "30", "-t", f"{d:.3f}",
          "-i", str(png), "-vf", vf, "-an",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", str(out)])


def build_stock_clip(path: str, d: float, info: dict,
                     out: pathlib.Path, start: float = 0.0) -> None:
    """Normalize real footage to source dims/duration: skip any dark leader,
    center-crop to frame, loop if shorter than the window, drop its audio,
    crossfade the edges."""
    w, h, fps = info["w"], info["h"], info["fps"]
    head = (f"trim=start={start:.3f},setpts=PTS-STARTPTS,"
            if start > 0.05 else "")
    vf = (f"{head}scale={w}:{h}:force_original_aspect_ratio=increase,"
          f"crop={w}:{h},"
          f"setsar=1,fps={fps:.3f},format=yuv420p,"
          f"fade=t=in:st=0:d=0.25,"
          f"fade=t=out:st={max(0.0, d - 0.25):.3f}:d=0.25")
    _run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", path, "-vf", vf,
          "-t", f"{d:.3f}", "-an",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", str(out)])


def gather_broll(items: list, workdir: pathlib.Path, info: dict,
                 words: list = None) -> dict:
    """Resolve each B-roll item to an overlay clip.

    footage: stock VIDEO -> stock PHOTO (Ken-Burns) -> dropped (never AI).
    page:    LIVE screen-recording of the real URL (smooth auto-scroll,
             same Chrome + allowlist) -> else headless-Chrome screenshot
             -> slow-drift clip; if both fail the shot is DROPPED (a page
             shot with no page is worse than plain footage).
    Any step failing just drops to the next — never fatal."""
    if not items:
        return {}
    workdir.mkdir(parents=True, exist_ok=True)
    clips, imgs, pages = {}, {}, {}
    try:
        import media                      # stock video/photo/quote fetchers
    except ImportError:
        media = None
    for i, item in enumerate(items):
        d = float(item.get("dur", 4.0))

        # ── page shot: LIVE recording of the real page (planned camera:
        #    the narration's own words/timeings steer the pans + holds) ──
        if item.get("type") == "page" and item.get("url") and media:
            rec = None
            if d >= 4.0:
                # narration inside THIS shot's window, times rebased to 0
                t0 = float(item.get("at") or 0)
                shot_words = [
                    {"w": w.get("w"), "s": round(float(w.get("s")) - t0, 2),
                     "e": round(float(w.get("e")) - t0, 2)}
                    for w in (words or [])
                    if float(w.get("e") or 0) > t0
                    and float(w.get("s") or 0) < t0 + d]
                try:
                    rec = media.record_page(item["url"], workdir,
                                             info["w"], info["h"], d,
                                             words=shot_words)
                except Exception as e:  # noqa: BLE001
                    print(f"page record[{i}] {type(e).__name__}: {str(e)[:120]}")
                    rec = None
            if rec:
                try:
                    clip = workdir / f"broll_{i}.mp4"
                    build_stock_clip(rec, d, info, clip)
                    clips[i] = str(clip)
                    print(f"broll[{i}] PAGE recording: {item['url']}")
                    continue
                except Exception as e:  # noqa: BLE001
                    print(f"page record[{i}] encode failed: {str(e)[:120]}")
            # fallback (or short window): static screenshot + slow drift
            try:
                shot = media.screenshot_page(item["url"], workdir,
                                             info["w"], info["h"])
            except Exception as e:  # noqa: BLE001
                print(f"page screenshot[{i}] {type(e).__name__}: {str(e)[:120]}")
                shot = None
            if shot:
                pages[i] = shot
                print(f"broll[{i}] PAGE screenshot: {item['url']}")
                continue
            print(f"broll[{i}] page shot failed — dropped")
            continue

        q = stock_query(item.get("prompt", ""))
        if media:
            try:
                vid = media.find_video(q, workdir)
            except Exception as e:  # noqa: BLE001
                print(f"stock video[{i}] {type(e).__name__}: {str(e)[:120]}")
                vid = None
            if vid and vid.get("path"):
                try:
                    clip = workdir / f"broll_{i}.mp4"
                    build_stock_clip(vid["path"], d, info, clip,
                                     start=float(vid.get("start") or 0))
                    print(f"broll[{i}] stock VIDEO: {vid.get('source')} "
                          f"({q!r})")
                    clips[i] = str(clip)
                    continue
                except Exception as e:  # noqa: BLE001
                    print(f"stock clip[{i}] encode failed: {str(e)[:120]}")
            try:
                img = media.find_image(q, workdir)
            except Exception as e:  # noqa: BLE001
                print(f"stock photo[{i}] {type(e).__name__}: {str(e)[:120]}")
                img = None
            if img and img.get("path"):
                print(f"broll[{i}] stock PHOTO: {img.get('source')} ({q!r})")
                imgs[i] = img["path"]
                continue
        # REAL media only — no AI-generated imagery. If nothing real matches,
        # the shot is dropped and the footage simply plays.
        print(f"broll[{i}] no real media found for {q!r} — skipped")
    if imgs:
        clips.update(build_broll_clips(items, imgs, info, workdir))
    if pages:
        clips.update(build_broll_clips(items, pages, info, workdir,
                                       zoom=0.06, headroom=1.3))
    return clips


def build_broll_clips(items, images, info, workdir: pathlib.Path,
                      zoom: float = 0.10, headroom: float = 2.0) -> dict:
    """Ken-Burns clip per B-roll item: {index: clip_path}.

    zoom = how far the drift pushes in; headroom = upscale before the pan
    (pages use less headroom so text stays sharp)."""
    clips = {}
    w, h, fps = info["w"], info["h"], info["fps"]
    hw, hh = min(int(w * headroom), w + 1080), min(int(h * headroom), h + 1080)
    for i, item in enumerate(items):
        img = images.get(i)
        if not img:
            continue
        d = float(item.get("dur", 4.0))
        n = max(12, int(round(d * fps)))
        step = 0.10 / n
        clip = workdir / f"broll_{i}.mp4"
        vf = (
            f"scale={hw}:{hh}:force_original_aspect_ratio=increase,"
            f"crop={hw}:{hh},"
            f"zoompan=z='min(zoom+{step:.6f},1.10)':"
            f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
            f"d={n}:s={w}x{h}:fps={fps},"
            f"format=yuv420p,"
            f"fade=t=in:st=0:d=0.25,fade=t=out:st={max(0.0, d - 0.25):.3f}:d=0.25"
        )
        _run(["ffmpeg", "-y", "-i", img, "-vf", vf, "-t", f"{d:.3f}",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", str(clip)])
        clips[i] = str(clip)
    return clips


def _canvas(w: int, h: int, fmt: str) -> tuple:
    """Output canvas for the requested format (always an exact aspect).

    "9:16" -> vertical canvas (long edge preserved) with blurred-fill
    letterboxing added by the render graph; "16:9" -> landscape; "source"
    keeps the input dims."""
    if fmt == "9:16":
        if w >= h:
            cw = min(w, h)
            return cw, int(round(cw * 16 / 9 / 2) * 2)
        return int(round(h * 9 / 16 / 2) * 2), h
    if fmt in ("16:9", "landscape"):
        if h >= w:
            ch = min(w, h)
            return int(round(ch * 16 / 9 / 2) * 2), ch
        return w, int(round(w * 9 / 16 / 2) * 2)
    return w, h


def _round_alpha(w: int, h: int, r: int) -> str:
    """geq alpha expression: opaque rounded rectangle, transparent corners.

    Verified recipe (ffmpeg geq on yuva420p needs lum/cb/cr passthrough plus
    `a=`): four corner circles of radius r are punched out."""
    w1, h1, rr = w - 1 - r, h - 1 - r, r * r
    return ("if(lt(X,{r})*lt(Y,{r})*gt(pow(X-{r},2)+pow(Y-{r},2),{rr}),0,"
            "if(gt(X,{w1})*lt(Y,{r})*gt(pow(X-{w1},2)+pow(Y-{r},2),{rr}),0,"
            "if(lt(X,{r})*gt(Y,{h1})*gt(pow(X-{r},2)+pow(Y-{h1},2),{rr}),0,"
            "if(gt(X,{w1})*gt(Y,{h1})*gt(pow(X-{w1},2)+pow(Y-{h1},2),{rr}),"
            "0,255))))").format(r=r, w1=w1, h1=h1, rr=rr)


def render(source: str, plan: dict, words: list, out_path: str,
           workdir: pathlib.Path, music_path: str = None,
           on_progress=None, notify=None) -> dict:
    """on_progress(pct, elapsed, eta) — encode progress (throttled).
    notify(text) — phase-change messages (B-roll fetching etc)."""
    info = probe(source)
    dur = info["dur"]
    TW, TH = _canvas(info["w"], info["h"],
                     str(plan.get("format") or "source"))
    canvas = {"w": TW, "h": TH, "fps": info["fps"], "dur": dur,
              "has_audio": info["has_audio"]}
    # skill rule #1: never slice through a spoken word
    cuts = timeline.snap_to_words(plan.get("cuts") or [], words)
    cuts = timeline.normalize(dur, cuts)
    segs = timeline.kept_segments(dur, cuts)
    if not segs:                                   # pathological: everything cut
        segs = [(0.0, dur)]
        cuts = []
    map_t = timeline.make_mapper(cuts)
    out_dur = sum(e - s for s, e in segs)
    workdir.mkdir(parents=True, exist_ok=True)

    # ── B-roll: stock video → stock photo → real footage only ─────────────
    # (harvested/clipped at CANVAS dims so overlays cover the output frame)
    broll_items = plan.get("broll") or []
    if broll_items and notify:
        notify(f"📼 fetching real stock footage for "
               f"{len(broll_items)} shot(s)…")
    clips = gather_broll(broll_items, workdir, dict(info, w=TW, h=TH),
                         words=words)

    # ── captions + title (output timeline) ──────────────────────────────────
    words_out = words_to_output(words, cuts)
    cap = plan.get("captions")
    title = plan.get("title")
    if title:                       # plan times are SOURCE — map them
        title = dict(title, at=round(map_t(float(title["at"])), 2))
    statements = []
    for st in plan.get("statements") or []:
        st = dict(st, at=round(map_t(float(st["at"])), 2))
        if st["at"] < out_dur - 0.5:
            statements.append(st)

    # ── quote SCREENSHOTS: real page, zoomed to the quote + highlighter ────
    stmt_bg = {}                       # statement index -> screenshot clip
    if statements:
        try:
            import media as _media
        except ImportError:
            _media = None
        for j, st in enumerate(statements):
            if _media is None or not st.get("url"):
                continue
            try:
                shot = _media.screenshot_quote(
                    st["url"], st.get("highlight") or st["text"],
                    workdir, TW, TH)
            except Exception as e:  # noqa: BLE001 — fall back to text card
                print(f"statement screenshot failed: {str(e)[:140]}")
                shot = None
            if not shot:
                continue
            sdir = workdir / "stmts" / str(j)
            sdir.mkdir(parents=True, exist_ok=True)
            d = float(st.get("dur", 5.0))
            if shot.get("rect"):
                outc = sdir / "quote.mp4"
                try:
                    build_quote_clip(shot["path"], shot["rect"],
                                     d, dict(info, w=TW, h=TH), outc)
                    stmt_bg[j] = str(outc)
                    print(f"statement {j}: quote page + highlighter sweep "
                          f"({'zoomed' if shot['zoomed'] else 'full page'})")
                    continue
                except Exception as e:  # noqa: BLE001
                    print(f"statement {j}: sweep failed: {str(e)[:120]}")
            built = build_broll_clips(
                [{"dur": d}], {0: shot["path"]},
                dict(info, w=TW, h=TH), sdir, zoom=0.05, headroom=1.25)
            if 0 in built:
                stmt_bg[j] = built[0]
                print(f"statement {j}: quote page background (no sweep)")
    ass_path = None
    fontsdir = ""
    # text cards only for statements WITHOUT a screenshot — the screenshot
    # canvas speaks for itself (page + yellow sweep + PiP)
    card_statements = [st for j, st in enumerate(statements)
                       if j not in stmt_bg]
    if (cap and cap.get("enabled") and words_out) or title or card_statements:
        # custom Google Font → install once, libass loads it via fontsdir
        if cap and cap.get("font"):
            got = ensure_font(cap["font"], workdir / "fonts")
            if got:
                cap = dict(cap, _font=got)
                fontsdir = str(workdir / "fonts")
        ass_path = workdir / "captions.ass"
        ass_path.write_text(build_ass(words_out, cap, title,
                                      TW, TH, out_dur,
                                      statements=card_statements))

    # ── inputs: 0 = source, 1..n = broll clips, statement shots, then music ──
    inputs = ["-i", source]
    clip_ids = {}
    for idx, (i, clip) in enumerate(sorted(clips.items()), start=1):
        clip_ids[i] = idx
        inputs += ["-i", clip]
    stmt_ids = {}
    for idx, (j, clip) in enumerate(sorted(stmt_bg.items()),
                                    start=len(clip_ids) + 1):
        stmt_ids[j] = idx
        inputs += ["-i", clip]
    music_idx = None
    if music_path and os.path.exists(music_path) and \
            (plan.get("music") or {}).get("track") == "ambient":
        music_idx = len(inputs) // 2
        inputs += ["-i", music_path]

    parts, labels = [], []

    # cut → concat (video+audio per kept segment)
    for k, (s, e) in enumerate(segs):
        parts.append(f"[0:v]trim=start={s:.3f}:end={e:.3f},"
                     f"setpts=PTS-STARTPTS[v{k}]")
        parts.append(f"[0:a]atrim=start={s:.3f}:end={e:.3f},"
                     f"asetpts=PTS-STARTPTS[a{k}]"
                     if info["has_audio"] else
                     f"anullsrc=r=44100:cl=stereo,atrim=duration={e - s:.3f}[a{k}]")
        labels.append((f"[v{k}]", f"[a{k}]"))
    # concat needs SEGMENT order: [v0][a0][v1][a1]... (not videos then audios)
    cat_in = "".join(f"{v}{a}" for v, a in labels)
    parts.append(f"{cat_in}concat=n={len(labels)}:v=1:a=1[vc][ac]")

    # ── PiP windows: page shots, quote canvases AND footage b-roll shrink
    #    the source into a rounded top-right box — you're never gone ────────
    windows = []
    for i, item in enumerate(broll_items):
        if i in clip_ids:
            so = map_t(float(item["at"]))
            eo = map_t(min(dur, float(item["at"]) + float(item.get("dur", 4.0))))
            if eo - so >= 0.4:
                windows.append((so, eo))
    for st in statements:
        s0 = float(st["at"])
        s1 = min(out_dur, s0 + float(st.get("dur", 5.0)))
        if s1 - s0 >= 0.5:
            windows.append((s0, s1))

    # ── output canvas: blurred letterbox when the format differs ───────────
    if (TW, TH) != (info["w"], info["h"]):
        parts.append("[vc]split=2[c1][c2]")
        parts.append(f"[c1]scale={TW}:{TH}:force_original_aspect_ratio=increase,"
                    f"crop={TW}:{TH},gblur=sigma=24,eq=brightness=-0.06[cbg]")
        parts.append(f"[c2]scale={TW}:{TH}:"
                    f"force_original_aspect_ratio=decrease[cfg]")
        parts.append("[cbg][cfg]overlay=(W-w)/2:(H-h)/2:format=auto[vbase]")
    else:
        parts.append("[vc]null[vbase]")
    # one split copy per PiP window + the base the overlay chain reads
    base = "[vbase]"
    if windows:
        splits = "".join(f"[pp{k}]" for k in range(len(windows)))
        parts.append(f"[vbase]split={len(windows) + 1}[bg0]{splits}")
        base = "[bg0]"
    cur = base

    # ── B-roll overlays on the OUTPUT timeline ──────────────────────────────
    for i, item in enumerate(broll_items):
        if i not in clip_ids:
            continue
        so = map_t(float(item["at"]))
        eo = map_t(min(dur, float(item["at"]) + float(item.get("dur", 4.0))))
        if eo - so < 0.4:
            continue
        nxt = f"[ov{i}]"
        # NOTE: TB is *seconds per tick* — multiply gives ~0. Divide to convert
        # seconds -> stream ticks (verified: +6.0/TB -> pts_time 6.0).
        parts.append(f"[{clip_ids[i]}:v]setpts=PTS-STARTPTS+{so:.3f}/TB[b{i}]")
        parts.append(f"{cur}[b{i}]overlay=0:0:"
                     f"enable='between(t,{so:.3f},{eo:.3f})'{nxt}")
        cur = nxt

    # ── quote-page screenshots replace the frame during statement windows ───
    for j, sid in stmt_ids.items():
        st = statements[j]
        so = float(st["at"])
        eo = min(out_dur, so + float(st.get("dur", 5.0)))
        if eo - so < 0.5:
            continue
        parts.append(f"[{sid}:v]setpts=PTS-STARTPTS+{so:.3f}/TB[sb{j}]")
        parts.append(f"{cur}[sb{j}]overlay=0:0:"
                     f"enable='between(t,{so:.3f},{eo:.3f})'[sv{j}]")
        cur = f"[sv{j}]"

    # ── text-card statements dim the frame; screenshot canvases stay bright ─
    for j, st in enumerate(statements):
        if j in stmt_bg:
            continue
        s0 = float(st["at"])
        s1 = min(out_dur, s0 + float(st.get("dur", 5.0)))
        if s1 - s0 < 0.5:
            continue
        parts.append(f"{cur}drawbox=x=0:y=0:w=iw:h=ih:color=black@0.45:"
                     f"t=fill:enable='between(t,{s0:.3f},{s1:.3f})'[dw{j}]")
        cur = f"[dw{j}]"

    # ── PiP box: rounded corners, source footage, BOTTOM-right corner
    # (the user's standing order), lifted clear of the caption zone so it
    # never covers subtitles ─────────────────────────────────────────────────
    if windows:
        m = max(8, TW // 40)
        vertical = TH >= TW * 1.2
        if ass_path:
            # keep in sync with captions.py metrics (MarginV + one line)
            base = round(min(TW, TH) * (0.078 if vertical else 0.070))
            margin_v = round(TH * (0.155 if vertical else 0.11))
            clear = m + margin_v + round(base * 1.25)
        else:
            clear = m
        pw = int(TW * (0.40 if TH > TW else 0.30))
        pw -= pw % 2
        ph = int(round(pw * TH / TW / 2) * 2)
        ph -= ph % 2
        alpha = _round_alpha(pw, ph, max(6, pw // 14))
        for k, (so, eo) in enumerate(windows):
            parts.append(
                f"[pp{k}]scale={pw}:{ph},format=yuva420p,"
                f"geq=lum='p(X,Y)':cb='p(X,Y)':cr='p(X,Y)':a='{alpha}'[pip{k}]")
            parts.append(f"{cur}[pip{k}]overlay=W-w-{m}:H-h-{clear}:format=auto:"
                         f"enable='between(t,{so:.3f},{eo:.3f})'[ps{k}]")
            cur = f"[ps{k}]"

    # ── captions / title burn-in ─────────────────────────────────────────────
    if ass_path:
        fd = f":fontsdir='{_esc(fontsdir)}'" if fontsdir else ""
        parts.append(f"{cur}subtitles='{_esc(str(ass_path))}'{fd}[vout]")
    else:
        parts.append(f"{cur}null[vout]")

    # ── audio: narration (+ ducked music) ──────────────────────────────────
    parts.append(f"[ac]aformat=sample_rates=44100:channel_layouts=stereo[narr]")
    if music_idx is not None:
        vol = float((plan.get("music") or {}).get("volume", 0.15))
        parts.append(
            f"[{music_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"volume={vol:.3f},atrim=duration={out_dur:.3f},"
            f"asetpts=PTS-STARTPTS[bgm]")
        parts.append("[narr][bgm]amix=inputs=2:duration=first:normalize=0[aout]")
    else:
        parts.append("[narr]anull[aout]")

    cmd = (["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs,
            "-filter_complex", ";\n".join(parts),
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
            "-c:a", "aac", "-b:a", "128k",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out_path])
    print(f"render: {dur:.1f}s -> {out_dur:.1f}s "
          f"({len(cuts)} cuts, {len(clips)} b-roll, "
          f"{'captions' if ass_path else 'no captions'}, "
          f"{'music' if music_idx is not None else 'no music'})")
    if on_progress:
        prog = workdir / "ffmpeg_progress.txt"
        errf = workdir / "ffmpeg_stderr.log"
        at = cmd.index(out_path)
        cmd = cmd[:at] + ["-progress", str(prog), "-nostats"] + cmd[at:]
        _run_progress(cmd, prog, errf, out_dur, on_progress)
    else:
        _run(cmd)
    size_mb = os.path.getsize(out_path) / 1_048_576
    return {"source_dur": round(dur, 2), "out_dur": round(out_dur, 2),
            "removed": round(dur - out_dur, 2), "cuts": len(cuts),
            "broll": len(clips), "size_mb": round(size_mb, 2)}


if __name__ == "__main__":
    # local smoke test: renderv.py source plan.json words.json out.mp4
    src, plan_f, words_f, out = sys.argv[1:5]
    plan = json.load(open(plan_f))
    words = json.load(open(words_f))
    stats = render(src, plan, words, out, pathlib.Path("work"))
    print(json.dumps(stats))
