"""
Moment Engine v3: orchestration.

    free signals (audio, heatmap, comments)  ->  ~10-20 candidate windows
    ->  Gemini watches only those windows (public YouTube videos)
    ->  rank, snap the cuts to quiet points, return the moments list

Returns the same JSON shape as the v2 discover endpoint, plus `why`,
`verified` and `events` per moment.
"""

import math
import os
import shutil
import tempfile
import time
from typing import Any, Dict, Optional


from . import fusion, judge, rank, signals


class NoSignalError(RuntimeError):
    """Neither audio, heatmap nor comments were available: let the caller fall back."""


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def discover_moments_v3(
    video_source: str,
    target_duration: int = 45,
    max_moments: int = 8,
    known_title: Optional[str] = None,
    known_duration: Optional[float] = None,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
) -> Dict[str, Any]:
    t0 = time.time()
    target = int(target_duration or 45)
    max_moments = int(max_moments or 8)
    is_url = video_source.startswith("http://") or video_source.startswith("https://")
    work_dir = tempfile.mkdtemp(prefix="moments_v3_")
    try:
        # 1. Free signals
        if is_url:
            src = signals.fetch_youtube_source(
                video_source, work_dir, start_sec=start_sec, end_sec=end_sec,
                max_comments=_env_int("V3_MAX_COMMENTS", 100),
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
        if not present:
            raise NoSignalError("no audio, heatmap or comment signal")

        # 2. Candidate windows (10 per Gemini call; long videos get a second call)
        long_video = (range_end - range_start) > _env_int("V3_LONG_VIDEO_S", 2700)
        calls = min(_env_int("V3_MAX_GEMINI_CALLS", 2), 2 if long_video else 1)
        k = min(judge.MAX_WINDOWS_PER_CALL * max(1, calls), max(8, int(math.ceil(max_moments * 1.4))))
        windows = fusion.pick_windows(fused, tracks, k, range_start, range_end)
        if not windows:
            raise NoSignalError("signals found no candidate windows")

        # 3. Gemini watches the windows (public YouTube videos only for now)
        min_d, max_d = rank.duration_bounds(target)
        verdicts: Dict[int, Dict] = {}
        if is_url and calls > 0 and (src.get("availability") in (None, "public")):
            verdicts = judge.judge_windows(
                video_source, windows, title, min_d, max_d, target,
                fps=float(os.getenv("V3_GEMINI_FPS", "1.0")),
            )
        t_judge = time.time()
        print(f"[MomentsV3] step 3/3: ranking {len(windows)} windows ({len(verdicts)} checked by Gemini)", flush=True)

        # 4. Rank and format
        moments = rank.build_moments(
            windows, verdicts, rms_hops, signals.HOP_S, range_start, range_end, target, max_moments,
            comment_times=[t for t, _ in comment_pairs],
        )
        print(
            f"[MomentsV3] '{title}' {rank.fmt(duration)} | signals={present} windows={len(windows)} "
            f"verified={len(verdicts)} moments={len(moments)} | signals {t_signals - t0:.1f}s, "
            f"gemini {t_judge - t_signals:.1f}s, total {time.time() - t0:.1f}s",
            flush=True,
        )
        return {
            "video_title": title,
            "duration": duration,
            "duration_formatted": rank.fmt(duration),
            "moments": moments,
            "engine": "moments_v3",
            "verified": bool(verdicts),
            "signals_used": present,
        }
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
