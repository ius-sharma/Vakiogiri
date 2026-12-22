"""
Moment Engine v3: find moments by what is said (Groq LLMs, free tier).

find_story_moments() reads the whole transcript in chunks and returns moments with
a setup and a payoff. compare_moments() then puts the best ones side by side so the
final scores are comparable with each other.

Free tier: ~8k tokens per minute PER MODEL, so chunks are spread over several models
and each worker waits out its own 429s until a shared deadline.
"""

import json
import os
import queue
import re
import threading
import time
from typing import Any, Dict, List, Optional

import numpy as np

from .judge import MOMENT_TYPES, _to_seconds

DEFAULT_MODELS = "openai/gpt-oss-120b,qwen/qwen3.8-27b,openai/gpt-oss-20b"
CHUNK_TOKENS = 4200      # input text per call; leaves room for prompt + answer under 8k
ANSWER_TOKENS = 1800
LOUD = 0.55              # audio-track level that is worth telling the LLM about


def groq_client():
    key = os.getenv("GROQ_API_KEY", "").strip()
    if not key:
        return None
    try:
        from groq import Groq
        return Groq(api_key=key, max_retries=0, timeout=60.0)
    except Exception as e:
        print(f"[MomentsV3] Groq client unavailable: {e}", flush=True)
        return None


def story_models() -> List[str]:
    return [m.strip() for m in os.getenv("V3_STORY_MODELS", DEFAULT_MODELS).split(",") if m.strip()]


def estimate_tokens(text: str) -> int:
    """Rough and on the high side; Devanagari costs far more tokens per character."""
    ascii_n = sum(1 for c in text if ord(c) < 128)
    return int(ascii_n * 0.3 + (len(text) - ascii_n) * 0.7) + 1


def format_lines(lines: List[Dict], audio: Optional[np.ndarray]) -> List[str]:
    out = []
    for x in lines:
        mark = ""
        if audio is not None:
            a, b = int(x["start"]), min(len(audio), int(x["end"]) + 2)
            if a < b and float(audio[a:b].max()) >= LOUD:
                mark = " (LOUD)"
        out.append(f"[{int(x['start'])}]{mark} {x['text']}")
    return out


def make_chunks(lines: List[Dict], audio: Optional[np.ndarray], fused: Optional[np.ndarray],
                max_chunks: int) -> List[Dict]:
    """Split into ~CHUNK_TOKENS pieces with overlap; keep the liveliest if there are too many."""
    rendered = format_lines(lines, audio)
    costs = [estimate_tokens(r) for r in rendered]
    chunks, i = [], 0
    while i < len(lines):
        j, tok = i, 0
        while j < len(lines) and (j == i or tok + costs[j] <= CHUNK_TOKENS):
            tok += costs[j]
            j += 1
        chunks.append({"start": lines[i]["start"], "end": lines[j - 1]["end"], "text": "\n".join(rendered[i:j])})
        if j >= len(lines):
            break
        k = j                                     # overlap ~45 s so no moment is cut in half
        while k > i + 1 and lines[j]["start"] - lines[k - 1]["start"] < 45:
            k -= 1
        i = k
    if len(chunks) > max_chunks:
        def liveliness(c):
            if fused is None:
                return 0.0
            seg = fused[int(c["start"]):int(c["end"]) + 1]
            return float(np.percentile(seg, 95)) if len(seg) else 0.0
        chunks = sorted(sorted(chunks, key=liveliness, reverse=True)[:max_chunks], key=lambda c: c["start"])
    return chunks


def finder_prompt(min_d: int, max_d: int, target: int) -> str:
    return (
        "You are a senior YouTube Shorts editor for Indian gaming and Hinglish creators. You read the timed "
        "transcript of part of ONE video and pick the moments that would work as standalone Shorts.\n"
        "Each line starts with [seconds]. (LOUD) means a sudden shout, laugh or bang there. Automatic captions "
        "contain mistakes: judge the meaning.\n\n"
        "WHAT COUNTS: something happens AND pays off: a plan that goes wrong, a surprise, a funny exchange or "
        "one-liner, rage, a clutch, a reveal, a strong opinion. A stranger must get it without the rest of the video.\n"
        "WHAT DOES NOT: greetings, subscribe/like requests, sponsor reads, menus, plain narration, loud noise "
        "with nothing happening. Return fewer moments, or none, rather than weak ones.\n\n"
        "RULES\n"
        f"- At most 4 moments. About {target} s each, allowed {min_d}-{max_d} s.\n"
        "- start = the [seconds] of the line where the setup begins, with a first line that hooks. end = when the "
        "payoff AND the reaction to it are over. Copy real times from the transcript.\n"
        "- score 0-100: 90+ exceptional, 75-89 strong, 60-74 decent. Most moments are below 80.\n"
        f"- type: one of {', '.join(MOMENT_TYPES)}.\n"
        "- title: max 60 characters, in Roman script, as the creator would say it (Hinglish is fine), at most one "
        "emoji, only what really happens.\n"
        "- hook_quote: the opening words from the transcript, in Roman script.\n"
        "- reason: one short sentence naming the setup and the payoff.\n"
        'Answer with JSON only: {"moments":[{"start":n,"end":n,"score":n,"type":"..","title":"..",'
        '"hook_quote":"..","reason":".."}]}'
    )


COMPARE_PROMPT = (
    "You are the final judge of YouTube Shorts for one video. You get numbered candidate clips with their dialogue. "
    "Compare them WITH EACH OTHER. The best Short hooks in the first 2 seconds, makes sense alone, and has a clear "
    "payoff. Punish clips that are only noise or narration, need context, or repeat another clip's joke or event.\n"
    "Use the full range and never give two clips the same score. duplicate_of = number of a better clip showing the "
    "same event, else 0.\n"
    'Answer with JSON only: {"ranking":[{"clip":n,"score":0-100,"duplicate_of":n}]} with every clip once.'
)


def _retry_after(err: Exception) -> float:
    try:
        return float(err.response.headers.get("retry-after"))
    except Exception:
        m = re.search(r"try again in (?:(\d+)m)?([\d.]+)s", str(err))
        return (int(m.group(1) or 0) * 60 + float(m.group(2))) if m else 20.0


def _ask(client, model: str, system: str, user: str, max_tokens: int = ANSWER_TOKENS) -> Dict[str, Any]:
    effort = "none" if model.startswith("qwen/") else "low"
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format={"type": "json_object"},
        reasoning_effort=effort,
        temperature=0.2,
        max_completion_tokens=max_tokens,
    )
    return json.loads(resp.choices[0].message.content or "{}")


def _clean(item: Any, chunk: Dict, min_d: int, max_d: int) -> Optional[Dict]:
    if not isinstance(item, dict):
        return None
    s, e = _to_seconds(item.get("start")), _to_seconds(item.get("end"))
    try:
        score = max(0, min(100, int(round(float(item.get("score", 0))))))
    except (TypeError, ValueError):
        return None
    if s is None or e is None or e - s < 5 or e - s > max_d * 2:
        return None
    if s < chunk["start"] - 5 or e > chunk["end"] + 15:     # a time that is not in this chunk is invented
        return None
    mtype = str(item.get("type", "other")).lower()
    return {
        "is_highlight": score >= 55, "score": score, "type": mtype if mtype in MOMENT_TYPES else "other",
        "start": s, "end": e,
        "title": str(item.get("title") or "").strip()[:80],
        "hook_quote": str(item.get("hook_quote") or "").strip()[:200],
        "reason": str(item.get("reason") or "").strip()[:240],
        "events": [], "by": "transcript",
    }


def dedupe(moments: List[Dict]) -> List[Dict]:
    kept: List[Dict] = []
    for m in sorted(moments, key=lambda x: x["score"], reverse=True):
        if all(min(m["end"], k["end"]) - max(m["start"], k["start"]) < 0.4 * min(m["end"] - m["start"], k["end"] - k["start"])
               for k in kept):
            kept.append(m)
    return kept


def find_story_moments(lines: List[Dict], audio: Optional[np.ndarray], fused: Optional[np.ndarray],
                       title: str, min_d: int, max_d: int, target: int) -> List[Dict]:
    client = groq_client()
    if client is None:
        print("[MomentsV3] GROQ_API_KEY missing: dialogue step skipped", flush=True)
        return []
    if not lines:
        return []
    models = story_models()
    chunks = make_chunks(lines, audio, fused, int(os.getenv("V3_MAX_STORY_CHUNKS", "9")))
    print(f"[MomentsV3] step 2/4: reading the dialogue, {len(chunks)} parts on {len(models)} models", flush=True)
    system = finder_prompt(min_d, max_d, target)
    deadline = time.time() + float(os.getenv("V3_STORY_BUDGET_S", "210"))
    todo: "queue.Queue" = queue.Queue()
    for n, c in enumerate(chunks):
        todo.put((n, c, 0))
    found: List[Dict] = []
    done: set = set()
    lock = threading.Lock()

    def worker(model: str) -> None:
        while time.time() < deadline and len(done) < len(chunks):
            try:
                n, c, tries = todo.get_nowait()
            except queue.Empty:
                time.sleep(0.2)        # another worker may still hand a part back
                continue
            wait, give_up = 0.0, False
            try:
                data = _ask(client, model, system, f"Video title: {title}\n\nTRANSCRIPT\n{c['text']}")
                items = [m for m in (_clean(i, c, min_d, max_d) for i in data.get("moments") or []) if m]
                with lock:
                    found.extend(items)
                    done.add(n)
                continue
            except Exception as e:
                status = getattr(e, "status_code", None)
                if status == 429:
                    wait = _retry_after(e)
                    give_up = time.time() + wait > deadline      # e.g. the daily limit
                else:
                    tries += 1
                    give_up = status in (401, 403, 404)
                print(f"[MomentsV3] {model} part {n + 1}: {status or type(e).__name__} {str(e)[:160]}", flush=True)
            if tries >= 3:
                with lock:
                    done.add(n)                                  # skip this part, keep the rest
            else:
                todo.put((n, c, tries))
            if give_up:
                return
            time.sleep(min(wait, max(0.0, deadline - time.time())))

    threads = [threading.Thread(target=worker, args=(m,), daemon=True) for m in models]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=max(1.0, deadline - time.time() + 65))
    with lock:
        result = dedupe(list(found))
        n_done = len(done)
    print(f"[MomentsV3] dialogue: {len(result)} moments from {n_done}/{len(chunks)} parts", flush=True)
    return result


def compare_moments(cands: List[Dict], title: str) -> Dict[int, Dict]:
    """cands: [{'idx','text','start','end','type','loud'}] -> {idx: {'score','duplicate_of'}}; {} on failure."""
    client = groq_client()
    if client is None or len(cands) < 2:
        return {}
    numbered = {n: c for n, c in enumerate(cands, start=1)}
    user = f"Video title: {title}\n\n" + "\n\n".join(
        f"CLIP {n} ({int(c['end'] - c['start'])} s, {c['type']}{', loud reaction' if c['loud'] else ''}): "
        f"{c['text'] or '(no speech)'}" for n, c in numbered.items()
    )
    deadline = time.time() + float(os.getenv("V3_COMPARE_BUDGET_S", "75"))
    while time.time() < deadline:
        waits = []
        for model in story_models():
            try:
                data = _ask(client, model, COMPARE_PROMPT, user, 1400)
                out = {}
                for r in data.get("ranking") or []:
                    try:
                        n, sc = int(r.get("clip")), float(r.get("score"))
                        dup = int(r.get("duplicate_of") or 0)
                    except (TypeError, ValueError, AttributeError):
                        continue
                    if n in numbered:
                        out[numbered[n]["idx"]] = {
                            "score": max(0.0, min(100.0, sc)),
                            "duplicate_of": numbered[dup]["idx"] if dup in numbered and dup != n else None,
                        }
                if len(out) >= max(2, len(cands) // 2):
                    print(f"[MomentsV3] final round: {model} compared {len(out)} clips", flush=True)
                    return out
                print(f"[MomentsV3] final round: {model} gave an incomplete ranking", flush=True)
            except Exception as e:
                if getattr(e, "status_code", None) == 429:
                    waits.append(_retry_after(e))
                print(f"[MomentsV3] final round: {model} failed: {str(e)[:160]}", flush=True)
        if not waits or time.time() + min(waits) > deadline:
            break
        time.sleep(min(waits) + 0.5)
    return {}
