#!/usr/bin/env python3
"""tg.py — thin Telegram Bot API client.

Talks to TG_BASE, which is normally https://api.telegram.org but points at
the local Bot API server (http://127.0.0.1:8081) on the runner — local mode
means unlimited file downloads and 2000 MB uploads.

All methods raise TGError with Telegram's own description on failure.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request

TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_BASE = os.environ.get("TG_BASE", "https://api.telegram.org")
CLOUD = "https://api.telegram.org"

# HYBRID ROUTING (learned the hard way): the local Bot API server's session
# never receives pending updates — 101 runs polled it and got [] every time
# while api.telegram.org was holding the user's messages (verified live).
# So CHAT traffic goes to the CLOUD; the local server is used ONLY for file
# transfers (getFile local paths / sendVideo of up to 2000 MB).
CLOUD_METHODS = {
    "getUpdates", "sendMessage", "sendChatAction", "answerCallbackQuery",
    "sendChatPhoto", "sendDocument", "editMessageText",
}


class TGError(RuntimeError):
    pass


def _url(method: str) -> str:
    if not TG_TOKEN:
        raise TGError("TG_TOKEN not set")
    local = TG_BASE.startswith("http://127") or TG_BASE.startswith("http://localhost")
    base = CLOUD if (local and method in CLOUD_METHODS) else TG_BASE
    return f"{base}/bot{TG_TOKEN}/{method}"


def call(method: str, params: dict = None, timeout: int = 60,
         retries: int = 3):
    """JSON POST (GET for read-only is unnecessary — POST works everywhere).

    TRANSIENT NETWORK RETRY: a single `Connection reset by peer` from
    api.telegram.org (seen live on the runner, Errno 104) used to bubble up
    and kill the whole run. Resets/timeouts/5xx now retry with backoff —
    only a real Telegram API error (4xx with description) raises at once.
    """
    data = json.dumps(params or {}).encode()
    for attempt in range(max(1, retries)):
        req = urllib.request.Request(
            _url(method), data=data,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                wait = 1.5 * (attempt + 1)
                print(f"tg: {method} HTTP {e.code} — retry in {wait:.0f}s")
                time.sleep(wait)
                continue
            raise TGError(f"{method}: HTTP {e.code} {e.read()[:300]!r}") \
                from None
        except Exception as e:  # noqa: BLE001 — surface network issues plainly
            transient = any(s in str(e) for s in (
                "reset", "timed out", "timeout", "aborted", "closed",
                "unreachable", "resolution", "Broken pipe"))
            if transient and attempt < retries - 1:
                wait = 1.5 * (attempt + 1)
                print(f"tg: {method} net error ({str(e)[:80]}) — "
                      f"retry in {wait:.0f}s")
                time.sleep(wait)
                continue
            raise TGError(f"{method}: {e}") from None
        if not out.get("ok"):
            raise TGError(f"{method}: {out.get('description')}")
        return out["result"]
    raise TGError(f"{method}: retries exhausted")  # unreachable


def send_video(chat_id, path, caption="", reply_markup=None, timeout=1800):
    """Multipart upload via curl (robust for 100s-of-MB files)."""
    args = ["curl", "-fsS", "--max-time", str(timeout), "-X", "POST",
            _url("sendVideo"),
            "-F", f"chat_id={chat_id}",
            "-F", f"video=@{path}",
            "-F", "supports_streaming=true"]
    if caption:
        args += ["-F", f"caption={caption[:1000]}"]
    if reply_markup:
        args += ["-F", f"reply_markup={json.dumps(reply_markup, ensure_ascii=False)}"]
    p = subprocess.run(args, capture_output=True, text=True)
    if p.returncode != 0:
        raise TGError(f"sendVideo failed: {p.stderr[-300:]}")
    return json.loads(p.stdout)["result"]


def send_file(chat_id, path, kind="document", caption="", timeout=600):
    """Generic multipart upload: kind = document | audio | photo.
    Same curl pattern as send_video — robust and dependency-free."""
    if kind not in ("document", "audio", "photo"):
        raise TGError(f"send_file: unknown kind {kind}")
    args = ["curl", "-fsS", "--max-time", str(timeout), "-X", "POST",
            _url("send" + kind.capitalize()),
            "-F", f"chat_id={chat_id}",
            "-F", f"{kind}=@{path}"]
    if caption:
        args += ["-F", f"caption={caption[:1000]}"]
    p = subprocess.run(args, capture_output=True, text=True)
    if p.returncode != 0:
        raise TGError(f"send{kind.capitalize()} failed: {p.stderr[-300:]}")
    return json.loads(p.stdout)["result"]


def download(file_id: str, dest: str) -> str:
    """Fetch a file. In local mode getFile returns an absolute runner path
    (the server already pulled the bytes from Telegram's DC) — just copy it.
    Falls back to an HTTP download for cloud mode (20 MB cap)."""
    info = call("getFile", {"file_id": file_id}, timeout=120)
    fp = info.get("file_path", "")
    if fp.startswith("/") and os.path.exists(fp):
        import shutil
        shutil.copyfile(fp, dest)
        return dest
    if not fp:
        raise TGError("getFile returned no file_path")
    base = TG_BASE if "127.0.0.1" not in TG_BASE else "https://api.telegram.org"
    url = f"{base}/file/bot{TG_TOKEN}/{fp}"
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=600) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    return dest


def keyboard(rows):
    return {"inline_keyboard": rows}
