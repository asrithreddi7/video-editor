#!/usr/bin/env python3
"""media.py — free media harvester: B-roll video, photos, quote statements.

Stdlib only, zero cost. Providers run in order, first success wins:

  video   Pexels -> Pixabay -> Wikimedia Commons -> Internet Archive
  image   Pexels -> Pixabay -> Wikimedia Commons -> Openverse -> NASA
  text    Wikiquote -> Wikipedia summary fallback

Pexels/Pixabay only run when PEXELS_API_KEY / PIXABAY_API_KEY are set;
everything else is keyless. A provider never raises: any failure prints a
one-line warning and returns None/[] so find_*() falls through to the next
one. Downloads stream to <workdir> with a hard size cap (80MB video /
12MB image) and time cap (120s / 45s), and the first bytes must match
known media magic — HTML error pages never land on disk.

Files are saved as broll_<slug>_<n>.mp4 (webm/ogg get their real
extension; ffprobe sniffs content anyway) or broll_<slug>_<n>.jpg.
"""

from __future__ import annotations

import base64
import html
import json
import os
import pathlib
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter

# Wikimedia blocks the default Python UA — every request carries this one.
UA = "video-editor-pipeline/1.0 (github asrithreddi7)"
API_TIMEOUT = 20                       # search/API calls (spec: 10-30s)
DL_SOCKET = 30                         # per-read socket timeout while downloading
DL_TIME = {"video": 120, "image": 45, "audio": 60}  # wall-clock per download
MAX_BYTES = {"video": 80 * 1024 * 1024, "image": 12 * 1024 * 1024,
             "audio": 8 * 1024 * 1024}
PROVIDER_BUDGET = 120                  # seconds one provider may spend total
MAX_TRIES = 3                          # download attempts inside one provider
ARCHIVE_FORMATS = {"MPEG4", "h.264", "512Kb MPEG4", "MPEG4 Mango",
                   "HiRes MPEG4"}


# --------------------------------------------------------------------------
# plumbing
# --------------------------------------------------------------------------

def _slug(text: str, maxlen: int = 36) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return (s[:maxlen].strip("-") or "clip")


def _deadline(seconds: int = PROVIDER_BUDGET) -> float:
    return time.monotonic() + seconds


def _get_json(url: str, headers: dict = None, timeout: int = API_TIMEOUT):
    """GET + json.loads. Raises on any failure — callers wrap."""
    hdr = {"User-Agent": UA}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(5_000_000)
    return json.loads(raw.decode("utf-8", "replace"))


def _sniff(head: bytes, expect: str = ""):
    """(kind, ext) from magic bytes, or None if not a media type we accept.

    With expect="audio", containers that carry BOTH audio and video (ogg)
    count as audio; wav/flac are recognised only there (they'd never appear
    in the video/image paths anyway)."""
    if len(head) >= 12 and head[:3] == b"\x00\x00\x00" and head[4:8] == b"ftyp":
        return "video", ".mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video", ".webm"
    if head[:4] == b"OggS":                      # Commons video/ogg or audio
        return ("audio", ".ogg") if expect == "audio" else ("video", ".ogv")
    if head[:3] == b"\xff\xd8\xff":
        return "image", ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", ".jpg"
    if head[:4] == b"RIFF" and len(head) >= 12:
        if head[8:12] == b"WAVE":
            return "audio", ".wav"
        if head[8:12] == b"WEBP":
            return "image", ".jpg"
    if head[:4] == b"fLaC":
        return "audio", ".flac"
    return None


def _fetch_media(url: str, tmp: pathlib.Path, expect: str,
                 deadline: float = None) -> str:
    """Stream url into tmp with size/time caps + magic check. Returns ext.

    Raises on any failure and removes tmp; never returns junk bytes.
    """
    cap = MAX_BYTES[expect]
    max_time = DL_TIME[expect]
    if deadline is not None:
        max_time = max(10, min(max_time, deadline - time.monotonic()))
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    head = bytearray()
    got = 0
    ext = None
    try:
        with urllib.request.urlopen(req, timeout=DL_SOCKET) as r:
            cl = r.headers.get("Content-Length")
            if cl and cl.isdigit() and int(cl) > cap:
                raise RuntimeError(f"content-length {cl} > {cap} cap")
            stop = time.monotonic() + max_time
            with open(tmp, "wb") as f:
                while True:
                    if time.monotonic() > stop:
                        raise RuntimeError(f"download exceeded {max_time}s")
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > cap:
                        raise RuntimeError(f"over {cap} byte cap")
                    if ext is None and len(head) < 16:
                        head += chunk[:16 - len(head)]
                    if ext is None and len(head) >= 16:
                        hit = _sniff(bytes(head), expect)
                        if hit is None:
                            raise RuntimeError(
                                f"not media: {bytes(head[:16])!r}")
                        if hit[0] != expect:
                            raise RuntimeError(
                                f"expected {expect}, got {hit[0]}")
                        ext = hit[1]
                    f.write(chunk)
        if ext is None:                          # tiny file — sniff what we got
            hit = _sniff(bytes(head), expect)
            if hit is None:
                raise RuntimeError(f"not media (short): {bytes(head[:16])!r}")
            if hit[0] != expect:
                raise RuntimeError(f"expected {expect}, got {hit[0]}")
            ext = hit[1]
        if got < 2048:
            raise RuntimeError(f"only {got} bytes")
        return ext
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _grab(url: str, workdir: pathlib.Path, query: str, expect: str,
          deadline: float = None, provider: str = "") -> str:
    """Download url into workdir as broll_<slug>_<n>.<ext>. Path or None."""
    try:
        workdir.mkdir(parents=True, exist_ok=True)
        slug = _slug(query)
        n = 0
        while list(workdir.glob(f"broll_{slug}_{n}.*")):
            n += 1
        tmp = workdir / f"broll_{slug}_{n}.part"
        ext = _fetch_media(url, tmp, expect, deadline=deadline)
        dest = workdir / f"broll_{slug}_{n}{ext}"
        tmp.rename(dest)
        print(f"media: saved {dest.name} ({dest.stat().st_size} bytes)")
        return str(dest)
    except Exception as e:                       # noqa: BLE001 — never raise
        print(f"media: download failed ({expect}) {str(e)[:160]}")
        if provider:
            _maybe_dead(provider, e)
        try:
            if "tmp" in locals():
                tmp.unlink()
        except OSError:
            pass
        return None


def _parse_length(val) -> float:
    """Archive length: seconds, "42.5", "0:42" or "1:02:03" -> seconds."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    try:
        if ":" in s:
            secs = 0.0
            for part in s.split(":"):
                secs = secs * 60 + float(part)
            return secs
        return float(s)
    except ValueError:
        return None


# --------------------------------------------------------------------------
# visibility & relevance gates (no more black-screen or off-topic b-roll)
# --------------------------------------------------------------------------

_DEAD = set()          # providers disabled for this run (401/403 etc.)


def _maybe_dead(name: str, err) -> None:
    """A 401/403 from a keyed provider means the key is paused — stop
    spending the provider budget on it for the rest of this run."""
    if isinstance(err, urllib.error.HTTPError) and err.code in (401, 403):
        _DEAD.add(name)
        print(f"media: {name} disabled for this run (HTTP {err.code})")


def brightness_profile(path, cap_s: int = 40) -> list:
    """YAVG luminance for each of the first seconds (ffmpeg signalstats)."""
    try:
        p = subprocess.run(
            ["ffmpeg", "-v", "error", "-t", str(cap_s), "-i", str(path),
             "-vf", "fps=1,signalstats,metadata=print:file=-",
             "-f", "null", "-"], capture_output=True, text=True, timeout=90)
    except Exception:  # noqa: BLE001 — advisory only
        return []
    return [float(v) for v in re.findall(r"YAVG=([0-9.]+)",
                                         (p.stdout or "") + (p.stderr or ""))]


def visible_offset(vals: list):
    """First second that is clearly visible (2 consecutive lit samples).

    Returns seconds to start from, or None when the whole profile is dark —
    a black/leader-heavy clip must never reach the timeline (that is exactly
    how a b-roll window became a blank screen)."""
    for i in range(len(vals) - 1):
        if vals[i] > 45 and vals[i + 1] > 45:
            return float(i)
    return None


def image_is_blank(path) -> bool:
    """True for near-black or flat/placeholder stills."""
    try:
        p = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1",
             "-vf", "signalstats,metadata=print:file=-", "-f", "null", "-"],
            capture_output=True, text=True, timeout=30)
    except Exception:  # noqa: BLE001
        return False
    txt = (p.stdout or "") + (p.stderr or "")

    def g(k):
        m = re.search(k + r"=([0-9.]+)", txt)
        return float(m.group(1)) if m else None

    avg, lo, hi = g("YAVG"), g("YMIN"), g("YMAX")
    if avg is None:
        return False
    if avg < 15:
        return True                                   # near-black
    if lo is not None and hi is not None and hi - lo < 12:
        return True                                   # flat gray/white junk
    return False


def relevance(query: str, *texts) -> int:
    """Query keywords that appear in the candidate's metadata (>=4 letters)."""
    words = {w for w in re.findall(r"[a-z]{4,}", str(query).lower())
             if w not in _STOPWORDS}
    blob = " ".join(str(t or "") for t in texts).lower()
    return sum(1 for w in words if w in blob)


# --------------------------------------------------------------------------
# keywords
# --------------------------------------------------------------------------

_STOPWORDS = {
    "the", "and", "that", "with", "this", "have", "from", "they", "been",
    "were", "said", "each", "which", "their", "there", "would", "could",
    "should", "about", "after", "before", "being", "between", "both",
    "during", "every", "found", "great", "above", "below", "under", "over",
    "more", "most", "other", "some", "such", "only", "into", "than", "then",
    "them", "also", "upon", "when", "what", "while", "will", "your", "just",
    "like", "very", "much", "many", "made", "make", "does", "these", "those",
    "through", "again", "further", "here", "where", "which", "because",
    "would", "been", "have", "does", "they", "them", "then", "than", "that",
    "this", "with", "from", "were", "what", "when", "your", "about", "after",
    "before", "under", "over", "most", "some", "such", "only", "also",
    "into", "most", "very", "just", "like", "well", "back", "even", "still",
    "another", "never", "always", "thing", "things", "going", "really",
    "know", "think", "want", "need", "take", "come", "good", "first",
    "last", "long", "down", "work", "life", "world", "hand", "part",
    "place", "right", "fact", "because", "through", "during", "without",
    "again", "once", "here", "why", "how", "all", "any", "few", "same",
    "tell", "called", "using", "used", "one", "two", "out", "get", "one",
    "its", "our", "his", "her", "she", "him", "who", "way", "day", "man",
    "new", "now", "old", "see", "way", "use", "per", "via", "yet",
}


def keywords(text: str, n: int = 3) -> str:
    """Crude topic extraction: top-n frequent meaningful words."""
    words = re.findall(r"[a-z]+", str(text).lower())
    words = [w for w in words if len(w) > 3 and w not in _STOPWORDS]
    if not words:
        return ""
    counts = Counter(words)
    return " ".join(w for w, _ in counts.most_common(max(1, int(n))))


# --------------------------------------------------------------------------
# video
# --------------------------------------------------------------------------

def _pexels_video(query: str, workdir: pathlib.Path):
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key or "pexels" in _DEAD:
        if not key:
            print("media: skip Pexels video (PEXELS_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://api.pexels.com/videos/search?per_page=6"
           "&orientation=portrait&query=" + urllib.parse.quote(query))
    try:
        data = _get_json(url, headers={"Authorization": key})
    except Exception as e:                        # noqa: BLE001
        _maybe_dead("pexels", e)
        raise
    cands = []
    for v in (data or {}).get("videos") or []:
        who = ((v.get("user") or {}).get("name")) or "Pexels"
        for f in v.get("video_files") or []:
            if f.get("link") and (f.get("height") or 0) >= 720:
                cands.append((who, f))
    if not cands:
        return None
    tall = [c for c in cands if (c[1].get("height") or 0) >= 1280] or cands
    mp4 = [c for c in tall if "mp4" in (c[1].get("file_type") or "")] or tall
    mp4.sort(key=lambda c: c[1].get("height") or 10 ** 6)  # smallest >=720p
    for who, f in mp4[:MAX_TRIES]:
        if time.monotonic() > dl:
            break
        path = _grab(f["link"], workdir, query, "video", deadline=dl,
                     provider="pexels")
        if path:
            return {"path": path, "kind": "video", "source": "Pexels",
                    "credit": f"{who} / Pexels"}
    return None


def _pixabay_video(query: str, workdir: pathlib.Path):
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key or "pixabay" in _DEAD:
        if not key:
            print("media: skip Pixabay video (PIXABAY_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://pixabay.com/api/videos/?per_page=6&q="
           + urllib.parse.quote(query) + "&key=" + urllib.parse.quote(key))
    try:
        data = _get_json(url)
    except Exception as e:                        # noqa: BLE001
        _maybe_dead("pixabay", e)
        raise
    tries = 0
    for hit in (data or {}).get("hits") or []:
        who = hit.get("user") or "Pixabay"
        vids = hit.get("videos") or {}
        for q in ("medium", "large", "small"):     # spec order
            u = (vids.get(q) or {}).get("url")
            if not u:
                continue
            if time.monotonic() > dl:
                return None
            tries += 1
            path = _grab(u, workdir, query, "video", deadline=dl,
                         provider="pixabay")
            if path:
                return {"path": path, "kind": "video", "source": "Pixabay",
                        "credit": f"{who} / Pixabay"}
            if tries >= MAX_TRIES:
                return None
    return None


def _commons_search(query: str, kind: str):
    """Yield (page_title, imageinfo) from a Commons filetype: search."""
    filetype = {"video": "filetype:video ",
                "audio": "filetype:audio "}.get(kind, "filetype:bitmap ")
    url = ("https://commons.wikimedia.org/w/api.php?action=query&format=json"
           "&generator=search&gsrnamespace=6&gsrlimit=8&prop=imageinfo"
           "&iiprop=" + urllib.parse.quote("url|mime|size")
           + "&gsrsearch=" + urllib.parse.quote(filetype + query))
    data = _get_json(url)
    pages = ((data or {}).get("query") or {}).get("pages") or {}
    for page in pages.values():
        for ii in page.get("imageinfo") or []:
            yield (page.get("title") or "Wikimedia Commons"), ii


def _commons_video(query: str, workdir: pathlib.Path):
    dl = _deadline()
    tries = 0
    for title, ii in _commons_search(query, "video"):
        if ii.get("mime") not in ("video/webm", "video/ogg", "video/mp4"):
            continue
        if not ii.get("url"):
            continue
        # SEMANTIC GATE (same idea as the Archive one): the file's own
        # title must mention the query — Commons search matches loosely
        # and a topical-sounding query used to accept unrelated clips
        if relevance(query, title) == 0:
            print(f"media: commons off-topic, skipped: {title[:70]!r}")
            continue
        try:
            if int(ii.get("size") or 0) > MAX_BYTES["video"]:
                continue
        except (TypeError, ValueError):
            pass
        if time.monotonic() > dl:
            break
        tries += 1
        path = _grab(ii["url"], workdir, query, "video", deadline=dl)
        if path:
            return {"path": path, "kind": "video",
                    "source": "Wikimedia Commons", "credit": title}
        if tries >= MAX_TRIES:
            break
    return None


SFX_QUERIES = {
    "whoosh": ["whoosh", "swoosh effect", "swipe sound effect",
               "whoosh sound effect"],
    "hit": ["dull thud", "deep hit gravity", "impact boom sound effect",
            "cinematic hit sound effect"],
}
SFX_TITLE_OK = {
    "whoosh": ("whoosh", "swoosh", "swish", "swipe", "swoosh", "transition",
               "wind gust"),
    "hit": ("hit", "thud", "impact", "boom", "bang", "slam", "punch",
            "drum"),
}
SFX_LEN = {"whoosh": 1.6, "hit": 1.2}


def find_sfx(kind: str, workdir: pathlib.Path) -> str | None:
    """A short SFX stem for cut seams ("whoosh") / pop-ins ("hit").

    1. REAL free audio first: Wikimedia Commons CC files (filetype:audio).
    2. If none download/normalise cleanly, a deterministic ffmpeg synth
       (noise sweep / low thud) — pure code, never AI, never fatal.
    Returns a 44.1 kHz stereo wav path (trimmed + levelled) or None."""
    kind = kind if kind in SFX_QUERIES else "whoosh"
    workdir = pathlib.Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    out = workdir / f"sfx_{kind}.wav"
    if out.exists() and out.stat().st_size > 20000:
        return str(out)
    lim = SFX_LEN[kind]

    def _norm(src: str) -> bool:
        """trim + steady level + click-free edges -> out"""
        r = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-i", src,
             "-af", f"atrim=duration={lim:.2f},"
                    "aformat=sample_rates=44100:channel_layouts=stereo,"
                    "dynaudnorm=g=7:f=200,afade=t=out:st="
                    f"{max(0.0, lim - 0.18):.2f}:d=0.18",
             "-c:a", "pcm_s16le", str(out)],
            capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and out.exists() and out.stat().st_size > 20000

    for q in SFX_QUERIES[kind]:
        for title, ii in _commons_search(q, "audio"):
            url = ii.get("url")
            if not url:
                continue
            # topical gate: Commons audio search matches spoken words too
            # ("a recording of the word swoosh") — only real effect files.
            # Wiktionary pronunciations (LL-Q*) are people SAYING the word.
            tl = title.lower()
            if "ll-q" in tl or "wiktionary" in tl:
                continue
            if not any(t in tl for t in SFX_TITLE_OK[kind]):
                continue
            try:
                if int(ii.get("size") or 0) > MAX_BYTES["audio"]:
                    continue
            except (TypeError, ValueError):
                pass
            raw = _grab(url, workdir, "sfx_" + kind, "audio")
            if raw and _norm(raw):
                try:
                    pathlib.Path(raw).unlink()
                except OSError:
                    pass
                print(f"media: SFX {kind}: real Commons file {title[:60]!r}")
                return str(out)
            if raw:
                try:
                    pathlib.Path(raw).unlink()
                except OSError:
                    pass

    # ── deterministic synth fallback (still $0, still no AI) ──────────────
    if kind == "whoosh":
        af = ("anoisesrc=colour=pink:duration=1.0:amplitude=0.8,"
              "volume=eval=frame:volume='if(lt(t,0.45),t/0.45,"
              "max(0,(1.0-(t-0.45)/0.55)))',lowpass=f=2600")
    else:
        af = ("sine=frequency=88:duration=0.6,"
              "volume=eval=frame:volume='exp(-6.0*t)',"
              "aformat=sample_rates=44100")
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", af,
         "-af", f"atrim=duration={lim:.2f},"
                "aformat=sample_rates=44100:channel_layouts=stereo,"
                "afade=t=out:st="
                f"{max(0.0, lim - 0.18):.2f}:d=0.18",
         "-c:a", "pcm_s16le", str(out)],
        capture_output=True, text=True, timeout=60)
    if r.returncode == 0 and out.exists() and out.stat().st_size > 20000:
        print(f"media: SFX {kind}: synthesized (no Commons match)")
        return str(out)
    print(f"media: SFX {kind} unavailable: {r.stderr[:140]}")
    return None


def _archive_video(query: str, workdir: pathlib.Path, collections: str = ""):
    dl = _deadline()
    q = urllib.parse.quote(f"{query} AND mediatype:movies"
                           + (f" AND ({collections})" if collections else ""))
    url = ("https://archive.org/advancedsearch.php?q=" + q
           + "&fl[]=identifier&rows=10&output=json")
    data = _get_json(url)
    docs = ((data or {}).get("response") or {}).get("docs") or []
    for doc in docs:
        ident = doc.get("identifier")
        if not ident:
            continue
        if time.monotonic() > dl:
            break
        try:
            meta = _get_json("https://archive.org/metadata/"
                             + urllib.parse.quote(str(ident), safe=""))
        except Exception as e:                    # noqa: BLE001 — skip id
            print(f"media: archive metadata {ident} failed: {str(e)[:100]}")
            continue
        # SEMANTIC GATE: the item's own metadata must mention the query —
        # this is how "Silicon Valley corporate office" stopped matching a
        # Berkeley rent-board meeting recording.
        md = (meta or {}).get("metadata") or meta or {}
        if relevance(query, md.get("title"), md.get("subject"),
                     md.get("description")) == 0:
            print(f"media: archive off-topic, skipped: "
                  f"{str(md.get('title'))[:70]!r}")
            continue
        cands = []
        for f in (meta or {}).get("files") or []:
            name = f.get("name") or ""
            if (f.get("format") or "") not in ARCHIVE_FORMATS \
                    and not name.lower().endswith(".mp4"):
                continue
            try:
                size = int(f.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            if size and size > MAX_BYTES["video"]:
                continue
            secs = _parse_length(f.get("length"))
            # prefer runtime parseable and <= 90s, then smaller files
            cands.append((0 if (secs is not None and secs <= 90) else 1,
                          size, name))
        cands.sort()
        for _, _, name in cands[:4]:
            if time.monotonic() > dl:
                break
            u = ("https://archive.org/download/"
                 + urllib.parse.quote(str(ident), safe="")
                 + "/" + urllib.parse.quote(name, safe="/"))
            path = _grab(u, workdir, query, "video", deadline=dl)
            if path:
                return {"path": path, "kind": "video",
                        "source": ("Internet Archive (newsreel)"
                                   if collections else "Internet Archive"),
                        "credit": str(ident)}
    return None


# Universal Newsreels (1929-67, public domain) + Prelinger Archives —
# genuine "news channel" footage for history/documentary narration.
_NEWSREEL_SCOPE = ("collection:universal_newsreels OR collection:prelinger")


def _newsreel_video(query: str, workdir: pathlib.Path):
    """Public-domain newsreel search — the real newsreel look (crowds,
    headlines spinning, press conferences) instead of modern stock. Same
    metadata relevance gate + dark-leader skip + size caps as the plain
    archive fetcher; keyless. Tried BEFORE generic archive so period
    material wins when the narration is about the past."""
    return _archive_video(query, workdir, collections=_NEWSREEL_SCOPE)


def _nasa_video(query: str, workdir: pathlib.Path):
    """images-api.nasa.gov — real NASA footage, keyless, no signup.

    The user's b-roll pool was missing NASA video entirely (only images);
    this adds mission/space footage as a first-class source."""
    if "nasa" in _DEAD:
        return None
    dl = _deadline()
    url = ("https://images-api.nasa.gov/search?media_type=video"
           "&page_size=6&q=" + urllib.parse.quote(query))
    try:
        data = _get_json(url)
    except Exception as e:                        # noqa: BLE001
        _maybe_dead("nasa", e)
        raise
    for item in ((data or {}).get("collection") or {}).get("items") or []:
        if time.monotonic() > dl:
            return None
        href = item.get("href")
        if not href:
            continue
        try:
            coll = _get_json(href)
        except Exception:                         # noqa: BLE001
            continue
        urls = ([str(u) for u in coll] if isinstance(coll, list)
                else [str(l.get("href", "")) for l in coll.get("links") or []])
        mp4s = [u.replace("http://", "https://")
                for u in urls if u.lower().split("?")[0].endswith(".mp4")]
        # smallest rendition first (NASA renditions run 50-600 MB — _grab's
        # size cap filters the monsters), every rendition of every item
        for pref in ("~mobile", "~small", "~medium", "~preview", "~orig"):
            for u in [x for x in mp4s if pref in x]:
                if time.monotonic() > dl:
                    return None
                path = _grab(u, workdir, query, "video", deadline=dl,
                             provider="nasa")
                if path:
                    title = next((d.get("title")
                                  for d in item.get("data") or []
                                  if d.get("title")), "")
                    return {"path": path, "kind": "video", "source": "NASA",
                            "credit": str(title)[:80] or "NASA"}
    return None


# burned-in promo text: URLs, domains, @handles, ALLCAPS+number brands
# ("HIGHERCALLING88.COM" was a real reject in production)
_WM_RE = re.compile(r"(https?://\S+|www\.[a-z0-9.-]+\.[a-z]{2,}"
                    r"|[a-z0-9-]{3,}\.(?:com|net|org|tv|io|co|me|xyz)"
                    r"|@[a-z0-9_.]{3,}|\b[A-Z0-9]{5,}\d{1,3}\b)", re.I)


def text_overlay_hit(path) -> bool:
    """True when frames carry a static burned-in watermark (OCR) or a
    persistent bottom text band (subtitles/credits — these would CLASH
    with our own captions, and QA flagged exactly that in production).

    Samples THREE frames SPREAD ACROSS THE WHOLE CLIP (the old sampling
    only ever saw the first ~6 seconds — a watermark at 0:57 slipped
    straight through). A watermark is STATIC, so the same promo text in
    2+ frames rejects the clip; a bottom band counts as a hit when 2+ of
    the 3 frames show readable text down there (moving subtitles still
    trigger — presence, not content, is what we test). Returns False when
    tesseract isn't installed — the gate silently skips, never blocks."""
    exe = shutil.which("tesseract")
    if not exe:
        return False
    try:
        p = pathlib.Path(str(path))
        # clip duration (for spread sampling) — unknown => old behaviour
        dur = 0.0
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "format=duration", "-of", "csv=p=0", str(p)],
                capture_output=True, text=True, timeout=20)
            dur = float((r.stdout or "0").strip() or 0)
        except (ValueError, subprocess.SubprocessError):
            dur = 0.0
        td = p.parent / "_ocr"
        if td.exists():
            for old in td.glob("*.png"):
                old.unlink()
        td.mkdir(exist_ok=True)
        marks = (0.15, 0.5, 0.85) if dur > 6 else (0.05, 0.5, 0.95)
        frames = []
        for i, frac in enumerate(marks):
            ss = max(0.0, dur * frac)
            out = td / f"f{i}.png"
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-ss", f"{ss:.2f}",
                     "-i", str(p), "-frames:v", "1", "-vf", "scale=480:-2",
                     str(out)], capture_output=True, text=True, timeout=30,
                    check=True)
                if out.exists() and out.stat().st_size > 500:
                    frames.append(out)
            except subprocess.SubprocessError:
                continue
        if not frames:
            return False
        wm_hits = 0
        band_hits = 0
        for fr in frames:
            r = subprocess.run([exe, str(fr), "stdout", "--psm", "11"],
                               capture_output=True, text=True, timeout=30)
            ocr = r.stdout or ""
            if _WM_RE.search(ocr):
                wm_hits += 1
            # bottom text band: crop the lowest 25% and count words
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", str(fr),
                     "-vf", "crop=iw:ih*0.25:0:ih*0.75",
                     str(td / "b.png")], capture_output=True, timeout=20,
                    check=True)
                r2 = subprocess.run([exe, str(td / "b.png"), "stdout",
                                     "--psm", "11"],
                                    capture_output=True, text=True,
                                    timeout=30)
                words_ = re.findall(r"[A-Za-z0-9][A-Za-z0-9'’]{1,}",
                                    r2.stdout or "")
                if len(words_) >= 4:
                    band_hits += 1
            except subprocess.SubprocessError:
                pass
        if wm_hits >= 2 or (len(frames) <= 1 and wm_hits == 1):
            print(f"media: burned-in promo text in {wm_hits}/{len(frames)} "
                  f"sampled frame(s) — rejected")
            return True
        if band_hits >= 2 or (len(frames) <= 1 and band_hits == 1):
            print(f"media: bottom text band (subtitles/credits) in "
                  f"{band_hits}/{len(frames)} frames — rejected")
            return True
        return False
    except Exception as e:                        # noqa: BLE001
        print(f"media: watermark scan skipped ({str(e)[:80]})")
        return False


def find_video(query: str, workdir: pathlib.Path, _again: bool = True) -> dict | None:
    """First working free video provider. {"path","kind","source","credit"}.

    Every hit passes a VISIBILITY GATE: the clip's opening must be lit —
    dark leaders are skipped (start offset recorded in "start"), fully dark
    clips are rejected and we fall through to the next provider."""
    query = str(query).strip() or "b-roll"
    workdir = pathlib.Path(workdir)
    for fn in (_pexels_video, _pixabay_video, _commons_video,
               _nasa_video, _newsreel_video, _archive_video):
        if any(p in fn.__name__ for p in _DEAD):
            continue
        try:
            hit = fn(query, workdir)
        except Exception as e:                    # noqa: BLE001 — fall through
            _maybe_dead(fn.__name__.lstrip("_").split("_")[0], e)
            print(f"media: {fn.__name__} failed: {str(e)[:160]}")
            hit = None
        if hit:
            vals = brightness_profile(hit["path"])
            off = visible_offset(vals)
            if vals and off is None:
                print(f"media: {hit['source']} clip too dark — rejected "
                      f"({query!r})")
                continue
            if off:
                hit["start"] = off
                print(f"media: skipping {off:.0f}s dark leader "
                      f"({hit['source']})")
            if text_overlay_hit(hit["path"]):
                print(f"media: {hit['source']} clip has burned-in promo "
                      f"text — rejected ({query!r})")
                continue
            return hit
    # second chance: same search with just the top keywords
    short = keywords(query, 2)
    if _again and len(query.split()) > 3 and short \
            and short.lower() != query.lower():
        print(f"media: retry video search with {short!r}")
        return find_video(short, workdir, _again=False)
    print(f"media: no video found for {query!r}")
    return None


# --------------------------------------------------------------------------
# images
# --------------------------------------------------------------------------

def _pexels_image(query: str, workdir: pathlib.Path):
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key or "pexels" in _DEAD:
        if not key:
            print("media: skip Pexels image (PEXELS_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://api.pexels.com/v1/search?per_page=6"
           "&orientation=portrait&query=" + urllib.parse.quote(query))
    try:
        data = _get_json(url, headers={"Authorization": key})
    except Exception as e:                        # noqa: BLE001
        _maybe_dead("pexels", e)
        raise
    tries = 0
    for p in (data or {}).get("photos") or []:
        who = p.get("photographer") or "Pexels"
        src = p.get("src") or {}
        for k in ("large2x", "portrait", "original", "large"):
            u = src.get(k)
            if not u:
                continue
            if time.monotonic() > dl:
                return None
            tries += 1
            path = _grab(u, workdir, query, "image", deadline=dl,
                         provider="pexels")
            if path:
                return {"path": path, "kind": "image", "source": "Pexels",
                        "credit": f"{who} / Pexels"}
            if tries >= MAX_TRIES:
                return None
    return None


def _pixabay_image(query: str, workdir: pathlib.Path):
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key or "pixabay" in _DEAD:
        if not key:
            print("media: skip Pixabay image (PIXABAY_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://pixabay.com/api/?image_type=photo&orientation=vertical"
           "&per_page=6&q=" + urllib.parse.quote(query)
           + "&key=" + urllib.parse.quote(key))
    try:
        data = _get_json(url)
    except Exception as e:                        # noqa: BLE001
        _maybe_dead("pixabay", e)
        raise
    tries = 0
    for hit in (data or {}).get("hits") or []:
        u = hit.get("largeImageURL")
        if not u:
            continue
        if time.monotonic() > dl:
            return None
        tries += 1
        path = _grab(u, workdir, query, "image", deadline=dl,
                     provider="pixabay")
        if path:
            who = hit.get("user") or "Pixabay"
            return {"path": path, "kind": "image", "source": "Pixabay",
                    "credit": f"{who} / Pixabay"}
        if tries >= MAX_TRIES:
            return None
    return None


def _commons_image(query: str, workdir: pathlib.Path):
    dl = _deadline()
    tries = 0
    for title, ii in _commons_search(query, "image"):
        if ii.get("mime") not in ("image/jpeg", "image/png"):
            continue
        if not ii.get("url"):
            continue
        try:
            if (ii.get("width") or 0) < 800:
                continue
            if int(ii.get("size") or 0) > MAX_BYTES["image"]:
                continue
        except (TypeError, ValueError):
            pass
        if time.monotonic() > dl:
            break
        tries += 1
        path = _grab(ii["url"], workdir, query, "image", deadline=dl)
        if path:
            return {"path": path, "kind": "image",
                    "source": "Wikimedia Commons", "credit": title}
        if tries >= MAX_TRIES:
            break
    return None


def _openverse_image(query: str, workdir: pathlib.Path):
    dl = _deadline()
    url = ("https://api.openverse.org/v1/images/?license_type=commercial"
           "&page_size=6&format=json&q=" + urllib.parse.quote(query))
    data = _get_json(url)      # anonymous rate limits — any error falls to NASA
    tries = 0
    for r in (data or {}).get("results") or []:
        u = r.get("url") or r.get("thumbnail")
        if not u:
            continue
        if time.monotonic() > dl:
            return None
        tries += 1
        path = _grab(u, workdir, query, "image", deadline=dl)
        if path:
            who = r.get("creator") or r.get("title") or "Openverse"
            return {"path": path, "kind": "image", "source": "Openverse",
                    "credit": f"{who} / Openverse"}
        if tries >= MAX_TRIES:
            return None
    return None


def _nasa_image(query: str, workdir: pathlib.Path):
    dl = _deadline()
    url = ("https://images-api.nasa.gov/search?media_type=image&q="
           + urllib.parse.quote(query))
    data = _get_json(url)
    items = ((data or {}).get("collection") or {}).get("items") or []
    tries = 0
    for it in items:
        for link in it.get("links") or []:
            u = link.get("href")
            if not u:
                continue
            if time.monotonic() > dl:
                return None
            tries += 1
            path = _grab(u, workdir, query, "image", deadline=dl)
            if path:
                return {"path": path, "kind": "image", "source": "NASA",
                        "credit": "NASA"}
            if tries >= MAX_TRIES:
                return None
    return None


def find_image(query: str, workdir: pathlib.Path, _again: bool = True) -> dict | None:
    """First working free image provider. {"path","kind","source","credit"}.

    Hits pass a BLANKNESS GATE (flat white/gray placeholder junk is rejected
    and the next provider gets a turn)."""
    query = str(query).strip() or "b-roll"
    workdir = pathlib.Path(workdir)
    for fn in (_pexels_image, _pixabay_image, _commons_image,
               _openverse_image, _nasa_image):
        if any(p in fn.__name__ for p in _DEAD):
            continue
        try:
            hit = fn(query, workdir)
        except Exception as e:                    # noqa: BLE001 — fall through
            _maybe_dead(fn.__name__.lstrip("_").split("_")[0], e)
            print(f"media: {fn.__name__} failed: {str(e)[:160]}")
            hit = None
        if hit:
            if image_is_blank(hit["path"]):
                print(f"media: blank/flat image from {hit['source']} "
                      f"— rejected ({query!r})")
                continue
            if text_overlay_hit(hit["path"]):
                print(f"media: {hit['source']} image has burned-in text "
                      f"— rejected ({query!r})")
                continue
            return hit
    short = keywords(query, 2)
    if _again and len(query.split()) > 3 and short \
            and short.lower() != query.lower():
        print(f"media: retry image search with {short!r}")
        return find_image(short, workdir, _again=False)
    print(f"media: no image found for {query!r}")
    return None


# --------------------------------------------------------------------------
# statements
# --------------------------------------------------------------------------

def _clean_statement(s: str) -> str:
    """Strip wiki markup remnants: templates, tags, links, headings, refs."""
    s = html.unescape(str(s))
    s = re.sub(r"\{\{[^{}]*\}\}", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", s)
    s = re.sub(r"'{2,}", "", s)
    s = re.sub(r"\[[^\]]*\]", " ", s)             # [1], [dagger], [edit]
    s = re.sub(r"\(\([^)]*\)\)", " ", s)          # ((...))
    s = re.sub(r"==+[^=]*==+", " ", s)            # == Quotes ==
    s = re.sub(r"^[*#:\s]+", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _clamp180(s: str) -> str:
    s = re.sub(r"\s+", " ", str(s)).strip()
    if len(s) <= 180:
        return s
    head = s[:180]
    dot = head.rfind(". ")
    if dot >= 40 and len(head[:dot + 1]) >= 10:
        return head[:dot + 1].strip()
    cut = head.rsplit(" ", 1)[0].rstrip(",;:—–- ")
    return cut if len(cut) >= 10 else head


_JUNK = re.compile(r"https?://|ISBN\s*\d|\bRetrieved\b|\bArchived\b"
                   r"|External links|See also|^\W*$")


def _score(s: str) -> int:
    """Prefer quoted pairs, em-dash attributions, trailing famous names."""
    score = 0
    if re.search(r'["“][^"“”]{8,}["”]', s):
        score += 3
    if " — " in s or " – " in s:
        score += 2
    if re.search(r"[—–-]\s*[A-Z][A-Za-z.'\- ]{2,}$", s):
        score += 2
    if re.search(r"\b(?:said|wrote|remarked|observed)\b", s, re.I):
        score += 1
    return score


def _line_candidates(line: str) -> list:
    """A line 40-220 chars is a candidate; longer lines group sentences."""
    if 40 <= len(line) <= 220:
        return [line]
    sents = [x.strip() for x in re.split(r"(?<=[.!?…])\s+", line) if x.strip()]
    out, buf = [], ""
    for s in sents:
        if len(s) > 220:
            if 40 <= len(buf) <= 220:
                out.append(buf)
            buf = ""
            continue
        if buf and len(buf) + 1 + len(s) > 220:
            if 40 <= len(buf) <= 220:
                out.append(buf)
            buf = s
        else:
            buf = f"{buf} {s}".strip() if buf else s
        if len(buf) >= 40:
            out.append(buf)
            buf = ""
    if 40 <= len(buf) <= 220:
        out.append(buf)
    return out


def _wikiquote_statements(query: str, limit: int) -> list:
    url = ("https://en.wikiquote.org/w/api.php?action=query&format=json"
           "&list=search&srnamespace=0&srlimit=4&srsearch="
           + urllib.parse.quote(query))
    data = _get_json(url)
    hits = ((data or {}).get("query") or {}).get("search") or []
    titles = [h.get("title") for h in hits if h.get("title")]
    if not titles:
        return []
    url = ("https://en.wikiquote.org/w/api.php?action=query&format=json"
           "&prop=extracts&explaintext=1&exlimit=20&titles="
           + urllib.parse.quote("|".join(titles)))
    data = _get_json(url)
    pages = ((data or {}).get("query") or {}).get("pages") or {}
    cands = []
    for page in pages.values():
        title = page.get("title") or query
        for raw in (page.get("extract") or "").split("\n"):
            line = _clean_statement(raw)
            if not line or _JUNK.search(line):
                continue
            for cand in _line_candidates(line):
                cands.append((_score(cand), len(cands), cand, title))
    cands.sort(key=lambda c: (-c[0],              # best score first
                              0 if len(c[2]) <= 180 else 1,  # no truncation
                              c[1]))               # stable original order
    out, seen = [], set()
    for _, _, text, title in cands:
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        # real page URL -> the renderer can screenshot the quote in place
        page = urllib.parse.quote(title.replace(" ", "_"), safe="_")
        out.append({"text": _clamp180(text), "source": title,
                    "url": f"https://en.wikiquote.org/wiki/{page}"})
        if len(out) >= limit:
            break
    return out


def _wiki_summary(title: str) -> str:
    d = _get_json("https://en.wikipedia.org/api/rest_v1/page/summary/"
                  + urllib.parse.quote(title.replace(" ", "_"), safe="_"))
    d = d or {}
    if d.get("type") == "disambiguation":
        return ""
    return d.get("extract") or ""


def _wikipedia_statements(query: str, limit: int) -> list:
    """Fallback: 1-2 whole sentences of a Wikipedia summary, source Wikipedia."""
    extract, page_title = "", ""
    kw = keywords(query, 1)
    if kw:
        try:
            extract = _wiki_summary(kw.capitalize())
            if extract:
                page_title = kw.capitalize()
        except Exception as e:                    # noqa: BLE001
            print(f"media: wikipedia summary failed: {str(e)[:100]}")
    if len(extract) < 60:
        try:
            d = _get_json("https://en.wikipedia.org/w/api.php?action=query"
                          "&format=json&list=search&srlimit=4&srsearch="
                          + urllib.parse.quote(query))
            hits = ((d or {}).get("query") or {}).get("search") or []
        except Exception as e:                    # noqa: BLE001
            print(f"media: wikipedia search failed: {str(e)[:100]}")
            hits = []
        for h in hits:
            if not h.get("title"):
                continue
            try:
                cand = _wiki_summary(h["title"])
            except Exception:                     # noqa: BLE001
                continue
            if len(cand) >= 60:
                extract = cand
                page_title = h["title"]
                break
    if len(extract) < 60:
        return []
    out = []
    for s in re.split(r"(?<=[.!?])\s+", extract):
        s = s.strip()
        if 60 <= len(s) <= 200:
            out.append(_clamp180(s))
            if len(out) >= 2:
                break
    if not out and 60 <= len(extract) <= 200:
        out.append(_clamp180(extract))
    url = ("https://en.wikipedia.org/wiki/"
           + urllib.parse.quote(page_title.replace(" ", "_"), safe="_")) \
        if page_title else ""
    recs = []
    for t in out[:max(1, limit)]:
        rec = {"text": t, "source": "Wikipedia"}
        if url:
            rec["url"] = url
        recs.append(rec)
    return recs


def find_statements(query: str, limit: int = 6) -> list:
    """Quote statements: Wikiquote first, Wikipedia fills the gaps.

    STRICT TOPICALITY GATE (user decision: only quotes 100% on-context):
    a quote must share at least TWO keywords with the transcript keywords.
    One shared word ("dark" in anything) is not enough — this is how
    unrelated quotes from a random show stop reaching the card."""
    limit = max(1, min(int(limit), 20))
    out, seen = [], set()

    def add(items):
        for it in items:
            key = it["text"].strip().lower()
            if not key or key in seen:
                continue
            hits = relevance(query, it.get("text"), it.get("source"))
            if hits < 2:
                print(f"media: off-topic quote skipped ({hits} kw): "
                      f"{key[:60]!r}")
                continue
            seen.add(key)
            out.append(it)

    try:
        add(_wikiquote_statements(query, limit))
    except Exception as e:                        # noqa: BLE001
        print(f"media: wikiquote failed: {str(e)[:160]}")
    if len(out) < limit:
        try:
            add(_wikipedia_statements(query, limit))
        except Exception as e:                    # noqa: BLE001
            print(f"media: wikipedia failed: {str(e)[:160]}")
    return out[:limit]


# --------------------------------------------------------------------------
# page screenshots (real public pages — never AI imagery)
# --------------------------------------------------------------------------

_PAGE_HOSTS = ("en.wikipedia.org", "en.wikiquote.org", ".gov", ".mil")

_CHROME_CANDIDATES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def _allowed_page(url: str) -> bool:
    """Same allowlist plan.validate() enforces — defence in depth."""
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(host == h or host.endswith(h) for h in _PAGE_HOSTS) or \
        host.endswith(".gov") or host.endswith(".mil") or \
        host in ("nasa.gov", "fbi.gov", "cdc.gov", "nist.gov", "nsa.gov",
                 "noaa.gov")


def _chrome() -> str | None:
    import shutil
    for cand in _CHROME_CANDIDATES:
        if shutil.which(cand):
            return cand
    return None


def screenshot_page(url: str, workdir: pathlib.Path,
                    w: int, h: int) -> str | None:
    """Headless-Chrome screenshot of a real public page, cropped to a
    w×h viewport (no browser chrome in headless mode).

    Returns the PNG path or None (caller drops the shot — never fatal).
    """
    if not _allowed_page(url):
        print(f"media: page URL not allowed: {url}")
        return None
    exe = _chrome()
    if not exe:
        print("media: no Chrome/Chromium found for page shots")
        return None
    workdir.mkdir(parents=True, exist_ok=True)
    slug = _slug(re.sub(r"[^a-z0-9]+", " ", url.lower()), 40).replace(" ", "_")
    out = workdir / f"page_{slug or 'shot'}.png"
    cmd = [exe, "--headless=new", "--disable-gpu", "--no-sandbox",
           "--disable-dev-shm-usage", "--hide-scrollbars",
           "--disable-extensions", "--run-all-compositor-stages-before-draw",
           f"--window-size={w},{h}", "--virtual-time-budget=12000",
           f"--screenshot={out}", url]
    try:
        subprocess.run(cmd, capture_output=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        print(f"media: screenshot failed: {type(e).__name__}: {str(e)[:120]}")
        return None
    if not out.exists() or out.stat().st_size < 8000:
        print(f"media: empty screenshot for {url}")
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
        return None
    return str(out)


_PACE_DROP = {
    "the", "and", "for", "with", "that", "this", "from", "was", "were",
    "are", "his", "her", "their", "have", "has", "had", "but", "not",
    "you", "all", "can", "its", "into", "than", "then", "when", "what",
    "which", "there", "they", "them", "been", "being", "who", "how",
    "why", "our", "out", "about", "will", "would", "could", "over",
    "after", "before", "during", "under", "between", "through",
    "these", "those", "some", "many", "more", "most", "only", "also",
    "just", "like", "make", "made", "take", "took", "very", "still",
    # glue that snuck into camera picks ("…trip around the Sun. Astronomers
    # call this…") while the REAL page words got cut off at the 6-pick cap
    "around", "across", "because", "where", "every", "never", "always",
    "call", "calls", "look", "looks", "give", "gives", "keep", "keeps",
}


def _pace_keywords(words: list, dur: float) -> list:
    """Spoken content words that should DRIVE the recording's camera.

    Picks the narration's concrete words (nouns/numbers — the things that
    physically appear in an article) with their relative timing inside the
    shot, deduped in spoken order. Glue words are dropped."""
    picks, seen = [], set()
    for w in words or []:
        t = re.sub(r"[^\w'-]+", "", str(w.get("w") or "")).strip().lower()
        keep = (t not in _PACE_DROP
                and ((len(t) >= 4) or (t.isdigit() and len(t) >= 3)))
        if not keep or t in seen:
            continue
        s = float(w.get("s") or 0)
        if s > dur - 1.2:            # word lands after the shot ends
            continue
        seen.add(t)
        picks.append({"t": t, "at": round(s, 2),
                      "end": round(float(w.get("e") or s), 2),
                      "i": len(picks)})
        if len(picks) >= 10:
            break
    return picks


_PACE_SEL = "p,li,h2,h3,td,blockquote"


def _pace_scan_expr(kws: list) -> str:
    """JS: find each spoken keyword in the rendered article and return its
    block index, offset inside the block's text, and the scroll position
    that parks it a third down the viewport.

    Match ladder (production saw 6 keywords -> 0 matches, killing the
    whole camera plan): exact substring → 6-char prefix (page says
    "rotations", we said "rotation") → window.find() across ANY node
    (text split across elements or outside the block selector)."""
    return (
        "(()=>{const kws=" + json.dumps(kws, ensure_ascii=False) + ";"
        "const sel='" + _PACE_SEL + "';"
        "const blocks=[...document.querySelectorAll(sel)];"
        "const out=[];"
        "for(const k of kws){"
        "let hit=null;"
        "for(let bi=0;bi<blocks.length;bi++){"
        "const el=blocks[bi],r=el.getBoundingClientRect();"
        "if(r.height<8||r.width<40)continue;"
        "const txt=(el.textContent||'').toLowerCase();"
        "let idx=txt.indexOf(k.t),mlen=k.t.length;"
        "if(idx<0&&k.t.length>=6){idx=txt.indexOf(k.t.slice(0,6));mlen=6;}"
        "if(idx<0)continue;"
        "hit={i:k.i,bi,idx,len:mlen,"
        "y:Math.max(0,Math.min(el.getBoundingClientRect().top+window.scrollY"
        "-innerHeight*0.32,"
        "document.documentElement.scrollHeight-innerHeight)),"
        "at:k.at,end:k.end};break;}"
        "if(!hit){try{"
        "if(window.find(k.t,false,false,true,false,false,false)){"
        "const s=getSelection();const rr=s.rangeCount?s.getRangeAt(0)"
        ".getBoundingClientRect():null;"
        "if(rr&&(rr.height||rr.width)){"
        "hit={i:k.i,bi:-1,idx:0,len:k.t.length,"
        "y:Math.max(0,Math.min(rr.top+window.scrollY-innerHeight*0.32,"
        "document.documentElement.scrollHeight-innerHeight)),"
        "at:k.at,end:k.end};}}"
        "}catch(e){}}"
        "if(hit)out.push(hit);"
        "if(out.length>=3)break;}"
        "return JSON.stringify(out);})()")


def _pace_timeline(hits: list, dur: float) -> list:
    """Beat plan: land on the headline → eased pan to the passage the
    words are about → HOLD while those words are on screen → next.

    A camera on a tripod, not a thumb flicking Shorts: pans take
    0.7-1.6s (distance-scaled, ease-in-out in JS), holds last 1.7-3.4s
    (scaled to how long the keyword is actually spoken), moves are
    sequenced so they never overlap."""
    stops, cursor, prev_y = [], 1.15, 0.0
    for h in sorted(hits, key=lambda x: x["at"]):
        if len(stops) >= (2 if dur < 8.0 else 3):
            break
        dist = abs(float(h["y"]) - prev_y)
        mv = round(min(1.6, max(0.7, dist / 900.0 * 1.3)), 2)
        arrive = max(cursor + mv, float(h["at"]) - 0.35)
        if arrive + 1.4 > dur:
            break
        hold = min(3.4, max(1.7, float(h["end"]) - float(h["at"]) + 1.4))
        depart = round(min(arrive + hold, dur - 0.3), 2)
        stops.append({"y": round(float(h["y"]), 1),
                      "a": round(arrive, 2), "d": depart, "mv": mv,
                      "from": round(prev_y, 1), "bi": int(h["bi"]),
                      "idx": int(h["idx"]), "len": int(h["len"])})
        cursor, prev_y = depart + 0.1, float(h["y"])
    return stops


def _pace_expr(stops: list, lead: float = 0.0) -> str:
    """JS choreography: drives scroll + yellow keyword highlight from the
    timeline. CSS Custom Highlight API paints the spoken phrase; if the
    Chrome build lacks it, the pans/holds still run (try/catch).
    `lead` = seconds the DOM scan took before this ran — added back so
    beats land on the narration's words, not shifted by the scan."""
    return (
        "(()=>{const stops=" + json.dumps(stops) + ";"
        "try{const s=document.createElement('style');"
        "s.textContent='::highlight(pacehl){background:#ffd54a;"
        "color:#111;}';document.head.appendChild(s);}catch(e){}"
        "const blocks=[...document.querySelectorAll('" + _PACE_SEL + "')];"
        "const ease=k=>k<.5?2*k*k:1-Math.pow(-2*k+2,2)/2;"
        "let cur=-1;"
        "function setHL(st){"
        "try{if(cur>=0)CSS.highlights.delete('pacehl');}catch(e){}"
        "cur=st?st.bi:-1;if(!st)return;"
        "try{const el=blocks[st.bi];if(!el)return;"
        "const w=document.createTreeWalker(el,NodeFilter.SHOW_TEXT);"
        "let n,acc=0,a=null,b=null;"
        "while((n=w.nextNode())){const L=n.data.length;"
        "if(!a&&acc+L>st.idx)a=[n,st.idx-acc];"
        "if(a&&acc+L>=st.idx+st.len){b=[n,st.idx+st.len-acc];break;}"
        "acc+=L;}"
        "if(!a)return;"
        "const r=document.createRange();"
        "r.setStart(a[0],a[1]);"
        "r.setEnd(b?b[0]:a[0],b?b[1]:a[0].data.length);"
        "CSS.highlights.set('pacehl',new Highlight(r));}catch(e){}}"
        "const t0=performance.now(),off=" + json.dumps(round(lead, 2)) + ";"
        "const endT=stops.length?stops[stops.length-1].d+0.4:0;"
        "function frame(now){"
        "const t=(now-t0)/1000+off;let y=window.scrollY;"
        "for(const s of stops){"
        "if(t>=s.d){y=s.y;continue;}"
        "if(t>=s.a){y=s.y;break;}"
        "const k=Math.max(0,Math.min(1,(t-(s.a-s.mv))/s.mv));"
        "y=s.from+(s.y-s.from)*ease(k);break;}"
        "window.scrollTo(0,y);"
        # highlight: clear only while panning to the NEXT stop; after the
        # last stop it stays on as the resting frame of the shot
        "const act=stops.find(s=>t>=s.a&&t<s.d);"
        "if(act){if(act.bi!==cur)setHL(act);}"
        "else{const nxt=stops.find(s=>t<s.a);"
        "if(nxt&&cur!==-1)setHL(null);}"
        "if(t<endT)requestAnimationFrame(frame);}"
        "requestAnimationFrame(frame);})()")


def record_page(url: str, workdir: pathlib.Path, w: int, h: int,
                dur: float = 6.0, words: list = None) -> str | None:
    """LIVE screen-recording of a real allowlisted page — batch 1.

    Opens the page in the SAME headless Chrome as screenshots, then runs
    a PLANNED camera move while a DevTools-Protocol screencast captures
    frames: hold the headline, eased pan to the passage the narration is
    talking about, HOLD there while those words are spoken (Word
    timings from Whisper drive the beats), yellow-highlighting the
    spoken phrase — falls back to a single smooth scroll when no spoken
    keyword appears in the article. Frames are stitched back at their
    REAL capture timestamps (concat demuxer), so even a bursty capture
    stays smooth.

    Returns an MP4 path, or None → caller falls back to the static
    screenshot clip. Allowlist enforced first, hard deadline, never fatal.
    A recording is a real browser session on a real page — still zero AI
    imagery, still no login-walled content.
    """
    if not _allowed_page(url):
        print(f"media: record URL not allowed: {url}")
        return None
    exe = _chrome()
    if not exe:
        return None
    try:
        import websocket              # websocket-client (requirements.txt)
    except ImportError:
        print("media: websocket-client not installed — recording skipped")
        return None
    import select as _select

    dur = max(3.0, min(float(dur), 12.0))
    workdir.mkdir(parents=True, exist_ok=True)
    slug = _slug(re.sub(r"[^a-z0-9]+", " ", url.lower()), 40).replace(" ", "_")
    prof = workdir / "_crprofile"
    proc, ws = None, None
    frames = []                        # (epoch_ms, jpeg bytes)
    try:
        cmd = [exe, "--headless=new", "--disable-gpu", "--no-sandbox",
               "--disable-dev-shm-usage", "--hide-scrollbars",
               "--disable-extensions", "--mute-audio",
               f"--window-size={w},{h}", f"--user-data-dir={prof}",
               "--remote-debugging-port=0", "about:blank"]
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        # Chrome prints "DevTools listening on ws://127.0.0.1:PORT/..."
        port = None
        end = time.monotonic() + 15
        while time.monotonic() < end and port is None and proc.poll() is None:
            r, _, _ = _select.select([proc.stderr], [], [], 1.0)
            if r:
                line = proc.stderr.readline()
                m = re.search(r"DevTools listening on "
                              r"ws://127\.0\.0\.1:(\d+)", line or "")
                if m:
                    port = int(m.group(1))
        if not port:
            print("media: Chrome debug port never came up — no recording")
            return None
        tabs = json.loads(urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=10)
            .read().decode() or "[]")
        ws_url = next((t.get("webSocketDebuggerUrl") for t in tabs
                       if t.get("type") == "page" and t.get("webSocketDebuggerUrl")),
                      None)
        if not ws_url:
            print("media: no debuggable page target — no recording")
            return None
        ws = websocket.create_connection(ws_url, timeout=10)

        seq = [0]

        def send(method, params=None):
            seq[0] += 1
            ws.send(json.dumps({"id": seq[0], "method": method,
                                "params": params or {}}))
            return seq[0]

        def pump(mid=None, until=None, limit=12.0):
            """Receive until command `mid` is answered and (optionally)
            `until()` is true — always dispatching screencast/load events."""
            deadline = time.monotonic() + limit
            got = False
            while time.monotonic() < deadline:
                if until is not None and until() and (mid is None or got):
                    return True
                if mid is None and until is None:
                    return True
                if got and until is None:
                    return True
                try:
                    ws.settimeout(max(0.1, min(0.5,
                                              deadline - time.monotonic())))
                    msg = json.loads(ws.recv())
                except Exception:      # noqa: BLE001 — timeout, keep trying
                    if time.monotonic() >= deadline:
                        return got
                    continue
                if msg.get("method") == "Page.screencastFrame":
                    p = msg.get("params") or {}
                    try:
                        data = base64.b64decode(p.get("data") or "")
                    except Exception:  # noqa: BLE001
                        data = b""
                    ts = float((p.get("metadata") or {}).get("timestamp") or 0)
                    if data and ts > 0:
                        frames.append((ts * 1000.0, data))
                    try:
                        ws.send(json.dumps({
                            "id": seq[0] + 100000 + len(frames),
                            "method": "Page.screencastFrameAck",
                            "params": {"sessionId": p.get("sessionId")}}))
                    except Exception:  # noqa: BLE001
                        pass
                elif msg.get("method") == "Page.loadEventFired":
                    loaded["v"] = True
                elif msg.get("id") == mid:
                    got = True
                    if until is None:
                        return True
            return got

        def eval_js(expression, limit=6.0):
            """Runtime.evaluate that RETURNS the value — used for the DOM
            scan (screencast frames are still acked while waiting)."""
            mid = send("Runtime.evaluate",
                       {"expression": expression, "returnByValue": True})
            deadline = time.monotonic() + limit
            while time.monotonic() < deadline:
                try:
                    ws.settimeout(max(0.1, min(0.5,
                                              deadline - time.monotonic())))
                    msg = json.loads(ws.recv())
                except Exception:      # noqa: BLE001
                    continue
                if msg.get("method") == "Page.screencastFrame":
                    p = msg.get("params") or {}
                    try:
                        data = base64.b64decode(p.get("data") or "")
                    except Exception:  # noqa: BLE001
                        data = b""
                    ts = float((p.get("metadata") or {}).get("timestamp") or 0)
                    if data and ts > 0:
                        frames.append((ts * 1000.0, data))
                    try:
                        ws.send(json.dumps({
                            "id": seq[0] + 300000 + len(frames),
                            "method": "Page.screencastFrameAck",
                            "params": {"sessionId": p.get("sessionId")}}))
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                if msg.get("id") == mid:
                    try:
                        return (((msg.get("result") or {}).get("result")
                                 or {}).get("value"))
                    except Exception:  # noqa: BLE001
                        return None
            return None

        # viewport = output frame size (portrait shorts and landscape alike)
        i = send("Emulation.setDeviceMetricsOverride",
                 {"width": int(w), "height": int(h), "deviceScaleFactor": 1,
                  "mobile": bool(h > w)})
        pump(i)
        pump(send("Page.enable"))
        pump(send("Runtime.enable"))
        nav = send("Page.navigate", {"url": url})
        loaded = {"v": False}
        # Page.loadEventFired marks the DOM ready; then give images/fonts a
        # beat so the recording doesn't start on a white skeleton
        pump(nav, until=lambda: loaded["v"], limit=15)
        load_end = time.monotonic() + 10
        while time.monotonic() < load_end and not loaded["v"]:
            try:
                ws.settimeout(0.4)
                msg = json.loads(ws.recv())
                if msg.get("method") == "Page.loadEventFired":
                    loaded["v"] = True
                elif msg.get("method") == "Page.screencastFrame":
                    continue           # screencast not started yet
            except Exception:          # noqa: BLE001
                pass
        time.sleep(1.0)

        pump(send("Page.startScreencast",
                  {"format": "jpeg", "quality": 70, "maxWidth": int(w),
                   "maxHeight": int(h), "everyNthFrame": 1}))
        t_start = time.monotonic()

        # ── PLANNED camera: pan to what the words are about, HOLD there,
        #    yellow-highlight the spoken phrase (falls back to one smooth
        #    glide when no spoken keyword appears on the page) ───────────
        stops = []
        try:
            kws = _pace_keywords(words, dur)
            if kws:
                raw = eval_js(_pace_scan_expr(kws))
                hits = json.loads(raw or "[]")
                stops = _pace_timeline(hits, dur)
                print(f"media: pace {len(kws)} keyword(s) -> "
                      f"{len(hits)} match(es) in page -> "
                      f"{len(stops)} stop(s)")
        except Exception as e:         # noqa: BLE001 — glide fallback below
            print(f"media: pace scan failed: {str(e)[:100]}")
            stops = []
        lead = time.monotonic() - t_start
        if stops:
            pump(send("Runtime.evaluate",
                      {"expression": _pace_expr(stops, lead)}))
        else:
            scroll_ms = int(max(2.0, dur - 1.0) * 1000)
            expr = ("(() => { const total = Math.max("
                    "document.documentElement.scrollHeight - innerHeight, 0);"
                    "const target = Math.min(total, Math.max(total * 0.7, 480));"
                    f"const ms = {scroll_ms}, t0 = performance.now();"
                    "function step(t){ const k = Math.min(1, (t - t0) / ms);"
                    "const e = 1 - Math.pow(1 - k, 2);"
                    "window.scrollTo(0, target * e);"
                    "if (k < 1) requestAnimationFrame(step); }"
                    "requestAnimationFrame(step); })()")
            pump(send("Runtime.evaluate", {"expression": expr}))
        # capture until the scroll has finished + a short settle
        while time.monotonic() - t_start < dur + 0.6:
            try:
                ws.settimeout(0.3)
                msg = json.loads(ws.recv())
                if msg.get("method") == "Page.screencastFrame":
                    p = msg.get("params") or {}
                    data = base64.b64decode(p.get("data") or "")
                    ts = float((p.get("metadata") or {}).get("timestamp") or 0)
                    if data and ts > 0:
                        frames.append((ts * 1000.0, data))
                    ws.send(json.dumps({
                        "id": seq[0] + 100000 + len(frames),
                        "method": "Page.screencastFrameAck",
                        "params": {"sessionId": p.get("sessionId")}}))
            except Exception:          # noqa: BLE001
                pass
        try:
            send("Page.stopScreencast")
        except Exception:              # noqa: BLE001
            pass
    except Exception as e:             # noqa: BLE001
        print(f"media: recording failed: {type(e).__name__}: {str(e)[:140]}")
        return None
    finally:
        try:
            if ws is not None:
                ws.close()
        except Exception:              # noqa: BLE001
            pass
        try:
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except Exception:      # noqa: BLE001
                    proc.kill()
        except Exception:              # noqa: BLE001
            pass
        try:
            import shutil
            shutil.rmtree(prof, ignore_errors=True)
        except Exception:              # noqa: BLE001
            pass

    need = max(12, int(dur * 3))
    if len(frames) < need:
        print(f"media: only {len(frames)} frames captured "
              f"(<{need}) — falling back to screenshot")
        return None
    fdir = workdir / "_recframes"
    fdir.mkdir(exist_ok=True)
    for old in fdir.glob("*.jpg"):
        old.unlink()
    items, last_ts = [], None
    for n, (ts, data) in enumerate(sorted(frames)):
        if ts == last_ts:
            continue
        last_ts = ts
        p = fdir / f"f{n:05d}.jpg"
        p.write_bytes(data)
        items.append((p, ts))
    if len(items) < need:
        print(f"media: {len(items)} unique frames — falling back")
        return None
    # stitch at REAL capture times (a bursty screencast stays smooth);
    # concat resolves paths against the list's own dir -> write ABSOLUTE.
    # Screencast is silent during static holds, so the clip runs short —
    # freeze-pad the LAST frame (a settled reading position) to land on
    # exactly the window duration the renderer asked for.
    spans = []
    for k, (_, ts) in enumerate(items):
        d = ((items[k + 1][1] - ts) / 1000.0) if k + 1 < len(items) else 0.2
        spans.append(max(0.033, min(d, 0.5)))
    total = sum(spans)
    if total < dur:
        spans[-1] = min(2.5, spans[-1] + (dur - total))
    lines = []
    for k, (p, _) in enumerate(items):
        lines.append(f"file '{p.resolve()}'\nduration {spans[k]:.3f}")
    lines.append(f"file '{items[-1][0].resolve()}'")
    lst = fdir / "concat.txt"
    lst.write_text("\n".join(lines))
    out = workdir / f"rec_{slug or 'page'}.mp4"
    # concat can shave the tail (its final duplicate line drops duration;
    # -t+tpad+concat also mis-trims) — so DON'T trim here: clone-freeze 3s
    # past the end, always over-covering the window. build_stock_clip trims
    # to the exact duration downstream, so no loop jump can be seen.
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
           "-i", str(lst), "-an",
           "-vf", (f"scale={w}:{h}:flags=bicubic,setsar=1,format=yuv420p,"
                   "tpad=stop_mode=clone:stop_duration=3"),
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           str(out)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if r.returncode != 0:
            print(f"media: recording encode failed: {r.stderr[:200]}")
            return None
    except Exception as e:             # noqa: BLE001
        print(f"media: recording encode failed: {str(e)[:140]}")
        return None
    if not out.exists() or out.stat().st_size < 10000:
        return None
    print(f"media: recorded {len(items)} frames -> {out.name} "
          f"({out.stat().st_size // 1024} KB)")
    return str(out)


def _crop_central(png: str, workdir: pathlib.Path) -> str | None:
    """Crop a generous window around the middle of the shot (text-fragment
    matches are scrolled into the centre of the viewport)."""
    out = workdir / ("zoom_" + pathlib.Path(png).name)
    vf = "crop=iw*0.78:ih*0.56:iw*0.11:ih*0.22"
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(png),
                        "-vf", vf, str(out)], capture_output=True, timeout=40)
    except Exception:  # noqa: BLE001
        return None
    return str(out) if out.exists() and out.stat().st_size > 5000 else None


def highlight_rect(png: str):
    """Locate Chrome's text-fragment band (pale purple ~233,210,253) in a
    screenshot. Returns (x, y, w, h) as FRACTIONS of the image, or None —
    the renderer sweeps the yellow marker across exactly this rect."""
    try:
        from PIL import Image
        im = Image.open(png).convert("RGB")
    except Exception:  # noqa: BLE001
        return None
    w, h = im.size
    px = im.load()
    step = max(1, min(w, h) // 500)
    xs, ys = [], []
    for y in range(0, h, step):
        for x in range(0, w, step):
            r, g, b = px[x, y]
            # lavender band; rejects white (b-g=0), links (r<g), black text
            if r > 200 and b > 232 and (b - g) > 20 and (r - g) > 8:
                xs.append(x)
                ys.append(y)
    if len(xs) < 10:
        return None
    x0, x1 = min(xs) / w, (max(xs) + step) / w
    y0, y1 = min(ys) / h, (max(ys) + step) / h
    if (x1 - x0) < 0.04 or (y1 - y0) < 0.006:
        return None
    if (x1 - x0) * (y1 - y0) > 0.6:      # whole-page tint = false positive
        return None
    return (round(x0, 4), round(y0, 4),
            round(min(x1 - x0, 1 - x0), 4), round(min(y1 - y0, 1 - y0), 4))


def _crop_around(png: str, rect, workdir: pathlib.Path):
    """Crop a readable window centred on the highlight band (a real zoom onto
    the quote). Returns (path, rect_in_crop_fractions)."""
    try:
        from PIL import Image
        im = Image.open(png).convert("RGB")
    except Exception:  # noqa: BLE001
        return png, rect
    W, H = im.size
    x0, y0, rw, rh = rect
    cx, cy = x0 + rw / 2, y0 + rh / 2
    cw = min(1.0, max(0.52, rw * 2.6))
    ch = min(1.0, max(0.30, rh * 5.0))
    if cw * W < 700:
        cw = min(1.0, 700 / W)
    if ch * H < 340:
        ch = min(1.0, 340 / H)
    left = min(max(0.0, cx - cw / 2), 1.0 - cw)
    top = min(max(0.0, cy - ch / 2), 1.0 - ch)
    box = (int(left * W), int(top * H), int((left + cw) * W),
           int((top + ch) * H))
    out = workdir / ("zoom_" + pathlib.Path(png).name)
    try:
        im.crop(box).save(out)
    except Exception:  # noqa: BLE001
        return png, rect
    new_rect = ((x0 - left) / cw, (y0 - top) / ch, rw / cw, rh / ch)
    new_rect = tuple(max(0.0, min(1.0, v)) for v in new_rect)
    if new_rect[2] * new_rect[3] <= 0:
        return png, rect
    return str(out), new_rect


def _crop_article(png: str, vw: int, vh: int, workdir: pathlib.Path):
    """Readable fallback window when no highlight band was found:
    a viewport-scale crop (never the entire scroll-height page).
    Fragment screenshots are already scrolled to the quote — crop those
    centred; plain full-page shots get a window near the article lead."""
    try:
        from PIL import Image
        im = Image.open(png).convert("RGB")
    except Exception:                                  # noqa: BLE001
        return None
    W, H = im.size
    if W < 400 or H < 200:
        return None
    scrolled = H <= vh * 1.35                          # viewport shot
    cw = int(W * 0.78)
    ch = int(min(H, vh * 0.66 if scrolled else vh * 0.66))
    ch = max(ch, 240)
    if not scrolled and ch >= H:                       # tiny full-page shot
        ch = int(H * 0.55)
    left = (W - cw) // 2
    top = int(H * 0.06) if scrolled else int(H * 0.12)
    top = max(0, min(top, H - ch))
    out = workdir / ("win_" + pathlib.Path(png).name)
    try:
        im.crop((left, top, left + cw, top + ch)).save(out)
    except Exception:                                  # noqa: BLE001
        return None
    return str(out) if out.exists() and out.stat().st_size > 5000 else None


def screenshot_quote(url: str, text: str, workdir: pathlib.Path,
                     w: int, h: int, highlight: str = ""):
    """Screenshot of the real page with the QUOTE ZOOMED when detectable.

    Chrome Text Fragments (`#:~:text=...`) scroll to and highlight the exact
    phrase in pale purple. One long fragment fails whenever punctuation or
    a page quirk fights the prefix match (production: the whole quote fell
    back to an unreadable full-page shot), so we try a LADDER:
      1. the planner's short `highlight` phrase (most likely to land),
      2. the first ~60 chars of the quote,
      3. the full (≤120 char) prefix,
    first hit wins — cropped to the band with its sweep rect.
    Only if every fragment misses: a cropped article window (readable-ish)
    instead of the entire scroll-height page.
    Returns {"path", "zoomed", "rect"} or None.
    """
    frag = re.sub(r"\s+", " ", str(text or "")).strip().strip("\"'”“")
    if not frag or not _allowed_page(url):
        return None

    cands = []
    hl = re.sub(r"\s+", " ", str(highlight or "")).strip().strip("\"'”“")
    if hl and len(hl) <= 100 and hl.lower() in frag.lower():
        cands.append(hl)
    short = frag[:60]
    if len(short) >= 12:
        short = short.rsplit(" ", 1)[0] if " " in short else short
        if short.lower() not in {c.lower() for c in cands}:
            cands.append(short)
    long_ = frag[:120]
    if len(long_) >= 12:
        long_ = long_.rsplit(" ", 1)[0]
        if long_.lower() not in {c.lower() for c in cands}:
            cands.append(long_)

    tried = []
    for c in cands:
        hl_url = url + "#:~:text=" + urllib.parse.quote(c)
        shot = screenshot_page(hl_url, workdir / "frag", w, h)
        if not shot:
            continue
        tried.append(shot)
        rect = highlight_rect(shot)
        if rect:
            path, rect = _crop_around(shot, rect, workdir)
            print(f"media: quote located via {c[:40]!r} — zoomed, highlight "
                  f"rect {tuple(round(v, 3) for v in rect)}")
            return {"path": path, "zoomed": True, "rect": rect}

    # nothing lit up: a readable article window beats the full scroll page
    plain = tried[0] if tried else screenshot_page(url, workdir / "plain",
                                                   w, h)
    if plain:
        crop = _crop_article(plain, w, h, workdir)
        if crop:
            print(f"media: quote band not visible in {len(cands)} "
                  f"fragment attempt(s) — readable article window")
            return {"path": crop, "zoomed": False, "rect": None}
        print("media: quote band not visible — full-page fallback")
        return {"path": plain, "zoomed": False, "rect": None}
    return None


# --------------------------------------------------------------------------
# smoke test
# --------------------------------------------------------------------------

if __name__ == "__main__":
    import sys
    from concurrent.futures import ThreadPoolExecutor

    query = sys.argv[1] if len(sys.argv) > 1 else "ocean sunset"
    workdir = pathlib.Path(__file__).resolve().parent.parent / "work"
    print(f"media: smoke test for {query!r} -> {workdir}")

    # each call gets a hard ceiling so one stalled provider can't hang the run
    jobs = [("video", lambda: find_video(query, workdir), 300),
            ("image", lambda: find_image(query, workdir), 300),
            ("statements", lambda: find_statements(query), 90)]
    results = {}
    for name, fn, ceiling in jobs:
        ex = ThreadPoolExecutor(max_workers=1)
        t0 = time.monotonic()
        try:
            results[name] = ex.submit(fn).result(timeout=ceiling)
        except Exception as e:                    # noqa: BLE001 — degrade
            print(f"media: {name} smoke test failed: {str(e)[:160]}")
            results[name] = [] if name == "statements" else None
        finally:
            ex.shutdown(wait=False)
        print(f"media: {name} took {time.monotonic() - t0:.1f}s")
    print(json.dumps(results, indent=2, ensure_ascii=False))
