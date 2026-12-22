import os
import shutil
import subprocess
import sys
import wave

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from edit_engine import sfx  # noqa: E402


def _read(path):
    with wave.open(path) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768


@pytest.mark.parametrize("name", list(sfx.SOUNDS))
def test_sounds_are_short_clean_and_at_level(name):
    x = sfx.SOUNDS[name]()
    assert np.isfinite(x).all() and len(x) < sfx.SR
    assert np.abs(x).max() == pytest.approx(sfx.PEAK[name], rel=0.01)
    assert abs(x[0]) < 0.01 and abs(x[-1]) < 0.01                    # no clicks
    assert abs(float(x.mean())) < 0.02


def test_boom_reaches_phone_speakers():
    x = sfx.boom()
    p = np.abs(np.fft.rfft(x)) ** 2
    f = np.fft.rfftfreq(len(x), 1 / sfx.SR)
    assert p[(f > 130) & (f < 1500)].sum() / p.sum() > 0.12


def test_assign_uses_script_choice_beats_and_limits():
    z = [{"beat": "fail", "sfx": None}, {"beat": "win", "sfx": "none"}, {"beat": "shout", "sfx": "boom"}, {"beat": "fail", "sfx": "junk"}]
    sfx.assign(z, "script")
    assert [x["sfx"] for x in z] == ["boom", "none", "boom", "whoosh"]   # third boom swapped
    z = [{"beat": "shout"}, {"beat": "shout"}, {"beat": "tension"}]
    sfx.assign(z, "sound")
    assert [x["sfx"] for x in z] == ["whoosh", "whoosh", "none"]


def test_track_puts_the_accent_on_the_beat(tmp_path):
    path = str(tmp_path / "s.wav")
    zooms = [{"t": 0.0, "sfx": "whoosh"}, {"t": 5.0, "sfx": "whoosh"}, {"t": 9.95, "sfx": "boom"}]
    x = _read(sfx.write_track(zooms, 10.0, path))
    assert len(x) == 10 * sfx.SR
    around = np.abs(x[int(4.5 * sfx.SR):int(6 * sfx.SR)])
    smooth = np.convolve(around, np.ones(1200) / 1200, mode="same")
    assert abs(4.5 + smooth.argmax() / sfx.SR - 5.08) < 0.08
    assert sfx.write_track([{"t": 1, "sfx": "none"}], 10.0, path) is None


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_mixed_command_renders_and_keeps_length(tmp_path):
    src, out, track = (str(tmp_path / n) for n in ("in.mp4", "out.mp4", "s.wav"))
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x120:d=6:r=30", "-f", "lavfi",
                    "-i", "sine=f=300:d=6", "-shortest", src], check=True, timeout=60)
    cmd = ["ffmpeg", "-v", "error", "-y", "-ss", "0", "-t", "6", "-i", src, "-filter_complex", "[0:v]scale=160:120[outv]",
           "-map", "[outv]", "-map", "0:a?", "-af", "volume=0.05,asetpts=PTS-STARTPTS", "-c:a", "aac", out]
    sfx.write_track([{"t": 3.0, "sfx": "boom"}], 6.0, track)
    mixed = sfx.add_to_command(cmd, track)
    assert "-af" in cmd and "-af" not in mixed                         # the plain command is left alone
    subprocess.run(mixed, check=True, timeout=60)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", out, "-vn", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                         stdout=subprocess.PIPE, check=True).stdout
    x = np.abs(np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768)
    assert abs(len(x) / 8000 - 6) < 0.1
    assert x[int(3.05 * 8000):int(3.4 * 8000)].max() > 5 * x[8000:16000].max()
