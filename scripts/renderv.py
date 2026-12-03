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
from captions import build_ass, words_to_output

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


def stock_query(prompt: str) -> str:
    """3-8 literal words for a stock-footage search."""
    import re
    words = [w for w in re.sub(r"[^\w'\-]+", " ", prompt).split()
             if w.lower() not in _STYLE_DROP][:8]
    return " ".join(words) or prompt[:60]


def build_stock_clip(path: str, d: float, info: dict,
                     out: pathlib.Path) -> None:
    """Normalize real footage to source dims/duration: center-crop to frame,
    loop if shorter than the window, drop its audio, crossfade the edges."""
    w, h, fps = info["w"], info["h"], info["fps"]
    vf = (f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
          f"setsar=1,fps={fps:.3f},format=yuv420p,"
          f"fade=t=in:st=0:d=0.25,"
          f"fade=t=out:st={max(0.0, d - 0.25):.3f}:d=0.25")
    _run(["ffmpeg", "-y", "-stream_loop", "-1", "-i", path, "-vf", vf,
          "-t", f"{d:.3f}", "-an",
          "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", str(out)])


def gather_broll(items: list, workdir: pathlib.Path, info: dict) -> dict:
    """Resolve each B-roll item to an overlay clip:
    real stock VIDEO -> stock PHOTO (Ken-Burns) -> AI-generated still.
    Any step failing just drops to the next — never fatal."""
    if not items:
        return {}
    workdir.mkdir(parents=True, exist_ok=True)
    clips, imgs = {}, {}
    try:
        import media                      # stock video/photo/quote fetchers
    except ImportError:
        media = None
    for i, item in enumerate(items):
        d = float(item.get("dur", 4.0))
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
                    build_stock_clip(vid["path"], d, info, clip)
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
    return clips


def build_broll_clips(items, images, info, workdir: pathlib.Path) -> dict:
    """Ken-Burns clip per B-roll item: {index: clip_path}."""
    clips = {}
    w, h, fps = info["w"], info["h"], info["fps"]
    hw, hh = min(w * 2, w + 1080), min(h * 2, h + 1080)   # zoom headroom, capped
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


def render(source: str, plan: dict, words: list, out_path: str,
           workdir: pathlib.Path, music_path: str = None,
           on_progress=None, notify=None) -> dict:
    """on_progress(pct, elapsed, eta) — encode progress (throttled).
    notify(text) — phase-change messages (B-roll fetching etc)."""
    info = probe(source)
    dur = info["dur"]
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
    broll_items = plan.get("broll") or []
    if broll_items and notify:
        notify(f"📼 fetching real stock footage for "
               f"{len(broll_items)} shot(s)…")
    clips = gather_broll(broll_items, workdir, info)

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
    ass_path = None
    if (cap and cap.get("enabled") and words_out) or title or statements:
        ass_path = workdir / "captions.ass"
        ass_path.write_text(build_ass(words_out, cap, title,
                                      info["w"], info["h"], out_dur,
                                      statements=statements))

    # ── inputs: 0 = source, 1..n = broll clips, then optional music ─────────
    inputs = ["-i", source]
    clip_ids = {}
    for idx, (i, clip) in enumerate(sorted(clips.items()), start=1):
        clip_ids[i] = idx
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
    cur = "[vc]"

    # ── B-roll overlays on the OUTPUT timeline ──────────────────────────────
    for i, item in enumerate(broll_items):
        if i not in clip_ids:
            continue
        so = map_t(float(item["at"]))
        eo = map_t(min(dur, float(item["at"]) + float(item.get("dur", 4.0))))
        if eo - so < 0.4:
            continue
        nxt = f"[ov{i}]"
        parts.append(f"[{clip_ids[i]}:v]setpts=PTS-STARTPTS+{so:.3f}*TB[b{i}]")
        parts.append(f"{cur}[b{i}]overlay=0:0:"
                     f"enable='between(t,{so:.3f},{eo:.3f})'{nxt}")
        cur = nxt

    # ── captions / title burn-in ───────────────────────────────────────────
    if ass_path:
        parts.append(f"{cur}subtitles='{_esc(str(ass_path))}'[vout]")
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
