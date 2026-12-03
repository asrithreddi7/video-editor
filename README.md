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
| **Planner** (chain, first hit wins) | **Gemini** `gemini-3.6-flash` — **watches the actual video file** (Files API) → **OpenRouter** free video/image models (`nemotron-3.5-super-vl:free`, `gemma-4-26b:free`) → **Groq** llama-4-scout vision → pollinations `gpt-oss-20b`. **Multi-key rotation** (`*_API_KEYS` comma-separated) stacks free rate limits; 429s rotate to the next key | $0 |
| **Vision** | 8 keyframes ride along for every vision-capable provider; the video itself goes to Gemini when ≤300 MB | $0 |
| **B-roll footage** | REAL stock **video clips + photos** fetched free from Pexels, Pixabay, Wikimedia Commons, Internet Archive, Openverse, NASA — **no AI-generated imagery ever**; a shot with no real source simply stays plain footage | $0 |
| **Statements** | sourced quote cards pulled from Wikiquote / Wikipedia and placed by the planner | $0 |
| **Render** | one ffmpeg graph: cuts → B-roll overlays → burned captions/title/statements → ducked music | $0 |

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
scripts/plan.py    provider chain (Gemini video → OpenRouter → Groq →
                   pollinations) + transcript + quotes → validated JSON plan
scripts/media.py   free B-roll: stock video/photo/quote fetchers (Pexels,
                   Pixabay, Wikimedia, Internet Archive, Openverse, NASA,
                   Wikiquote) — no-key sources work out of the box
scripts/renderv.py cuts + B-roll overlays + ASS captions/statements + music
scripts/tg.py      thin Bot API client (cloud or local server)
scripts/state.py   private-repo sessions (clone/push, conflict-retried)
scripts/local_api.sh  builds tdlib/telegram-bot-api once (cached)
docs/editing-guide.md  the editing doctrine the planner follows (from the
                       ai-video-editor skill: cut craft, B-roll taste, captions)
```
