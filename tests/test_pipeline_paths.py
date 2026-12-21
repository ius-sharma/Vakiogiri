"""
Regression tests for run_pipeline() paths that crashed on 21 Dec 2026:
- selected moments + direct stream (Option D): "name 'youtube_url' is not defined"
- local upload + selected moments: unbound is_partial_stream
Heavy modules are stubbed so this runs without ffmpeg, Whisper or OpenCV.
"""

import importlib
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = "https://www.youtube.com/watch?v=fW2TXVJ8n10"
SELECTED = [{"start": 30, "end": 60, "title": "A"}]


def _load_pipeline(monkeypatch):
    stubs = {
        "moment_detector": ["detect_best_moments", "transcribe_video_audio", "extract_audio_pcm"],
        "story_synthesizer": ["synthesize_story_blueprints", "stitch_synthesized_story"],
        "stream_detector": ["detect_stream_audio_peaks", "stitch_highlight_compilation"],
        "gemini_stream_detector": ["detect_stream_highlights_gemini"],
        "vakiogiri_layout": ["vakiogiri_layout_engine"],
    }
    for name, attrs in stubs.items():
        mod = types.ModuleType(name)
        for a in attrs:
            setattr(mod, a, lambda *x, **k: None)
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.syspath_prepend(ROOT)
    sys.modules.pop("pipeline", None)
    pipeline = importlib.import_module("pipeline")
    monkeypatch.setattr(pipeline, "check_ffmpeg_installed", lambda: True)
    return pipeline


def test_selected_moments_direct_stream_passes_url(monkeypatch, tmp_path):
    P = _load_pipeline(monkeypatch)
    monkeypatch.setattr(P, "probe_stream_metadata", lambda u: {"duration": 600.0, "title": "t", "live_status": "not_live"})
    monkeypatch.setattr(P, "resolve_youtube_stream_source", lambda u, quality="720p": {"type": "single", "url": "https://x"})
    seen = {}

    def fake_slice(url, start_sec, duration_sec, output_path, quality):
        seen["url"] = url
        return False
    monkeypatch.setattr(P, "download_clip_micro_slice", fake_slice)
    P.run_pipeline(URL, str(tmp_path / "clips"), download_dir=str(tmp_path / "dl"),
                   selected_moments=SELECTED, stream_output_mode="clips", caption_style="none")
    assert seen["url"] == URL


def test_local_upload_with_selected_moments(monkeypatch, tmp_path):
    P = _load_pipeline(monkeypatch)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"0")
    monkeypatch.setattr(P, "get_video_duration", lambda p: 90.0)
    seen = {}
    monkeypatch.setattr(P, "split_and_crop_video", lambda **k: (seen.update(k), [])[1])
    P.run_pipeline(str(video), str(tmp_path / "clips"), download_dir=str(tmp_path / "dl"),
                   selected_moments=SELECTED, stream_output_mode="clips", caption_style="none")
    assert seen["stream_source"] is None and seen["moments"][0]["start"] == 30
