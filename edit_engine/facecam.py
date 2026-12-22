"""
Find the streamer's webcam overlay without any AI service.

The border of a webcam overlay is a rectangle that stays at the same pixels while the
game behind it keeps moving. So: take frames across the clip, keep only edges present in
nearly all of them, and look for a rectangle made of those edges near a side of the
screen. A face (or, without a face model, skin tones) inside it tells a webcam from a
minimap or a HUD panel.
"""

from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np

SCAN_W = 640
Box = Tuple[int, int, int, int]      # x, y, w, h


def sample_frames(video_path: str, start: float, duration: float, n: int = 12) -> List[np.ndarray]:
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    frames = []
    for i in range(n):
        f = int((start + duration * (i + 0.5) / n) * fps)
        if total and f >= total:
            break
        cap.set(cv2.CAP_PROP_POS_FRAMES, f)
        ok, frame = cap.read()
        if ok and frame is not None:
            frames.append(frame)
    cap.release()
    return frames


def _persistent_edges(small: List[np.ndarray]) -> Tuple[np.ndarray, np.ndarray]:
    """Boolean maps of vertical and horizontal edges that exist in ~85% of the frames."""
    gx, gy = [], []
    for f in small:
        g = cv2.cvtColor(f, cv2.COLOR_BGR2GRAY).astype(np.float32)
        x, y = np.zeros_like(g), np.zeros_like(g)
        x[:, 1:] = np.abs(g[:, 1:] - g[:, :-1])
        y[1:, :] = np.abs(g[1:, :] - g[:-1, :])
        # tolerate a one pixel wobble from scaling and compression
        gx.append(np.maximum(x, np.maximum(np.roll(x, 1, 1), np.roll(x, -1, 1))))
        gy.append(np.maximum(y, np.maximum(np.roll(y, 1, 0), np.roll(y, -1, 0))))
    return np.percentile(gx, 15, axis=0) > 9.0, np.percentile(gy, 15, axis=0) > 9.0


def _strong_lines(mask: np.ndarray, axis: int, min_len: float, k: int = 24) -> List[int]:
    """Positions with the most persistent-edge pixels, neighbours merged."""
    counts = mask.sum(axis=axis).astype(np.float32)
    out: List[int] = []
    for p in np.argsort(-counts):
        if counts[p] < min_len or len(out) >= k:
            break
        if all(abs(int(p) - q) > 2 for q in out):
            out.append(int(p))
    return out


def find_static_rectangles(frames: List[np.ndarray]) -> List[Dict[str, Any]]:
    """Candidate overlays in full-resolution pixels, best first."""
    if len(frames) < 4:
        return []
    H, W = frames[0].shape[:2]
    k = SCAN_W / float(W)
    w, h = SCAN_W, int(round(H * k))
    small = [cv2.resize(f, (w, h), interpolation=cv2.INTER_AREA) for f in frames]
    vert, horiz = _persistent_edges(small)
    xs = sorted(set([0, w] + _strong_lines(vert, 0, h * 0.09)))
    ys = sorted(set([0, h] + _strong_lines(horiz, 1, w * 0.07)))
    cv = np.vstack([np.zeros((1, w)), np.cumsum(vert, axis=0)])        # cv[y, x]
    ch = np.hstack([np.zeros((h, 1)), np.cumsum(horiz, axis=1)])       # ch[y, x]

    def side_v(x: int, y0: int, y1: int) -> Optional[float]:
        return None if x <= 1 or x >= w - 1 else float(cv[y1, x] - cv[y0, x]) / (y1 - y0)

    def side_h(y: int, x0: int, x1: int) -> Optional[float]:
        return None if y <= 1 or y >= h - 1 else float(ch[y, x1] - ch[y, x0]) / (x1 - x0)

    found = []
    for i, x0 in enumerate(xs):
        for x1 in xs[i + 1:]:
            bw = x1 - x0
            if not 0.09 * w <= bw <= 0.46 * w:
                continue
            for j, y0 in enumerate(ys):
                for y1 in ys[j + 1:]:
                    bh = y1 - y0
                    if not 0.13 * h <= bh <= 0.75 * h or not 0.5 <= bw / bh <= 2.3:
                        continue
                    if min(x0, w - x1) > 0.12 * w and min(y0, h - y1) > 0.12 * h:
                        continue                                       # floating mid-screen: not a webcam
                    sides = [s for s in (side_v(x0, y0, y1), side_v(x1, y0, y1),
                                         side_h(y0, x0, x1), side_h(y1, x0, x1)) if s is not None]
                    if len(sides) < 2 or min(sides) < 0.55:
                        continue
                    found.append({
                        "score": float(np.mean(sides)) * (bw * bh) ** 0.25,
                        "box": (int(round(x0 / k)), int(round(y0 / k)), int(round(bw / k)), int(round(bh / k))),
                    })
    found.sort(key=lambda c: c["score"], reverse=True)
    return found[:12]


def _face_in(crops: List[np.ndarray], cascade) -> Tuple[float, Optional[Box]]:
    """(share of frames with a face, median face box) inside the crops."""
    hits = []
    for c in crops:
        g = cv2.cvtColor(c, cv2.COLOR_BGR2GRAY)
        z = max(1.0, 320.0 / max(g.shape))
        g = cv2.resize(g, None, fx=z, fy=z) if z > 1 else g
        faces = cascade.detectMultiScale(g, 1.1, 4, minSize=(int(min(g.shape) * 0.16),) * 2)
        if len(faces):
            hits.append([v / z for v in max(faces, key=lambda b: b[2] * b[3])])
    if not hits:
        return 0.0, None
    med = np.median(np.array(hits, dtype=np.float32), axis=0)
    return len(hits) / len(crops), tuple(int(v) for v in med)        # type: ignore[return-value]


def _skin_share(crops: List[np.ndarray]) -> float:
    shares = []
    for c in crops:
        ycc = cv2.cvtColor(c, cv2.COLOR_BGR2YCrCb)
        mask = cv2.inRange(ycc, np.array((50, 135, 85), np.uint8), np.array((245, 178, 130), np.uint8))
        shares.append(float(mask.mean()) / 255.0)
    return float(np.median(shares)) if shares else 0.0


def crop_for(box: Box, face: Optional[Box], aspect: float) -> Dict[str, int]:
    """Largest useful crop of `aspect` (w/h) inside the webcam, centred on the face."""
    bx, by, bw, bh = box
    pad = max(2, int(round(min(bw, bh) * 0.012)))                    # leave the overlay border out
    bx, by, bw, bh = bx + pad, by + pad, bw - 2 * pad, bh - 2 * pad
    full_h = min(bh, bw / aspect)
    if face:
        fx, fy, fw, fh = face
        ch = min(full_h, max(fh * 2.3, full_h * 0.72))
        cx, cy = box[0] + fx + fw / 2.0, box[1] + fy + fh / 2.0
        y = cy - ch * 0.42
    else:
        ch = full_h
        cx = bx + bw / 2.0
        y = float(by)                                                 # heads are near the top
    cw = ch * aspect
    x = min(max(cx - cw / 2.0, bx), bx + bw - cw)
    y = min(max(y, by), by + bh - ch)
    out = {"x": int(x), "y": int(y), "w": int(cw), "h": int(ch)}
    return {n: v - v % 2 for n, v in out.items()}


def detect_webcam(video_path: str, start: float, duration: float, aspect: float, cascade=None) -> Optional[Dict[str, int]]:
    """
    {'x','y','w','h'} crop of the streamer plus 'cam_x','cam_y','cam_w','cam_h' (the whole
    overlay), or None when no webcam rectangle was found.
    """
    frames = sample_frames(video_path, start, duration)
    has_model = cascade is not None and not cascade.empty()
    for cand in find_static_rectangles(frames):
        x, y, w, h = cand["box"]
        crops = [f[y:y + h, x:x + w] for f in frames]
        face = None
        if has_model:
            share, face = _face_in(crops[::2], cascade)
            ok = share >= 0.3
        else:
            ok = _skin_share(crops) >= 0.05
        if ok:
            crop = crop_for(cand["box"], face, aspect)
            crop.update({"cam_x": x, "cam_y": y, "cam_w": w, "cam_h": h})
            return crop
    return None
