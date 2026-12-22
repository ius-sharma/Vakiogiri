"""
Moment Engine v3: what is being said, with timestamps.

1. YouTube's own captions (creator-made or automatic): free, no quota, whole video.
2. Otherwise Groq Whisper on the loudest candidate windows only, because the free
   tier allows a limited number of audio seconds per hour.
"""

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

LINE_S = 8.0       # merge caption fragments into lines of about this length
MAX_GAP_S = 2.0    # a longer pause always starts a new line


def pick_caption_track(info: Dict[str, Any]) -> Optional[Dict[str, str]]:
    """{'lang', 'url', 'kind'} of the best json3 track in the language actually spoken."""
    def json3(formats):
        return next((f.get("url") for f in formats or [] if f.get("ext") == "json3" and f.get("url")), None)

    manual = info.get("subtitles") or {}
    auto = info.get("automatic_captions") or {}
    spoken = (info.get("language") or "").split("-")[0]
    orig = [k for k in auto if k.endswith("-orig")]
    if not spoken and orig:
        spoken = orig[0].split("-")[0]

    order = [("manual", k) for k in manual if spoken and k.split("-")[0] == spoken]
    order += [("auto", k) for k in orig]
    if spoken:
        order += [("auto", k) for k in auto if k == spoken]
    order += [("manual", k) for k in manual if k.split("-")[0] in ("hi", "en")]
    for kind, key in order:
        url = json3((manual if kind == "manual" else auto).get(key))
        if url:
            return {"lang": key, "url": url, "kind": kind}
    return None


def merge_lines(pieces: List[Dict]) -> List[Dict]:
    """Join small timed pieces into readable lines of about LINE_S seconds."""
    lines: List[Dict] = []
    for p in sorted(pieces, key=lambda x: x["start"]):
        text = re.sub(r"\s+", " ", p.get("text") or "").strip()
        if not text:
            continue
        cur = lines[-1] if lines else None
        if cur and p["start"] - cur["end"] <= MAX_GAP_S and p["end"] - cur["start"] <= LINE_S:
            cur["text"] += " " + text
            cur["end"] = max(cur["end"], p["end"])
        else:
            lines.append({"start": float(p["start"]), "end": float(p["end"]), "text": text})
    return [{"start": round(x["start"], 1), "end": round(x["end"], 1), "text": x["text"]} for x in lines]


def parse_json3(raw: str) -> List[Dict]:
    """YouTube json3 captions -> merged lines."""
    events = json.loads(raw).get("events") or []
    pieces = []
    for ev in events:
        text = "".join(s.get("utf8", "") for s in ev.get("segs") or [])
        if not text.strip():
            continue
        start = float(ev.get("tStartMs", 0)) / 1000.0
        pieces.append({"start": start, "end": start + float(ev.get("dDurationMs", 0)) / 1000.0, "text": text})
    # rolling auto captions overlap: a piece ends where the next one begins
    for a, b in zip(pieces, pieces[1:]):
        a["end"] = max(a["start"] + 0.1, min(a["end"], b["start"]))
    return merge_lines(pieces)


def fetch_captions(ydl, info: Dict[str, Any]) -> Dict[str, Any]:
    """Download the best caption track through an open YoutubeDL (keeps its cookies)."""
    track = pick_caption_track(info)
    if not track:
        print("[MomentsV3] captions: none on this video", flush=True)
        return {"lines": [], "lang": None}
    try:
        raw = ydl.urlopen(track["url"]).read().decode("utf-8", "replace")
        lines = parse_json3(raw)
        print(f"[MomentsV3] captions: {len(lines)} lines ({track['kind']} {track['lang']})", flush=True)
        return {"lines": lines, "lang": track["lang"]}
    except Exception as e:
        print(f"[MomentsV3] captions failed: {str(e)[:200]}", flush=True)
        return {"lines": [], "lang": None}


def transcribe_windows(audio_path: str, windows: List[Dict], work_dir: str) -> List[Dict]:
    """Groq Whisper on the given windows (strongest first), within a seconds budget."""
    from .story import groq_client
    client = groq_client()
    if client is None or not audio_path or not windows:
        return []
    budget = float(os.getenv("V3_WHISPER_BUDGET_S", "900"))
    model = os.getenv("V3_WHISPER_MODEL", "whisper-large-v3-turbo")
    todo, used = [], 0.0
    for w in windows:
        length = w["end"] - w["start"]
        if used + length > budget:
            break
        todo.append(w)
        used += length

    def one(w: Dict) -> List[Dict]:
        path = os.path.join(work_dir, f"win_{int(w['start'])}.mp3")
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-y", "-ss", str(w["start"]),
                 "-t", str(w["end"] - w["start"]), "-i", audio_path,
                 "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", path],
                check=True, timeout=90,
            )
            with open(path, "rb") as f:
                resp = client.audio.transcriptions.create(
                    file=(os.path.basename(path), f.read()), model=model,
                    response_format="verbose_json", temperature=0,
                )
            data = resp.model_dump() if hasattr(resp, "model_dump") else dict(resp)
            return [
                {"start": w["start"] + float(s["start"]), "end": w["start"] + float(s["end"]), "text": s.get("text", "")}
                for s in data.get("segments") or []
                if float(s.get("no_speech_prob") or 0) < 0.6
            ]
        except Exception as e:
            print(f"[MomentsV3] whisper failed at {int(w['start'])}s: {str(e)[:200]}", flush=True)
            return []

    with ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(one, todo))
    # windows can overlap: drop pieces that start inside text we already have
    pieces, last = [], -1.0
    for p in sorted((x for part in parts for x in part), key=lambda x: x["start"]):
        if p["start"] >= last - 0.3:
            pieces.append(p)
            last = p["end"]
    lines = merge_lines(pieces)
    print(f"[MomentsV3] whisper: {len(lines)} lines from {len(todo)} windows ({int(used)} s of audio)", flush=True)
    return lines


def text_between(lines: List[Dict], start: float, end: float, max_chars: int = 600) -> str:
    text = " ".join(x["text"] for x in lines if x["end"] > start and x["start"] < end)
    if len(text) <= max_chars:
        return text
    half = max_chars // 2   # keep the hook and the payoff
    return text[:half] + " ... " + text[-half:]
