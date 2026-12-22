"""
Sound effects for the edit plan. Every sound is synthesised here, so there is no sample
library and nothing a creator could get a copyright claim for.

A sound only ever sits on a zoom, so it adds weight to an effect that is already there
instead of adding another one.
"""

import os
import wave
from typing import Dict, List, Optional

import numpy as np

SR = 48000
NAMES = ("whoosh", "boom", "ding", "pop", "none")

# what fits a beat when the script plan did not name a sound
BY_BEAT = {"shout": "boom", "fail": "boom", "punchline": "pop", "win": "ding",
           "twist": "whoosh", "hook": "whoosh", "tension": "whoosh", "reaction": "whoosh"}
# peak level (the voice peaks around 0.8): clearly there, never over the words
PEAK = {"whoosh": 0.28, "boom": 0.45, "ding": 0.20, "pop": 0.30}
# seconds from the start of the sound to its accent, which should land on the zoom
ACCENT = {"whoosh": 0.24, "boom": 0.01, "ding": 0.0, "pop": 0.0}
MAX_EACH = 2


def enabled() -> bool:
    return os.getenv("EDIT_SFX", "on").strip().lower() not in ("off", "0", "false", "no")


def _t(seconds: float) -> np.ndarray:
    return np.arange(int(SR * seconds)) / SR


def _finish(x: np.ndarray, name: str) -> np.ndarray:
    fade = min(len(x) // 4, int(SR * 0.02))
    x[-fade:] *= np.linspace(1, 0, fade)
    x[: 96] *= np.linspace(0, 1, 96)                 # 2 ms, no click at the start
    return (x / (np.abs(x).max() + 1e-9) * PEAK[name]).astype(np.float32)


def whoosh() -> np.ndarray:
    """Air rushing past: noise in a band that sweeps up to the accent and falls away."""
    t = _t(0.55)
    noise = np.random.default_rng(7).standard_normal(len(t))
    size, hop = 1024, 256
    win = np.hanning(size)
    pad = np.concatenate([noise, np.zeros(size)])
    out, freqs = np.zeros(len(pad)), np.fft.rfftfreq(size, 1 / SR)
    for i in range(0, len(t), hop):
        at = i / SR
        centre = 450 + 2600 * np.exp(-((at - ACCENT["whoosh"]) / 0.13) ** 2)
        band = np.exp(-0.5 * (np.log2(np.maximum(freqs, 20) / centre) / 0.55) ** 2)
        out[i:i + size] += np.fft.irfft(np.fft.rfft(pad[i:i + size] * win) * band) * win
    env = np.where(t < ACCENT["whoosh"], (t / ACCENT["whoosh"]) ** 2, np.exp(-(t - ACCENT["whoosh"]) / 0.09))
    return _finish(out[: len(t)] * env, "whoosh")


def boom() -> np.ndarray:
    """Low hit. The soft clipping adds overtones so it is still heard on a phone speaker."""
    t = _t(0.95)
    freq = 62 + 120 * np.exp(-t / 0.05)
    body = np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t / 0.24)
    thud = np.random.default_rng(3).standard_normal(len(t))
    thud = np.convolve(thud, np.ones(48) / 48, mode="same") * np.exp(-t / 0.02)
    return _finish(np.tanh(5.0 * body) * np.exp(-t / 0.5) + 1.2 * thud, "boom")


def ding() -> np.ndarray:
    """Small bright bell."""
    t = _t(0.9)
    x = sum(a * np.sin(2 * np.pi * f * t) * np.exp(-t / d)
            for f, a, d in ((1318.5, 1.0, 0.26), (2637.0, 0.45, 0.16), (3951.1, 0.2, 0.09)))
    return _finish(x, "ding")


def pop() -> np.ndarray:
    """Short bubble pop."""
    t = _t(0.13)
    freq = 380 + 620 * (t / t[-1]) ** 0.6
    return _finish(np.sin(2 * np.pi * np.cumsum(freq) / SR) * np.exp(-t / 0.032), "pop")


SOUNDS = {"whoosh": whoosh, "boom": boom, "ding": ding, "pop": pop}


def assign(zooms: List[Dict], by: str) -> None:
    """
    Give each zoom its 'sfx' (in place). Without a script nobody knows whether a loud
    second is a joke or a fail, so only the neutral whoosh is used then.
    """
    used: Dict[str, int] = {}
    for z in zooms:
        if by != "script":
            want = "whoosh"
        else:
            want = z.get("sfx") if z.get("sfx") in NAMES else BY_BEAT.get(z.get("beat"), "whoosh")
        if want != "none" and used.get(want, 0) >= MAX_EACH:
            want = "whoosh" if want != "whoosh" and used.get("whoosh", 0) < MAX_EACH else "none"
        used[want] = used.get(want, 0) + 1
        z["sfx"] = want


def write_track(zooms: List[Dict], duration: float, path: str) -> Optional[str]:
    """One WAV as long as the clip with every sound in place, or None if there is nothing to play."""
    todo = [z for z in zooms if z.get("sfx") in SOUNDS]
    if not todo:
        return None
    track = np.zeros(int(SR * duration), dtype=np.float32)
    for z in todo:
        x = SOUNDS[z["sfx"]]()
        i = int((float(z["t"]) + 0.08 - ACCENT[z["sfx"]]) * SR)      # zooms start 0.08 s before the beat
        if i < 0:
            x, i = x[-i:], 0
        n = min(len(x), len(track) - i)
        if n > 0:
            track[i:i + n] += x[:n]
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes((np.clip(track, -1, 1) * 32767).astype("<i2").tobytes())
    return path


def add_to_command(cmd: List[str], track: str) -> List[str]:
    """Copy of a finished ffmpeg command with the SFX track mixed under the clip's own sound."""
    cmd = list(cmd)
    a = cmd.index("-af")
    voice = cmd[a + 1]
    del cmd[a:a + 2]
    fc = cmd.index("-filter_complex")
    fmt = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    cmd[fc + 1] += (
        f";[0:a]{voice},{fmt}[voice];[1:a]{fmt}[sfx];"
        "[voice][sfx]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,"
        "alimiter=limit=0.84:level=false[outa]"
    )
    cmd[cmd.index("0:a?")] = "[outa]"
    i = cmd.index("-i")
    return cmd[:i + 2] + ["-i", track] + cmd[i + 2:]
