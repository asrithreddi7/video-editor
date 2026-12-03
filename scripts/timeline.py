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


def removed_before(t: float, cuts: list) -> float:
    """Total seconds removed from the source timeline before source-time t."""
    return sum(c["end"] - c["start"] for c in cuts if c["end"] <= t)
