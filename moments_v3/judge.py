"""
Moment Engine v3: Gemini watches the candidate windows.

One request carries up to 10 windows of the same public YouTube video (clip
offsets, low resolution), so a discover costs 1-2 requests of the free tier.
Gemini answers per window: is it a real highlight, where the Short should start
and end, a title, the words actually heard at the start, and the events inside.
"""

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

MAX_WINDOWS_PER_CALL = 10
_blocked_until = 0.0     # set when Google refuses the whole project, so we stop asking for a while
DEFAULT_MODELS = "gemini-3.8-flash,gemini-3.5-flash,gemini-flash-latest"
EVENT_KINDS = ["kill", "death", "win", "fail", "scream", "laugh", "joke", "reveal", "rage", "reaction", "other"]
MOMENT_TYPES = ["clutch", "fail", "funny", "rage", "reaction", "skill", "story", "reveal", "other"]


def _fmt(sec: float) -> str:
    sec = max(0, int(sec))
    h, m, s = sec // 3600, (sec % 3600) // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def get_client():
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key or api_key == "PASTE_YOUR_GEMINI_API_KEY_HERE":
        return None
    from google import genai
    from google.genai import types
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=int(os.getenv("V3_GEMINI_TIMEOUT_S", "120")) * 1000))


def model_names() -> List[str]:
    raw = os.getenv("GEMINI_MOMENT_MODEL", DEFAULT_MODELS)
    return [m.strip() for m in raw.split(",") if m.strip()]


def system_prompt(min_d: int, max_d: int, target: int) -> str:
    return (
        "You are a senior YouTube Shorts editor for Indian gaming and Hinglish creators.\n"
        "You will watch several short windows cut from ONE video. For EACH window decide whether it holds "
        "a moment that works as a standalone Short, and exactly where that Short should start and end.\n"
        "Judge only what you actually see and hear. Never invent words, kills or reactions.\n\n"
        "RULES\n"
        "- start_s and end_s are seconds counted from the start of THAT window (0 = its first second).\n"
        "- The Short must open on something that grabs attention within ~2 s (no dead air, no menu), keep the "
        "setup a viewer needs, and end only after the payoff and the reaction finish. Never cut mid-sentence.\n"
        f"- Aim for about {target} s; allowed {min_d}-{max_d} s.\n"
        "- score (0-100): 90+ = would do well as a Short on its own (clear hook, payoff, strong reaction); "
        "70-89 = good; 50-69 = weak but usable; below 50 = not a highlight. Use the full range honestly.\n"
        f"- type: one of {', '.join(MOMENT_TYPES)}.\n"
        "- title: what a creator would post, in the language spoken (Hinglish is fine), max 60 characters, "
        "at most one emoji, no false claims.\n"
        "- hook_quote: the exact words spoken in the first seconds of your Short, or \"\" if nobody speaks.\n"
        f"- events: notable beats inside the window for editing (memes, zooms, sound effects): t = seconds from "
        f"the window start, kind one of {', '.join(EVENT_KINDS)}, note at most 8 words.\n\n"
        "Return JSON only: {\"windows\": [ {\"window\": <number>, \"is_highlight\": true|false, \"score\": 0-100, "
        "\"type\": \"...\", \"start_s\": n, \"end_s\": n, \"title\": \"...\", \"hook_quote\": \"...\", "
        "\"reason\": \"one short sentence\", \"events\": [{\"t\": n, \"kind\": \"...\", \"note\": \"...\"}]} ] } "
        "with exactly one entry per window."
    )


def build_contents(url: str, windows: List[Dict], title: str, fps: float) -> List[Any]:
    from google.genai import types
    parts: List[Any] = [types.Part(text=f"Video title: {title or 'unknown'}. {len(windows)} windows follow.")]
    for n, w in enumerate(windows, start=1):
        parts.append(types.Part(text=(
            f"WINDOW {n}: {_fmt(w['start'])} to {_fmt(w['end'])} of the video "
            f"({int(w['end'] - w['start'])} s long)."
        )))
        parts.append(types.Part(
            file_data=types.FileData(file_uri=url),
            video_metadata=types.VideoMetadata(
                start_offset=f"{int(w['start'])}s",
                end_offset=f"{int(w['end'])}s",
                fps=fps,
            ),
        ))
    parts.append(types.Part(text="Now return the JSON for every window, in order."))
    return [types.Content(role="user", parts=parts)]


def _to_seconds(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().lower().rstrip("s")
    if ":" in s:
        try:
            parts = [float(p) for p in s.split(":")]
        except ValueError:
            return None
        sec = 0.0
        for p in parts:
            sec = sec * 60 + p
        return sec
    try:
        return float(s)
    except ValueError:
        return None


def to_absolute(val: Any, win: Dict) -> Optional[float]:
    """Gemini was asked for window-relative seconds; accept absolute ones too."""
    v = _to_seconds(val)
    if v is None:
        return None
    length = win["end"] - win["start"]
    if -2.0 <= v <= length + 5.0:
        return max(win["start"], min(win["end"], win["start"] + v))
    if win["start"] - 5.0 <= v <= win["end"] + 5.0:
        return max(win["start"], min(win["end"], v))
    return None


def parse_verdicts(raw_text: str, windows: List[Dict]) -> Dict[int, Dict]:
    """Map window idx -> cleaned verdict. Tolerates code fences and loose JSON."""
    if not raw_text:
        return {}
    text = raw_text.strip()
    m = re.search(r"\{.*\}|\[.*\]", text, re.DOTALL)
    if m:
        text = m.group(0)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    items = data.get("windows", []) if isinstance(data, dict) else data
    out: Dict[int, Dict] = {}
    for pos, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        n = item.get("window", pos + 1)
        try:
            n = int(n)
        except (TypeError, ValueError):
            n = pos + 1
        if not 1 <= n <= len(windows):
            continue
        win = windows[n - 1]
        score = item.get("score", 0)
        try:
            score = max(0, min(100, int(round(float(score)))))
        except (TypeError, ValueError):
            score = 0
        events = []
        for ev in item.get("events") or []:
            if not isinstance(ev, dict):
                continue
            t = to_absolute(ev.get("t"), win)
            if t is None:
                continue
            kind = str(ev.get("kind", "other")).lower()
            events.append({
                "t": round(t, 1),
                "kind": kind if kind in EVENT_KINDS else "other",
                "note": str(ev.get("note", ""))[:80],
            })
        mtype = str(item.get("type", "other")).lower()
        out[win["idx"]] = {
            "is_highlight": bool(item.get("is_highlight", score >= 50)),
            "score": score,
            "type": mtype if mtype in MOMENT_TYPES else "other",
            "start": to_absolute(item.get("start_s"), win),
            "end": to_absolute(item.get("end_s"), win),
            "title": str(item.get("title", "")).strip()[:80],
            "hook_quote": str(item.get("hook_quote", "")).strip()[:200],
            "reason": str(item.get("reason", "")).strip()[:240],
            "events": sorted(events, key=lambda e: e["t"]),
        }
    return out


def _judge_batch(client, url: str, windows: List[Dict], title: str, min_d: int, max_d: int,
                 target: int, fps: float) -> Dict[int, Dict]:
    from google.genai import types
    contents = build_contents(url, windows, title, fps)
    config = types.GenerateContentConfig(
        system_instruction=system_prompt(min_d, max_d, target),
        response_mime_type="application/json",
        temperature=0.2,
        media_resolution=types.MediaResolution.MEDIA_RESOLUTION_LOW,
    )
    global _blocked_until
    t0 = time.time()
    budget = float(os.getenv("V3_GEMINI_BUDGET_S", "200"))
    for name in model_names():
        if time.time() < _blocked_until:
            break
        if time.time() - t0 > budget:
            print(f"[MomentsV3] Gemini budget of {int(budget)} s used up, skipping {name}", flush=True)
            break
        print(f"[MomentsV3] step 3/4: {name} watching {len(windows)} windows", flush=True)
        try:
            resp = client.models.generate_content(model=name, contents=contents, config=config)
            verdicts = parse_verdicts(getattr(resp, "text", "") or "", windows)
            if verdicts:
                print(f"[MomentsV3] {name} judged {len(verdicts)}/{len(windows)} windows", flush=True)
                for v in verdicts.values():
                    v["model"] = name
                    v["by"] = "gemini"
                return verdicts
            print(f"[MomentsV3] {name} returned no usable JSON", flush=True)
        except Exception as e:
            if "PERMISSION_DENIED" in str(e):      # project-wide: other models would fail the same way
                if time.time() >= _blocked_until:
                    print("[MomentsV3] Gemini refused this project (billing / free tier). Clips will not be "
                          f"watched; using dialogue and audio only. {str(e)[:220]}", flush=True)
                _blocked_until = time.time() + 1800
                break
            print(f"[MomentsV3] {name} failed: {str(e)[:300]}", flush=True)
    return {}


def judge_windows(url: str, windows: List[Dict], title: str, min_d: int, max_d: int, target: int,
                  fps: float = 1.0) -> Dict[int, Dict]:
    """All windows, in batches of 10 run side by side. {} when Gemini is unavailable."""
    client = get_client()
    if client is None or not windows or time.time() < _blocked_until:
        return {}
    batches = [windows[i:i + MAX_WINDOWS_PER_CALL] for i in range(0, len(windows), MAX_WINDOWS_PER_CALL)]
    verdicts: Dict[int, Dict] = {}
    with ThreadPoolExecutor(max_workers=min(2, len(batches))) as pool:
        futures = [pool.submit(_judge_batch, client, url, b, title, min_d, max_d, target, fps) for b in batches]
        for f in futures:
            verdicts.update(f.result())
    return verdicts
