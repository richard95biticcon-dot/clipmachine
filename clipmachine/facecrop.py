"""Smart auto-crop ("auto" layout): find the speaker and center the vertical crop on them.

Samples ~12 frames of the clip, detects faces locally (OpenCV, free), and decides:
  - one steady face  -> "crop" layout with the window centered on that face
  - no steady face, or speakers far apart (a two-shot) -> "blur" layout, so nobody gets cut off
"""
from __future__ import annotations

import logging
import statistics
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger(__name__)
Box = tuple  # (x, y, w, h) or (x, y, w, h, confidence)
MIN_CONFIDENCE = 3.0  # OpenCV level weight; crowd/background false positives score lower


@dataclass
class Decision:
    layout: str
    crop_x: float
    reason: str


def sample_frames(video: Path, start: float, end: float, out_dir: Path, n: int = 12) -> list[Path]:
    dur = max(0.5, end - start)
    out_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}", "-i", str(video),
                    "-vf", f"fps={n / dur:.4f},scale=640:-2", "-frames:v", str(n), str(out_dir / "f_%02d.jpg")],
                   check=False, capture_output=True)
    return sorted(out_dir.glob("f_*.jpg"))


_cascade = None


def detect_faces(frame: Path) -> tuple[list[Box], tuple[int, int]]:
    """(faces, (width, height)) for one image, with OpenCV's bundled frontal-face detector."""
    global _cascade
    import cv2

    if _cascade is None:
        _cascade = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    img = cv2.imread(str(frame))
    if img is None:
        return [], (0, 0)
    h, w = img.shape[:2]
    gray = cv2.equalizeHist(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    side = max(24, int(w * 0.06))
    rects, _levels, weights = _cascade.detectMultiScale3(gray, scaleFactor=1.1, minNeighbors=6, minSize=(side, side),
                                                          outputRejectLevels=True)
    faces = [(int(x), int(y), int(fw), int(fh), float(wt)) for (x, y, fw, fh), wt in zip(rects, weights)
             if float(wt) >= MIN_CONFIDENCE]
    return faces, (w, h)


def decide(video: Path, start: float, end: float, size: tuple[int, int] = (1080, 1920),
           detector: Optional[Callable[[Path], tuple[list[Box], tuple[int, int]]]] = None,
           frames: Optional[list[Path]] = None) -> Decision:
    detector = detector or detect_faces
    with tempfile.TemporaryDirectory(prefix="cm_faces_") as tmp:
        frames = frames if frames is not None else sample_frames(video, start, end, Path(tmp))
        centers: list[float] = []
        src_w = src_h = 0
        for f in frames:
            faces, (w, h) = detector(f)
            if w and h:
                src_w, src_h = w, h
            if faces:
                # the most confident face is the speaker (biggest face as a tie-breaker / when no scores)
                best = max(faces, key=lambda b: (b[4] if len(b) > 4 else 0, b[2] * b[3]))
                x, _y, fw, _fh = best[:4]
                centers.append((x + fw / 2) / w)
    n = len(frames)
    if not n or not src_w:
        return Decision("blur", 0.5, "couldn't read frames")
    if len(centers) < max(3, n * 0.5):
        return Decision("blur", 0.5, f"no steady face ({len(centers)}/{n} frames)")
    xs = sorted(centers)
    q1, q3 = xs[len(xs) // 4], xs[(3 * len(xs)) // 4]
    if q3 - q1 > 0.22:
        return Decision("blur", 0.5, "two people far apart: keeping both in frame")
    fx = statistics.median(xs)
    out_w, out_h = size
    k = max(out_w / src_w, out_h / src_h)
    scaled_w = src_w * k
    if scaled_w <= out_w + 1:
        return Decision("crop", 0.5, "source is already vertical")
    crop_x = min(1.0, max(0.0, (fx * scaled_w - out_w / 2) / (scaled_w - out_w)))
    return Decision("crop", round(crop_x, 3), f"face at {fx:.0%} across in {len(centers)}/{n} frames")


def resolve(layout: str, video: Path, start: float, end: float, size: tuple[int, int], crop_x: float) -> tuple[str, float, str]:
    """Turn the 'auto' layout into a concrete one. Any other layout passes through unchanged."""
    if layout != "auto":
        return layout, crop_x, ""
    try:
        d = decide(video, start, end, size)
    except Exception as e:  # never fail a render because of face detection
        log.warning("auto-crop failed (%s): using blur", e)
        return "blur", 0.5, f"auto-crop unavailable: {e}"
    log.info("auto layout: %s (%s)", d.layout, d.reason)
    return d.layout, d.crop_x, d.reason
