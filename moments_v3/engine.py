"""
Moment Engine v3: orchestration.

    1. free signals: audio loudness, Most Replayed heatmap, comments, captions
    2. Groq LLMs read the dialogue and propose moments; loud peaks fill the gaps
    3. Gemini watches the candidate clips (only when the key's project allows it)
    4. final round compares the best clips with each other; rank, clean cut points

Returns the same JSON shape as the v2 discover endpoint, plus `why`, `checked_by`,
`verified` and `events` per moment.
"""

import math
import os
import shutil
import tempfile
import time
from typing import Any, Dict, List, Optional

import numpy as np

from . import fusion, judge, rank, signals, story, transcript


class NoSignalError(RuntimeError):
    """Nothing to work with (no audio, heatmap, comments or dialogue): let the caller fall back."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def extend_to_reaction(end: float, audio: Optional[np.ndarray], limit: float) -> float:
    """If people are still shouting or laughing just after the last word, keep that in."""
    if audio is None:
        return end
    a, b = int(end), int(min(len(audio), end + 6))
    hot = [t for t in range(a, b) if audio[t] >= story.LOUD]
    return min(limit, max(end, hot[-1] + 1.5)) if hot else end


def merge_candidates(stories: List[Dict], loud: List[Dict], fused: np.ndarray, tracks: Dict,
                     lo: float, hi: float, k: int) -> tuple:
    """
    Dialogue moments first, then loud windows that no dialogue moment covers.
    Returns (windows, verdicts by window idx).
    """
    windows: List[Dict] = []
    verdicts: Dict[int, Dict] = {}
    keep_loud = max(2, k // 4)
    for m in stories[: max(1, k - keep_loud)]:
        s, e = max(lo, m["start"]), min(hi, m["end"])
        if e - s < 5:
            continue
        end = extend_to_reaction(e, tracks.get("audio"), hi)
        seg = fused[int(s): int(end) + 1]
        peak = int(s) + (int(np.argmax(seg)) if len(seg) else 0)
        idx = len(windows)
        windows.append({
            "idx": idx, "peak": float(peak),
            "start": round(max(lo, s - 20), 1), "end": round(min(hi, end + 15), 1),
            "signal_score": round(float(seg.max()) if len(seg) else 0.0, 3),
            "signals": {n: round(float(tr[int(s): int(end) + 1].max()), 3)
                        for n, tr in tracks.items() if tr is not None and int(s) < len(tr)},
        })
        verdicts[idx] = {**m, "start": s, "end": end}
    for w in loud:
        if len(windows) >= k:
            break
        if any(v["start"] - 5 <= w["peak"] <= v["end"] + 10 for v in verdicts.values()):
            continue
        windows.append({**w, "idx": len(windows)})
    return windows, verdicts


def final_round(verdicts: Dict[int, Dict], windows: List[Dict], lines: List[Dict], title: str) -> int:
    """Re-score the best candidates against each other (in place). Returns how many were compared."""
    by_idx = {w["idx"]: w for w in windows}
    best = sorted((i for i, v in verdicts.items() if v["is_highlight"] and v["start"] is not None and v["end"] is not None),
                  key=lambda i: verdicts[i]["score"], reverse=True)[:12]
    ranking = story.compare_moments([{
        "idx": i, "start": verdicts[i]["start"], "end": verdicts[i]["end"], "type": verdicts[i]["type"],
        "loud": by_idx[i].get("signals", {}).get("audio", 0.0) >= story.LOUD,
        "text": transcript.text_between(lines, verdicts[i]["start"], verdicts[i]["end"], 420),
    } for i in best], title)
    for i, r in ranking.items():
        v = verdicts[i]
        # the comparison only reads dialogue, so it counts less for clips Gemini actually watched
        share = 0.25 if v.get("by") == "gemini" else 0.6
        v["score"] = int(round((1 - share) * v["score"] + share * r["score"]))
        if r["duplicate_of"] is not None and ranking.get(r["duplicate_of"], {}).get("score", 0) > r["score"]:
            v["duplicate"] = True
    return len(ranking)


def discover_moments_v3(
    video_source: str,
    target_duration: int = 45,
    max_moments: int = 8,
    known_title: Optional[str] = None,
    known_duration: Optional[float] = None,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    local_path: Optional[str] = None,
    exact_count: bool = False,
) -> Dict[str, Any]:
    """
    local_path: already downloaded copy of the URL's video, used for audio instead of downloading.
    exact_count: return up to max_moments; otherwise the list is capped at V3_MAX_SHOWN (6).
    """
    t0 = time.time()
    target = int(target_duration or 45)
    # a short list of the best beats a long list with fillers
    max_moments = max(1, int(max_moments or 8))
    if not exact_count:
        max_moments = min(max_moments, _env_int("V3_MAX_SHOWN", 6))
    is_url = video_source.startswith("http://") or video_source.startswith("https://")
    work_dir = tempfile.mkdtemp(prefix="moments_v3_")
    try:
        # 1. Free signals
        if is_url:
            src = signals.fetch_youtube_source(
                video_source, work_dir, start_sec=start_sec, end_sec=end_sec,
                max_comments=_env_int("V3_MAX_COMMENTS", 100), local_audio=local_path,
            )
        elif os.path.isfile(video_source):
            src = {
                "title": os.path.splitext(os.path.basename(video_source))[0],
                "duration": signals.probe_duration(video_source),
                "heatmap": [], "comments": [], "audio_path": video_source, "audio_offset": 0.0,
            }
        else:
            raise FileNotFoundError(f"Source not found: {video_source}")

        title = known_title or src.get("title") or "Video"
        duration = float(src.get("duration") or known_duration or 0.0)
        if duration <= 0:
            raise NoSignalError("unknown video duration")
        n_sec = int(math.ceil(duration))
        range_start = max(0.0, float(start_sec or 0.0))
        range_end = min(duration, float(end_sec)) if end_sec else duration
        if range_end - range_start < 20:
            range_start, range_end = 0.0, duration

        rms_hops = None
        if src.get("audio_path"):
            t_a = time.time()
            hops = signals.audio_rms_timeline(src["audio_path"])
            print(f"[MomentsV3] audio loudness read in {time.time() - t_a:.0f}s ({len(hops) * signals.HOP_S / 60:.0f} min)", flush=True)
            rms_hops = signals.place_hops_on_timeline(hops, src.get("audio_offset", 0.0), duration)
        comment_pairs = signals.comment_timestamps(src.get("comments", []), duration)
        t_signals = time.time()

        tracks = {
            "audio": fusion.audio_track(fusion.hops_to_seconds(rms_hops, signals.HOP_S)) if rms_hops is not None else None,
            "heatmap": fusion.heatmap_track(src.get("heatmap", []), n_sec),
            "comments": fusion.comments_track(comment_pairs, n_sec),
        }
        fused, present = fusion.fuse(tracks, n_sec)
        lines = [x for x in src.get("lines") or [] if x["end"] > range_start and x["start"] < range_end]
        if not present and not lines:
            raise NoSignalError("no audio, heatmap, comment or caption signal")

        # 2. Candidates: what is said first, then loud peaks nobody talks over
        long_video = (range_end - range_start) > _env_int("V3_LONG_VIDEO_S", 2700)
        calls = min(_env_int("V3_MAX_GEMINI_CALLS", 2), 2 if long_video else 1)
        k = judge.MAX_WINDOWS_PER_CALL * max(1, calls)
        min_d, max_d = rank.duration_bounds(target)
        loud = fusion.pick_windows(fused, tracks, k, range_start, range_end) if present else []
        if not lines and rms_hops is not None:
            lines = transcript.transcribe_windows(src["audio_path"], loud, work_dir)
        stories = story.find_story_moments(lines, tracks["audio"], fused if present else None, title, min_d, max_d, target)
        windows, verdicts = merge_candidates(stories, loud, fused, tracks, range_start, range_end, k)
        if not windows:
            raise NoSignalError("no candidate moments found")
        n_story = len(verdicts)
        t_story = time.time()

        # 3. Gemini watches the windows (public YouTube videos only for now)
        watched: Dict[int, Dict] = {}
        if is_url and calls > 0 and (src.get("availability") in (None, "public")):
            watched = judge.judge_windows(
                video_source, windows, title, min_d, max_d, target,
                fps=float(os.getenv("V3_GEMINI_FPS", "1.0")),
            )
            verdicts.update(watched)
        t_judge = time.time()

        # 4. Compare the best ones with each other, then rank and format
        print(f"[MomentsV3] step 4/4: comparing the best of {len(verdicts)} moments", flush=True)
        n_compared = final_round(verdicts, windows, lines, title)
        moments = rank.build_moments(
            windows, verdicts, rms_hops, signals.HOP_S, range_start, range_end, target, max_moments,
            comment_times=[t for t, _ in comment_pairs],
        )
        print(
            f"[MomentsV3] '{title}' {rank.fmt(duration)} | signals={present} lines={len(lines)} dialogue={n_story} "
            f"watched={len(watched)} compared={n_compared} moments={len(moments)} | fetch {t_signals - t0:.0f}s, "
            f"dialogue {t_story - t_signals:.0f}s, gemini {t_judge - t_story:.0f}s, total {time.time() - t0:.0f}s",
            flush=True,
        )
        return {
            "video_title": title,
            "duration": duration,
            "duration_formatted": rank.fmt(duration),
            "moments": moments,
            "engine": "moments_v3",
            "verified": bool(watched),
            "signals_used": present + (["dialogue"] if n_story else []),
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
