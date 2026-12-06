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
import re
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


def build_freeze_clip(src: str, at: float, d: float, info: dict,
                      out: pathlib.Path) -> bool:
    """FREEZE FRAME: hold one source frame for d seconds (narration keeps
    running underneath — the overlay only replaces the PICTURE). Two cheap
    passes: grab the frame, loop it to duration."""
    png = out.with_suffix(".png")
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, at):.3f}",
              "-i", src, "-frames:v", "1", str(png)])
    except RuntimeError as e:
        print(f"freeze: no frame at {at:.1f}s ({str(e)[:100]})")
        return False
    if not png.exists() or png.stat().st_size < 500:
        print(f"freeze: no frame at {at:.1f}s")
        return False
    fps = max(1.0, float(info.get("fps", 30.0)))
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate",
              f"{fps:.3f}", "-t", f"{d:.3f}", "-i", str(png),
              "-vf", "setsar=1,format=yuv420p",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
              "-an", str(out)])
    except RuntimeError as e:
        print(f"freeze: encode failed ({str(e)[:100]})")
        return False
    return out.exists() and out.stat().st_size > 1000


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

        # ── supplied clip (tests / "use this clip"): skip the search ────────
        pre = item.get("clip")
        if pre and pathlib.Path(str(pre)).exists():
            try:
                clip = workdir / f"broll_{i}.mp4"
                build_stock_clip(str(pre), d, info, clip)
                clips[i] = str(clip)
                print(f"broll[{i}] supplied clip: {pre}")
                continue
            except Exception as e:                      # noqa: BLE001
                print(f"supplied clip failed: {str(e)[:120]}")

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
           on_progress=None, notify=None, preview: bool = False) -> dict:
    """on_progress(pct, elapsed, eta) — encode progress (throttled).
    notify(text) — phase-change messages (B-roll fetching etc).
    preview=True → DRAFT render: half-res canvas + fast preset so the
    cut can be approved before spending minutes on full quality."""
    info = probe(source)
    dur = info["dur"]
    TW, TH = _canvas(info["w"], info["h"],
                     str(plan.get("format") or "source"))
    if preview:
        ow = TW
        TW = min(ow, max(360, (TW // 2) // 2 * 2))
        TH = max(2, (int(TH * (TW / ow)) // 2) * 2)
    canvas = {"w": TW, "h": TH, "fps": info["fps"], "dur": dur,
              "has_audio": info["has_audio"]}
    # skill rule #1: never slice through a spoken word
    cuts = timeline.snap_to_words(plan.get("cuts") or [], words)
    cuts = timeline.normalize(dur, cuts)
    # motion tools: shared mapper (cuts + ramps + xfade seams) — same
    # helper the /srt and /audio exports use, so everything agrees
    XFADE = {"fade": "fade", "wipe": "wipeleft", "flash": "fadewhite"}
    mapper, trans = timeline.planner_mapper(plan, dur, cuts)
    fade = mapper.fade
    segs = mapper.segs
    if not segs:                          # pathological: everything cut
        segs = [(0.0, dur)]
        cuts, fade, trans = [], 0.0, "none"
        mapper = timeline.Mapper(dur, [], [], 0.0)
    ramps = mapper.ramps
    map_t = mapper.map
    out_dur = mapper.out_dur
    workdir.mkdir(parents=True, exist_ok=True)

    # ── motion/look tools parsed from the plan (all times SOURCE→output) ──
    zooms = []                       # (so, eo, amount) punch-in windows
    for z in plan.get("zooms") or []:
        if not isinstance(z, dict):
            continue
        try:
            at, zd = float(z["at"]), float(z.get("dur", 2.0))
            amt = max(1.06, min(1.30, float(z.get("amount", 1.15))))
        except (TypeError, ValueError):
            continue
        so, eo = mapper.map(at), mapper.map(at + zd)
        if eo - so >= 0.4 and len(zooms) < 5:
            zooms.append((so, eo, amt))
    bwm = []                           # (so, eo) B&W moments
    for b in plan.get("bw") or []:
        if not isinstance(b, dict):
            continue
        try:
            at, bd = float(b["at"]), float(b.get("dur", 3.0))
        except (TypeError, ValueError):
            continue
        so, eo = mapper.map(at), mapper.map(at + bd)
        if eo - so >= 0.4 and len(bwm) < 4:
            bwm.append((so, eo))
    callouts = []                      # big-number pop-ins (ASS)
    for c in plan.get("callouts") or []:
        if not isinstance(c, dict) or not str(c.get("text", "")).strip():
            continue
        try:
            at = float(c["at"])
            cd = float(c.get("dur", 2.5))
        except (TypeError, ValueError):
            continue
        so = mapper.map(at)
        if len(callouts) >= 3:
            break
        callouts.append({"at": so,
                         "dur": max(0.8, mapper.map(at + cd) - so),
                         "text": str(c["text"])[:18],
                         "sub": str(c.get("sub", ""))[:20]})
    freeze_items = []                  # (so, eo, clip-path)
    for k, fz in enumerate(plan.get("freezes") or []):
        if not isinstance(fz, dict) or k >= 3:
            continue
        try:
            at = float(fz["at"])
            fd = max(0.5, min(4.0, float(fz.get("dur", 1.5))))
        except (TypeError, ValueError):
            continue
        if at < 0.5 or at > dur - 0.5:
            continue
        fdir = workdir / "freeze" / str(k)
        fdir.mkdir(parents=True, exist_ok=True)
        clip = fdir / "fz.mp4"
        if build_freeze_clip(source, at, fd,
                             dict(info, w=TW, h=TH), clip):
            freeze_items.append((mapper.map(at), mapper.map(at + fd),
                                 str(clip)))
    grain = bool(plan.get("grain"))
    vignette = bool(plan.get("vignette"))
    progress = bool(plan.get("progress"))

    # ── B-roll: stock video → stock photo → real footage only ─────────────
    # (harvested/clipped at CANVAS dims so overlays cover the output frame)
    broll_items = plan.get("broll") or []
    if broll_items and notify:
        notify(f"📼 fetching real stock footage for "
               f"{len(broll_items)} shot(s)…")
    clips = gather_broll(broll_items, workdir, dict(info, w=TW, h=TH),
                         words=words)

    # ── captions + title (output timeline) ──────────────────────────────────
    words_out = words_to_output(words, cuts, mapper=mapper)
    cap = plan.get("captions")
    title = plan.get("title")
    if title:                       # plan times are SOURCE — map them
        title = dict(title, at=round(map_t(float(title["at"])), 2))
    statements = []
    for st in plan.get("statements") or []:
        st = dict(st, at=round(map_t(float(st["at"])), 2))
        if st["at"] < out_dur - 0.5:
            statements.append(st)

    # ── SFX placements (planner flag): whooshes at cut seams / quote cards,
    #    hits on callout pop-ins — mapped to OUTPUT time, min 0.55s apart,
    #    max 10 (never fatal: no asset → no sfx, render continues) ─────────
    sfx_places, sfx_src = [], {}
    if plan.get("sfx"):
        for c in cuts:
            t = map_t(c["start"])
            if 0.05 <= t <= out_dur - 0.3:
                sfx_places.append((round(t, 3), "whoosh"))
        for st in statements:
            if 0.05 <= st["at"] <= out_dur - 0.3:
                sfx_places.append((round(st["at"], 3), "whoosh"))
        for co in callouts:
            if 0.05 <= co["at"] <= out_dur - 0.3:
                sfx_places.append((round(co["at"], 3), "hit"))
        sfx_places.sort()
        tight = []
        for t, k in sfx_places:
            if tight and t - tight[-1][0] < 0.55:
                if k == "hit":              # a pop-in beats a whoosh there
                    tight[-1] = (t, k)
                continue
            tight.append((t, k))
        sfx_places = tight[:10]
        sfx_src = {}
        if sfx_places:
            try:
                import media as _sm
                for kind in sorted({k for _, k in sfx_places}):
                    p = _sm.find_sfx(kind, workdir / "sfx")
                    if p:
                        sfx_src[kind] = p
                sfx_places = [x for x in sfx_places if x[1] in sfx_src]
            except Exception as e:         # noqa: BLE001 — sfx is optional
                print(f"sfx unavailable: {str(e)[:120]}")
                sfx_places, sfx_src = [], {}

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
                    st["url"], st["text"],
                    workdir, TW, TH,
                    highlight=st.get("highlight") or "")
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
    if (cap and cap.get("enabled") and words_out) or title or \
            card_statements or callouts:
        # custom Google Font → install once, libass loads it via fontsdir
        if cap and cap.get("font"):
            got = ensure_font(cap["font"], workdir / "fonts")
            if got:
                cap = dict(cap, _font=got)
                fontsdir = str(workdir / "fonts")
        ass_path = workdir / "captions.ass"
        ass_path.write_text(build_ass(words_out, cap, title,
                                      TW, TH, out_dur,
                                      statements=card_statements,
                                      callouts=callouts))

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
    freeze_ids = []
    for _, _, clip in freeze_items:
        freeze_ids.append(len(inputs) // 2)
        inputs += ["-i", clip]
    music_idx = None
    if music_path and os.path.exists(music_path) and \
            (plan.get("music") or {}).get("track") == "ambient":
        music_idx = len(inputs) // 2
        inputs += ["-i", music_path]
    sfx_ids = {}
    if sfx_places:
        for kind in sorted(sfx_src):
            sfx_ids[kind] = len(inputs) // 2
            inputs += ["-i", sfx_src[kind]]

    parts, labels = [], []

    # ── segments: trim pieces (SPEED RAMPS split kept ranges) → per-segment
    #    streams → concat (hard cuts) or xfade/acrossfade (transitions) ─────
    pieces = mapper.pieces()
    seglens = [sum((b - a) / rt for a, b, rt in ps) for ps in pieces]
    for k, ps in enumerate(pieces):
        vchain, achain = [], []
        for j, (a, b, rt) in enumerate(ps):
            v = f"trim=start={a:.3f}:end={b:.3f},setpts="
            if rt > 1.001:
                # ramped piece: shorter PTS + fps normalize so concat/xfade
                # see a constant frame rate (speech sped up to match picture)
                v += (f"(PTS-STARTPTS)/{rt:.3f},"
                      f"fps={info['fps']:.3f}")
            else:
                v += "PTS-STARTPTS"
            vchain.append(v)
            if info["has_audio"]:
                a = (f"atrim=start={a:.3f}:end={b:.3f},"
                     f"asetpts=(PTS-STARTPTS)")
            else:
                a = (f"anullsrc=r=44100:cl=stereo,"
                     f"atrim=duration={b - a:.3f},asetpts=(PTS-STARTPTS)")
            if rt > 1.001:
                a += f",atempo={rt:.3f}"      # ≤2.0 — single atempo op
            achain.append(a)
        if len(ps) == 1:
            # settb=AVTB: xfade dies on timebase mismatches (the fps filter
            # on ramped pieces rescales TB to 1/1000000 vs source 1/15360)
            parts.append(f"[0:v]{vchain[0]},settb=AVTB[sv{k}]")
            parts.append(f"[0:a]{achain[0]},asettb=AVTB[sa{k}]")
        else:
            vin, ain = [], []
            for j in range(len(ps)):
                parts.append(f"[0:v]{vchain[j]}[pv{k}_{j}]")
                parts.append(f"[0:a]{achain[j]}[pa{k}_{j}]")
                vin.append(f"[pv{k}_{j}]")
                ain.append(f"[pa{k}_{j}]")
            # concat needs SEGMENT order: [v0][a0][v1][a1]...
            cat = "".join(v + a for v, a in zip(vin, ain))
            parts.append(f"{cat}concat=n={len(ps)}:v=1:a=1[cv{k}][ca{k}]")
            parts.append(f"[cv{k}]settb=AVTB[sv{k}]")
            parts.append(f"[ca{k}]asettb=AVTB[sa{k}]")

    nseg = len(pieces)
    if fade > 0 and nseg > 1:
        # TRANSITIONS: chain xfade across seams — each seam shortens the
        # output by `fade`, and everything after it shifts back by k*fade
        # (the Mapper already accounted this for every overlay/caption time)
        xname = XFADE[trans]
        acc = 0.0                                  # pre-xfade length so far
        for k in range(1, nseg):
            acc += seglens[k - 1]
            off = acc - k * fade                   # seam start in acc output
            sv = "[sv0]" if k == 1 else f"[xf{k - 1}]"
            sa = "[sa0]" if k == 1 else f"[xa{k - 1}]"
            parts.append(f"{sv}[sv{k}]xfade=transition={xname}:"
                         f"duration={fade}:offset={off:.3f}"
                         f"{'[vc]' if k == nseg - 1 else f'[xf{k}]'}")
            parts.append(f"{sa}[sa{k}]acrossfade=d={fade}:c1=tri:c2=tri"
                         f"{'[ac]' if k == nseg - 1 else f'[xa{k}]'}")
    elif nseg == 1:
        parts.append("[sv0]null[vc]")
        parts.append("[sa0]anull[ac]")
    else:
        cat = "".join(f"[sv{k}][sa{k}]" for k in range(nseg))
        parts.append(f"{cat}concat=n={nseg}:v=1:a=1[vc][ac]")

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
    # ── PUNCH-IN ZOOM: a scaled copy of the base, overlaid only during its
    #    window — an instant push-in on an emphasis beat ────────────────────
    vbase = "[vbase]"
    if zooms:
        zin = "".join(f"[zb{i}]" for i in range(len(zooms)))
        parts.append(f"[vbase]split={len(zooms) + 1}[zbase]{zin}")
        zc = "[zbase]"
        for i, (so, eo, amt) in enumerate(zooms):
            a = round(amt, 3)
            parts.append(f"[zb{i}]scale=iw*{a}:ih*{a}:flags=bilinear,"
                         f"crop={TW}:{TH}:(iw-ow)/2:(ih-oh)/2[zc{i}]")
            parts.append(f"{zc}[zc{i}]overlay=0:0:"
                         f"enable='between(t,{so:.3f},{eo:.3f})'[zo{i}]")
            zc = f"[zo{i}]"
        vbase = f"[zo{len(zooms) - 1}]"
    # one split copy per PiP window + the base the overlay chain reads
    base = vbase
    if windows:
        splits = "".join(f"[pp{k}]" for k in range(len(windows)))
        parts.append(f"{vbase}split={len(windows) + 1}[bg0]{splits}")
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

    # ── FREEZE FRAMES: picture holds on the beat while narration runs ─────
    for i, (so, eo, clip) in enumerate(freeze_items):
        if eo - so < 0.4:
            continue
        parts.append(f"[{freeze_ids[i]}:v]setpts=PTS-STARTPTS+{so:.3f}/TB"
                     f"[fz{i}]")
        parts.append(f"{cur}[fz{i}]overlay=0:0:"
                     f"enable='between(t,{so:.3f},{eo:.3f})'[fv{i}]")
        cur = f"[fv{i}]"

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

    # ── LOOK TOOLS: B&W moment → grain → vignette → progress bar ───────────
    # (after PiP so the whole visible frame shifts together; captions stay
    #  in color on top — they're the accent layer)
    for i, (so, eo) in enumerate(bwm):
        parts.append(f"{cur}hue=s=0:enable='between(t,{so:.3f},{eo:.3f})'"
                     f"[bw{i}]")
        cur = f"[bw{i}]"
    look = []
    if vignette:
        look.append("vignette=angle=PI/4.5")
    if grain:
        look.append("noise=alls=7:allf=t+u")
    if look:
        parts.append(f"{cur}{','.join(look)}[look]")
        cur = "[look]"
    if progress and out_dur > 3:
        acc = str((cap or {}).get("color", "#FFD54A"))
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", acc):
            acc = "#FFD54A"
        th = max(4, round(min(TW, TH) * 0.007))
        # drawbox expressions evaluate at INIT only (verified on ffmpeg 9),
        # so the growing bar is N static slices revealed by enable windows —
        # the same stepped pattern the quote highlighter sweep uses.
        N = 40
        sl = max(1, TW // N)
        for i in range(N):
            x = i * sl
            wsl = min(sl, TW - x)
            t0 = (i / N) * out_dur
            nxt = "[prog]" if i == N - 1 else f"[pg{i}]"
            parts.append(f"{cur}drawbox=x={x}:y={TH - th}:w={wsl}:h={th}:"
                         f"color=0x{acc[1:]}@0.92:t=fill:"
                         f"enable='gte(t,{t0:.3f})'{nxt}")
            cur = nxt

    # ── captions / title burn-in ─────────────────────────────────────────────
    if ass_path:
        fd = f":fontsdir='{_esc(fontsdir)}'" if fontsdir else ""
        parts.append(f"{cur}subtitles='{_esc(str(ass_path))}'{fd}[vout]")
    else:
        parts.append(f"{cur}null[vout]")

    # ── audio: narration (+ music, DUCKED under speech) (+ sfx on top) ─────
    parts.append(f"[ac]aformat=sample_rates=44100:channel_layouts=stereo[narr]")
    if music_idx is not None:
        vol = float((plan.get("music") or {}).get("volume", 0.15))
        parts.append(
            f"[{music_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"volume={vol:.3f},atrim=duration={out_dur:.3f},"
            f"asetpts=PTS-STARTPTS[bgm0]")
        # DUCKING: the bed drops whenever the narrator speaks — music
        # breathes with the voice instead of sitting flat under it
        parts.append("[narr]asplit=2[n1][n2]")
        parts.append("[bgm0][n2]sidechaincompress=threshold=0.035:ratio=12:"
                     "attack=15:release=450[bgm]")
        parts.append("[n1][bgm]amix=inputs=2:duration=first:normalize=0[bed]")
    else:
        parts.append("[narr]anull[bed]")

    if sfx_places:
        # each kind summed (per placement: level + delay), then laid over
        # the bed — NOT ducked: whooshes are cut accents, they'd die under
        # sidechain compression
        kind_labels = []
        for kind, idx in sorted(sfx_ids.items()):
            uses = [t for t, k in sfx_places if k == kind]
            if not uses:
                continue
            split = "".join(f"[{kind}{j}]" for j in range(len(uses)))
            parts.append(f"[{idx}:a]asplit={len(uses)}{split}")
            for j, t in enumerate(uses):
                lvl = 0.5 if kind == "whoosh" else 0.6
                parts.append(f"[{kind}{j}]volume={lvl:.2f},"
                             f"adelay={int(t * 1000)}:all=1"
                             f"[{kind}p{j}]")
            labs = "".join(f"[{kind}p{j}]" for j in range(len(uses)))
            if len(uses) > 1:
                parts.append(f"{labs}amix=inputs={len(uses)}:"
                             f"duration=longest:normalize=0[{kind}sum]")
            else:
                parts.append(f"{labs}anull[{kind}sum]")
            kind_labels.append(f"[{kind}sum]")
        if len(kind_labels) > 1:
            parts.append("".join(kind_labels) +
                         f"amix=inputs={len(kind_labels)}:"
                         "duration=longest:normalize=0[sfxmix]")
        else:
            parts.append(f"{kind_labels[0]}anull[sfxmix]")
        parts.append("[bed][sfxmix]amix=inputs=2:duration=first:"
                     "normalize=0[aout]")
    else:
        parts.append("[bed]anull[aout]")

    cmd = (["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs,
            "-filter_complex", ";\n".join(parts),
            "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264",
            "-preset", "ultrafast" if preview else "veryfast",
            "-crf", "30" if preview else "21",
            "-c:a", "aac", "-b:a", "128k",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
            out_path])
    print(f"render: {dur:.1f}s -> {out_dur:.1f}s "
          f"({len(cuts)} cuts, {len(ramps)} ramps"
          f"{', ' + trans if fade else ''}, {len(clips)} b-roll, "
          f"{len(zooms)} zoom, {len(freeze_items)} freeze, "
          f"{len(callouts)} callout, "
          f"{'captions' if ass_path else 'no captions'}, "
          f"{'music' if music_idx is not None else 'no music'}"
          + (f", {len(sfx_places)} sfx" if sfx_places else "") + ")")
    if on_progress:
        prog = workdir / "ffmpeg_progress.txt"
        errf = workdir / "ffmpeg_stderr.log"
        at = cmd.index(out_path)
        cmd = cmd[:at] + ["-progress", str(prog), "-nostats"] + cmd[at:]
        _run_progress(cmd, prog, errf, out_dur, on_progress)
    else:
        _run(cmd)
    size_mb = os.path.getsize(out_path) / 1_048_576
    stats = {"source_dur": round(dur, 2), "out_dur": round(out_dur, 2),
             "removed": round(dur - out_dur, 2), "cuts": len(cuts),
             "broll": len(clips), "size_mb": round(size_mb, 2),
             "sfx": len(sfx_places)}
    # ── post-render CAPTION AUDIT: deterministic pixel check on the REAL
    #    file — accent-colored caption ink must never reach the bottom band
    #    (a vision model can miss this; measured pixels can't) ──────────────
    if cap and cap.get("enabled") and words_out and not preview:
        try:
            stats["audit"] = caption_audit(out_path, cap.get("color")
                                            or "#FFD54A", words_out, TW, TH)
        except Exception as e:              # noqa: BLE001 — audit never fails
            print(f"caption audit skipped: {str(e)[:120]}")
    return stats


def export_audio(source: str, plan: dict, words: list, out_path: str) -> dict:
    """/audio — narration only, EDITED like the video (cuts + speed ramps),
    mp3. Shares timeline.planner_mapper with render(), so the audio timing
    matches the picture exactly."""
    info = probe(source)
    dur = info["dur"]
    cuts = timeline.normalize(dur, timeline.snap_to_words(plan.get("cuts") or [],
                                                          words))
    mapper, _ = timeline.planner_mapper(plan, dur, cuts)
    pieces = mapper.pieces() or [[(0.0, dur, 1.0)]]
    parts, labels = [], []
    for k, ps in enumerate(pieces):
        if len(ps) == 1:
            a, b, rt = ps[0]
            parts.append(f"{_achain(info, a, b, rt)}[as{k}]")
        else:
            labs = []
            for j, (a, b, rt) in enumerate(ps):
                parts.append(f"{_achain(info, a, b, rt)}[ap{k}_{j}]")
                labs.append(f"[ap{k}_{j}]")
            parts.append("".join(labs) +
                         f"concat=n={len(ps)}:v=0:a=1[as{k}]")
        labels.append(f"[as{k}]")
    if mapper.fade and len(labels) > 1:
        # same seam math as the render's acrossfade chain: each transition
        # shortens the audio by `fade`, keeping picture and sound in sync
        for k in range(1, len(labels)):
            src_ = labels[0] if k == 1 else f"[xa{k - 1}]"
            dst = "[aout]" if k == len(labels) - 1 else f"[xa{k}]"
            parts.append(f"{src_}{labels[k]}acrossfade=d={mapper.fade}:"
                         f"c1=tri:c2=tri{dst}")
    else:
        parts.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[aout]")
    pathlib.Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    _run(["ffmpeg", "-y", "-v", "error", "-i", source,
          "-filter_complex", ";\n".join(parts), "-map", "[aout]",
          "-c:a", "libmp3lame", "-q:a", "3", out_path])
    return {"duration": mapper.out_dur,
            "size_mb": round(os.path.getsize(out_path) / 1_048_576, 2)}


def _achain(info: dict, a: float, b: float, rt: float) -> str:
    """one piece of edited narration: trim (or silence) + optional atempo"""
    if info["has_audio"]:
        c = f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=(PTS-STARTPTS)"
        if rt > 1.001:
            c += f",atempo={rt:.3f}"
        return c
    return (f"anullsrc=r=44100:cl=stereo,atrim=duration={(b - a) / rt:.3f},"
            f"asetpts=PTS-STARTPTS")


def build_thumb(source: str, at: float, text: str, workdir: pathlib.Path,
                out_png: pathlib.Path, font: str = "") -> bool:
    """/thumb — a real frame from the source with the HOOK line burned on in
    the caption style (the thumbnail is a frame, never an AI image)."""
    frame = workdir / "thumb_frame.png"
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, at):.3f}",
              "-i", source, "-frames:v", "1", str(frame)])
    except RuntimeError as e:
        print(f"thumb: frame failed ({str(e)[:120]})")
        return False
    if not frame.exists() or frame.stat().st_size < 500:
        return False
    d = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "json", str(frame)],
        capture_output=True, text=True, check=True).stdout)["streams"][0]
    w, h = int(d["width"]), int(d["height"])
    fam = font or "DejaVu Sans"
    size = round(min(w, h) * 0.085)
    words_ = str(text).strip().split()
    line1 = " ".join(words_[:4]).upper()
    line2 = " ".join(words_[4:8]).upper()
    body = line1 + (f"\\N{line2}" if line2 else "")
    ass = workdir / "thumb.ass"
    ass.write_text(f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Thumb,{fam},{size},&H00FFFFFF,&H00FFD54A,&H00111111,&H80000000,-1,0,0,0,100,100,1,0,1,{max(5, size // 8)},4,2,40,40,{round(h * 0.14)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:05.00,Thumb,,0,0,0,,{body}
""")
    fdir = workdir / "thumb_fonts"
    fdir.mkdir(exist_ok=True)
    fd = ""
    if font and ensure_font(font, fdir):
        fd = f":fontsdir='{_esc(str(fdir))}'"
    try:
        _run(["ffmpeg", "-y", "-v", "error", "-i", str(frame),
              "-vf", f"subtitles='{_esc(str(ass))}'{fd}", str(out_png)])
    except RuntimeError as e:
        print(f"thumb: burn failed ({str(e)[:120]})")
        return False
    return out_png.exists() and out_png.stat().st_size > 1000


def caption_audit(path: str, color: str, words_out: list,
                  w: int, h: int) -> list:
    """Deterministic post-render check: accent-colored caption ink in the
    bottom 6% of the REAL output = captions pushed off-frame (QA vision
    models sometimes miss exactly this). Samples word midpoints across the
    video; flags when ≥2 sampled frames show the accent colour down there.
    Returns offending times (empty = clean)."""
    try:
        rgb = tuple(int(str(color)[i:i + 2], 16) for i in (1, 3, 5))
    except (ValueError, IndexError):
        return []
    if not words_out:
        return []
    picks, step = [], max(1, len(words_out) // 8)
    for i in range(0, len(words_out), step):
        wd = words_out[i]
        t = (float(wd["s"]) + float(wd["e"])) / 2
        if 0.2 <= t:
            picks.append(t)
        if len(picks) >= 8:
            break
    bh = max(8, int(h * 0.06))
    bad = []
    for t in picks:
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.3f}",
                 "-i", str(path), "-frames:v", "1",
                 "-vf", f"crop={w}:{bh}:0:{h - bh}",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                capture_output=True, timeout=30, check=True)
        except (subprocess.SubprocessError, OSError):
            continue
        raw = r.stdout
        band = len(raw) // 3
        if not band:
            continue
        hits = sum(1 for i in range(0, len(raw) - 2, 3)
                   if abs(raw[i] - rgb[0]) <= 60
                   and abs(raw[i + 1] - rgb[1]) <= 60
                   and abs(raw[i + 2] - rgb[2]) <= 60)
        if hits >= band * 0.004:
            bad.append(round(t, 2))
    return bad if len(bad) >= 2 else []


_SHORT_POWER = {
    "why", "how", "never", "nobody", "secret", "truth", "exposed",
    "actually", "biggest", "worst", "best", "first", "last", "imagine",
    "discovered", "banned", "hidden", "mistake", "million", "billion",
    "everything", "nothing", "impossible", "dangerous", "crazy", "insane",
    "vanished", "exploded", "collapsed", "exactly", "proof", "warning",
}


def short_windows(words: list, duration: float, n: int = 2,
                  win: float = 24.0) -> list:
    """/shorts — pick n non-overlapping candidate windows (15-40s) whose
    words carry hook energy (questions, numbers, power words) + density.
    Deterministic, no model needed. Returns [(t0, t1)]."""
    if not words or duration < 12:
        return []
    win = max(15.0, min(win, duration))
    if duration <= win + 6:
        return [(0.0, round(duration, 1))]
    cands, t = [], 0.0
    while t + win <= duration + 0.01:
        ww = [w for w in words if t <= float(w.get("s") or 0) < t + win]
        if len(ww) >= 18:
            pw = sum(1 for w in ww
                     if str(w.get("w") or "").strip(".,!?'\"").lower()
                     in _SHORT_POWER)
            dg = sum(1 for w in ww if any(c.isdigit()
                                          for c in str(w.get("w") or "")))
            q = sum(1 for w in ww if "?" in str(w.get("w") or ""))
            cands.append((pw * 3 + dg * 2 + q * 4 + len(ww) / 30.0, t))
        t += 5.0
    picked = []
    for sc, t0 in sorted(cands, key=lambda x: (-x[0], x[1])):
        if len(picked) >= max(1, min(3, n)):
            break
        if any(min(t0 + win, p + win) - max(t0, p) > 0.15 * win
               for p in picked):
            continue
        picked.append(t0)
    return sorted((round(p, 1), round(min(duration, p + win), 1))
                  for p in picked)


def make_short(src: str, t0: float, t1: float, words: list,
               out: pathlib.Path, workdir: pathlib.Path,
               cap: dict = None, w: int = 1080, h: int = 1920) -> dict:
    """Vertical 9:16 repurpose of ONE window of a 16:9 (or any) video:
    blurred background + fitted centre + word captions for that window +
    fade-out audio. Real source only, $0, deterministic."""
    info = probe(src)
    d = max(2.0, float(t1) - float(t0))
    workdir.mkdir(parents=True, exist_ok=True)
    parts = [f"[0:v]trim=start={t0:.3f}:end={t1:.3f},"
             "setpts=PTS-STARTPTS,split=2[bg][fg]"]
    parts.append(f"[bg]scale={w}:{h}:force_original_aspect_ratio=increase,"
                 f"crop={w}:{h},gblur=sigma=22,eq=brightness=-0.08[bbg]")
    parts.append(f"[fg]scale={w}:{h}:force_original_aspect_ratio=decrease[fgf]")
    parts.append("[bbg][fgf]overlay=(W-w)/2:(H-h)/2:format=auto[v0]")
    if info.get("has_audio"):
        parts.append(f"[0:a]atrim=start={t0:.3f}:end={t1:.3f},"
                     f"asetpts=PTS-STARTPTS,"
                     f"afade=t=out:st={max(0.0, d - 0.35):.3f}:d=0.35[a0]")
    else:
        parts.append(f"anullsrc=r=44100:cl=stereo,atrim=duration={d:.3f}[a0]")

    win_words = []
    for wd in words or []:
        try:
            s = float(wd["s"]) - t0
            e = float(wd["e"]) - t0
        except (TypeError, KeyError, ValueError):
            continue
        if e <= 0.05 or s >= d - 0.05:
            continue
        win_words.append({"w": wd["w"], "s": round(max(0.0, s), 2),
                          "e": round(min(d, e), 2)})
    fd = ""
    if win_words and (cap is None or cap.get("enabled", True)):
        cap = dict(cap or {"enabled": True}, enabled=True)
        cap.setdefault("color", "#FFD54A")
        if cap.get("font"):
            got = ensure_font(cap["font"], workdir / "fonts")
            if got:
                cap = dict(cap, _font=got)
                fd = f":fontsdir='{_esc(str(workdir / 'fonts'))}'"
        ass = workdir / "short.ass"
        ass.write_text(build_ass(win_words, cap, None, w, h, d))
        parts.append(f"[v0]subtitles='{_esc(str(ass))}'{fd}[vout]")
    else:
        parts.append("[v0]null[vout]")

    cmd = (["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-i", str(src), "-filter_complex", ";\n".join(parts),
            "-map", "[vout]", "-map", "[a0]",
            "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-c:a", "aac", "-b:a", "160k", "-t", f"{d:.3f}",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)])
    _run(cmd)
    if not out.exists() or out.stat().st_size < 10000:
        raise RuntimeError("short encode produced no file")
    return {"path": str(out), "dur": round(d, 2),
            "words": len(win_words)}


if __name__ == "__main__":
    # local smoke test: renderv.py source plan.json words.json out.mp4
    src, plan_f, words_f, out = sys.argv[1:5]
    plan = json.load(open(plan_f))
    words = json.load(open(words_f))
    stats = render(src, plan, words, out, pathlib.Path("work"))
    print(json.dumps(stats))
