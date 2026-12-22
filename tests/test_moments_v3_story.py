import json
import os
import sys
import threading
import time

import httpx
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from moments_v3 import engine, judge, keepalive, signals, story, transcript  # noqa: E402


class FakeErr(Exception):
    def __init__(self, status, headers=None):
        super().__init__(f"error {status}")
        self.status_code = status
        self.response = httpx.Response(status, headers=headers or {})


def fake_client(reply):
    """reply(model, system, user) -> dict to return, or raises."""
    class Msg:
        def __init__(self, c): self.message = type("M", (), {"content": c})
    class Comp:
        def create(self, model, messages, **kw):
            data = reply(model, messages[0]["content"], messages[1]["content"])
            return type("R", (), {"choices": [Msg(json.dumps(data))]})
    return type("C", (), {"chat": type("Ch", (), {"completions": Comp()})()})()


def _lines(n, step=8):
    return [{"start": float(i * step), "end": float(i * step + step - 1), "text": f"line number {i} kuch bol raha hai"} for i in range(n)]


def test_caption_track_prefers_spoken_language():
    def f(u): return [{"ext": "vtt", "url": u + "v"}, {"ext": "json3", "url": u}]
    info = {"automatic_captions": {"en": f("translated"), "hi-orig": f("orig"), "hi": f("hi")}, "subtitles": {"live_chat": [{"ext": "json", "url": "x"}]}}
    assert transcript.pick_caption_track(info)["url"] == "orig"
    info["subtitles"]["hi"] = f("manual")
    assert transcript.pick_caption_track(info)["url"] == "manual"
    assert transcript.pick_caption_track({}) is None


def test_json3_rolling_captions_become_lines():
    raw = json.dumps({"events": [
        {"tStartMs": 0, "dDurationMs": 5000, "segs": [{"utf8": "are "}, {"utf8": "bhai"}]},
        {"tStartMs": 2000, "aAppend": 1, "segs": [{"utf8": "\n"}]},
        {"tStartMs": 3000, "dDurationMs": 3000, "segs": [{"utf8": "ruk ja"}]},
        {"tStartMs": 60000, "dDurationMs": 2000, "segs": [{"utf8": "gaya"}]},
    ]})
    assert transcript.parse_json3(raw) == [
        {"start": 0.0, "end": 6.0, "text": "are bhai ruk ja"}, {"start": 60.0, "end": 62.0, "text": "gaya"}]


def test_chunks_cover_everything_overlap_and_fit_the_limit():
    lines = _lines(900)                                  # 2 hours
    chunks = story.make_chunks(lines, None, None, 99)
    assert chunks[0]["start"] == 0 and chunks[-1]["end"] == lines[-1]["end"]
    for a, b in zip(chunks, chunks[1:]):
        assert a["start"] < b["start"] < a["end"]
    assert all(story.estimate_tokens(c["text"]) < story.CHUNK_TOKENS * 1.1 for c in chunks)
    fused = np.zeros(7300, dtype=np.float32)
    fused[5000:5100] = 1.0
    few = story.make_chunks(lines, None, fused, 2)
    assert len(few) == 2 and any(c["start"] <= 5000 <= c["end"] for c in few)


def test_story_waits_out_429_and_drops_invented_times(monkeypatch):
    calls = []
    def reply(model, system, user):
        calls.append(model)
        if len(calls) == 1:
            raise FakeErr(429, {"retry-after": "0.05"})
        return {"moments": [
            {"start": 80, "end": 125, "score": 88, "type": "funny", "title": "Bhai gir gaya", "hook_quote": "ruk", "reason": "r"},
            {"start": "1:22", "end": "2:04", "score": 70, "type": "funny", "title": "same event"},
            {"start": 90000, "end": 90040, "score": 99, "title": "invented"},
        ]}
    monkeypatch.setattr(story, "groq_client", lambda: fake_client(reply))
    monkeypatch.setenv("V3_STORY_MODELS", "openai/gpt-oss-120b")
    out = story.find_story_moments(_lines(40), None, None, "t", 22, 68, 45)
    assert len(calls) == 2
    assert [m["title"] for m in out] == ["Bhai gir gaya"]


def test_story_gives_up_on_bad_key(monkeypatch):
    def reply(*a): raise FakeErr(401)
    monkeypatch.setattr(story, "groq_client", lambda: fake_client(reply))
    t0 = time.time()
    assert story.find_story_moments(_lines(40), None, None, "t", 22, 68, 45) == []
    assert time.time() - t0 < 5


def test_gemini_permission_denied_is_asked_once(monkeypatch):
    calls = []
    class Models:
        def generate_content(self, model, contents, config):
            calls.append(model)
            raise RuntimeError("403 PERMISSION_DENIED free tier is not available for this project")
    monkeypatch.setattr(judge, "get_client", lambda: type("C", (), {"models": Models()})())
    monkeypatch.setattr(judge, "_blocked_until", 0.0)
    wins = [{"idx": 0, "start": 0.0, "end": 90.0, "peak": 50.0}]
    assert judge.judge_windows("https://youtu.be/abcdefghijk", wins, "t", 22, 68, 45) == {}
    assert judge.judge_windows("https://youtu.be/abcdefghijk", wins, "t", 22, 68, 45) == {}
    assert len(calls) == 1


def _engine_setup(monkeypatch, reply):
    hops = np.full(1800, 0.02, dtype=np.float32)
    hops[1200:1206] = 0.5                                # loud bang at 600 s, nobody talks about it
    monkeypatch.setattr(signals, "fetch_youtube_source", lambda *a, **k: {
        "title": "GTA", "duration": 900.0, "availability": "public", "heatmap": [], "comments": [],
        "lines": _lines(112), "audio_path": "x.m4a"})
    monkeypatch.setattr(signals, "audio_rms_timeline", lambda p: hops)
    monkeypatch.setattr(judge, "judge_windows", lambda *a, **k: {})
    monkeypatch.setattr(story, "groq_client", lambda: fake_client(reply))


def test_quiet_dialogue_beats_loud_bang_without_gemini(monkeypatch):
    def reply(model, system, user):
        if "final judge" in system:
            n = user.count("CLIP ")
            return {"ranking": [{"clip": i, "score": 95 if "line number 26 " in user.split("CLIP ")[i] else 40, "duplicate_of": 0} for i in range(1, n + 1)]}
        return {"moments": [
            {"start": 200, "end": 240, "score": 70, "type": "funny", "title": "Quiet joke", "hook_quote": "h", "reason": "r"},
            {"start": 400, "end": 440, "score": 78, "type": "story", "title": "Weaker", "hook_quote": "h", "reason": "r"}]}
    _engine_setup(monkeypatch, reply)
    res = engine.discover_moments_v3("https://youtu.be/abcdefghijk", target_duration=45, max_moments=16)
    ms = res["moments"]
    assert ms[0]["title"] == "Quiet joke" and ms[0]["checked_by"] == "dialogue" and not ms[0]["verified"]
    assert ms[0]["start"] <= 201 and ms[0]["end"] >= 239
    assert ms[0]["score"] > ms[1]["score"] and len(ms) <= 6
    assert ms[-1]["checked_by"] == "sound"               # the bang only fills the list to three


def test_engine_still_works_without_groq(monkeypatch):
    _engine_setup(monkeypatch, None)
    monkeypatch.setattr(story, "groq_client", lambda: None)
    res = engine.discover_moments_v3("https://youtu.be/abcdefghijk", max_moments=6)
    assert res["moments"] and all(m["checked_by"] == "sound" for m in res["moments"])


def test_keepalive_is_valid_json_and_shares_the_job():
    runs = []
    gate = threading.Event()
    def job():
        runs.append(1)
        gate.wait(5)
        return {"moments": [{"title": "हंसी"}]}
    a = keepalive.json_with_keepalive("k", job, every_s=0.02)
    first = [next(a), next(a)]
    b = keepalive.json_with_keepalive("k", job, every_s=0.02)
    next(b)
    gate.set()
    assert first == [" ", " "]
    body = "".join(first) + "".join(a)
    assert body.startswith(" ") and json.loads(body)["moments"][0]["title"] == "हंसी"
    assert json.loads("".join(b)) == json.loads(body) and len(runs) == 1
