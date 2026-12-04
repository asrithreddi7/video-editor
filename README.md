# video-editor

**Your AI video editor, driven from Telegram — $0, forever.**

Send a video (any size, up to 2 GB) to the bot on Telegram. A few minutes
later an **edit plan** comes back: cuts with timestamps and reasons, B-roll
shots, caption style, title card, music. Reply in plain English to change it
— as many rounds as you like — then tap **✅ Render it**. The finished MP4
arrives back in the chat.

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

## How it works (all free, no servers, no cards)

| Piece | What | Cost |
|-------|------|------|
| **Engine** (this repo) | GitHub Actions polls the bot every 5 min. Public repo = **unlimited free minutes** | $0 |
| **Local Bot API server** | Telegram's own server, built once and cached on the runner — removes the cloud 20 MB cap (2 GB in, 2 GB out) | $0 |
| **Whisper** (`faster-whisper`, small/int8) | local CPU transcription with word timings | $0 |
| **Planner** (chain, first hit wins) | **Gemini** `gemini-3.6-flash` — **watches the actual video file** (Files API) → **OpenRouter** free video/image models → **Groq** `openai/gpt-oss-120b` → **GitHub Models** `gpt-4o-mini` (your PAT — GitHub's free inference tokens) → **Cloudflare Workers AI** (free 10k neurons/day reserve, vision included) → pollinations `gpt-oss-20b` (keyless). Calls **rotate through the whole ring**, so one provider's quota never blocks a plan; `*_API_KEYS` comma-separated stacks free rate limits | $0 |
| **Vision** | 8 keyframes ride along for every vision-capable provider; the video itself goes to Gemini when ≤300 MB | $0 |
| **B-roll footage** | REAL stock **video clips + photos** fetched free from Pexels, Pixabay, Wikimedia Commons, **NASA (video + photos)**, Internet Archive, Openverse — **no AI-generated imagery ever**; a shot with no real source simply stays plain footage. Every hit passes a **quality gate**: dark/blank clips are rejected (dark leaders are skipped instead), clips with **burned-in promo text / watermarks are OCR-rejected**, results are ranked by how well they match the narration (no more unrelated archive footage), paused `401` keys are auto-disabled for the run, and long queries get a shorter second search. Shots run **5–9s and are auto-spaced** — no clustered blips, and the first 3s (hook) stays clean | $0 |
| **Page shots** | facts get a **screenshot of the real page** (Wikipedia / *.gov — allowlisted), headless Chrome, cropped to frame; your video shrinks into a **rounded box in the bottom-right corner** (lifted clear of the captions) playing over it | $0 |
| **Statements** | sourced quotes pulled from Wikiquote / Wikipedia, key phrase highlighted. Each quote carries its **real source URL** — the render screenshots that exact page and **zooms to the quote itself** (Chrome text-fragment detection), then a **yellow highlighter sweeps slowly across the actual quote** on the page; full page + pulled-out quote only as fallback when the quote can't be located. Strict topic gate: a quote needs **≥2 shared keywords** with your transcript or it's dropped, and any statement the planner can't match to a **real provided quote is discarded** (never a "—Speaker" text card). If quotes exist but the planner drops them, they're **auto-injected** at non-hook beats | $0 |
| **Render** | one ffmpeg graph: cuts → blurred-fill 9:16 / 16:9 canvas → B-roll & page overlays → **bottom-right** rounded PiP **that plays over every B-roll window** (your video is never fully hidden) → burned captions/title/highlighter statements → ducked music. If the planner returns **zero cuts**, a Word-timing safety net cuts the dead air anyway (≥0.9s pauses, 0.25s breath kept) | $0 |

**Controls in the chat:** tap `3w…7w / ✨AI` for words-per-caption, `9:16 / 16:9 / orig`
for output format, or just type — *"captions in Anton, lime green"*, *"3 words
per caption"*, *"make it vertical"*. Replies keep working **after a render**:
type a change, the plan regenerates, tap ✅ again for the new version. Google
Fonts families are downloaded at
render time; any `#RRGGBB` hex works for caption color.

**Safety nets:** a **cut-vs-transcript check** drops/shrinks any cut that would
delete unique spoken words, and caption timing never double-draws rows.
Output stays in your video's **original shape by default** (tap `9:16`/`16:9`
to change it) and **title cards are off** unless you ask for one.

**Privacy:** this repo is public *code only*. Your videos are never stored —
only Telegram `file_id`s, re-downloaded at render time. Transcripts, plans
and the update offset live in the **private** `video-editor-state` repo.

## One active session per chat

The conversation is the editor tab: the plan message re-edits in place on
every reply. `/new` or 🗑 starts over; `/status` shows state; failed renders
return to *awaiting* with the reason — one tap retries.

## Secrets (Settings → Actions → Secrets)

| Secret | Needed | From |
|--------|--------|------|
| `TG_TOKEN` | yes | [@BotFather](https://t.me/botfather) → `/newbot` |
| `TG_API_ID`, `TG_API_HASH` | yes | [my.telegram.org](https://my.telegram.org) → API development tools |
| `STATE_TOKEN` | yes | PAT with `repo` scope (private state repo access) |
| `TG_CHAT` | yes | your Telegram numeric chat id |
| `GEMINI_API_KEYS` | no (**video AI**) | [aistudio.google.com](https://aistudio.google.com) → Get API key. Comma-separate keys from several Google accounts — Gemini quotas are per-project, so more keys = more RPM | 
| `OPENROUTER_API_KEYS` | no (video AI) | [openrouter.ai/keys](https://openrouter.ai/keys) — free, several keys rotate |
| `GROQ_API_KEYS` | no (vision) | [console.groq.com](https://console.groq.com) — free, no card |
| `CLOUDFLARE_AI_KEYS` | no (reserve) | [dash.cloudflare.com](https://dash.cloudflare.com) → Workers & Pages → API token, format `account_id:api_token` — free 10k neurons/day |
| `PEXELS_API_KEY` | no (stock video) | [pexels.com/api](https://www.pexels.com/api/) — free |
| `PIXABAY_API_KEY` | no (stock video) | [pixabay.com/api/docs](https://pixabay.com/api/docs/) — free |

Wikimedia Commons, Internet Archive, Openverse, NASA and Wikiquote need **no
keys at all** — stock footage and quotes work out of the box.

Until the three Telegram secrets exist the workflow idles politely
("editor idle") instead of failing.

## Layout

```
.editor.yml        cron */5 + manual dispatch, caches pip/model/bot-server
scripts/editor.py  orchestrator: updates → ingest / plan / instructions / render
scripts/plan.py    provider ring (Gemini video → OpenRouter → Groq →
                   GitHub Models → Cloudflare → pollinations) + transcript
                   + quotes → validated JSON plan, with the cut safety net
                   and title/format defaults
scripts/media.py   free B-roll: stock video/photo/quote fetchers (Pexels,
                   Pixabay, Wikimedia, Internet Archive, Openverse, NASA,
                   Wikiquote) + headless-Chrome page screenshots & quote
                   zoom-detection, with dark/blank/off-topic quality gates —
                   no-key sources work out of the box
scripts/renderv.py cuts + canvas format + B-roll/PiP overlays + ASS
                   captions/statements + music
scripts/tg.py      thin Bot API client (cloud or local server)
scripts/state.py   private-repo sessions (clone/push, conflict-retried)
scripts/local_api.sh  builds tdlib/telegram-bot-api once (cached)
docs/editing-guide.md  the editing doctrine the planner follows (from the
                       ai-video-editor skill: cut craft, B-roll taste, captions)
```
