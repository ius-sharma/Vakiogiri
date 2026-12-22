import os
import shutil
import subprocess
import sys

import numpy as np
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
cv2 = pytest.importorskip("cv2")

from edit_engine import facecam, plan, render  # noqa: E402

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
FLAT = {"level": np.ones(200), "x": np.full(200, 0.5), "y": np.full(200, 0.5)}


@pytest.fixture
def layout(monkeypatch):
    # another test may have left a stub module behind
    monkeypatch.delitem(sys.modules, "vakiogiri_layout", raising=False)
    import vakiogiri_layout
    return vakiogiri_layout.vakiogiri_layout_engine


def test_zooms_are_limited_spaced_and_snapped():
    wanted = [{"t": t, "target": "face", "beat": "shout"} for t in (3, 5, 12.4, 20, 28, 36, 44.8, "x")]
    out = plan.choose_zooms(wanted, [{"t": 12.75, "size": 9}], [], FLAT, 45.0, True)
    assert len(out) == 4
    assert all(b["t"] - a["t"] >= plan.MIN_GAP_S - 0.5 for a, b in zip(out, out[1:]))
    assert out[1]["t"] == pytest.approx(12.67)                 # moved from 12.4 onto the loud onset
    no_cam = plan.choose_zooms(wanted, [], [], FLAT, 45.0, False)
    assert {z["target"] for z in no_cam} == {"game"}


def test_script_plan_uses_llm_and_keeps_meme_slots(monkeypatch):
    monkeypatch.setattr(plan, "loudness_curve", lambda *a: np.zeros(180, dtype=np.float32))
    monkeypatch.setattr(plan, "motion_curve", lambda *a: FLAT)
    monkeypatch.setattr(plan, "ask_llm", lambda *a: {
        "zooms": [{"t": 10, "target": "face", "beat": "punchline", "why": "joke"}, "junk"],
        "memes": [{"t": 12, "emotion": "shocked", "idea": "surprised look"}, {"t": 999, "emotion": "x"}]})
    p = plan.make_plan("v.mp4", 0, 45, [{"start": 9, "end": 10, "text": "bhai"}], {"x": 0})
    assert p["by"] == "script" and len(p["zooms"]) == 1 and [m["t"] for m in p["memes"]] == [12.0]
    monkeypatch.setattr(plan, "ask_llm", lambda *a: None)
    assert plan.make_plan("v.mp4", 0, 45, [], None) == {"by": "sound", "zooms": [], "memes": []}


def test_presets_unchanged_without_edits(layout):
    box = {"x": 10, "y": 20, "w": 300, "h": 200}
    for mode, game in (("gaming_split", "crop=1080:960,setsar=1[top_half]"),
                       ("face_top_game_bottom", "crop=1080:1200,setsar=1[bot_half]")):
        g = layout.build_ffmpeg_filter(facecam_box=box, layout_mode=mode, source_size=(1920, 1080))
        assert g.startswith("[0:v]split=2") and game in g and "perspective" not in g


def test_game_crop_leaves_webcam_out(layout):
    box = {"x": 4, "y": 4, "w": 378, "h": 336, "cam_x": 0, "cam_y": 0, "cam_w": 387, "cam_h": 360}
    g = layout.build_ffmpeg_filter(facecam_box=box, source_size=(1920, 1080))
    assert "crop=1080:960:350:" in g                            # 387 px * 0.889 + 6
    box["cam_w"] = 900                                          # too big to dodge: stay centred
    assert "crop=1080:960:313:" in layout.build_ffmpeg_filter(facecam_box=box, source_size=(1920, 1080))


@needs_ffmpeg
def test_webcam_border_found_and_zoom_renders(tmp_path, layout):
    rng = np.random.default_rng(1)
    path = str(tmp_path / "v.mp4")
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), 30, (1280, 720))
    big = cv2.resize(rng.integers(0, 255, (60, 120, 3), dtype=np.uint8), (2560, 1440), interpolation=cv2.INTER_CUBIC)
    for i in range(180):
        f = big[i * 3:i * 3 + 720, i * 6:i * 6 + 1280].copy()
        f[430:720, 900:1280] = (60, 60, 60)
        cv2.ellipse(f, (1090 + i % 5, 560), (55, 75), 0, 0, 360, (130, 160, 215), -1)
        vw.write(f)
    vw.release()
    cam = facecam.detect_webcam(path, 0, 6, 1.125)
    assert cam and abs(cam["cam_x"] - 900) <= 6 and abs(cam["cam_y"] - 430) <= 6
    assert cam["x"] >= 900 and cam["y"] >= 430 and abs(cam["w"] / cam["h"] - 1.125) < 0.03

    zooms = [{"t": 1.0, "end": 2.5, "target": "face", "amount": 0.24, "fx": 0.5, "fy": 0.42},
             {"t": 3.5, "end": 4.5, "target": "game", "amount": 0.2, "fx": 0.5, "fy": 0.5}]
    g = layout.build_ffmpeg_filter(facecam_box=cam, zooms=zooms, source_size=(1280, 720))
    out = str(tmp_path / "o.mp4")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", path, "-filter_complex", g + "[v]", "-map", "[v]",
                    "-preset", "ultrafast", out], check=True, timeout=120)

    def face_width(t):
        cap = cv2.VideoCapture(out)
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * 30))
        row = cap.read()[1][980:][:, :, 2] > 180
        return row.sum(axis=1).max()
    assert face_width(1.8) > face_width(0.5) * 1.15             # punched in
    assert abs(face_width(3.0) - face_width(0.5)) <= 6          # and back out


def test_no_sound_means_no_loudness_filter(tmp_path):
    assert render.loudnorm_filter(str(tmp_path / "missing.mp4"), 0, 5) is None
