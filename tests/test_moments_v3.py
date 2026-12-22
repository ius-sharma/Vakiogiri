import json
import os
import shutil
import subprocess
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from moments_v3 import engine, fusion, judge, rank, signals  # noqa: E402


def _quiet_then_burst(n_sec=600, burst_at=300):
    """Synthetic loudness per 0.5 s: steady talk, one loud scream at burst_at."""
    rng = np.random.default_rng(0)
    hops = (0.02 + 0.003 * rng.standard_normal(n_sec * 2)).astype(np.float32)
    hops[burst_at * 2: burst_at * 2 + 6] = 0.4
    return hops


def test_comment_timestamp_parsing():
    assert signals.parse_comment_timestamps("7:21 pe hasi aa gayi, 1:02:03 best") == [441.0, 3723.0]
    assert signals.parse_comment_timestamps("score 3:2 nahi, 10:61 nahi") == []
    assert signals.parse_comment_timestamps("12:10", duration=600) == []


def test_audio_track_finds_the_burst():
    track = fusion.audio_track(fusion.hops_to_seconds(_quiet_then_burst(), 0.5))
    assert abs(int(np.argmax(track)) - 300) <= 3


def test_heatmap_relative_and_flat():
    hm = [{"start_time": i * 6, "end_time": (i + 1) * 6, "value": 0.3} for i in range(100)]
    assert fusion.heatmap_track(hm, 600) is None          # flat curve
    hm[50]["value"] = 1.0
    tr = fusion.heatmap_track(hm, 600)
    assert tr[303] == pytest.approx(1.0) and tr[10] == pytest.approx(0.0)


def test_pick_windows_spacing_and_shape():
    fused = np.zeros(1200, dtype=np.float32)
    fused[300], fused[320], fused[900] = 1.0, 0.9, 0.8
    wins = fusion.pick_windows(fused, {"audio": fused}, k=5, range_start=0, range_end=1200)
    peaks = [w["peak"] for w in wins]
    assert len(wins) == 2                                   # 320 is suppressed by 300
    assert all(abs(a - b) >= 75 for a in peaks for b in peaks if a != b)
    w = wins[0]
    assert w["end"] - w["start"] == pytest.approx(90)
    assert w["start"] < w["peak"] < w["end"]


def test_parse_verdicts_relative_absolute_and_junk():
    wins = [{"idx": 0, "start": 100.0, "end": 190.0, "peak": 155.0},
            {"idx": 1, "start": 500.0, "end": 590.0, "peak": 555.0}]
    raw = "```json\n" + json.dumps({"windows": [
        {"window": 1, "is_highlight": True, "score": 92, "type": "clutch", "start_s": 20, "end_s": 70,
         "title": "1v4 clutch", "hook_quote": "bhai dekh", "reason": "r",
         "events": [{"t": 40, "kind": "kill", "note": "first knock"}, {"t": "bad", "kind": "x"}]},
        {"window": 2, "is_highlight": False, "score": "31", "type": "weird", "start_s": 510, "end_s": "9:40"},
    ]}) + "\n```"
    v = judge.parse_verdicts(raw, wins)
    assert v[0]["start"] == 120 and v[0]["end"] == 170
    assert v[0]["events"] == [{"t": 140.0, "kind": "kill", "note": "first knock"}]
    assert v[1]["start"] == 510 and v[1]["end"] == 580    # absolute seconds and mm:ss accepted
    assert v[1]["type"] == "other" and v[1]["score"] == 31 and not v[1]["is_highlight"]
    assert judge.parse_verdicts("not json", wins) == {}


def test_build_moments_prefers_verified_and_keeps_duration():
    wins = [{"idx": i, "start": 100.0 + 200 * i, "end": 190.0 + 200 * i, "peak": 155.0 + 200 * i,
             "signal_score": 0.5, "signals": {"audio": 0.8}} for i in range(4)]
    verdicts = {
        0: {"is_highlight": True, "score": 95, "type": "clutch", "start": 120, "end": 125, "title": "A", "by": "gemini",
            "hook_quote": "q", "reason": "r", "events": []},
        1: {"is_highlight": False, "score": 30, "type": "other", "start": 300, "end": 340, "title": "B",
            "hook_quote": "", "reason": "", "events": []},
    }
    out = rank.build_moments(wins, verdicts, None, 0.5, 0, 1000, target=45, max_moments=8)
    assert out[0]["title"] == "A" and out[0]["verified"]
    assert out[0]["duration"] >= 22                         # 5 s answer grown to the minimum
    assert len(out) == 3                                    # 1 highlight + 2 best others
    for m in out:
        for key in ("id", "start", "end", "score", "virality_score", "reason", "hook_quote", "why"):
            assert key in m


def test_engine_url_path_with_mocked_sources(monkeypatch, tmp_path):
    hops = _quiet_then_burst(900, 400)
    monkeypatch.setattr(signals, "fetch_youtube_source", lambda *a, **k: {
        "title": "BGMI stream", "duration": 900.0, "availability": "public",
        "heatmap": [{"start_time": i * 9, "end_time": (i + 1) * 9, "value": 0.9 if i == 44 else 0.2} for i in range(100)],
        "comments": [{"text": "6:40 insane", "likes": 12}, {"text": "6:42 lol", "likes": 3}],
        "audio_path": "x.m4a", "audio_offset": 0.0,
    })
    monkeypatch.setattr(signals, "audio_rms_timeline", lambda p: hops)
    seen = {}

    def fake_judge(url, windows, title, min_d, max_d, target, fps=1.0):
        seen["n"] = len(windows)
        w = windows[0]
        return {w["idx"]: {"is_highlight": True, "score": 93, "type": "clutch", "start": w["start"] + 20,
                           "end": w["start"] + 70, "title": "Clutch", "hook_quote": "", "reason": "r",
                           "events": [{"t": w["start"] + 40, "kind": "kill", "note": ""}]}}
    monkeypatch.setattr(judge, "judge_windows", fake_judge)
    res = engine.discover_moments_v3("https://youtu.be/abcdefghijk", target_duration=45, max_moments=6)
    assert res["engine"] == "moments_v3" and res["verified"]
    assert set(res["signals_used"]) == {"audio", "heatmap", "comments"}
    top = res["moments"][0]
    assert top["title"] == "Clutch" and top["start"] <= 400 <= top["end"] + 30
    assert seen["n"] <= 10


def test_engine_raises_when_no_signal(monkeypatch):
    monkeypatch.setattr(signals, "fetch_youtube_source", lambda *a, **k: {
        "title": "t", "duration": 600.0, "heatmap": [], "comments": [], "audio_path": None})
    with pytest.raises(engine.NoSignalError):
        engine.discover_moments_v3("https://youtu.be/abcdefghijk")


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_audio_rms_pipe_on_real_file(tmp_path):
    path = tmp_path / "a.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-t", "10", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                    "-f", "lavfi", "-i", "sine=f=440:r=16000:d=2", "-filter_complex",
                    "[1]adelay=5000[s];[0][s]amix=inputs=2:duration=first", "-t", "10", str(path)],
                   check=True, timeout=60)
    hops = signals.audio_rms_timeline(str(path))
    assert 19 <= len(hops) <= 21
    assert hops[11] > 10 * (hops[2] + 1e-6)                 # tone at 5-7 s is louder than silence


def test_evaluate_scoring():
    from moments_v3 import evaluate
    moments = [{"start": 100, "end": 145, "score": 90}, {"start": 400, "end": 440, "score": 80}]
    assert evaluate.to_sec("1:02:10") == 3730
    assert evaluate.score(moments, [130.0, 455.0, 900.0]) == (2, 3, 2, 2)
