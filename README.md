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
| **Planner LLM** | Groq free tier (`GROQ_API_KEY`, optional) or pollinations `gpt-oss-20b` | $0 |
| **Vision** | 8 keyframes fed to Groq `llama-4-scout` vision (free, same key) so the plan is made by a model that *sees* the footage; transcript-only fallback | $0 |
| **B-roll images** | your own HF imagegen Space (ZeroGPU) — graceful skip if quota is out | $0 |
| **Render** | one ffmpeg graph: cuts → B-roll overlays → burned captions/title → ducked music | $0 |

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
| `HF_TOKEN` | no (B-roll) | Hugging Face token for the imagegen Space |
| `GROQ_API_KEY` | no (upgrade) | [console.groq.com](https://console.groq.com) — free, no card |

Until the three Telegram secrets exist the workflow idles politely
("editor idle") instead of failing.

## Layout

```
.editor.yml        cron */5 + manual dispatch, caches pip/model/bot-server
scripts/editor.py  orchestrator: updates → ingest / plan / instructions / render
scripts/plan.py    transcript + frames + instructions → validated JSON edit plan
scripts/renderv.py cuts + Ken-Burns B-roll + ASS captions + music → one ffmpeg graph
scripts/tg.py      thin Bot API client (cloud or local server)
scripts/state.py   private-repo sessions (clone/push, conflict-retried)
scripts/local_api.sh  builds tdlib/telegram-bot-api once (cached)
docs/editing-guide.md  the editing doctrine the planner follows (from the
                       ai-video-editor skill: cut craft, B-roll taste, captions)
```
