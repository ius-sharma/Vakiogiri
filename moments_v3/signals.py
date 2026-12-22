"""
Moment Engine v3: free signals.

Everything here works without downloading the video picture:
- one yt-dlp pass for metadata, the Most Replayed heatmap, top comments and a
  low-bitrate audio-only file
- audio loudness read through an ffmpeg pipe in 0.5 s blocks (no WAV on disk,
  no whole file in RAM, safe on a 1 GB server)
"""

import glob
import math
import os
import re
import subprocess
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COOKIES_PATH = os.path.join(ROOT_DIR, "cookies.txt")

HOP_S = 0.5          # loudness resolution
PIPE_SR = 8000       # enough for loudness, 4x less work than 16 kHz

# 12:34 or 1:02:03, not part of a longer number or time
_TS_RE = re.compile(r"(?<![\d:])(?:(\d{1,2}):)?(\d{1,3}):([0-5]\d)(?![\d:])")


def _ydl_opts(extra: Dict[str, Any]) -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "nocheckcertificate": True,
        "socket_timeout": 20,
        "retries": 5,
        "noplaylist": True,
    }
    if os.path.exists(COOKIES_PATH):
        opts["cookiefile"] = COOKIES_PATH
    opts.update(extra)
    return opts


def parse_comment_timestamps(text: str, duration: Optional[float] = None) -> List[float]:
    """All 'mm:ss' / 'h:mm:ss' references in a comment, in seconds."""
    found = []
    for h, m, s in _TS_RE.findall(text or ""):
        sec = int(h or 0) * 3600 + int(m) * 60 + int(s)
        if duration is None or sec <= duration:
            found.append(float(sec))
    return found


def fetch_youtube_source(
    url: str,
    work_dir: str,
    start_sec: Optional[float] = None,
    end_sec: Optional[float] = None,
    max_comments: int = 100,
    local_audio: Optional[str] = None,
) -> Dict[str, Any]:
    """
    One yt-dlp pass: title, duration, heatmap, top comments, captions and an audio-only
    file (skipped when local_audio, an already downloaded copy of the video, is given).
    If the audio download fails or is too slow, metadata/heatmap/comments are still returned.

    The whole audio track is always downloaded (~25 MB per hour) with yt-dlp's chunked
    native downloader. Time-range downloads go through ffmpeg, which YouTube throttles
    to roughly real time (a 1 h slice took over 10 min), so start/end are applied later
    in fusion instead.
    """
    import time
    import yt_dlp
    from .transcript import fetch_captions

    timeout_s = float(os.getenv("V3_AUDIO_TIMEOUT_S", "150"))
    t0 = time.time()

    def _watchdog(d):
        if time.time() - t0 > timeout_s:
            raise yt_dlp.utils.DownloadError(f"audio download exceeded {int(timeout_s)} s")

    common = {
        "getcomments": max_comments > 0,
        "extractor_args": {"youtube": {
            "max_comments": [str(max_comments), str(max_comments), "0", "0"],
            "comment_sort": ["top"],
        }},
    }
    audio_opts = dict(common)
    audio_opts.update({
        # YouTube's ~50 kbps opus/aac streams: ~20 MB per hour of video
        "format": "bestaudio[abr<=80]/worstaudio[acodec!=none]/bestaudio",
        "outtmpl": os.path.join(work_dir, "audio.%(ext)s"),
        "http_chunk_size": 10 * 1024 * 1024,   # chunked requests avoid YouTube's per-connection throttle
        "progress_hooks": [_watchdog],
    })
    print(f"[MomentsV3] step 1/4: fetching audio, captions, heatmap and comments for {url}", flush=True)

    info: Optional[Dict[str, Any]] = None
    audio_path: Optional[str] = None
    captions: Dict[str, Any] = {"lines": [], "lang": None}
    try:
        with yt_dlp.YoutubeDL(_ydl_opts(audio_opts)) as ydl:
            info = ydl.extract_info(url, download=not local_audio)
            captions = fetch_captions(ydl, info or {})
        for d in (info or {}).get("requested_downloads") or []:
            if d.get("filepath") and os.path.exists(d["filepath"]):
                audio_path = d["filepath"]
        if local_audio:
            audio_path = local_audio
        if not audio_path:
            hits = sorted(glob.glob(os.path.join(work_dir, "audio.*")))
            audio_path = hits[0] if hits else None
    except Exception as e:
        print(f"[MomentsV3] audio download failed ({e}); trying metadata only", flush=True)
        try:
            meta_opts = dict(common)
            meta_opts["skip_download"] = True
            with yt_dlp.YoutubeDL(_ydl_opts(meta_opts)) as ydl:
                info = ydl.extract_info(url, download=False)
                captions = fetch_captions(ydl, info or {})
            audio_path = local_audio
        except Exception as e2:
            print(f"[MomentsV3] metadata fetch failed too: {e2}", flush=True)
            info = None

    info = info or {}
    size_mb = (os.path.getsize(audio_path) / 1e6) if audio_path and os.path.exists(audio_path) else 0.0
    print(
        f"[MomentsV3] step 1/4 done in {time.time() - t0:.0f}s: audio {size_mb:.1f} MB, "
        f"heatmap {len(info.get('heatmap') or [])} points, comments {len(info.get('comments') or [])}",
        flush=True,
    )
    comments = [
        {"text": c.get("text") or "", "likes": int(c.get("like_count") or 0)}
        for c in (info.get("comments") or [])
    ]
    return {
        "title": info.get("title"),
        "duration": float(info.get("duration") or 0.0),
        "heatmap": info.get("heatmap") or [],
        "comments": comments,
        "lines": captions["lines"],
        "audio_path": audio_path,
        "audio_offset": 0.0,   # full track: audio second 0 = video second 0
        "was_live": bool(info.get("was_live")),
        "availability": info.get("availability"),
    }


def audio_rms_timeline(path: str) -> np.ndarray:
    """Loudness (RMS, 0..1) every HOP_S seconds, decoded through an ffmpeg pipe."""
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin", "-i", path,
        "-vn", "-ac", "1", "-ar", str(PIPE_SR), "-f", "s16le", "-",
    ]
    hop = int(PIPE_SR * HOP_S)
    nbytes = hop * 2
    out: List[float] = []
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while True:
            buf = proc.stdout.read(nbytes)
            if len(buf) < nbytes:
                break
            a = np.frombuffer(buf, dtype=np.int16).astype(np.float32) / 32768.0
            out.append(float(np.sqrt(np.mean(a * a) + 1e-12)))
    finally:
        if proc.stdout:
            proc.stdout.close()
        proc.wait()
    return np.asarray(out, dtype=np.float32)


def probe_duration(path: str) -> float:
    try:
        out = subprocess.check_output(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
            stderr=subprocess.DEVNULL,
        )
        return float(out.strip() or 0.0)
    except Exception:
        return 0.0


def place_hops_on_timeline(rms_hops: np.ndarray, offset_s: float, duration_s: float) -> np.ndarray:
    """Put a (possibly sliced) hop array onto a full-video hop timeline; gaps = NaN."""
    n = int(math.ceil(max(duration_s, 1.0) / HOP_S))
    full = np.full(n, np.nan, dtype=np.float32)
    start = int(round(offset_s / HOP_S))
    if start >= n or len(rms_hops) == 0:
        return full
    take = min(len(rms_hops), n - start)
    full[start:start + take] = rms_hops[:take]
    return full


def comment_timestamps(comments: List[Dict[str, Any]], duration: float) -> List[Tuple[float, float]]:
    """(time, weight) for every timestamp people wrote; liked comments weigh more."""
    pairs = []
    for c in comments:
        for t in parse_comment_timestamps(c.get("text", ""), duration or None):
            pairs.append((t, 1.0 + math.log1p(max(0, c.get("likes", 0)))))
    return pairs
