"""
Moment Engine v3: final ranking, clip edges and the response format.
Pure functions, no I/O.
"""

from typing import Any, Dict, List, Optional, Tuple

import numpy as np

SIGNAL_LABELS = {"audio": "audio spike", "heatmap": "replay peak", "comments": "comment timestamps"}


def fmt(sec: float) -> str:
    sec = max(0, int(round(sec)))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def duration_bounds(target: int) -> Tuple[int, int]:
    target = int(target or 45)
    return max(12, int(round(target * 0.5))), max(60, int(round(target * 1.5)))


def fix_duration(s: float, e: float, min_d: float, max_d: float, lo: float, hi: float) -> Tuple[float, float]:
    """Keep the payoff: grow the end first when short, trim the start when long."""
    s, e = max(lo, s), min(hi, e)
    if e <= s:
        e = min(hi, s + min_d)
    if e - s < min_d:
        e = min(hi, s + min_d)
        s = max(lo, e - min_d)
    if e - s > max_d:
        s = e - max_d
    return round(s, 2), round(e, 2)


def snap_to_quiet(s: float, e: float, rms_hops: Optional[np.ndarray], hop_s: float,
                  lo: float, hi: float) -> Tuple[float, float]:
    """Move the cut points onto the quietest nearby half-second (breath / pause)."""
    if rms_hops is None or len(rms_hops) == 0:
        return s, e

    def quietest(a: float, b: float, fallback: float) -> float:
        i0, i1 = int(max(0, a) / hop_s), int(max(0, b) / hop_s) + 1
        seg = rms_hops[i0:i1]
        if len(seg) == 0 or np.all(np.isnan(seg)):
            return fallback
        return (i0 + int(np.nanargmin(seg))) * hop_s

    ns = quietest(max(lo, s - 2.0), min(hi, s + 0.5), s)
    ne = quietest(max(lo, e - 0.5), min(hi, e + 2.5), e) + hop_s
    if ne - ns < 5:
        return s, e
    return round(ns, 2), round(min(hi, ne), 2)


def signal_why(signals: Dict[str, float], n_comment_hits: int = 0) -> List[str]:
    why = []
    for name in ("audio", "heatmap", "comments"):
        if signals.get(name, 0.0) >= 0.45:
            label = SIGNAL_LABELS[name]
            if name == "comments" and n_comment_hits:
                label = f"{n_comment_hits} comment timestamps"
            why.append(label)
    return why


def _overlap(a: Dict, b: Dict) -> float:
    inter = max(0.0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
    return inter / max(1e-6, min(a["end"] - a["start"], b["end"] - b["start"]))


def build_moments(
    windows: List[Dict],
    verdicts: Dict[int, Dict],
    rms_hops: Optional[np.ndarray],
    hop_s: float,
    range_start: float,
    range_end: float,
    target: int,
    max_moments: int,
    comment_times: Optional[List[float]] = None,
) -> List[Dict[str, Any]]:
    min_d, max_d = duration_bounds(target)
    judged = bool(verdicts)
    cands = []
    for w in windows:
        v = verdicts.get(w["idx"])
        sig = float(w.get("signal_score", 0.0))
        if v:
            s = v["start"] if v["start"] is not None else w["peak"] - target * 0.6
            e = v["end"] if v["end"] is not None else s + target
            final = 0.75 * v["score"] + 25.0 * min(1.0, sig * 1.5)
            if not v["is_highlight"]:
                final *= 0.5
        else:
            s, e = w["peak"] - target * 0.6, w["peak"] + target * 0.4
            final = 40.0 + 45.0 * min(1.0, sig * 1.5)
        s, e = fix_duration(s, e, min_d, max_d, max(range_start, w["start"] - 10), min(range_end, w["end"] + 10))
        s, e = snap_to_quiet(s, e, rms_hops, hop_s, range_start, range_end)
        hits = sum(1 for t in (comment_times or []) if s - 5 <= t <= e + 5)
        why = signal_why(w.get("signals", {}), hits)
        if v:
            why.append(("Gemini watched: " if v.get("by") == "gemini" else "dialogue: ") + v["type"])
        cands.append({"w": w, "v": v, "start": s, "end": e, "final": final, "why": why})

    cands.sort(key=lambda c: c["final"], reverse=True)
    picked: List[Dict] = []
    for c in cands:
        if c["v"] and c["v"].get("duplicate"):
            continue
        if any(_overlap(c, p) > 0.3 for p in picked):
            continue
        picked.append(c)

    if judged:
        good = [c for c in picked if c["v"] and c["v"]["is_highlight"]]
        rest = [c for c in picked if c not in good]
        picked = good + rest[: max(0, 3 - len(good))]   # never fewer than 3 if we have them
    picked = picked[:max_moments]

    moments = []
    for n, c in enumerate(picked, start=1):
        v, w = c["v"], c["w"]
        dur = round(c["end"] - c["start"], 1)
        score = int(round(max(1.0, min(99.0, c["final"]))))
        signal_pct = int(round(100 * min(1.0, float(w.get("signal_score", 0.0)) * 1.5)))
        if v:
            title = v["title"] or f"Highlight at {fmt(c['start'])}"
            reason = v["reason"] or "Picked as a highlight."
            topic = v["type"]
        else:
            title = f"Highlight at {fmt(c['start'])}"
            reason = ("Strong " + ", ".join(c["why"]) if c["why"] else "Signal peak") + " (picked by sound only, not checked)."
            topic = "unverified"
        moments.append({
            "id": f"moment_{n}",
            "title": title,
            "start": round(c["start"], 1),
            "end": round(c["end"], 1),
            "duration": dur,
            "start_formatted": fmt(c["start"]),
            "end_formatted": fmt(c["end"]),
            "duration_formatted": fmt(dur),
            # both naming styles are read by the frontend
            "score": score,
            "virality_score": score,
            "reason": reason,
            "virality_reason": reason,
            "hook_quote": (v or {}).get("hook_quote", ""),
            "topic": topic,
            "heatmap_score": signal_pct,
            "verified": bool(v) and v.get("by") == "gemini",
            # what looked at this moment: the clip itself, its dialogue, or only the sound level
            "checked_by": ("video" if v.get("by") == "gemini" else "dialogue") if v else "sound",
            "why": c["why"],
            "events": (v or {}).get("events", []),
        })
    return moments
