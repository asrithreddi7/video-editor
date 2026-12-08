#!/usr/bin/env python3
"""editor.py — one GitHub Actions run = one poll cycle of the video editor.

Flow (all state in the PRIVATE repo, videos never stored anywhere):
  new video  → download (local Bot API, no size cap) → transcribe (local
               Whisper) → AI edit plan → sent back with ✅ / 🗑️ buttons
  any text   → appended to the instruction history, plan regenerated and
               the plan message re-edited (the "editor tab" conversation)
  ✅ render  → re-download by file_id → ffmpeg executes the plan → finished
               MP4 sent back
  🗑 cancel  → session dropped

Failed renders go back to awaiting with the reason — one tap retries.
"""

import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import traceback

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import plan as planner  # noqa: E402
import captions  # noqa: E402
import renderv  # noqa: E402
import state  # noqa: E402
import tg  # noqa: E402
import timeline  # noqa: E402
import transcribe  # noqa: E402

WORK = pathlib.Path(os.environ.get("WORK_DIR", "work"))
MUSIC = str(SCRIPTS.parent / "assets" / "music.mp3")
OWNER = int(os.environ.get("TG_CHAT", "0") or 0)
STALE_RENDER_S = 15 * 60

HELP = (
    "🎬 *Video editor* — send me a video (any size), I'll come back with an "
    "edit plan.\n\n"
    "• Reply in plain English to change it — as many rounds as you like, "
    "even after a render (then tap ✅ to render the new version)\n"
    "• ✅ Render it → finished MP4 comes back here\n"
    "• `/make <topic> [as a female voice]` → no video? I write the script, "
    "narrate it (pick the voice) and build a plan from REAL footage — then "
    "you ✅\n"
    "• `/preview` → fast low-res DRAFT of the plan so you can approve the "
    "cut before the final render\n"
    "• `/shorts [n]` → split this video into n (≤3) vertical 9:16 clips at "
    "its highest-energy moments\n"
    "• `/srt` → subtitles file (edit-timed) · `/audio` → the narration, "
    "cut like the video · `/thumb [secs] [text]` → thumbnail frame\n"
    "• `/undo [N]` → take back your last change (or restore #N) · "
    "`/history` → numbered plan history\n"
    "• 🗑 cancel → throw the session away\n\n"
    "Commands: /make  /preview  /shorts  /srt  /audio  /thumb  /undo  "
    "/history  /new  /status  /cancel  /help"
)

MAKE_SYSTEM = (
    "You write scripts for short vertical videos (45-75 seconds, spoken "
    "aloud by one narrator, no music cues, no stage directions). "
    "Answer EXACTLY as JSON: "
    '{"voice":"male"|"female","lines":["line one", "..."]}'
    " Rules: 6-10 lines, 110-170 words total; line 1 is a scroll-stopping "
    "hook that states the surprising fact or conflict outright; every line "
    "is natural spoken English (contractions fine), one sentence or clause "
    "each, no emojis, no hashtags, no 'in this video', never ask to like "
    "or subscribe; include concrete checkable facts — real names, numbers, "
    "dates, places — because the editor searches stock footage and source "
    "pages for exactly those nouns; close on a thought that lands, not a "
    "call to action. voice = the narrator gender that suits the topic "
    "(male unless told otherwise)."
)


def fmt_t(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def extract_frames(src: pathlib.Path, dur: float, n: int = 8) -> list:
    """Evenly spaced stills as base64 JPEGs — the planner's 'eyes'.

    Downscaled to 384px wide (cheap for a vision model). Never fatal: if
    ffmpeg or the frames fail, the plan just runs transcript-only.
    """
    try:
        outdir = WORK / "frames"
        if outdir.exists():
            for old in outdir.glob("*.jpg"):
                old.unlink()
        outdir.mkdir(parents=True, exist_ok=True)
        fps = max(0.01, n / max(dur, 1.0))
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", str(src),
             "-vf", f"fps={fps:.6f},scale=384:-2",
             "-frames:v", str(n), "-q:v", "5", str(outdir / "f%02d.jpg")],
            capture_output=True, text=True, check=True)
        return [base64.b64encode(f.read_bytes()).decode()
                for f in sorted(outdir.glob("*.jpg"))][:n]
    except Exception as e:  # noqa: BLE001
        print(f"WARN frame extraction failed: {str(e)[:200]}")
        return []


# ── plan message ─────────────────────────────────────────────────────────────
def plan_text(sess: dict) -> str:
    p = sess["plan"]
    lines = [f"🎬 *{sess['name']}* — {fmt_t(sess['duration'])}", ""]
    if p.get("summary"):
        lines.append(f"_{p['summary']}_")
        lines.append("")
    removed = sum(c["end"] - c["start"] for c in p["cuts"])
    lines.append(f"✂️ *Cuts:* {len(p['cuts'])} ({fmt_t(removed)} removed)")
    for c in p["cuts"][:8]:
        lines.append(f"   • {fmt_t(c['start'])}–{fmt_t(c['end'])} {c['why']}")
    if len(p["cuts"]) > 8:
        lines.append(f"   +{len(p['cuts']) - 8} more")
    cap = p.get("captions")
    if cap:
        words_pc = int(cap.get("words") or 0)
        pace = f"{words_pc} words/caption" if words_pc else "auto pace"
        lines.append(f"🅰 *Captions:* on · {pace} · {cap['color']}"
                     f"{', ALL CAPS' if cap.get('all_caps') else ''}"
                     f"{', ' + cap['font'] if cap.get('font') else ''}")
    else:
        lines.append("🅰 *Captions:* off")
    if p.get("title"):
        t = p["title"]
        lines.append(f"🏷 *Title card:* \"{t['text']}\" @ {fmt_t(t['at'])}")
    if p.get("broll"):
        pages = sum(1 for b in p["broll"] if b.get("type") == "page")
        extra = f" · {pages} page shot(s)" if pages else ""
        lines.append(f"🎞 *B-roll:* {len(p['broll'])} shots{extra}")
    if p.get("statements"):
        lines.append(f"📜 *Statements:* {len(p['statements'])} cards")
    lines.append(f"📐 *Format:* {p.get('format', 'source')}")
    m = p.get("music") or {}
    if m.get("track") == "ambient":
        lines.append(f"🎵 *Music:* ambient {int(m['volume'] * 100)}%")
    else:
        lines.append("🎵 *Music:* none")
    if sess.get("instructions"):
        lines.append(f"\n💬 {len(sess['instructions'])} change(s) applied")
    lines.append("\nReply here with any changes — or tap below.")
    if cap and not int(cap.get("words") or 0):
        lines.append("\n❓ *How many words per caption?* Tap 3w–7w below, "
                     "or ✨AI for my recommended pace.")
    return "\n".join(lines)


def plan_markup(sess: dict = None):
    rows = [[{"text": "✅ Render it", "callback_data": "ed:render"}],
            [{"text": "🗑 Cancel", "callback_data": "ed:cancel"}]]
    p = (sess or {}).get("plan") or {}
    cap = p.get("captions")
    if cap:
        # how many words per caption? 3/4/5/6/7 or let the AI choose
        rows.insert(1, [
            {"text": f"{n}w", "callback_data": f"ed:cw:{n}"} for n in (3, 4, 5, 6, 7)
        ] + [{"text": "✨AI", "callback_data": "ed:cw:0"}])
    rows.append([
        {"text": "9:16", "callback_data": "ed:fmt:9:16"},
        {"text": "16:9", "callback_data": "ed:fmt:16:9"},
        {"text": "orig", "callback_data": "ed:fmt:source"},
    ])
    return tg.keyboard(rows)


def record_plan(sess: dict) -> None:
    """Snapshot (instructions, plan) after every plan change — powers
    /history and /undo N. Keeps the last 12 entries."""
    h = sess.setdefault("history", [])
    h.append({"instructions": list(sess.get("instructions") or []),
              "plan": sess.get("plan"), "at": time.time()})
    del h[:-12]


def push_plan_message(sess: dict, chat_id: int) -> None:
    text = plan_text(sess)
    if sess.get("plan_msg_id"):
        try:
            tg.call("editMessageText", {
                "chat_id": chat_id, "message_id": sess["plan_msg_id"],
                "text": text, "parse_mode": "Markdown",
                "reply_markup": plan_markup(sess)})
            return
        except tg.TGError as e:
            if "message is not modified" in str(e):
                return
            print(f"WARN editMessageText: {e} — sending fresh")
            sess.pop("plan_msg_id", None)
    r = tg.call("sendMessage", {"chat_id": chat_id, "text": text,
                                "parse_mode": "Markdown",
                                "reply_markup": plan_markup(sess)})
    sess["plan_msg_id"] = r["message_id"]


# ── handlers ────────────────────────────────────────────────────────────────
def pick_video(msg: dict):
    for key in ("video", "video_note", "animation"):
        if msg.get(key):
            v = msg[key]
            return v.get("file_id"), v.get("file_name") or f"{key}.mp4"
    doc = msg.get("document") or {}
    mime = doc.get("mime_type", "")
    if doc and (mime.startswith("video/") or doc.get("file_name", "")
                .lower().endswith((".mp4", ".mov", ".mkv", ".webm", ".m4v"))):
        return doc.get("file_id"), doc.get("file_name") or "video.mp4"
    return None, None


def handle_video(msg: dict, chat_id: int) -> None:
    file_id, name = pick_video(msg)
    if not file_id:
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "Send me a video file 📹 "
                                        "(any length — up to 2 GB)"})
        return
    if state.load_session(chat_id) and \
            state.load_session(chat_id).get("src_msg_id") == msg["message_id"]:
        return  # already ingested (offset was rewound)

    tg.call("sendChatAction", {"chat_id": chat_id, "action": "record_video"})
    size_mb = ((msg.get("video") or msg.get("document") or {})
               .get("file_size") or 0) / 1_048_576
    if size_mb > 5:
        tg.call("sendMessage", {
            "chat_id": chat_id,
            "text": f"📥 {name} · {size_mb:.0f} MB — downloading…"})
    print(f"ingest: {name} ({size_mb:.0f} MB)")
    WORK.mkdir(exist_ok=True)
    src = WORK / "source" / (name.replace("/", "_")[:80])
    src.parent.mkdir(parents=True, exist_ok=True)
    tg.download(file_id, str(src))

    info = renderv.probe(str(src))
    print(f"probe: {info['w']}x{info['h']} {info['fps']:.0f}fps "
          f"{info['dur']:.1f}s")
    tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    tg.call("sendMessage", {
        "chat_id": chat_id,
        "text": f"🎤 transcribing · {fmt_t(info['dur'])} of speech "
                "(Whisper large-v3-turbo)…"})
    tr = transcribe.transcribe(str(src), str(WORK / "words.json"))
    print(f"transcribed {len(tr['words'])} words ({tr['language']})")

    tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    frames = extract_frames(src, info["dur"])
    print(f"{len(frames)} stills for the vision planner")
    tg.call("sendMessage", {
        "chat_id": chat_id,
        "text": "🧠 planning the edit — cuts, captions, B-roll "
                "(this takes a minute)…"})

    # optional extras, each never fatal: real sourced quotes (Wikiquote et al)
    # and TRUE VIDEO vision (Gemini Files API — the model watches the video)
    quotes, video_uri = [], None
    try:
        import media
        kws = media.keywords(" ".join(l["text"] for l in tr["lines"])[:6000], 8)
        quotes = media.find_statements(kws)
        print(f"{len(quotes)} statements found for '{kws}'")
    except Exception as e:  # noqa: BLE001
        print(f"WARN statements: {str(e)[:160]}")
    if src.stat().st_size <= planner.MAX_VIDEO_MB * 1048576:
        video_uri = planner.upload_video(str(src))
    p = planner.build_plan(tr, info["dur"], [], frames=frames,
                           quotes=quotes, video=video_uri,
                           words=tr["words"])

    sess = {
        "status": "awaiting",
        "src_msg_id": msg["message_id"],
        "file_id": file_id,
        "name": name,
        "duration": info["dur"],
        "info": info,
        "words": tr["words"],
        "lines": tr["lines"],
        "instructions": [],
        "frames": frames,
        "quotes": quotes,
        "video_uri": video_uri,
        "plan": p,
        "plan_msg_id": None,
        "created": time.time(),
        "updated": time.time(),
    }
    record_plan(sess)
    state.save_session(chat_id, sess)
    push_plan_message(sess, chat_id)
    state.save_session(chat_id, sess)
    state.push(f"session created: {name}")
    print(f"plan sent for {name}")


def handle_make(topic: str, chat_id: int, voice: str = None,
                auto_render: bool = False, fmt: str = None) -> None:
    """/make <topic> — topic IN, ordinary session OUT.

    script (LLM ring) → narration (Kokoro → edge-tts → Piper) → Whisper
    word timings on the generated audio → REAL stock footage from the
    topic's own nouns → one muxed 1080×1920 source video → then the
    EXACT same plan/confirm/render loop as an uploaded video. The built
    source is sent back to the chat once so its file_id persists (the
    normal storage rule: videos live only as Telegram file_ids)."""
    sess = state.load_session(chat_id)
    if sess and sess.get("status") == "rendering":
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "⏳ still rendering — hold on"})
        return

    def step(text: str) -> None:
        tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        tg.call("sendMessage", {"chat_id": chat_id, "text": text})

    replacing = " (replacing the current session)" if sess else ""
    step(f"✍️ writing a script — “{topic[:60]}”…{replacing}")

    # 1. script from the same rotating LLM ring as the planner
    #    (retry: a weak ring member can answer in prose/'OK'/off-topic
    #     text instead of a script — each retry also rotates the ring)
    data, lines, last = None, [], ""
    for attempt in range(5):
        try:
            raw = planner.complete(MAKE_SYSTEM, f"Topic: {topic}",
                                    temperature=0.75).strip()
            # SAME repair ladder as the edit planner (fences, Python repr,
            # quote-swap) — a script answer with single-quoted JSON used
            # to burn an entire attempt on a recoverable parse error
            data = planner._parse_json(raw)
            if not isinstance(data, dict):
                raise ValueError(f"no JSON object in response: {raw[:80]!r}")
            lines = [str(l).strip() for l in (data.get("lines") or [])
                     if str(l).strip()]
            if len(lines) < 2:
                raise ValueError("fewer than 2 lines in script")
            # CONTENT GATE: the script must be about the topic — ring
            # members occasionally answer 'OK' or serve unrelated cached
            # text; a script that never names a topic word never ships.
            topic_words = [w for w in re.findall(r"[a-z0-9']+", topic.lower())
                           if len(w) >= 4]
            joined = " ".join(lines).lower()
            if topic_words and not any(w in joined for w in topic_words):
                raise ValueError("script never mentions the topic "
                                 f"({', '.join(topic_words[:3])})")
            break
        except Exception as ex:          # noqa: BLE001
            last = str(ex)[:200]
            data = None
            print(f"make script attempt {attempt + 1}: {last}")
    if not data or len(lines) < 2:
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": f"❌ script failed after retries: "
                                        f"{last or 'unknown'} — send "
                                        "/make again"})
        return
    g = str(voice or data.get("voice") or "male").lower()
    voice = "af_heart" if (g.startswith("f") or g.startswith("af")) \
        else "am_fenrir"
    slug = re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")[:40] \
        or "make"
    name = f"make_{slug}.mp4"
    src = WORK / "source" / name
    src.parent.mkdir(parents=True, exist_ok=True)
    wav = src.with_suffix(".wav")

    # 2. narration — voice ring, never fatal per engine
    step(f"🎙️ narrating — {voice} (Kokoro → edge-tts → Piper)…")
    res = None
    try:
        import narrate
        res = narrate.narrate({"lines": lines, "voice": voice}, wav)
    except Exception as ex:          # noqa: BLE001
        print(f"narrate failed: {str(ex)[:200]}")
    if not res:
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "❌ no voice engine worked (Kokoro, "
                                        "edge-tts, Piper) — send /make again "
                                        "in a few minutes"})
        return

    # 3. REAL base footage from the topic's nouns (never AI imagery).
    #    COLLAGE: up to two real search angles (the topic itself, then the
    #    script's own nouns) — the base becomes a sequence of shots instead
    #    of one clip looping for a minute (one weak clip used to poison
    #    the WHOLE video; QA caught its watermark at 0:57).
    step("🎞️ finding REAL footage for the base…")
    import media
    try:
        q = renderv.stock_query(topic)
    except Exception:                                # noqa: BLE001
        q = topic
    queries = [q]
    try:
        q2 = media.keywords(" ".join(lines)[:1500], 4)
        if q2 and q2.lower() != q.lower():
            queries.append(q2)
    except Exception:                                # noqa: BLE001
        pass
    vids, seen_paths = [], set()
    for qq in queries:
        try:
            hit = media.find_video(qq, WORK)
        except Exception as ex:                      # noqa: BLE001
            print(f"make stock video: {str(ex)[:120]}")
            hit = None
        if hit and hit.get("path") and hit["path"] not in seen_paths:
            seen_paths.add(hit["path"])
            vids.append(hit)
    img = None
    if not vids:
        try:
            img = media.find_image(q, WORK)
        except Exception as ex:                      # noqa: BLE001
            print(f"make stock image: {str(ex)[:120]}")
            img = None
    if not vids and not img:
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": f"❌ no real footage found for "
                                        f"{q!r} — send /make with a "
                                        "different topic"})
        return

    # 4. mux: base footage (looped/cropped to 1080×1920) + narration = source
    dur = float(res["duration"])
    base_media, src_desc = None, "stock"
    if len(vids) >= 2:
        # two+ shots: cut 8s segments into a block, then loop the block
        segs = []
        for n, v in enumerate(vids[:3]):
            segp = src.with_name(f"base_seg{n}.mp4")
            try:
                renderv.build_stock_clip(v["path"], 8.0,
                                         {"w": 1080, "h": 1920, "fps": 30.0},
                                         segp, start=float(v.get("start") or 0))
                segs.append(segp)
            except Exception as ex:                  # noqa: BLE001
                print(f"make base segment {n} failed: {str(ex)[:120]}")
        if len(segs) >= 2:
            lst = src.with_name("base_block.txt")
            lst.write_text("".join(f"file '{p.resolve()}'\n" for p in segs))
            block = src.with_name("base_block.mp4")
            try:
                r = subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-f", "concat",
                     "-safe", "0", "-i", str(lst), "-c", "copy",
                     str(block)], capture_output=True, text=True, timeout=300)
                if r.returncode == 0 and block.exists() and \
                        block.stat().st_size > 10000:
                    base_media = block
                    src_desc = " + ".join(
                        (v.get("source") or "stock") for v in vids[:3])
                    print(f"make: base collage block from {len(segs)} shots")
            except Exception as ex:                  # noqa: BLE001
                print(f"make base block failed: {str(ex)[:120]}")
    if base_media:
        head = ["-stream_loop", "-1", "-i", str(base_media)]
    elif vids:
        head = ["-stream_loop", "-1", "-i", vids[0]["path"]]
        src_desc = vids[0].get("source") or "stock"
    else:
        head = ["-loop", "1", "-i", img["path"]]
        src_desc = img.get("source") or "stock"
    vf = ("scale=1080:1920:force_original_aspect_ratio=increase,"
          "crop=1080:1920,fps=30")   # identity for a pre-built collage block
    cmd = (["ffmpeg", "-y", "-v", "error"] + head + ["-i", str(wav),
           # EXPLICIT maps: default selection would take the STOCK clip's
           # own soundtrack (old film noise) over the narration
           "-map", "0:v:0", "-map", "1:a:0",
           "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
           "-crf", "21", "-pix_fmt", "yuv420p", "-c:a", "aac",
           "-b:a", "160k", "-t", f"{dur:.2f}",
           "-movflags", "+faststart", str(src)])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as ex:          # noqa: BLE001
        r = None
        print(f"make mux failed: {str(ex)[:200]}")
    if r is None or r.returncode != 0 or not src.exists():
        err = (r.stderr or "")[-300:] if r else ""
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": f"❌ building the base failed: "
                                        f"{err or 'ffmpeg'}"})
        return

    # 5. from here it is an ordinary session: transcribe → frames → plan
    step("🎤 transcribing the narration (word timings)…")
    info = renderv.probe(str(src))
    tr = transcribe.transcribe(str(src), str(WORK / "words.json"))
    # SANITY GUARD: generated audio occasionally makes Whisper hallucinate
    # ("I'm I'm I'm" loops → 16 words). The script is KNOWN — if the
    # transcript captures less than half of it, transcribe once more.
    expect = sum(len(str(l).split()) for l in lines)
    if len(tr["words"]) < max(6, expect // 2):
        print(f"whisper looked wrong ({len(tr['words'])}w vs ~{expect}w "
              "expected) — retrying")
        tr = transcribe.transcribe(str(src), str(WORK / "words.json"))
    print(f"make: {name} {info['dur']:.1f}s, {len(tr['words'])} words "
          f"(script ~{expect})")

    frames = extract_frames(src, info["dur"])
    quotes = []
    try:
        kws = media.keywords(" ".join(l["text"]
                                      for l in tr["lines"])[:6000], 8)
        quotes = media.find_statements(kws)
        print(f"{len(quotes)} statements found for {kws}")
    except Exception as ex:          # noqa: BLE001
        print(f"WARN statements: {str(ex)[:160]}")
    video_uri = None
    if src.stat().st_size <= planner.MAX_VIDEO_MB * 1048576:
        try:
            video_uri = planner.upload_video(str(src))
        except Exception as ex:      # noqa: BLE001
            print(f"WARN video upload: {str(ex)[:160]}")

    step("🧠 planning the edit — cuts, captions, B-roll (a minute)…")
    p = planner.build_plan(tr, info["dur"], [], frames=frames,
                            quotes=quotes, video=video_uri,
                            words=tr["words"])

    # 6. persist the built source: send it once, keep its file_id (the
    #    same storage rule as uploaded videos — no bytes in the state repo)
    file_id = None
    try:
        tg.call("sendChatAction", {"chat_id": chat_id,
                                    "action": "upload_video"})
        sent = tg.send_video(chat_id, str(src),
                             caption=f"🧱 base footage ({src_desc}) + "
                                     f"{voice} narration — the plan below "
                                     "edits this")
        file_id = (sent.get("video") or {}).get("file_id")
    except Exception as ex:          # noqa: BLE001
        print(f"WARN base video send: {str(ex)[:200]}")

    sess = {
        "status": "awaiting",
        "src_msg_id": None,
        "file_id": file_id,
        "name": name,
        "title": topic,
        "made": {"topic": topic, "voice": voice, "script": lines},
        "duration": info["dur"],
        "info": info,
        "words": tr["words"],
        "lines": tr["lines"],
        "instructions": [],
        "frames": frames,
        "quotes": quotes,
        "video_uri": video_uri,
        "plan": p,
        "plan_msg_id": None,
        "created": time.time(),
        "updated": time.time(),
    }
    if fmt in ("9:16", "16:9", "source"):
        sess["plan"]["format"] = fmt
    record_plan(sess)
    state.save_session(chat_id, sess)
    push_plan_message(sess, chat_id)
    state.save_session(chat_id, sess)
    state.push(f"/make session: {topic[:60]}")
    print(f"/make plan sent for {topic!r}")
    if auto_render:
        # TrendAgent path: the proposal tap WAS the approval — render now.
        # The plan message above stays as the editable record (reply to
        # change it, tap ✅ to re-render a new version).
        print("auto-render: starting")
        do_render(sess, chat_id)


def handle_export(cmd: str, text: str, sess: dict, chat_id: int) -> None:
    """Packager exports: /srt (subtitles), /audio (edited narration),
    /thumb (hook frame as a photo). All use the SAME mapper as the render,
    so exports match the finished video exactly."""
    plan = sess.get("plan") or {}
    words = sess.get("words") or []
    dur = float(sess.get("duration") or 0)
    name = sess.get("name") or "video"
    try:
        tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        WORK.mkdir(exist_ok=True)
        src = WORK / "source" / name.replace("/", "_")[:80]
        if not (src.exists() and src.stat().st_size > 0):
            src = WORK / "render_src.mp4"
            tg.download(sess["file_id"], str(src))
        cuts = timeline.normalize(dur,
                                  timeline.snap_to_words(plan.get("cuts") or [],
                                                         words))

        if cmd == "/srt":
            if not words:
                tg.call("sendMessage", {"chat_id": chat_id,
                                        "text": "no transcript for this "
                                                "video yet — render once "
                                                "first"})
                return
            m, _ = timeline.planner_mapper(plan, dur, cuts)
            wout = captions.words_to_output(words, cuts, mapper=m)
            srt = captions.build_srt(wout, m.out_dur)
            if not srt.strip():
                raise RuntimeError("empty transcript")
            f = WORK / "export.srt"
            f.write_text(srt)
            tg.send_file(chat_id, str(f), "document",
                         caption=f"📄 {name} — {srt.count(' --> ')} cues, "
                                 f"edit-timed ({fmt_t(m.out_dur)})")
            print(f"export: srt {f.stat().st_size}B, "
                  f"{srt.count(' --> ')} cues")

        elif cmd == "/audio":
            if not words:
                raise RuntimeError("no transcript — cannot edit audio")
            out = WORK / "export_audio.mp3"
            st = renderv.export_audio(str(src), plan, words, str(out))
            tg.send_file(chat_id, str(out), "audio",
                         caption=f"🎙 {name} — narration, cut+ramped like "
                                 f"the video ({fmt_t(st['duration'])}, "
                                 f"{st['size_mb']} MB)")
            print(f"export: audio {st['size_mb']}MB / "
                  f"{st['duration']}s")

        elif cmd == "/thumb":
            # /thumb            → hook frame + first script line
            # /thumb 12.5 text  → frame at 12.5s + given headline
            args = text.split(None, 1)[1:] if len(text.split(None, 1)) > 1 else []
            at, head = None, ""
            if args:
                mm = re.match(r"^(\d+(?:\.\d+)?)\s*(.*)$", args[0])
                if mm:
                    at = float(mm.group(1))
                    head = mm.group(2).strip()
            if at is None:
                at = words[0]["s"] if words else 1.0
                at += 0.6
            if not head:
                lines = sess.get("lines") or []
                head = (lines[0] if lines else plan.get("summary") or name)
            out = WORK / "thumb.png"
            ok = renderv.build_thumb(str(src), at, head, WORK, out,
                                     font=(plan.get("captions") or {}).get("font") or "")
            if not ok:
                raise RuntimeError("could not grab a frame")
            tg.send_file(chat_id, str(out), "photo",
                         caption=f"🖼 {name} thumbnail · frame at {fmt_t(at)}")
            print(f"export: thumb at {at}s")

    except Exception as e:
        print(f"export {cmd} failed: {e}")
        try:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": f"❌ {cmd} failed: "
                                            f"{str(e)[:200]}"})
        except Exception:
            pass


def handle_text(msg: dict, chat_id: int) -> None:
    text = (msg.get("text") or "").strip()
    if not text:
        return
    sess = state.load_session(chat_id)

    if text.startswith(("/help", "/start")):
        tg.call("sendMessage", {"chat_id": chat_id, "text": HELP,
                                "parse_mode": "Markdown"})
        return
    if text.startswith(("/status",)):
        if sess:
            tg.call("sendMessage", {"chat_id": chat_id, "text":
                                    f"session: {sess['name']} — "
                                    f"*{sess['status']}* — "
                                    f"{len(sess.get('instructions', []))} change(s)",
                                    "parse_mode": "Markdown"})
        else:
            tg.call("sendMessage", {"chat_id": chat_id, "text": "no active session"})
        return
    if text.startswith(("/cancel", "/new")):
        if sess:
            state.drop(state.session_path(chat_id))
            state.push("session cancelled")
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "session dropped — send a new video 📹"})
        return
    if text.startswith("/make"):
        parts = re.split(r"\s+", text, maxsplit=1)
        topic = parts[1].strip() if len(parts) > 1 else ""   # /make@Bot t
        # VOICE PICK: "/make <topic> as a female voice" / "voice=female"
        vpick = None
        m = re.search(r"\s+voice\s*=\s*(female|male)\s*$", topic, re.I)
        if not m:
            m = re.search(r"[\s,]+(?:as|with|in)\s+(?:a\s+|an\s+)?"
                          r"(female|male|woman|man|girl|boy)"
                          r"\s*(?:voice|tone|voiceover)?\s*$",
                          topic, re.I)
        if m:
            vpick = ("female" if m.group(1).lower()
                     in ("female", "woman", "girl") else "male")
            topic = topic[:m.start()].strip(" ,.-")
        if not topic:
            tg.call("sendMessage", {"chat_id": chat_id, "text":
                                    "usage: `/make <topic> [as a "
                                    "female/male voice]`\n\n"
                                    "e.g. `/make the 1958 Greenland "
                                    "hydrogen bomb as a female voice` — "
                                    "I write the script, narrate it and "
                                    "build the plan from REAL footage",
                                    "parse_mode": "Markdown"})
            return
        handle_make(topic, chat_id, voice=vpick)
        return

    # ── /preview — fast low-res DRAFT of the current plan (approve the cut
    #    before paying for a full-quality render) ────────────────────────────
    if text.startswith("/preview"):
        if not sess:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no active session"})
            return
        if sess["status"] == "rendering":
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "⏳ still rendering — hold on"})
            return
        if sess["status"] == "cancelled" or not sess.get("plan"):
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no plan yet — send a video "
                                            "first"})
            return
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "👀 DRAFT render — half resolution, "
                                        "fast…"})
        do_render(sess, chat_id, preview=True)
        return

    # ── /shorts [n] — auto-split a rendered video into 9:16 shorts at the
    #    highest-energy moments (transcript-scored, deterministic) ──────────
    if text.startswith("/shorts"):
        if not sess:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no active session"})
            return
        if sess["status"] == "rendering":
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "⏳ still rendering — hold on"})
            return
        words = sess.get("words") or []
        if not words:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no transcript yet — render "
                                            "once first"})
            return
        sp = text.split()
        try:
            n = int(sp[1]) if len(sp) > 1 else 2
        except ValueError:
            n = 2
        dur = float(sess.get("duration") or 0)
        wins = renderv.short_windows(words, dur, n=max(1, min(3, n)))
        if not wins:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "too little transcript to "
                                            "split"})
            return
        try:
            tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
            src = WORK / "source" / sess["name"].replace("/", "_")[:80]
            if not (src.exists() and src.stat().st_size > 0):
                src = WORK / "render_src.mp4"
                tg.download(sess["file_id"], str(src))
        except Exception as e:                      # noqa: BLE001
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": f"❌ source gone: {str(e)[:140]}"})
            return
        cap = (sess.get("plan") or {}).get("captions")
        for i, (t0, t1) in enumerate(wins, 1):
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": f"✂️ clip {i}/{len(wins)} — "
                                            f"{fmt_t(t0)} → {fmt_t(t1)}…"})
            outp = WORK / f"short_{i}.mp4"
            try:
                renderv.make_short(str(src), t0, t1, words, outp, WORK,
                                   cap=cap)
                tg.call("sendChatAction",
                        {"chat_id": chat_id, "action": "upload_video"})
                tg.send_video(chat_id, str(outp),
                              caption=f"🎞 short {i}/{len(wins)} · "
                                      f"{fmt_t(t0)}–{fmt_t(t1)} · 9:16")
            except Exception as e:                  # noqa: BLE001
                tg.call("sendMessage", {"chat_id": chat_id,
                                        "text": f"❌ clip {i} failed: "
                                                f"{str(e)[:140]}"})
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "✅ shorts sent — caption timing "
                                        "follows each window"})
        return

    # ── /history — what happened to this session's plan, numbered ───────────
    if text.startswith("/history"):
        h = (sess or {}).get("history") or []
        if not h:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no history yet — it starts "
                                            "with your first plan"})
            return
        rows = []
        start = max(1, len(h) - 11)
        for i, ent in enumerate(h[start - 1:], start=start):
            p = ent.get("plan") or {}
            n = len(ent.get("instructions") or [])
            summ = str(p.get("summary") or "plan")[:58]
            rows.append(f"#{i} · {n} change(s) · {summ}")
        tg.call("sendMessage", {
            "chat_id": chat_id,
            "text": "📜 plan history (oldest first):\n" + "\n".join(rows) +
                    f"\n\n`/undo N` restores #N",
            "parse_mode": "Markdown"})
        return

    # ── /undo [N] — take back the last instruction (or jump to #N) ─────────
    if text.startswith("/undo"):
        if not sess:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no active session"})
            return
        if sess["status"] == "rendering":
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "⏳ still rendering — hold on"})
            return
        if sess["status"] == "cancelled":
            state.drop(state.session_path(chat_id))
            state.push("stale session cleared")
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "old session closed — send a "
                                            "new video 📹"})
            return
        parts_ = text.split()
        target = None
        if len(parts_) > 1 and parts_[1].lstrip("#").isdigit():
            target = int(parts_[1].lstrip("#"))
        if target is not None:
            # restore the SNAPSHOT directly — no planner round trip needed
            h = sess.get("history") or []
            if not (1 <= target <= len(h)):
                tg.call("sendMessage", {
                    "chat_id": chat_id,
                    "text": f"no #{target} — /history lists them"})
                return
            ent = h[target - 1]
            sess["instructions"] = list(ent.get("instructions") or [])
            if ent.get("plan"):
                sess["plan"] = ent["plan"]
            sess["status"] = "awaiting"
            sess["updated"] = time.time()
            state.save_session(chat_id, sess)
            state.push(f"history #{target} restored")
            push_plan_message(sess, chat_id)
            record_plan(sess)
            state.save_session(chat_id, sess)
            tg.call("sendMessage", {
                "chat_id": chat_id,
                "text": f"⏪ restored #{target} — tap ✅ to render it"})
            return
        if not sess.get("instructions"):
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "nothing to undo"})
            return
        dropped = sess["instructions"].pop()
        sess["status"] = "awaiting"
        sess["updated"] = time.time()
        state.save_session(chat_id, sess)
        state.push("instruction undone")
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": f"↩️ removed: “{dropped[:80]}”"})
        tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
        p = planner.build_plan({"lines": sess["lines"]}, sess["duration"],
                               sess["instructions"], prev_plan=sess["plan"],
                               frames=sess.get("frames"),
                               quotes=sess.get("quotes"),
                               video=sess.get("video_uri"),
                               words=sess.get("words"))
        sess["plan"] = p
        push_plan_message(sess, chat_id)
        record_plan(sess)
        state.save_session(chat_id, sess)
        state.push("plan updated")
        return

    # ── packager exports: /srt subtitles · /audio narration · /thumb ────────
    if text.startswith(("/srt", "/audio", "/thumb")):
        cmd = text.split()[0].split("@")[0]
        if not sess or not sess.get("plan"):
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "no active edit — send a video "
                                            "or `/make <topic>` first",
                                    "parse_mode": "Markdown"})
            return
        if sess["status"] == "rendering":
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "⏳ still rendering — hold on"})
            return
        handle_export(cmd, text, sess, chat_id)
        return

    if not sess:
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "Send me a video first 📹"})
        return
    if sess["status"] == "rendering":
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "⏳ still rendering — hold on"})
        return
    if sess["status"] == "cancelled":
        state.drop(state.session_path(chat_id))
        state.push("stale session cleared")
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "old session closed — send a new video 📹"})
        return
    if sess["status"] == "done":
        # keep the session alive: orders AFTER a render re-plan the video
        # and re-enable the Render button (was: session dropped, orders lost)
        sess["status"] = "awaiting"

    # → the edit loop
    sess.setdefault("instructions", []).append(text)
    sess["updated"] = time.time()
    state.save_session(chat_id, sess)
    state.push("instruction recorded")
    tg.call("sendChatAction", {"chat_id": chat_id, "action": "typing"})
    p = planner.build_plan({"lines": sess["lines"]}, sess["duration"],
                           sess["instructions"], prev_plan=sess["plan"],
                           frames=sess.get("frames"),
                           quotes=sess.get("quotes"),
                           video=sess.get("video_uri"),
                           words=sess.get("words"))
    sess["plan"] = p
    push_plan_message(sess, chat_id)
    record_plan(sess)
    state.save_session(chat_id, sess)
    state.push("plan updated")


def handle_callback(q: dict, chat_id: int) -> None:
    data = q.get("data", "")
    qid = q.get("callback_query_id")
    try:
        tg.call("answerCallbackQuery", {"callback_query_id": qid})
    except tg.TGError as e:
        print(f"WARN answerCallbackQuery: {e}")

    # ── TrendAgent buttons (proposal written by scripts/trend.py) ──────
    # Produce → the ordinary /make pipeline (script → narration → real
    # footage → plan) with auto-render, 9:16. Skip → mark dead, move on.
    if data in ("tr:ok", "tr:no"):
        pend = state.load("trends/pending.json") or {}
        mid = (q.get("message") or {}).get("message_id")
        if pend.get("status") != "proposed":
            try:
                tg.call("editMessageReplyMarkup", {
                    "chat_id": chat_id, "message_id": mid,
                    "reply_markup": {"inline_keyboard": []}})
            except tg.TGError:
                pass
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "that proposal already expired — "
                                            "next one comes with the next "
                                            "scout run 🔥"})
            return
        if data == "tr:no":
            pend["status"] = "skipped"
            pend["updated"] = time.time()
            state.save("trends/pending.json", pend)
            state.push("trend skipped")
            try:
                tg.call("editMessageText", {
                    "chat_id": chat_id, "message_id": mid,
                    "text": "⏭ skipped: "
                            f"{pend.get('title', '?')}\n\n"
                            "I'll come back with the next trend."})
            except tg.TGError as e:
                print(f"WARN tr:no edit: {e}")
            return
        pend["status"] = "producing"
        pend["updated"] = time.time()
        state.save("trends/pending.json", pend)
        state.push(f"trend approved -> produce: {str(pend.get('title'))[:60]}")
        try:
            tg.call("editMessageReplyMarkup",
                    {"chat_id": chat_id, "message_id": mid,
                     "reply_markup": {"inline_keyboard": []}})
        except tg.TGError:
            pass
        # the concept is a rich topic: title + hook + angle carry the trend
        topic = (f"{pend.get('title', 'trend video')} — hook: "
                 f"{pend.get('hook', '')} — {pend.get('concept', '')} "
                 f"(trend: {pend.get('trend', '')})")
        handle_make(topic, chat_id, auto_render=True, fmt="9:16")
        return

    sess = state.load_session(chat_id)

    # words-per-caption buttons (3w..7w / AI) — instant, no re-plan needed
    if data.startswith("ed:cw:"):
        if not sess or not sess.get("plan", {}).get("captions"):
            return
        n = int(data.split(":")[2])
        sess["plan"]["captions"]["words"] = n
        sess["updated"] = time.time()
        state.save_session(chat_id, sess)
        state.push(f"caption pace {n or 'AI'}")
        try:
            tg.call("editMessageText", {
                "chat_id": chat_id,
                "message_id": (q.get("message") or {}).get("message_id"),
                "text": plan_text(sess), "parse_mode": "Markdown",
                "reply_markup": plan_markup(sess)})
        except tg.TGError as e:
            print(f"WARN edit cw: {e}")
        return

    # format buttons: 9:16 / 16:9 / original
    if data.startswith("ed:fmt:"):
        if not sess:
            return
        fmt = data.split(":", 2)[2]
        sess["plan"]["format"] = fmt if fmt in ("9:16", "16:9") else "source"
        sess["updated"] = time.time()
        state.save_session(chat_id, sess)
        state.push(f"format {sess['plan']['format']}")
        try:
            tg.call("editMessageText", {
                "chat_id": chat_id,
                "message_id": (q.get("message") or {}).get("message_id"),
                "text": plan_text(sess), "parse_mode": "Markdown",
                "reply_markup": plan_markup(sess)})
        except tg.TGError as e:
            print(f"WARN edit fmt: {e}")
        return

    if data == "ed:cancel":
        if sess:
            state.drop(state.session_path(chat_id))
            state.push("session cancelled via button")
        try:
            tg.call("editMessageReplyMarkup",
                    {"chat_id": chat_id,
                     "message_id": (q.get("message") or {}).get("message_id"),
                     "reply_markup": {"inline_keyboard": []}})
        except tg.TGError:
            pass
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "cancelled — send a new video any time 📹"})
        return

    if data != "ed:render":
        return
    if not sess:
        tg.call("sendMessage", {"chat_id": chat_id, "text": "no active session"})
        return

    if sess["status"] == "rendering":
        if time.time() - sess.get("updated", 0) < STALE_RENDER_S:
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "⏳ already rendering"})
            return
        print("stale rendering state — resetting for retry")
    # status "done" is allowed too: changed plan -> render the new version

    do_render(sess, chat_id)


def do_render(sess: dict, chat_id: int, preview: bool = False) -> None:
    sess["status"] = "rendering"
    sess["updated"] = time.time()
    state.save_session(chat_id, sess)
    state.push("render started")
    try:
        tg.call("sendChatAction", {"chat_id": chat_id, "action": "record_video"})
        WORK.mkdir(exist_ok=True)
        # reuse the video downloaded at ingest if this render is same-run
        src = WORK / "source" / sess["name"].replace("/", "_")[:80]
        if not (src.exists() and src.stat().st_size > 0):
            tg.call("sendMessage", {"chat_id": chat_id,
                                    "text": "📥 downloading the video…"})
            src = WORK / "render_src.mp4"
            tg.download(sess["file_id"], str(src))

        def _phase(text: str) -> None:
            tg.call("sendMessage", {"chat_id": chat_id, "text": text})

        def _prog(pct: int, elapsed: float, eta: float) -> None:
            tg.call("sendMessage", {
                "chat_id": chat_id,
                "text": f"🎞 rendering {pct}% · {fmt_t(elapsed)} elapsed"
                        f" · ~{fmt_t(eta)} left"})

        out = WORK / ("preview.mp4" if preview else "edited.mp4")
        stats = renderv.render(str(src), sess["plan"], sess["words"],
                               str(out), WORK, music_path=MUSIC,
                               on_progress=_prog, notify=_phase,
                               preview=preview)

        if preview:
            cap = (f"👀 DRAFT {sess['name']} · {fmt_t(stats['out_dur'])} · "
                   f"low-res — reply with changes, tap ✅ for the final")
        else:
            cap = (f"✅ {sess['name']} · cut {fmt_t(stats['removed'])} · "
                   f"{stats['size_mb']} MB · {fmt_t(stats['out_dur'])}")
        tg.call("sendMessage", {"chat_id": chat_id,
                                "text": "⬆️ finished — uploading…"})
        tg.call("sendChatAction", {"chat_id": chat_id, "action": "upload_video"})
        tg.send_video(chat_id, str(out), caption=cap)
        sess["status"] = "done"
        sess["stats"] = stats
        sess["updated"] = time.time()
        state.save_session(chat_id, sess)
        state.push("render done")
        print(f"delivered: {stats}")
        # deterministic caption audit (bottom-edge pixel check) — runs
        # BEFORE the vision QA so a missed caption crop always has a
        # machine-checked backstop
        if not preview and stats.get("audit"):
            try:
                tg.call("sendMessage", {
                    "chat_id": chat_id,
                    "text": "⚠️ caption edge check: accent captions touched "
                            "the very bottom of the frame near "
                            + ", ".join(fmt_t(t) for t in stats["audit"][:3])
                            + " — reply with a change (e.g. “raise the "
                              "captions higher”) and tap ✅ to re-render."})
            except Exception as e:          # noqa: BLE001 — notice only
                print(f"WARN audit notice: {str(e)[:120]}")
        if preview:
            print("preview delivered — QA skipped (draft)")
            return
        # post-render VISUAL QA: sample the finished file, judge it against
        # the plan, tell the user what's wrong — silent when clean.
        try:
            issues = planner.qa_frames(str(out), sess["plan"],
                                       stats.get("out_dur", 0))
            if issues:
                tg.call("sendMessage", {
                    "chat_id": chat_id,
                    "text": "⚠️ QA spotted:\n"
                            + "\n".join(f"• {i}" for i in issues)
                            + "\n\nReply with a change to re-plan, then tap "
                              "✅ to re-render."})
                print(f"QA issues: {issues}")
            else:
                print("QA: clean")
        except Exception as e:  # noqa: BLE001 — QA never fails a render
            print(f"QA skipped: {type(e).__name__}: {str(e)[:160]}")
    except Exception as e:  # noqa: BLE001 — back to awaiting, tap retries
        print(f"RENDER FAILED: {e}\n{traceback.format_exc()}")
        sess["status"] = "awaiting"
        sess["updated"] = time.time()
        sess["last_error"] = str(e)[:300]
        state.save_session(chat_id, sess)
        state.push("render failed — awaiting retry")
        try:
            push_plan_message(sess, chat_id)
            tg.call("sendMessage", {"chat_id": chat_id, "text":
                                    f"⚠️ render failed: {str(e)[:400]}\n\n"
                                    "Fix the plan above if needed, then tap "
                                    "✅ Render again."})
        except tg.TGError as e2:
            print(f"WARN failure notice: {e2}")


# ── main ─────────────────────────────────────────────────────────────────────
def process_updates(updates: list) -> None:
    for u in updates:
        uid = u.get("update_id", 0)
        try:
            if "message" in u:
                m = u["message"]
                chat_id = m["chat"]["id"]
                if OWNER and chat_id != OWNER:
                    pass  # private bot; still refuse foreign chats
                elif "text" in m:
                    handle_text(m, chat_id)
                else:
                    handle_video(m, chat_id)
            elif "callback_query" in u:
                q = u["callback_query"]
                msg = q.get("message") or {}
                chat_id = (msg.get("chat") or {}).get("id", 0)
                if chat_id:
                    handle_callback(q, chat_id)
        except Exception as e:  # noqa: BLE001 — never lose the offset loop
            print(f"::error::update {uid}: {e}\n{traceback.format_exc()}")
            try:
                if OWNER:
                    tg.call("sendMessage", {
                        "chat_id": OWNER,
                        "text": f"⚠️ editor error: {str(e)[:300]}"})
            except Exception:  # noqa: BLE001
                pass
        state.set_offset(uid + 1)
        state.push(f"update {uid} processed")


def main() -> int:
    if not tg.TG_TOKEN:
        print("TG_TOKEN missing — editor idle (secrets not set yet)")
        return 0
    try:
        state.clone()
    except Exception as e:  # noqa: BLE001
        print(f"::error::state repo unreachable: {e}")
        return 1

    # CONTINUOUS poll: keep long-polling getUpdates until the budget runs out
    # (runs queue up under the concurrency group, so coverage is effectively
    # non-stop — the user gets answers in seconds, not at the next cron).
    budget = float(os.environ.get("POLL_SECONDS", "420"))
    deadline = time.time() + budget
    polls = 0
    while True:
        try:
            updates = tg.call("getUpdates",
                              {"offset": state.get_offset() or None,
                               "timeout": 30,
                               "allowed_updates": ["message",
                                                   "callback_query"]},
                              timeout=45)
        except tg.TGError as e:
            # NEVER kill the run over a poll blip — Telegram/CGNAT resets
            # (Errno 104) happen and used to take the whole bot offline with
            # zero messages. Warn, wait, retry until the budget is spent.
            if time.time() >= deadline:
                print(f"WARN getUpdates at budget end: {e}")
                break
            print(f"WARN getUpdates: {e} — retrying")
            time.sleep(5)
            continue
        polls += 1
        if updates:
            print(f"{len(updates)} update(s) [poll #{polls}]")
            process_updates(updates)
        if time.time() >= deadline:
            break
    print(f"poll budget spent ({polls} polls / {budget:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
