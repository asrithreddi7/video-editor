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

import html
import json
import os
import pathlib
import re
import subprocess
import time
import urllib.parse
import urllib.request
from collections import Counter

# Wikimedia blocks the default Python UA — every request carries this one.
UA = "video-editor-pipeline/1.0 (github asrithreddi7)"
API_TIMEOUT = 20                       # search/API calls (spec: 10-30s)
DL_SOCKET = 30                         # per-read socket timeout while downloading
DL_TIME = {"video": 120, "image": 45}  # wall-clock budget per download
MAX_BYTES = {"video": 80 * 1024 * 1024, "image": 12 * 1024 * 1024}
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


def _sniff(head: bytes):
    """(kind, ext) from magic bytes, or None if not a media type we accept."""
    if len(head) >= 12 and head[:3] == b"\x00\x00\x00" and head[4:8] == b"ftyp":
        return "video", ".mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "video", ".webm"
    if head[:4] == b"OggS":                      # Commons video/ogg
        return "video", ".ogv"
    if head[:3] == b"\xff\xd8\xff":
        return "image", ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", ".jpg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image", ".jpg"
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
                        hit = _sniff(bytes(head))
                        if hit is None:
                            raise RuntimeError(
                                f"not media: {bytes(head[:16])!r}")
                        if hit[0] != expect:
                            raise RuntimeError(
                                f"expected {expect}, got {hit[0]}")
                        ext = hit[1]
                    f.write(chunk)
        if ext is None:                          # tiny file — sniff what we got
            hit = _sniff(bytes(head))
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
          deadline: float = None) -> str:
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
    if not key:
        print("media: skip Pexels video (PEXELS_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://api.pexels.com/videos/search?per_page=6"
           "&orientation=portrait&query=" + urllib.parse.quote(query))
    data = _get_json(url, headers={"Authorization": key})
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
        path = _grab(f["link"], workdir, query, "video", deadline=dl)
        if path:
            return {"path": path, "kind": "video", "source": "Pexels",
                    "credit": f"{who} / Pexels"}
    return None


def _pixabay_video(query: str, workdir: pathlib.Path):
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key:
        print("media: skip Pixabay video (PIXABAY_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://pixabay.com/api/videos/?per_page=6&q="
           + urllib.parse.quote(query) + "&key=" + urllib.parse.quote(key))
    data = _get_json(url)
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
            path = _grab(u, workdir, query, "video", deadline=dl)
            if path:
                return {"path": path, "kind": "video", "source": "Pixabay",
                        "credit": f"{who} / Pixabay"}
            if tries >= MAX_TRIES:
                return None
    return None


def _commons_search(query: str, kind: str):
    """Yield (page_title, imageinfo) from a Commons filetype: search."""
    filetype = "filetype:video " if kind == "video" else "filetype:bitmap "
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


def _archive_video(query: str, workdir: pathlib.Path):
    dl = _deadline()
    q = urllib.parse.quote(f"{query} AND mediatype:movies")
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
                        "source": "Internet Archive", "credit": str(ident)}
    return None


def find_video(query: str, workdir: pathlib.Path) -> dict | None:
    """First working free video provider. {"path","kind","source","credit"}."""
    query = str(query).strip() or "b-roll"
    workdir = pathlib.Path(workdir)
    for fn in (_pexels_video, _pixabay_video, _commons_video, _archive_video):
        try:
            hit = fn(query, workdir)
        except Exception as e:                    # noqa: BLE001 — fall through
            print(f"media: {fn.__name__} failed: {str(e)[:160]}")
            hit = None
        if hit:
            return hit
    print(f"media: no video found for {query!r}")
    return None


# --------------------------------------------------------------------------
# images
# --------------------------------------------------------------------------

def _pexels_image(query: str, workdir: pathlib.Path):
    key = os.environ.get("PEXELS_API_KEY", "").strip()
    if not key:
        print("media: skip Pexels image (PEXELS_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://api.pexels.com/v1/search?per_page=6"
           "&orientation=portrait&query=" + urllib.parse.quote(query))
    data = _get_json(url, headers={"Authorization": key})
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
            path = _grab(u, workdir, query, "image", deadline=dl)
            if path:
                return {"path": path, "kind": "image", "source": "Pexels",
                        "credit": f"{who} / Pexels"}
            if tries >= MAX_TRIES:
                return None
    return None


def _pixabay_image(query: str, workdir: pathlib.Path):
    key = os.environ.get("PIXABAY_API_KEY", "").strip()
    if not key:
        print("media: skip Pixabay image (PIXABAY_API_KEY not set)")
        return None
    dl = _deadline()
    url = ("https://pixabay.com/api/?image_type=photo&orientation=vertical"
           "&per_page=6&q=" + urllib.parse.quote(query)
           + "&key=" + urllib.parse.quote(key))
    data = _get_json(url)
    tries = 0
    for hit in (data or {}).get("hits") or []:
        u = hit.get("largeImageURL")
        if not u:
            continue
        if time.monotonic() > dl:
            return None
        tries += 1
        path = _grab(u, workdir, query, "image", deadline=dl)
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


def find_image(query: str, workdir: pathlib.Path) -> dict | None:
    """First working free image provider. {"path","kind","source","credit"}."""
    query = str(query).strip() or "b-roll"
    workdir = pathlib.Path(workdir)
    for fn in (_pexels_image, _pixabay_image, _commons_image,
               _openverse_image, _nasa_image):
        try:
            hit = fn(query, workdir)
        except Exception as e:                    # noqa: BLE001 — fall through
            print(f"media: {fn.__name__} failed: {str(e)[:160]}")
            hit = None
        if hit:
            return hit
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
        out.append({"text": _clamp180(text), "source": title})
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
    extract = ""
    kw = keywords(query, 1)
    if kw:
        try:
            extract = _wiki_summary(kw.capitalize())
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
    return [{"text": t, "source": "Wikipedia"} for t in out[:max(1, limit)]]


def find_statements(query: str, limit: int = 6) -> list:
    """Quote statements: Wikiquote first, Wikipedia fills the gaps."""
    limit = max(1, min(int(limit), 20))
    out, seen = [], set()

    def add(items):
        for it in items:
            key = it["text"].strip().lower()
            if key and key not in seen:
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

_PAGE_HOSTS = ("en.wikipedia.org", ".gov", ".mil")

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
