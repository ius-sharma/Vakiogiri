"""
Decide where a Short gets edited. Light style: at most 4 zooms.

- the script says WHY something matters (punchline, fail, twist, shout) and where a meme
  would fit; memes are only written into the plan for now, nothing is drawn
- sound and picture say exactly WHEN: loud onsets and sudden motion

Without Groq the plan is made from sound and motion alone.
"""

import json
import subprocess
import time
from typing import Any, Dict, List, Optional

import cv2
import numpy as np

from . import sfx

HOP = 0.25                # seconds per value of the loudness / motion curves
MAX_ZOOMS = 4
MIN_GAP_S = 5.0
BEATS = ("hook", "punchline", "shout", "fail", "twist", "win", "tension", "reaction")


def loudness_curve(path: str, start: float, duration: float) -> np.ndarray:
    """dB above the clip's typical level, every HOP seconds."""
    sr = 8000
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-ss", str(start), "-t", str(duration), "-i", path,
         "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
    ).stdout
    n = int(sr * HOP)
    a = np.frombuffer(raw[: len(raw) // (2 * n) * 2 * n], dtype=np.int16).astype(np.float32) / 32768.0
    if len(a) == 0:
        return np.zeros(0, dtype=np.float32)
    db = 20 * np.log10(np.sqrt((a.reshape(-1, n) ** 2).mean(axis=1)) + 1e-5)
    return (db - np.median(db)).astype(np.float32)


def motion_curve(path: str, start: float, duration: float, cam: Optional[Dict[str, int]] = None) -> Dict[str, np.ndarray]:
    """
    Picture change every HOP seconds for the game (webcam masked out), relative to the
    clip's typical level, plus where on the screen it happened (0..1).
    """
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        return {"level": np.zeros(0), "x": np.zeros(0), "y": np.zeros(0)}
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(start * fps))
    step = max(1, int(round(fps * HOP)))
    W, H = 160, 90
    level, xs, ys, prev = [], [], [], None
    for i in range(int(duration * fps)):
        if not cap.grab():
            break
        if i % step:
            continue
        ok, frame = cap.retrieve()
        if not ok:
            break
        fh, fw = frame.shape[:2]
        g = cv2.cvtColor(cv2.resize(frame, (W, H), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(np.float32)
        if cam:
            x0, y0 = int(cam["cam_x"] * W / fw), int(cam["cam_y"] * H / fh)
            x1, y1 = int((cam["cam_x"] + cam["cam_w"]) * W / fw) + 1, int((cam["cam_y"] + cam["cam_h"]) * H / fh) + 1
            g[y0:y1, x0:x1] = 0
        if prev is None:
            level.append(0.0); xs.append(0.5); ys.append(0.5)
        else:
            d = np.abs(g - prev)
            level.append(float(d.mean()))
            hot = np.where(d > max(12.0, float(np.percentile(d, 92))))
            xs.append(float(hot[1].mean()) / W if len(hot[1]) else 0.5)
            ys.append(float(hot[0].mean()) / H if len(hot[0]) else 0.5)
        prev = g
    cap.release()
    lv = np.array(level, dtype=np.float32)
    med = float(np.median(lv)) if len(lv) else 0.0
    return {"level": lv / (med + 1.0), "x": np.array(xs), "y": np.array(ys)}


def _onsets(curve: np.ndarray, rise: float, floor: float, scale: float = 1.0) -> List[Dict[str, float]]:
    """Sudden jumps: value now minus the average of the second before."""
    out = []
    for i in range(4, len(curve)):
        jump = float(curve[i] - curve[i - 4:i].mean())
        if jump >= rise and curve[i] >= floor and curve[i] >= curve[i - 1]:
            # how high it gets matters more than how quiet it was before: normal talk after a
            # pause also jumps
            out.append({"t": round(i * HOP, 2), "size": float(curve[i]) * scale + 0.3 * min(jump, 12.0 * scale)})
    out.sort(key=lambda o: o["size"], reverse=True)
    kept: List[Dict[str, float]] = []
    for o in out:
        if all(abs(o["t"] - k["t"]) >= 2.0 for k in kept):
            kept.append(o)
    return kept[:8]


def script_lines(segments: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Caption cards (2-4 words) joined into sentences the LLM can follow."""
    from moments_v3.transcript import merge_lines
    return merge_lines([{"start": float(s.get("start", 0)), "end": float(s.get("end", 0)), "text": s.get("text", "")}
                        for s in segments or []]) if segments else []


SYSTEM = (
    "You edit gaming Shorts for Indian creators in a light, clean style: few effects, each one earned.\n"
    "You get the timed script of ONE Short (Hinglish, automatic transcript, expect mistakes) and the seconds where "
    "the sound or the picture jumps. Understand the meaning first, then choose.\n\n"
    "zooms: 2 to 4 beats where a quick punch-in makes the moment land. Good: the punchline, a shout, the fail, the "
    "twist, the win. Bad: ordinary talking, a setup line, filler. Keep them at least 5 seconds apart.\n"
    "- t = the second the beat HITS (when the key word is said or the thing happens), not where the sentence starts.\n"
    '- target = "face" when the streamer\'s reaction or line is the point, "game" when something on screen is.\n'
    f"- beat = one of {', '.join(BEATS)}.\n"
    "- sfx = the sound on that zoom: boom (a shock, a fail, a heavy line), pop (a light joke), ding (a win or a "
    "smart idea), whoosh (a twist or sudden change), none (let the moment breathe). Vary them; none is fine.\n"
    "memes: 0 to 2 places where a short reaction meme would make it funnier, right AFTER the line that sets it up. "
    "emotion = one or two words (shocked, sad, confused, laughing, evil plan). Give none if the clip is serious.\n"
    'Answer with JSON only: {"zooms":[{"t":n,"target":"face|game","beat":"..","sfx":"..","why":"max 8 words"}],'
    '"memes":[{"t":n,"emotion":"..","idea":"max 8 words"}]}'
)


def ask_llm(lines: List[Dict], loud: List[Dict], moves: List[Dict], duration: float, title: str) -> Optional[Dict]:
    from moments_v3 import story
    client = story.groq_client()
    if client is None or not lines:
        return None
    user = (
        f"Title: {title}\nLength: {duration:.0f} s\n"
        f"Sound jumps at: {[o['t'] for o in loud] or 'none'}\nPicture jumps at: {[o['t'] for o in moves] or 'none'}\n\nSCRIPT\n"
        + "\n".join(f"[{x['start']:.1f}-{x['end']:.1f}] {x['text']}" for x in lines)
    )[:7000]
    deadline = time.time() + 45
    for model in story.story_models():
        if time.time() > deadline:
            break
        try:
            data = story._ask(client, model, SYSTEM, user, 900)
            if isinstance(data.get("zooms"), list):
                return data
        except Exception as e:
            print(f"[EditEngine] {model} plan failed: {str(e)[:140]}", flush=True)
    return None


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def choose_zooms(wanted: List[Dict], loud: List[Dict], moves: List[Dict], motion: Dict[str, np.ndarray],
                 duration: float, has_cam: bool) -> List[Dict]:
    """Clean up the wishes: exact times, limits, spacing, focus point."""
    limit = MAX_ZOOMS if duration >= 35 else (3 if duration >= 18 else 2)
    out: List[Dict] = []
    for z in wanted:
        t = _num(z.get("t"))
        if t is None or not 0.0 <= t <= duration - 1.0:
            continue
        target = "face" if (z.get("target") == "face" and has_cam) else "game"
        # the ear is stricter than the script: move onto a real jump if one is right there
        near = [o for o in (loud if target == "face" else moves + loud) if abs(o["t"] - t) <= 0.7]
        if near:
            t = min(near, key=lambda o: abs(o["t"] - t))["t"]
        if any(abs(t - o["t"]) < MIN_GAP_S for o in out):
            continue
        fx, fy = 0.5, 0.42
        if target == "game":
            fy = 0.5
            i = int(t / HOP)
            seg = slice(max(0, i), i + 4)
            if len(motion["x"][seg]):
                fx = float(np.clip(motion["x"][seg].mean(), 0.35, 0.65))
                fy = float(np.clip(motion["y"][seg].mean(), 0.35, 0.65))
        hold = 1.5 if z.get("beat") in ("shout", "punchline", "win", "fail") else 1.1
        out.append({
            "t": round(max(0.0, t - 0.08), 2), "end": round(min(duration, t + hold), 2),
            "target": target, "beat": z.get("beat") if z.get("beat") in BEATS else "reaction",
            "amount": 0.24 if target == "face" else 0.2, "fx": round(fx, 3), "fy": round(fy, 3),
            "sfx": z.get("sfx"), "why": str(z.get("why") or "")[:80],
        })
        if len(out) >= limit:
            break
    return sorted(out, key=lambda z: z["t"])


def make_plan(video_path: str, start: float, duration: float, segments: List[Dict[str, Any]],
              cam: Optional[Dict[str, int]], title: str = "") -> Dict[str, Any]:
    has_cam = bool(cam)
    loud_curve = loudness_curve(video_path, start, duration)
    motion = motion_curve(video_path, start, duration, cam if cam and "cam_x" in cam else None)
    loud = _onsets(loud_curve, 7.0, 4.0)
    moves = _onsets(motion["level"], 1.2, 1.6, 0.1)
    data = ask_llm(script_lines(segments), loud, moves, duration, title)
    memes: List[Dict] = []
    if data:
        by, wanted = "script", [z for z in data["zooms"] if isinstance(z, dict)]
        for m in data.get("memes") or []:
            t = _num(m.get("t")) if isinstance(m, dict) else None
            if t is not None and 0.5 <= t <= duration - 1.0 and len(memes) < 2:
                memes.append({"t": round(t, 2), "emotion": str(m.get("emotion", ""))[:30], "idea": str(m.get("idea", ""))[:80]})
    else:
        by = "sound"
        # no script to judge by, so stay modest: the two loudest onsets and the biggest move
        wanted = [{"t": o["t"], "target": "face", "beat": "shout"} for o in loud[:2]]
        wanted += [{"t": o["t"], "target": "game", "beat": "tension"} for o in moves[:1]]
    zooms = choose_zooms(wanted, loud, moves, motion, duration, has_cam)
    sfx.assign(zooms, by)
    plan = {"by": by, "zooms": zooms, "memes": memes}
    print(f"[EditEngine] plan ({by}): {json.dumps(plan, ensure_ascii=False)[:600]}", flush=True)
    return plan
