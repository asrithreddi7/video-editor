#!/usr/bin/env python3
"""timeline.py — source-time ⇄ output-time mapping around the cut list.

Everything in the plan lives on the SOURCE timeline (the planner reads the
raw transcript). The renderer produces the OUTPUT timeline (source minus
cuts). These two helpers keep words, B-roll windows and the title card in
sync with where the footage actually ends up.
"""


def normalize(duration: float, cuts: list) -> list:
    """Validated, sorted, merged, non-overlapping cuts inside [0, duration]."""
    out = []
    for c in sorted(cuts, key=lambda c: c.get("start", 0)):
        s = max(0.0, min(float(c["start"]), duration))
        e = max(0.0, min(float(c["end"]), duration))
        if e - s < 0.1:
            continue
        if out and s < out[-1]["end"]:
            out[-1]["end"] = max(out[-1]["end"], e)
        else:
            out.append({"start": s, "end": e})
    return out


def snap_to_words(cuts: list, words: list) -> list:
    """Never cut through a word (the skill's cardinal rule).

    If a cut boundary lands INSIDE a spoken word, move it to the word's edge
    that KEEPS the word whole; drop cuts left under 0.3s by the move.
    """
    if not words:
        return cuts
    out = []
    for c in cuts:
        s, e = c["start"], c["end"]
        for w in words:                      # cuts <= 14, so this is nothing
            if w["s"] < s < w["e"]:
                s = w["e"]                   # word was half-cut: keep it
            if w["s"] < e < w["e"]:
                e = w["s"]
        if e - s >= 0.3:
            out.append({**c, "start": round(s, 2), "end": round(e, 2)})
    return out


def kept_segments(duration: float, cuts: list) -> list:
    """Source ranges that SURVIVE, as [(start, end), ...]."""
    segs, pos = [], 0.0
    for c in cuts:
        if c["start"] > pos:
            segs.append((pos, c["start"]))
        pos = max(pos, c["end"])
    if duration > pos:
        segs.append((pos, duration))
    return [(s, e) for s, e in segs if e - s > 0.05]


def make_mapper(cuts: list):
    """src_time -> output_time (cumulative removal of cut ranges)."""
    def f(t: float) -> float:
        removed = sum(min(c["end"], t) - c["start"] for c in cuts
                      if c["start"] < t)
        return max(0.0, t - removed)
    return f


# ── motion tools: speed ramps + transitions need a smarter mapper ───────────
def normalize_ramps(ramps: list, duration: float, cuts: list) -> list:
    """Clamp speed-ramp windows: inside kept material, clear of cuts, sane
    rate (speech stays intelligible), hook untouched, no overlaps."""
    out = []
    for r in ramps or []:
        if not isinstance(r, dict):
            continue
        try:
            s, e = float(r.get("start", 0)), float(r.get("end", 0))
            rate = float(r.get("rate", 1.5))
        except (TypeError, ValueError):
            continue
        s = max(3.0, min(s, duration))          # never the cold open
        e = max(0.0, min(e, duration))
        if e - s < 0.8:                          # sub-second ramps look broken
            continue
        rate = max(1.1, min(2.0, rate))          # >2x speech is unintelligible
        # keep clear of cuts (a ramp through removed footage has no effect)
        if any(c["start"] < e and s < c["end"] for c in cuts):
            continue
        # no overlap between ramps themselves
        if any(o["start"] < e and s < o["end"] for o in out):
            continue
        out.append({"start": round(s, 2), "end": round(e, 2),
                    "rate": round(rate, 2)})
    return out[:4]


class Mapper:
    """src_time -> OUTPUT_time across cuts + speed ramps + xfade seams.

    Output time = source time
        − seconds removed by cuts before t
        − ramp compaction (a 6s window at 1.5x costs only 4s of output)
        − fade × (number of kept-segment seams before t)
          — each xfade between segments k-1|k shifts segment k back by f.
    Everything a planner places (captions, b-roll, callouts) is SOURCE time;
    this keeps it glued to the picture no matter how the timeline is squeezed.
    """

    def __init__(self, duration: float, cuts: list, ramps: list = None,
                 fade: float = 0.0):
        self.cuts = cuts or []
        self.ramps = ramps or []
        self.fade = max(0.0, float(fade))
        self.segs = kept_segments(duration, self.cuts)

    def pre(self, t: float) -> float:
        """source -> pre-xfade output (cuts + ramps applied)."""
        removed = sum(min(c["end"], t) - c["start"] for c in self.cuts
                      if c["start"] < t)
        comp = 0.0
        for r in self.ramps:
            if r["start"] < t:
                ov = min(r["end"], t) - r["start"]
                if ov > 0:
                    comp += ov * (1.0 - 1.0 / r["rate"])
        return max(0.0, t - removed - comp)

    def _seam_shift(self, t: float) -> float:
        """xfade shifts everything from segment i on back by fade×i."""
        if self.fade <= 0 or not self.segs:
            return 0.0
        i = sum(1 for s, e in self.segs if e <= t)
        i = min(i, len(self.segs) - 1)     # t at last end = still last seg
        return self.fade * i

    def map(self, t: float) -> float:
        return max(0.0, self.pre(t) - self._seam_shift(t))

    @property
    def out_dur(self) -> float:
        """final output duration: kept time − ramp compaction − xfade seams"""
        total = 0.0
        for s, e in self.segs:                     # ramp compaction inside
            for r in self.ramps:
                if s < r["end"] and r["start"] < e:
                    ov = min(e, r["end"]) - max(s, r["start"])
                    if ov > 0:
                        total -= ov * (1.0 - 1.0 / r["rate"])
            total += e - s
        n = max(0, len(self.segs) - 1)
        return max(0.0, total - self.fade * n)

    def pieces(self) -> list:
        """Kept segments split at ramp boundaries: [[(a,b,rate), ...], ...].
        The segment builder speeds only the ramped pieces."""
        out = []
        for s, e in self.segs:
            pts, pos = [], s
            for r in self.ramps:
                a, b = max(s, r["start"]), min(e, r["end"])
                if b - a > 0.05:
                    pts.append((pos, a, 1.0))
                    pts.append((a, b, r["rate"]))
                    pos = b
            pts.append((pos, e, 1.0))
            out.append([(a, b, rt) for a, b, rt in pts if b - a > 0.01])
        return out


def planner_mapper(plan: dict, duration: float, cuts: list):
    """(Mapper, transition) straight from a plan dict — THE single source of
    truth for render AND exports (/srt, /audio), so subtitles, audio and
    picture can never drift apart. Drops the transition when seams are too
    tight for it."""
    ramps = normalize_ramps(plan.get("ramps"), duration, cuts)
    trans = str(plan.get("transition") or "none").lower()
    fade = 0.25 if trans in ("fade", "wipe", "flash") else 0.0
    m = Mapper(duration, cuts, ramps, fade=fade)
    if fade and (len(m.segs) < 2 or
                 any(e - s < 0.9 for s, e in m.segs)):
        trans, fade = "none", 0.0
        m = Mapper(duration, cuts, ramps, fade=0.0)
    return m, (trans if fade else "none")


def removed_before(t: float, cuts: list) -> float:
    """Total seconds removed from the source timeline before source-time t."""
    return sum(c["end"] - c["start"] for c in cuts if c["end"] <= t)
