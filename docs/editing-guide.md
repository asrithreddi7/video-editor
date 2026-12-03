# Editing guide — how this AI edits your footage

Distilled from the `ai-video-editor` skill (the agent-editing craft this
pipeline inherits). The planner prompt (`scripts/plan.py` SYSTEM) carries the
operational version of these rules; this document is the full doctrine.

## What the AI sees

1. **Word-level transcript** (Whisper `small`, timestamps every word) — this
   is the source of truth for every timestamp: cuts, captions, B-roll windows.
2. **Evenly spaced stills** (8 frames, 384px) — when a Groq key is present the
   plan is made by a *vision* model that can see lighting, location, framing
   and whether the picture is static or busy. The transcript still owns time;
   frames only inform *where visuals help* and *what the B-roll should look like*.
3. **The instruction history** — everything you typed, newest last. Explicit
   instructions always beat defaults.

## The cut doctrine

- **Silence**: remove dead air > 0.7 s, but leave 0.3–0.6 s natural pauses.
  A video with every breath removed sounds robotic. Long silence cuts get a
  0.3 s breath pad at each speech edge automatically.
- **Retakes**: same sentence said twice → keep the **last complete take**,
  cut every earlier attempt including half-finished words.
- **False starts**: "so the main, the key thing is…" → remove the abandoned
  part, resume at where the thought restarts cleanly.
- **Redo cues**: "let me say that again", "cut that", "one more time", "wait",
  "sorry" → remove the cue **and** the take it refers to.
- **Edge fillers**: "okay, recording", "is this on", trailing "and, um, yeah".
- **In-sentence fillers**: only clusters and long ones. A single "um" sounds
  human — do not over-cut.
- **Never**: reorder sentences, rewrite content, cut story, or slice through a
  spoken word. (A hard guard `timeline.snap_to_words()` enforces the last one
  at render time regardless of what the model planned.)
- Cuts: non-overlapping, inside the video, 0.3–45 s each, max 14, and the
  result must still flow as one continuous piece.

## B-roll doctrine (taste rules)

- **Communication over decoration**: a shot only where it *shows* something —
  a list, a number, a place, an object, a process, a before/after.
- **Cadence**: roughly one shot per 30–60 s (light). Personal and emotional
  lines stay on plain footage. Plenty of the video stays plain.
- **Never** cover the hook or an emotional peak; never match-cut B-roll over
  a face mid-sentence.
- Prompts: photorealistic, vertical-friendly, one named light source, no text
  in image, no close-up faces, grounded in the actual location the frames show.
- Engine: RealVisXL V5 stills on the free HF imagegen Space, animated with a
  slow Ken-Burns push. If quota runs out the render simply skips B-roll.

## Captions & title

- Default ON for speech video: word-synced chunks (2–4 words), alternating
  highlight, color from the plan (`#FFD54A` default). ALL CAPS only if asked.
- Title card: ≤ 30–40 chars, 2–3.5 s, placed at a natural opening beat. It
  must fit what the opening shot actually shows.

## Music

- Ambient bed at 10–20 % volume, ducked under speech, never a beat that
  competes with talking. `none` if the user says so.

## The conversation is the editor tab

- Every reply regenerates the plan in place (previous plan + new instruction).
- Nothing renders until **✅** is tapped; **🗑** drops everything.
- Failed renders return to awaiting with the reason — one tap retries.
