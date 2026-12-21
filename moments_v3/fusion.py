"""
Moment Engine v3: turn the free signals into per-second scores and pick
candidate windows for Gemini to check. Pure numpy, no I/O.
"""

import math
from typing import Dict, List, Optional, Tuple

import numpy as np

SIGNAL_WEIGHTS = {"audio": 0.45, "heatmap": 0.35, "comments": 0.20}


def _moving_avg(x: np.ndarray, w: int) -> np.ndarray:
    if w <= 1 or len(x) == 0:
        return x.astype(np.float32)
    k = np.ones(w, dtype=np.float32) / w
    return np.convolve(x, k, mode="same").astype(np.float32)


def _rolling_median(x: np.ndarray, w: int) -> np.ndarray:
    """Centred rolling median (window w, odd), edges padded."""
    if len(x) == 0:
        return x
    half = w // 2
    padded = np.pad(x, (half, half), mode="edge")
    view = np.lib.stride_tricks.sliding_window_view(padded, w)
    return np.median(view, axis=1).astype(np.float32)


def hops_to_seconds(rms_hops: np.ndarray, hop_s: float = 0.5) -> np.ndarray:
    """Energy-correct RMS per whole second (NaN where there is no audio)."""
    per = max(1, int(round(1.0 / hop_s)))
    n = len(rms_hops) // per
    if n == 0:
        return np.zeros(0, dtype=np.float32)
    sq = np.square(rms_hops[: n * per].reshape(n, per))
    with np.errstate(invalid="ignore"):
        return np.sqrt(np.nanmean(sq, axis=1)).astype(np.float32)


def audio_track(rms_sec: np.ndarray) -> Optional[np.ndarray]:
    """
    0..1 per second. Two parts:
    - loud: how far above the local (61 s) baseline this second is
    - burst: a jump from the previous 10 s to the next 2 s (calm -> scream / laugh / blast)
    """
    if len(rms_sec) < 20 or np.all(np.isnan(rms_sec)):
        return None
    has = ~np.isnan(rms_sec)
    db = 20.0 * np.log10(np.where(has, rms_sec, 1e-6) + 1e-6)
    floor = np.percentile(db[has], 5)
    db = np.where(has, db, floor)

    base = _rolling_median(db, 61)
    dev = db - base
    spread = 1.4826 * np.median(np.abs(dev[has])) + 1.0  # dB, robust
    loud = np.clip(dev / (3.0 * spread), 0.0, 1.0)

    cs = np.concatenate([[0.0], np.cumsum(db)])
    n = len(db)
    burst = np.zeros(n, dtype=np.float32)
    for t in range(10, n - 2):
        prev = (cs[t] - cs[t - 10]) / 10.0
        nxt = db[t:t + 3].max()
        burst[t] = (nxt - prev - 3.0) / 9.0
    burst = np.clip(burst, 0.0, 1.0)

    score = 0.55 * loud + 0.45 * burst
    score[~has] = 0.0
    return _moving_avg(score.astype(np.float32), 3)


def heatmap_track(heatmap: List[Dict], n_sec: int) -> Optional[np.ndarray]:
    """Most Replayed curve, relative to the video's own typical level (0..1)."""
    if not heatmap or n_sec <= 0:
        return None
    raw = np.zeros(n_sec, dtype=np.float32)
    for h in heatmap:
        s = int(max(0, math.floor(float(h.get("start_time", 0)))))
        e = int(min(n_sec, math.ceil(float(h.get("end_time", s + 1)))))
        if e > s:
            raw[s:e] = float(h.get("value", 0.0))
    med, top = float(np.median(raw)), float(raw.max())
    if top - med < 0.05:  # flat curve: nothing stands out
        return None
    return np.clip((raw - med) / (top - med), 0.0, 1.0)


def comments_track(pairs: List[Tuple[float, float]], n_sec: int, sigma: float = 8.0) -> Optional[np.ndarray]:
    """Gaussian bumps where people wrote timestamps; needs at least 2 mentions."""
    if n_sec <= 0 or len(pairs) < 2:
        return None
    x = np.zeros(n_sec, dtype=np.float32)
    span = int(3 * sigma)
    for t, w in pairs:
        c = int(t)
        lo, hi = max(0, c - span), min(n_sec, c + span + 1)
        if lo >= hi:
            continue
        idx = np.arange(lo, hi, dtype=np.float32)
        x[lo:hi] += w * np.exp(-0.5 * ((idx - t) / sigma) ** 2)
    m = float(x.max())
    return x / m if m > 0 else None


def fuse(tracks: Dict[str, Optional[np.ndarray]], n_sec: int) -> Tuple[np.ndarray, List[str]]:
    """Weighted average of the tracks that exist (weights renormalised)."""
    present = [k for k, v in tracks.items() if v is not None and k in SIGNAL_WEIGHTS]
    fused = np.zeros(n_sec, dtype=np.float32)
    if not present:
        return fused, []
    total = sum(SIGNAL_WEIGHTS[k] for k in present)
    for k in present:
        v = tracks[k][:n_sec]
        fused[: len(v)] += (SIGNAL_WEIGHTS[k] / total) * v
    return fused, present


def pick_windows(
    fused: np.ndarray,
    tracks: Dict[str, Optional[np.ndarray]],
    k: int,
    range_start: float,
    range_end: float,
    pre: float = 55.0,
    post: float = 35.0,
    min_gap: float = 75.0,
    min_score: float = 0.04,
) -> List[Dict]:
    """
    Greedy peak picking with suppression. Each window is pre+post seconds with the
    peak ~60% in, so Gemini sees the setup before the climax and the reaction after.
    """
    n = len(fused)
    lo, hi = int(max(0, range_start)), int(min(n, range_end))
    if hi - lo < 5:
        return []
    smooth = _moving_avg(fused, 5)
    masked = np.full(n, -1.0, dtype=np.float32)
    masked[lo:hi] = smooth[lo:hi]
    length = pre + post
    out: List[Dict] = []
    while len(out) < k:
        i = int(np.argmax(masked))
        if masked[i] < min_score:
            break
        s = max(float(lo), i - pre)
        e = min(float(hi), s + length)
        s = max(float(lo), e - length)
        signals = {
            name: round(float(tr[i]), 3)
            for name, tr in tracks.items() if tr is not None and i < len(tr)
        }
        out.append({
            "idx": len(out),
            "peak": float(i),
            "start": round(s, 1),
            "end": round(e, 1),
            "signal_score": round(float(smooth[i]), 3),
            "signals": signals,
        })
        a, b = max(0, int(i - min_gap)), min(n, int(i + min_gap) + 1)
        masked[a:b] = -1.0
    return out
