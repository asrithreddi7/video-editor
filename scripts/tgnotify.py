#!/usr/bin/env python3
"""tgnotify.py — one-way progress/notifier messages straight to your chat.

Used from BASH (server build %, workflow failure hook) and from PYTHON
(render progress). Deliberately talks to the CLOUD Bot API
(https://api.telegram.org) — it must work while the local server is still
compiling or dead. Sending text never hits any file-size limit.

CLI:
  python3 tgnotify.py "message"            send once
  python3 tgnotify.py --cmake-progress      parse cmake "[ NN%]" lines from
                                            stdin, message every 10% + ETA
Env: TG_TOKEN + TG_CHAT — silently no-ops if either is missing.
"""

import os
import re
import sys
import time
import urllib.parse
import urllib.request

CLOUD = "https://api.telegram.org"
_last = {}          # throttle key -> last send epoch


def fmt_dur(seconds: float) -> str:
    seconds = max(0, int(round(seconds)))
    if seconds >= 3600:
        return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
    if seconds >= 60:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds}s"


def send(text: str, key: str = None, min_interval: float = 0.0) -> bool:
    """Best-effort: never raises, throttled per key."""
    token = os.environ.get("TG_TOKEN", "")
    chat = os.environ.get("TG_CHAT", "")
    if not token or not chat:
        return False
    now = time.time()
    if key and now - _last.get(key, 0) < min_interval:
        return False
    _last[key or "once"] = now
    data = urllib.parse.urlencode(
        {"chat_id": chat, "text": str(text)[:3800]}).encode()
    try:
        req = urllib.request.Request(f"{CLOUD}/bot{token}/sendMessage",
                                     data=data)
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
        return True
    except Exception:  # noqa: BLE001 — notification must never break work
        return False


def cmake_progress() -> None:
    """Read cmake output on stdin; report every 10% with elapsed + ETA."""
    t0 = time.time()
    last_bucket = -1
    for line in sys.stdin:
        m = re.search(r"\[\s*(\d+)%\]", line)
        if not m:
            continue
        pct = int(m.group(1))
        bucket = pct // 10
        if bucket == last_bucket:
            continue
        last_bucket = bucket
        el = time.time() - t0
        eta = (el / pct) * (100 - pct) if pct >= 3 else 0
        msg = (f"🔧 one-time server build {pct}% · {fmt_dur(el)} elapsed"
               if pct < 100 else
               f"🔧 server build 100% · {fmt_dur(el)} total")
        if eta >= 5:
            msg += f" · ~{fmt_dur(eta)} left"
        send(msg, key="build", min_interval=12)
    send(f"✅ server build finished in {fmt_dur(time.time() - t0)}",
         key="build-done")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--cmake-progress":
        cmake_progress()
    elif len(sys.argv) > 1:
        send(" ".join(sys.argv[1:]))
    else:
        send(sys.stdin.read()[:3800])
