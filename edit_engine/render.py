"""FFmpeg pieces for the edit plan: punch-in zooms and an even voice level."""

import json
import re
import subprocess
from typing import Dict, List, Optional

ZOOM_IN_S = 0.16
ZOOM_OUT_S = 0.28
FPS = 30


def zoom_filter(zooms: List[Dict], w: int, h: int) -> str:
    """
    Chain of `perspective` filters, one per zoom. perspective samples between pixels, so
    the move is smooth (zoompan jumps by whole pixels), and `enable` means frames outside
    a zoom are passed through untouched.
    """
    parts = []
    for z in zooms:
        s, e = float(z["t"]), float(z["end"])
        if e - s < ZOOM_IN_S + ZOOM_OUT_S:
            e = s + ZOOM_IN_S + ZOOM_OUT_S
        t = f"((in-1)/{FPS})"
        ramp = f"clip(({t}-{s:.3f})/{ZOOM_IN_S},0,1)*clip(({e:.3f}-{t})/{ZOOM_OUT_S},0,1)"
        # share of the picture cut away, eased (3x^2-2x^3)
        cut = f"st(0,{ramp});st(1,ld(0)*ld(0)*(3-2*ld(0)));st(2,1-1/(1+{z['amount']:.3f}*ld(1)))"
        fx, fy = float(z["fx"]), float(z["fy"])
        left, top = f"{w}*{fx:.3f}*ld(2)", f"{h}*{fy:.3f}*ld(2)"
        right, bottom = f"{w}*(1-{1 - fx:.3f}*ld(2))", f"{h}*(1-{1 - fy:.3f}*ld(2))"
        parts.append(
            "perspective="
            f"x0='{cut};{left}':y0='{cut};{top}':x1='{cut};{right}':y1='{cut};{top}':"
            f"x2='{cut};{left}':y2='{cut};{bottom}':x3='{cut};{right}':y3='{cut};{bottom}':"
            f"interpolation=linear:sense=source:eval=frame:enable='between(t,{s:.3f},{e:.3f})'"
        )
    return ",".join(parts)


def loudnorm_filter(path: str, start: float, duration: float, target: float = -14.0) -> Optional[str]:
    """Two-pass loudness: measure first, then correct by exactly that much. None if there is no sound."""
    try:
        err = subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-ss", str(start), "-t", str(duration), "-i", path, "-vn",
             "-af", f"loudnorm=I={target}:TP=-1.5:LRA=11:print_format=json", "-f", "null", "-"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180,
        ).stderr.decode("utf-8", "replace")
        m = json.loads(re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", err)[-1])
        if not -60.0 < float(m["input_i"]) < 0.0:
            return None
        return (
            f"loudnorm=I={target}:TP=-1.5:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:"
            f"measured_LRA={m['input_lra']}:measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true"
        )
    except Exception as e:
        print(f"[EditEngine] loudness measurement skipped: {str(e)[:120]}", flush=True)
        return None
