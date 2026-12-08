#!/usr/bin/env python3
"""trend.py — TrendAgent scout: the internet -> ONE video concept -> Telegram.

The "agent that follows the trend for you" loop, fully on GitHub Actions:

  1. SCOUT    free, no-key sources: Later's weekly Reels trend roundup
              (hand-curated, updated weekly) + Google Trends RSS (US/IN,
              real-time). Every source is swappable in SOURCES below —
              this is how the agent "updates itself": new feed in, ranked
              out, nothing to retrain.
  2. RANK     freshness + faceless-doable + money angle, minus
              camera-required formats (a faceless account can't do GRWM).
  3. CONCEPT  the same free LLM ring as the editor picks the best trend
              and writes ONE vertical-video concept (title, hook,
              why-now, hashtags). Backlog in the PRIVATE state repo kills
              repeats across days.
  4. PROPOSE  one Telegram message: [🎬 Produce] [⏭ Skip].
              editor.py answers the callback: Produce -> /make -> auto
              render 9:16 -> delivered to the same chat. Nothing runs on
              your Mac.

State (private repo): trends/backlog.json (memory), trends/pending.json
(the one live proposal).
"""

import datetime
import html
import json
import os
import re
import sys
import pathlib
import urllib.request
import urllib.error

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import plan as planner    # noqa: E402 — free LLM ring (text-only here)
import state              # noqa: E402
import tg                 # noqa: E402

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# ── sources ──────────────────────────────────────────────────────────────────
# Each returns [{"name", "why", "age_days", "src"}]. No keys, all free.
# To teach the agent a new habit, add a function here — that's the whole
# "self-updating" story: feeds change, this list doesn't need a model retrain.

def fetch(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def _strip_tags(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(raw))


def later_roundup() -> list:
    """Later's weekly 'top Instagram trends' page (updated ~weekly)."""
    text = _strip_tags(fetch("https://later.com/blog/instagram-reels-trends/"))
    today = datetime.date.today()
    out = []
    # visible form: "Trend: <name> — December 04, 2026 Trend Recap: <pitch>"
    for m in re.finditer(
            r"Trend:\s*(.{3,90}?)\s*[—-]\s*([A-Z][a-z]+ \d{1,2}, \d{4})"
            r"(?:\s*Trend Recap:\s*(.{0,260}))?", text):
        name, date_s, recap = m.group(1).strip(), m.group(2), (m.group(3) or "")
        try:
            d = datetime.datetime.strptime(date_s, "%B %d, %Y").date()
            age = max(0, (today - d).days)
        except ValueError:
            age = 30
        out.append({"name": name.rstrip("* ").strip(),
                    "why": recap.strip(), "age_days": age, "src": "later"})
    return out


def google_trends(geo: str) -> list:
    """Real-time trending searches (RSS, no key)."""
    try:
        xml = fetch(f"https://trends.google.com/trending/rss?geo={geo}")
    except (urllib.error.URLError, OSError) as e:
        print(f"WARN google trends {geo}: {str(e)[:120]}")
        return []
    out = []
    for m in re.finditer(
            r"<item>.*?<title>(.*?)</title>.*?"
            r"(?:<ht:approx_traffic>(.*?)</ht:approx_traffic>)?"
            r"(?:<ht:news_item_title>(.*?)</ht:news_item_title>)?",
            xml, re.S):
        title, traffic, news = (g or "" for g in m.groups())
        title = html.unescape(title).strip()
        if not title:
            continue
        why = f"searching now ({traffic})" if traffic else \
              (html.unescape(news).strip() if news else "")
        out.append({"name": title, "why": why, "age_days": 0,
                    "src": f"trends-{geo}"})
    return out[:25]


# ── ranking ──────────────────────────────────────────────────────────────────
MONEY = ("gift", "worth", "money", "buy", "deal", "product", "wishlist",
         "recommend", "best", "top ", "guide", "shopping", "present",
         "under ", "favorite")
FACELESS = ("list", "facts", "stages", "things", "story", "history", "why ",
            "how ", "nobody", "everyone", "sign", "nostalgia", "ranking",
            "ai ", "tech", "christmas", "year in review", "receipts",
            "version of", "classic")
CAMERA = ("outfit", "makeup", "grwm", "haul", "manicure", "facial", "hair",
          "nail", "skincare", "morning routine", "get ready", "fit check")


def score(item: dict) -> float:
    n = (" " + item["name"].lower() + " " + item.get("why", "").lower())
    s = 1.0
    s += 2.0 * sum(1 for k in MONEY if k in n)
    s += 1.0 * sum(1 for k in FACELESS if k in n)
    s -= 2.0 * sum(1 for k in CAMERA if k in n)
    age = item.get("age_days", 30)
    s += 3.0 if age <= 7 else (1.5 if age <= 30 else 0.0)
    return round(s, 2)


# ── concept ──────────────────────────────────────────────────────────────────
SYSTEM = """You are the strategist behind a FACELESS vertical-video account
(YouTube Shorts / Reels / TikTok). You get internet trends ranked by
freshness and fit. Pick the ONE trend to ride TODAY and write a single
video concept a fully automated pipeline can produce with stock footage,
a narrator voice and captions — no on-camera person, no personal photos.

Rules: ride the trend's format but give it a faceless-friendly subject;
hook must work in the first 2 seconds; 30-45s video; money angle = share
and search intent, never spammy.

Reply with ONLY a JSON object:
{"trend": "<trend name>",
 "why_now": "<one line: why this is hot right now>",
 "title": "<video title>",
 "hook": "<first-line spoken hook>",
 "concept": "<2-3 sentences: the angle the video takes>",
 "hashtags": ["5 hashtags without the # key"]}"""


def make_concept(ranked: list) -> dict:
    lines = []
    for i, t in enumerate(ranked[:8], 1):
        lines.append(f"{i}. {t['name']}  (score {t['score']}, "
                     f"{t['age_days']}d old, {t['src']}) — {t['why'][:160]}")
    user = ("Ranked trends today:\n" + "\n".join(lines) +
            "\n\nReply with ONLY the JSON object.")
    last = None
    for _ in range(3):                     # ring rotates on each retry
        try:
            raw = planner.complete(SYSTEM, user, temperature=0.7)
            c = planner._parse_json(raw)
            if isinstance(c, dict) and c.get("trend") and c.get("title"):
                return c
            last = f"bad JSON: {str(raw)[:120]!r}"
        except Exception as e:             # noqa: BLE001
            last = str(e)[:200]
    raise RuntimeError(f"concept failed: {last}")


# ── main ─────────────────────────────────────────────────────────────────────
def scout() -> list:
    items, errors = [], []
    for fn in (lambda: later_roundup(),
               lambda: google_trends("US"),
               lambda: google_trends("IN")):
        try:
            got = fn()
            print(f"source -> {len(got)} items")
            items += got
        except Exception as e:             # noqa: BLE001
            errors.append(str(e)[:160])
            print(f"WARN source failed: {errors[-1]}")
    if errors and not items:
        raise RuntimeError("all sources down: " + " | ".join(errors))

    # dedupe by name (case-fold), drop anything already in memory
    backlog = state.load("trends/backlog.json", []) or []
    seen = {str(b.get("name", "")).lower() for b in backlog}
    uniq = {}
    for it in items:
        k = it["name"].lower()
        if k and k not in uniq:
            uniq[k] = it
    fresh = [i for i in uniq.values() if i["name"].lower() not in seen]
    ranked = sorted((dict(i, score=score(i)) for i in fresh),
                    key=lambda x: -x["score"])
    print(f"scout: {len(items)} raw -> {len(fresh)} unseen, "
          f"top: {ranked[0]['name'] if ranked else 'NONE'}")
    return ranked


def main() -> int:
    state.clone()
    chat = int(os.environ.get("TG_CHAT", "0") or 0)
    ranked = scout()
    if not ranked:
        print("nothing new on the internet — staying quiet")
        state.push("trend scout: no new trends")
        return 0

    concept = make_concept(ranked)
    now = datetime.datetime.now(datetime.timezone.utc)
    concept.update(status="proposed",
                   created=now.isoformat(timespec="seconds"),
                   candidates=[t["name"] for t in ranked[:8]])
    state.save("trends/pending.json", concept)

    # memory: everything we saw, so tomorrow doesn't re-propose today
    backlog = state.load("trends/backlog.json", []) or []
    backlog += [{"name": t["name"], "seen": now.date().isoformat(),
                 "score": t["score"], "src": t["src"]}
                for t in ranked[:20]]
    state.save("trends/backlog.json", backlog[-500:])

    tags = " ".join("#" + str(h).replace("#", "").replace(" ", "")
                    for h in (concept.get("hashtags") or [])[:5])
    text = (
        "🔥 TrendAgent proposal — "
        f"{now.strftime('%a %d %b %H:%M')} UTC\n\n"
        f"TREND: {concept['trend']}\n"
        f"Why now: {concept.get('why_now', '')}\n\n"
        f"🎬 {concept['title']}\n"
        f"Hook: “{concept.get('hook', '')}”\n"
        f"{concept.get('concept', '')}\n\n"
        f"{tags}\n\n"
        "Tap Produce and I write + render it (9:16, your narrator voice) "
        "— it lands in this chat. Skip and I move on.")
    tg.call("sendMessage", {"chat_id": chat, "text": text,
                            "reply_markup": {"inline_keyboard": [
                                [{"text": "🎬 Produce", "callback_data": "tr:ok"},
                                 {"text": "⏭ Skip",
                                  "callback_data": "tr:no"}]]}})
    state.push(f"trend proposed: {concept['title'][:60]}")
    print(f"proposed: {concept['title']!r}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:                 # noqa: BLE001
        import traceback
        traceback.print_exc()
        try:
            chat = int(os.environ.get("TG_CHAT", "0") or 0)
            if chat:
                tg.call("sendMessage",
                        {"chat_id": chat,
                         "text": f"⚠️ TrendAgent scout failed: {str(e)[:300]}"})
        except Exception:                  # noqa: BLE001
            pass
        sys.exit(1)
