#!/usr/bin/env python3
"""beat.py — $0 beat detection for the edit/anime pipeline (Batch 8b).

Deterministic tempo + beat grid from any audio ffmpeg can decode.
No librosa/aubio — numpy only (already in CI), ffmpeg does the decoding.

Method
------
  PCM (mono 22050) -> STFT magnitude -> spectral-flux onset envelope
  -> adaptive-threshold peaks (onsets, for placement work)
  -> autocorrelation tempo with a musical prior (resolves octave ambiguity
     toward ~125 BPM — the practical center of most edit/song material)
  -> parabolic peak interpolation for sub-frame BPM accuracy
  -> beat phase = envelope maximization over one beat period
  -> RMS energy curve + coarse loud/quiet sections

Targets (test gate): BPM within +/-2, beat times within +/-50 ms.

Output (JSON-safe):
  {"bpm": float|null, "beat_period": float|null, "beats": [...],
   "onsets": [...], "energy": [{"t": s, "rms": f}...],
   "sections": [{"t0": s, "t1": s, "tag": "loud"|"quiet"}...],
   "duration": float}

CLI:
  python scripts/beat.py song.mp3 [--json out.json]
"""

import argparse
import json
import subprocess
import sys

import numpy as np

SR = 22050
FRAME = 1024            # 46 ms analysis window
HOP = 512               # ~23 ms hop -> ~43 fps onset resolution
MIN_GAP = 0.095         # min seconds between onsets
BPM_LO, BPM_HI = 60.0, 200.0
BPM_PRIOR = 125.0       # musical prior center (octave tie-break)
PRIOR_SIGMA = 0.65      # log2 width of the prior


def load_pcm(path):
    """Decode any audio to mono float32 via ffmpeg (raises on failure)."""
    p = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le",
         "-ac", "1", "-ar", str(SR), "-"],
        capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {p.stderr[-300:]!r}")
    if not p.stdout:
        return np.zeros(0, dtype=np.float32)
    return (np.frombuffer(p.stdout, dtype=np.int16)
            .astype(np.float32) / 32768.0)


def onset_envelope(x):
    """STFT spectral flux (half-wave rectified). Returns (env, fps)."""
    if len(x) < FRAME * 2:
        return np.zeros(0, dtype=np.float32), SR / HOP
    frames = np.lib.stride_tricks.sliding_window_view(x, FRAME)[::HOP]
    win = np.hanning(FRAME).astype(np.float32)
    spec = np.abs(np.fft.rfft(frames * win, axis=1))
    d = np.diff(spec, axis=0)
    np.maximum(d, 0.0, out=d)
    flux = np.concatenate([[0.0], d.sum(axis=1)]).astype(np.float32)
    return flux, SR / HOP


def _moving(a, win):
    win = max(3, int(win))
    if len(a) < win:
        return np.full(len(a), float(a.mean()) if len(a) else 0.0,
                       dtype=np.float32)
    k = np.ones(win, dtype=np.float32) / win
    return np.convolve(a, k, mode="same")


def detect_onsets(flux, fps):
    """Peaks above an adaptive (moving mean + k*std) threshold."""
    if len(flux) < 8 or float(flux.max()) <= 1e-7:
        return np.zeros(0, dtype=np.float64)
    w = fps * 0.5
    avg = _moving(flux, w)
    std = np.sqrt(np.maximum(_moving(flux ** 2, w) - avg ** 2, 0.0))
    thr = avg + 0.9 * std
    peaks = []
    for t in range(1, len(flux) - 1):
        f = flux[t]
        if f <= thr[t] or f < flux[t - 1] or f <= flux[t + 1]:
            continue
        if not peaks or (t - peaks[-1]) / fps >= MIN_GAP:
            peaks.append(t)
        elif f > flux[peaks[-1]]:
            peaks[-1] = t
    return np.asarray(peaks, dtype=np.float64)


def estimate_bpm(flux, fps):
    """Autocorrelation tempo + musical prior + parabolic refinement."""
    n = len(flux)
    if n < int(fps * 4) or float(flux.max()) <= 1e-7:
        return None
    e = flux.astype(np.float64) - float(flux.mean())
    nfft = 1 << (2 * n - 1).bit_length()
    F = np.fft.rfft(e, nfft)
    ac = np.fft.irfft(F * np.conj(F))[:n]
    ac /= (ac[0] + 1e-12)
    lag_lo = max(2, int(round(fps * 60.0 / BPM_HI)))
    lag_hi = min(n - 2, int(round(fps * 60.0 / BPM_LO)))
    if lag_hi <= lag_lo:
        return None
    lags = np.arange(lag_lo, lag_hi + 1)
    bpms = 60.0 * fps / lags
    prior = np.exp(-0.5 * (np.log2(bpms / BPM_PRIOR) / PRIOR_SIGMA) ** 2)
    scores = ac[lags] * prior
    bi = int(np.argmax(scores))
    # parabolic interpolation for sub-frame BPM resolution
    lag_f = float(lags[bi])
    if 0 < bi < len(scores) - 1:
        y0, y1, y2 = scores[bi - 1], scores[bi], scores[bi + 1]
        den = y0 - 2 * y1 + y2
        if abs(den) > 1e-12:
            lag_f += float(np.clip(0.5 * (y0 - y2) / den, -0.5, 0.5))
    if lag_f <= 0 or ac[lags[bi]] < 0.01:
        return None
    return float(60.0 * fps / lag_f)


def beat_phase(onsets, period, duration):
    """Beat offset (sec) within [0, period) from detected onsets.

    Uses the circular mean of (onset mod period) — onsets are already
    peak-picked to ~frame precision, so this beats raw-envelope scanning
    (which lagged ~60 ms in tests)."""
    if period is None or period <= 0 or len(onsets) < 4:
        return None
    ang = 2.0 * np.pi * (np.mod(onsets, period) / period)
    s, c = float(np.sin(ang).mean()), float(np.cos(ang).mean())
    if s * s + c * c < 1e-6:          # onsets uniformly spread: no phase
        return None
    phase = (np.arctan2(s, c) / (2.0 * np.pi)) % 1.0 * period
    # keep the grid inside the audio: if the implied first beat is at the
    # very end, shift by one period so beats start inside [0, duration)
    while phase > duration - 0.05:
        phase -= period
    return float(phase % period)


def _runs(tags):
    runs, i = [], 0
    while i < len(tags):
        j = i
        while j < len(tags) and tags[j] == tags[i]:
            j += 1
        runs.append([i, j, tags[i]])
        i = j
    return runs


def energy_sections(x, duration):
    win = int(SR * 0.5)
    if len(x) == 0:
        return [], []
    n = int(np.ceil(len(x) / win))
    energy = []
    for i in range(n):
        seg = x[i * win:(i + 1) * win]
        rms = float(np.sqrt(np.mean(seg ** 2))) if len(seg) else 0.0
        energy.append({"t": round(i * 0.5, 3), "rms": round(rms, 5)})
    rms_arr = np.array([e["rms"] for e in energy], dtype=np.float32)
    sm = _moving(rms_arr, 5) if len(rms_arr) >= 3 else rms_arr
    med = float(np.median(sm))
    tags = [1 if v >= med else 0 for v in sm]
    # absorb runs shorter than 1.5 s into a neighbor
    minw = 3
    for _ in range(len(tags) + 1):
        runs = _runs(tags)
        if len(runs) <= 1:
            break
        short = next((r for r in runs if (r[1] - r[0]) < minw), None)
        if short is None:
            break
        idx = runs.index(short)
        new_tag = runs[idx - 1][2] if idx > 0 else runs[idx + 1][2]
        for k in range(short[0], short[1]):
            tags[k] = new_tag
    sections = []
    for a, b, tg in _runs(tags):
        sections.append({"t0": round(a * 0.5, 3),
                         "t1": round(min(b * 0.5, duration), 3),
                         "tag": "loud" if tg else "quiet"})
    return energy, sections


def analyze(path):
    x = load_pcm(path)
    duration = round(len(x) / SR, 3)
    flux, fps = onset_envelope(x)
    if len(flux) < 8 or float(flux.max()) <= 1e-7:
        return {"bpm": None, "beat_period": None, "beats": [],
                "onsets": [], "energy": [], "sections": [],
                "duration": duration}
    onsets = detect_onsets(flux, fps)
    bpm = estimate_bpm(flux, fps)
    if len(onsets) < 4:
        bpm = None                      # not enough rhythmic evidence
    beats = []
    period = None
    if bpm:
        period = round(60.0 / bpm, 5)
        phase = beat_phase(onsets, period, duration)
        if phase is not None:
            t = phase
            while t < duration - 0.05:
                beats.append(round(t, 4))
                t += 60.0 / bpm
    energy, sections = energy_sections(x, duration)
    return {
        "bpm": round(bpm, 3) if bpm else None,
        "beat_period": period,
        "beats": beats,
        "onsets": [round(float(o) / fps, 4) for o in onsets],
        "energy": energy,
        "sections": sections,
        "duration": duration,
    }


def main():
    ap = argparse.ArgumentParser(description="beat/tempo analysis")
    ap.add_argument("audio")
    ap.add_argument("--json", help="write result JSON to this path")
    args = ap.parse_args()
    res = analyze(args.audio)
    out = json.dumps(res, indent=2)
    if args.json:
        with open(args.json, "w") as f:
            f.write(out)
    print(out)


if __name__ == "__main__":
    main()
