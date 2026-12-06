# video-editor

**A complete AI video-editing studio that lives inside Telegram — built and
run for $0, forever.**

Send a video (any size, up to 2 GB). A few minutes later an **edit plan**
comes back: every cut with a timestamp and a reason, B-roll shots, caption
style, sourced quote cards, music. Reply in plain English to change it —
as many rounds as you like, even after a render — then tap **✅ Render it**.
The finished MP4 arrives back in the chat.

```
you:  [sends 800 MB video]
bot:  🎬 vlog_final.mp4 — 8:12
      ✂️ Cuts: 9 (1:34 removed)  🅰 Captions on  🎞 B-roll 4  🎵 ambient
      Reply with any changes — or tap below.   [✅ Render it] [🗑 Cancel]
you:  cut the first 20 seconds too, no music
bot:  (plan updated in place)
you:  ✅
bot:  ✅ vlog_final.mp4 · cut 2:14 · 64 MB
```

---

## Features

### ✂️ Editing intelligence

| Feature | Details |
|---------|---------|
| **Dead-air cuts** | Whisper word timings locate every pause ≥0.9s; cuts keep ~0.25s of natural breath and never slice a word. The planner adds semantic cuts (false starts, tangents) with a one-line reason each |
| **Cut safety net** | A cut-vs-transcript check drops or shrinks any cut that would delete unique spoken words — the story can never lose meaning |
| **Auto-cuts fallback** | If a weak planner returns zero cuts, deterministic silence detection cuts the dead air anyway, so opening filler (*"okay, so…"*) never survives or gets captioned |
| **Professional taste rules** | The planner follows an editing doctrine: clean cold open (first ~4s untouched by graphics), captions never open on filler words, picture changes on *semantic* beats not timers, fewer/longer/better-matched shots, personal or emotional lines stay plain |
| **Edit-by-chat loop** | Every reply re-plans against the full instruction history — orders given mid-conversation are honored, and the loop keeps working **after** a render (type a change → plan regenerates → tap ✅ for the new version) |

### 🎞 Visual layers

| Feature | Details |
|---------|---------|
| **B-roll footage** | Real stock **video clips and photos** from Pexels, Pixabay, Wikimedia Commons, **NASA video + photos**, **Universal Newsreels / Prelinger** (genuine public-domain 1929–67 "news channel" footage for history & documentary beats), Internet Archive, Openverse — **zero AI-generated imagery, ever**. A shot with no real source simply stays plain footage |
| **B-roll quality gate** | Dark/blank clips rejected (dark leaders skipped instead), **burned-in watermark/promo text OCR-rejected** — sampled at 15/50/85% across the **whole clip** (the old first-6-seconds sampling missed a watermark at 0:57) — and a **persistent bottom text band** (source subtitles/credits that would clash with our captions) rejects too; results ranked by narration match, topical-title gate on Commons/Archive, paused `401` keys auto-disabled, long queries retried short |
| **B-roll pacing** | Shots run **5–9 seconds** on a **dense cadence — roughly one every 8–15 s** (5–8 shots on a 60–90 s piece), auto-spaced ≥6s apart, never clustered — and the hook (first 3s) always stays clean |
| **Page shots** | Facts trigger a **live screen-recording of the real source page** (Wikipedia / `*.gov` — allowlisted): headless Chrome loads it, then runs a **PLANNED camera move driven by your narration's own word timings** — hold the headline, eased pan to the passage the words are about, **HOLD while those words are on screen**, and a **yellow highlight on the spoken phrase** (CSS Custom Highlight; falls back to a single smooth glide when no keyword appears on the page) — the "someone is looking this up right now" beat, paced to the script instead of flicked like a Shorts feed. Frames are stitched at their real capture timestamps (smooth even when bursty) and freeze-padded so the clip always covers the window. **Static screenshot + slow drift is the automatic fallback** whenever recording fails (short window, no Chrome, blocked page) — never fatal | $0 |
| **Bottom-right PiP** | Your video shrinks into a **rounded-corner box in the bottom-right**, lifted clear of the caption zone, and **plays over every B-roll/page window** — you are never fully hidden |
| **Statement / quote canvas** | Sourced quotes (Wikiquote / Wikipedia, ≥2 shared keywords with your transcript) are shown as a **screenshot of the real quote on its source page**: Chrome text-fragment detection zooms to the exact sentence, then a **yellow highlighter sweeps left→right across it**. Fabricated cards are impossible — any statement that can't be matched to a real provided quote is discarded (never a "—Speaker" text card), and if the planner drops real quotes they're **auto-injected** at non-hook beats |
| **Canvas formats** | `9:16` (vertical, blurred-fill), `16:9`, or **`source`** (default — your original dimensions) |

### 🎬 Motion & look tools (Batch 4)

The planner can reach for **nine cinematic tools** — with craft rules that
keep them rare (most plans use one or two, never all):

| Tool | What it does |
|------|--------------|
| **Speed ramps** | A baggy stretch of talking plays at 1.1–2.0× (speech stays intelligible), cut exactly around the sped-up window — picture *and* narration shift together, so captions stay glued to the words. Hook and emotional beats never ramp |
| **Punch-in zooms** | Instant 1.06–1.30× push-in landing on an emphasized fact or punchline |
| **Freeze frames** | The picture holds 0.5–4 s on a line that *lands* while the voice keeps going |
| **Transitions** | `fade` / `wipe` / `flash` (0.25 s xfade + matching audio crossfade) between segments — **default is hard cuts**; seams auto-drop when there's no room |
| **B&W moments** | One solemn/archival line dips to black & white — pairs with **grain** (temporal noise) + **vignette** for newsreel mood |
| **Big-number callouts** | A real figure or year (`$4.2B`, `1958`) pops in center-screen for 2–3.5 s with an optional sub-line — rendered through the ASS pipeline, so it uses the same fonts as captions |
| **Progress bar** | Thin accent bar growing along the bottom for long videos |
| **Music ducking** | The bed now *breathes*: `sidechaincompress` drops music under the narrator's voice and lifts it in the gaps |
| **Shared timeline** | One `Mapper` (cuts + ramps + seams) is the single source of truth — render, `/srt` and `/audio` all read it, so subtitles, audio and picture can never drift apart |
| **SFX layer** | `sfx:true` puts **real sound effects on the edit**: whooshes at every cut seam and quote-card entry, soft hits on callout pop-ins — fetched from Wikimedia Commons CC audio (topical gate keeps out spoken-word clips) with a deterministic synth fallback, mixed low under the voice and *not* ducked. The planner enables it for high-energy pieces, off for calm/serious material |

### 🅰 Captions & type

- Word-timed burned-in captions with per-word accuracy, chunked `3–7w` per card
- **Karaoke sweep** (default on): one ASS event per card with `\kf` fill
  tags — each word fills with the accent colour *as it's spoken*, verified
  by pixel test (accent grows mid-word, card ends fully filled)
- Google Fonts families downloaded at render time (Anton, Bebas, Montserrat…)
- Any `#RRGGBB` caption color; accent-color phrase highlight inside cards
- Title card optional — **off by default**, per standing choice
- Caption layout auto-clears the PiP box and the Shorts UI zone on vertical

### 🤖 Planning engine

- **Six-provider ring, first hit wins, rotating start:** Gemini (`gemini-3.6-flash`,
  *watches the actual video file* via Files API) → OpenRouter free video/image
  models → Groq `openai/gpt-oss-120b` → GitHub Models `gpt-4o-mini` →
  Cloudflare Workers AI (vision included) → pollinations (keyless). One
  provider's quota can never block you; `*_API_KEYS` comma-separated stacks
  free rate limits
- **8 keyframes** ride along for every vision-capable provider; the full video
  goes to Gemini when ≤300 MB
- **JSON validation layer** clamps timestamps, repairs clustered/garbage
  placements, enforces the quote allowlist and quote-pool matching, injects
  defaults — a bad model answer degrades gracefully instead of breaking render

### 💬 Chat experience

- Plan message **re-edits in place** on every reply — one conversation, one
  editor tab, unlimited rounds
- Buttons: `3w…7w / ✨AI` words-per-caption, `9:16 / 16:9 / orig` format,
  ✅ Render, 🗑 Cancel — or type anything (*"captions in Anton, lime green"*,
  *"no music"*, *"more b-roll on the facts"*)
- Failed renders return to *awaiting* with the reason — one tap retries
- **`/make <topic> [as a female voice]`** — no video? It writes the script,
  narrates it with
  the voice ring (**Kokoro `am_fenrir`/`af_heart` → edge-tts → Piper**;
  append *as a female/male voice* or `voice=female` to pick),
  builds a real-stock **multi-shot base** (up to two search angles cut
  into an 8-second-shot collage — not one clip looping for a minute) and
  drops into the *same* plan/✅ loop
- **`/preview`** — fast **low-res draft render** (half canvas, fast preset)
  so you can approve the cut before spending minutes on full quality
- **`/shorts [n]`** — splits the video into up to 3 **9:16 clips** at its
  highest-energy windows (deterministic transcript scoring: questions,
  numbers, hook words + speech density — no model), each with blurred-fill
  vertical framing and window-matched captions
- **`/srt`** — subtitles file, timed to the **edited** cut (ramps and
  transitions included, never drifting from the MP4) · **`/audio`** — the
  narration alone, cut and ramped exactly like the video, as an MP3 ·
  **`/thumb [secs] [headline]`** — a real frame from your video with the
  hook line burned on, ready to upload as a thumbnail
- **`/undo [N]`** — take back your last change request (or restore snapshot
  #N directly, no re-plan round trip) · **`/history`** — numbered plan
  history (last 12 states)
- `/new` `/status` `/cancel` `/help`; one active session per chat

### 🏗 Infrastructure (all $0)

| Piece | What | Cost |
|-------|------|------|
| **Engine** (this repo) | GitHub Actions polls the bot every 5 min. Public repo = **unlimited free minutes** | $0 |
| **Local Bot API server** | Telegram's own server, built once and cached on the runner — removes the cloud 20 MB cap (**2 GB in, 2 GB out**) | $0 |
| **Whisper** (`faster-whisper`, small/int8) | Local CPU transcription with word timings | $0 |
| **Planner ring** | Six free providers, see above | $0 |
| **Stock & archives** | Pexels, Pixabay, Wikimedia, Internet Archive (incl. **public-domain Universal Newsreels/Prelinger**), Openverse, NASA, Wikiquote — several need **no keys at all** | $0 |
| **Render** | One ffmpeg graph: cuts → blurred-fill canvas → B-roll/page overlays → bottom-right PiP → captions/title/quote-canvas → ducked music | $0 |

### ✅ Post-render visual QA

Every full render gets **two machine checks before the vision model ever
looks**: a **deterministic caption edge audit** — sampled frames are
measured for accent-coloured caption ink inside the bottom 6% of the *real
output file* (the failure mode QA models most often miss gets flagged with
timestamps, always) — and then the visual pass: the finished MP4 is
**sampled at 6 checkpoints** — hook,
statement canvas, B-roll window, mid-video, ending — and judged twice:
a **deterministic luma pass** (`signalstats`, catches black/frozen frames
with no model involved) and a **vision-only model pass** that checks the
frames against the plan: canvas actually visible? captions legible and clear
of the PiP? watermark text anywhere? The verdict comes back as
**"⚠️ QA spotted: …"** with a nudge to reply + re-render. Clean renders stay
silent. QA runs inside its own error trap — it can never fail a good
render, and a text-only fallback model is excluded from the ring so a blind
model can never hallucinate defects.

### 🔒 Privacy & safety

- This repo is public **code only** — videos are never stored anywhere; only
  Telegram `file_id`s, re-downloaded at render time
- Transcripts, plans and the update offset live in the **private**
  `video-editor-state` repo
- Page screenshots and quote URLs are **allowlisted** (`en.wikipedia.org`,
  `en.wikiquote.org`, `*.gov`, `*.mil`) — defence in depth at both the plan
  validator and the renderer

---

## Setup

### Secrets (Settings → Actions → Secrets)

| Secret | Needed | From |
|--------|--------|------|
| `TG_TOKEN` | yes | [@BotFather](https://t.me/botfather) → `/newbot` |
| `TG_API_ID`, `TG_API_HASH` | yes | [my.telegram.org](https://my.telegram.org) → API development tools |
| `STATE_TOKEN` | yes | PAT with `repo` scope (private state repo access) |
| `TG_CHAT` | yes | your Telegram numeric chat id |
| `GEMINI_API_KEYS` | no (**video AI**) | [aistudio.google.com](https://aistudio.google.com) → Get API key. Comma-separate keys from several Google accounts — quotas are per-project |
| `OPENROUTER_API_KEYS` | no (video AI) | [openrouter.ai/keys](https://openrouter.ai/keys) — free, several keys rotate |
| `GROQ_API_KEYS` | no (vision) | [console.groq.com](https://console.groq.com) — free, no card |
| `CLOUDFLARE_AI_KEYS` | no (reserve) | [dash.cloudflare.com](https://dash.cloudflare.com) → Workers & Pages → API token, format `account_id:api_token` — free 10k neurons/day |
| `PEXELS_API_KEY` | no (stock video) | [pexels.com/api](https://www.pexels.com/api/) — free |
| `PIXABAY_API_KEY` | no (stock video) | [pixabay.com/api/docs](https://pixabay.com/api/docs/) — free |

Wikimedia Commons, Internet Archive, Openverse, NASA and Wikiquote need **no
keys at all** — stock footage and quotes work out of the box. Until the three
Telegram secrets exist the workflow idles politely ("editor idle").

### Layout

```
.editor.yml         cron */5 + manual dispatch, caches pip/model/bot-server
scripts/editor.py   orchestrator: updates → ingest / plan / instructions / render
scripts/plan.py     provider ring + transcript + quotes → validated JSON plan,
                    with the cut safety net, quote-snap, auto-cuts and
                    title/format defaults
scripts/media.py    free B-roll fetchers (Pexels, Pixabay, Wikimedia, Archive,
                    Openverse, NASA video+photos) + headless-Chrome LIVE page
                    recordings (CDP screencast, screenshot fallback) &
                    quote zoom-detection, with dark/blank/off-topic/
                    watermark quality gates
scripts/renderv.py  cuts + ramps + xfade + canvas format + B-roll/PiP
                    overlays + zoom/freeze/B&W/callout/progress layers +
                    ASS captions/quote-canvas + ducked music — one ffmpeg
                    graph; also /srt, /audio and /thumb exports
scripts/timeline.py the Mapper: source↔output time for cuts, speed ramps
                    and transition seams (one source of truth)
scripts/tg.py       thin Bot API client (cloud or local server)
scripts/state.py    private-repo sessions (clone/push, conflict-retried)
scripts/local_api.sh  builds tdlib/telegram-bot-api once (cached)
docs/editing-guide.md the editing doctrine the planner follows
```

---

## Build your own

Want this editor — or your own variant of it — from OpenCode, Claude Code,
Cursor, or any coding agent? Two things make it work: a **spec prompt** that
pins down the architecture and the non-negotiable rules, and a few
**design principles** the agent must not improvise away.

### The prompt

Paste this as your first message (adjust the bits in `[brackets]`):

```text
Build me a Telegram AI video editor as a public GitHub repo that runs entirely
on GitHub Actions (cron poll every 5 minutes) — $0 forever, no servers, no
credit cards, no paid APIs. One run = one poll cycle.

FLOW
1. User sends a video (up to 2 GB) to the bot.
2. Download it through a local Telegram Bot API server (built once, cached on
   the runner) so there is no 20 MB cloud cap; transcribe it locally with
   faster-whisper (small/int8) capturing WORD TIMINGS.
3. Build an edit plan with an LLM and send it back as an editable message with
   ✅ Render / 🗑 Cancel buttons: cuts (timestamp + reason each), B-roll shots,
   caption style, optional title card, music.
4. Any text reply = an instruction. Append it to the instruction history,
   re-plan, and EDIT THE SAME MESSAGE IN PLACE. Unlimited rounds — including
   AFTER a render (typing a change must re-open awaiting status, never kill
   the session).
5. ✅ renders with ONE ffmpeg graph and sends the MP4 back through the local
   Bot API. Failed renders return to awaiting with the reason shown.

LLM LAYER
- A rotating ring of FREE providers, first success wins, start index rotates
  per call: Gemini (send the actual video file, ≤300 MB, via Files API) →
  OpenRouter free video models → Groq → GitHub Models → Cloudflare Workers AI →
  a keyless fallback. Comma-separated key lists per provider. 8 extracted
  keyframes ride along for vision-capable providers.
- The model answers JSON ONLY. Never trust it: validate/clamp everything
  (timestamps inside duration, sane durations, allowlisted URLs, default
  format = SOURCE dimensions, title cards OFF, music low) and repair bad
  placements deterministically. A weak model answer must degrade gracefully,
  never break the render.

THE PLAN JSON (minimum schema)
{"summary": str, "cuts": [{"start","end","why"}],
 "captions": {"enabled","words","color","font"},
 "title": {"text","at","dur"} | null,
 "broll": [{"at","dur","prompt","type":"footage"|"page","url"}],
 "statements": [{"at","dur","text","source","highlight","url"}],
 "music": {"track","volume"}, "format": "source"|"9:16"|"16:9"}

NON-NEGOTIABLE RULES
- ZERO AI-generated imagery. B-roll = real stock only (Pexels, Pixabay,
  Wikimedia Commons, NASA video+images, Internet Archive, Openverse — free
  keys, several keyless). No real source? The shot stays plain footage.
- Quality-gate every clip: reject dark/blank frames (skip dark leaders),
  OCR-reject burned-in watermarks/promo text (tesseract: static URL/caps
  text in 2+ sampled frames), rank by transcript relevance, auto-disable
  providers returning 401, retry long queries shortened.
- B-roll shots 5–9 s, auto-spaced ≥3 s apart, first 3 s (hook) never covered.
- "Statements" must be REAL sourced quotes (Wikiquote/Wikipedia, ≥2 shared
  keywords with the transcript). Screenshots the quote's real URL with
  headless Chrome, detects the quote on the page (text-fragment search),
  zooms to it, and sweeps a yellow highlighter across it. Any statement not
  matching a provided quote is DISCARDED — never fabricate a quote card or
  an attribution like "Speaker". If real quotes exist but the model dropped
  them, auto-inject 1–2 at non-hook beats.
- Page b-roll = headless-Chrome on the allowlisted page (en.wikipedia.org,
  *.gov) only, recorded as a LIVE video of the real page (CDP screencast)
  with a camera paced by the narration: Whisper word timings pick the
  spoken keywords, the DOM scan locates them in the article, then the
  timeline pans (0.7–1.6s eased), HOLDS on the passage while its words are
  spoken (1.7–3.4s) and yellow-highlights the phrase (sticky through the
  final rest). No keyword on the page → one smooth glide. Static
  screenshot + drift is the fallback whenever recording fails. Same
  allowlist enforced in validator AND renderer (defence in depth).
- Your own video is NEVER hidden: a rounded-corner PiP in the BOTTOM-RIGHT,
  lifted clear of the caption zone, plays over every B-roll/page window.
- If the planner returns 0 cuts, derive cuts deterministically from Whisper
  word timings (remove pauses ≥0.9 s, keep 0.25 s breath, never split words).
- Cut-vs-transcript safety net: drop/shrink cuts that delete unique words.
- After every render, run a visual QA pass: sample ~6 frames (hook, statement
  canvas, B-roll, middle, end), check luma deterministically for
  black/frozen frames, then ask a VISION-capable model (exclude text-only
  providers — a blind model hallucinates defects) whether canvas/captions/
  PiP match the plan; message the user "⚠️ QA spotted: …" on defects and
  stay silent when clean. QA runs in its own error trap and can never fail
  a finished render.
- Editing taste in the system prompt: clean cold open, captions never open
  on filler, cuts/picture changes on semantic beats not timers, fewer longer
  shots, emotional lines get plain footage, honor explicit user instructions
  over defaults.

STATE & PRIVACY
- Public repo = code only. All session state (transcripts, plans, Telegram
  update offset) in a SEPARATE PRIVATE repo accessed via PAT, cloned/pushed
  each cycle with conflict retry. Videos are never stored — keep only
  Telegram file_id and re-download at render time.

DELIVERABLES
- scripts/{editor,plan,media,renderv,tg,state}.py, a workflow YAML with
  */5 cron + manual dispatch + caches (pip, Whisper model, bot-server build),
  a secrets table in the README, and a docs/editing-guide.md capturing the
  cutting/B-roll/caption doctrine.
- Test locally before shipping: py_compile everything, run one real render
  offline against a sample plan, and verify frame-by-frame (extract frames
  with -vf select='eq(n,N)') that overlays appear at their scheduled times.
```

### Design principles (what a model will get wrong if you don't say them)

1. **The plan is data, not code.** LLM output must pass through a validator
   that clamps, repairs and defaults — models invent timestamps, cluster
   shots, and fabricate quotes. Deterministic repair beats retries.
2. **One ffmpeg graph, enable-gated.** Build every overlay as a filter-chain
   segment with `enable='between(t,…)')` — never re-encode per layer. When
   scheduling overlays, remember the ffmpeg trap: `setpts=PTS-STARTPTS+X*TB`
   adds ~0 seconds (`TB` is seconds-per-*tick*); the correct offset is
   `+X/TB`. Get this wrong and every scheduled overlay silently shows at t=0.
3. **Round-trip state in git.** A cron-based runner needs no database: a
   private repo with clone-commit-push *is* the session store.
4. **Downloads through Telegram's local Bot API** — that alone lifts the 20 MB
   limit to 2 GB for free.
5. **Free-tier resilience = a ring, not a key.** Chain providers, rotate the
   start, treat every failure as a fall-through, and cap each call with a
   deadline.
6. **Quality gates are features.** Dark-frame detection, watermark OCR,
   relevance ranking and keyword gates are what separate a usable editor
   from a demo — budget for them in the first version.
7. **Keep the conversation alive.** The single most common bug in chat
   editors: treating "already rendered" as terminal so later instructions get
   dropped. Rendered is a state, not an end.

### Roadmap

- **Map tiles (location beats)**, `/qa` re-run on demand, multi-language
  captions

## License / ethics

Real material only: stock under free licenses, public-domain archives,
government pages, Wikimedia Commons sound effects. No AI imagery, no cloned
real people's voices, no scraping
behind logins. When you upload synthetic media to YouTube, tick
"altered/synthetic content".
