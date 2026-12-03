#!/usr/bin/env python3
"""state.py — session persistence in the PRIVATE state repo.

The engine repo is public (free unlimited Actions), so nothing personal
may live there: sessions (transcripts, plans, file_ids, update offset) go
to asrithreddi7/video-editor-state — private, yours only. Videos themselves
are NEVER stored anywhere: only Telegram file_ids, re-downloaded on render.
"""

import json
import os
import pathlib
import subprocess

STATE_DIR = pathlib.Path(os.environ.get("STATE_DIR", ".state"))
STATE_REPO = os.environ.get("STATE_REPO", "asrithreddi7/video-editor-state")
STATE_TOKEN = os.environ.get("STATE_TOKEN", "")

_dirty = False


def _git(*args, check=True):
    return subprocess.run(
        ["git", *args], cwd=STATE_DIR, capture_output=True, text=True, check=check)


def clone() -> None:
    if (STATE_DIR / ".git").exists():
        return
    if not STATE_TOKEN:
        raise RuntimeError("STATE_TOKEN not set")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    url = f"https://x-access-token:{STATE_TOKEN}@github.com/{STATE_REPO}.git"
    r = subprocess.run(["git", "clone", "--quiet", url, str(STATE_DIR)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        # Empty repo (first run) clones fine; anything else is a real error.
        raise RuntimeError(f"state clone failed: {r.stderr[-300:]}")


def load(relpath: str, default=None):
    p = STATE_DIR / relpath
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text())
    except json.JSONDecodeError:
        return default


def save(relpath: str, obj) -> None:
    global _dirty
    p = STATE_DIR / relpath
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False))
    _dirty = True


def drop(relpath: str) -> None:
    global _dirty
    p = STATE_DIR / relpath
    if p.exists():
        p.unlink()
        _dirty = True


def get_offset() -> int:
    p = STATE_DIR / "offset.txt"
    try:
        return int(p.read_text().strip())
    except Exception:
        return 0


def set_offset(offset: int) -> None:
    global _dirty
    (STATE_DIR / "offset.txt").write_text(str(offset))
    _dirty = True


def push(message: str) -> bool:
    """Commit+push whatever changed. Never raises — state loss must not kill
    the job after a successful render."""
    global _dirty
    if not _dirty:
        return True
    try:
        _git("add", "-A")
        _git("config", "user.name", "video-editor[bot]")
        _git("config", "user.email", "video-editor@users.noreply.github.com")
        diff = _git("diff", "--cached", "--quiet", check=False)
        if diff.returncode == 0:
            _dirty = False
            return True
        _git("commit", "-q", "-m", message)
        for attempt in range(3):
            r = _git("push", "-q", "origin", "HEAD:main", check=False)
            if r.returncode == 0:
                _dirty = False
                return True
            _git("pull", "--rebase", "-q", "origin", "main", check=False)
        print(f"WARN: state push failed after retries ({message})")
        _dirty = False
        return False
    except Exception as e:  # noqa: BLE001
        print(f"WARN: state push error: {e}")
        _dirty = False
        return False


def session_path(chat_id: int) -> str:
    return f"sessions/{chat_id}.json"


def load_session(chat_id: int, default=None):
    return load(session_path(chat_id), default)


def save_session(chat_id: int, sess: dict) -> None:
    save(session_path(chat_id), sess)
