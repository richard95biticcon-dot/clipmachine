"""Non-LLM signals that point at "something happened here".

- heatmap: YouTube's "Most replayed" curve (viewers literally re-watching a moment)
- audio energy: loud spikes (shouting, laughter, hype) from the audio track
- community clips: moments viewers already clipped on Twitch (see discovery/twitch.py)
"""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass
class Peak:
    start: float
    end: float
    strength: float  # 0..1
    kind: str

    def label(self) -> str:
        from .transcript import fmt_ts

        return f"{fmt_ts(self.start)}-{fmt_ts(self.end)} ({self.kind}, {self.strength:.2f})"


def heatmap_peaks(heatmap: list[dict], top: int = 10, min_value: float = 0.35) -> list[Peak]:
    if not heatmap:
        return []
    pts = sorted(heatmap, key=lambda h: h.get("value", 0), reverse=True)
    peaks: list[Peak] = []
    for h in pts:
        v = float(h.get("value", 0))
        if v < min_value or len(peaks) >= top:
            break
        s, e = float(h["start_time"]), float(h["end_time"])
        if any(abs(p.start - s) < 45 for p in peaks):
            continue  # keep peaks spread out
        peaks.append(Peak(s, e, v, "most-replayed"))
    return sorted(peaks, key=lambda p: p.start)


def heat_at(heatmap: list[dict], start: float, end: float) -> float:
    vals = [float(h.get("value", 0)) for h in heatmap if h["end_time"] > start and h["start_time"] < end]
    return max(vals) if vals else 0.0


def audio_energy(audio: Path, rate: int = 4000) -> np.ndarray:
    """RMS loudness per second, streamed through ffmpeg so multi-hour files stay cheap."""
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-i", str(audio), "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"],
        stdout=subprocess.PIPE,
    )
    assert proc.stdout is not None
    out: list[float] = []
    chunk = rate * 2
    while True:
        buf = proc.stdout.read(chunk)
        if not buf:
            break
        x = np.frombuffer(buf, dtype=np.int16).astype(np.float32)
        out.append(float(np.sqrt(np.mean(x * x))) if x.size else 0.0)
    proc.wait()
    return np.asarray(out, dtype=np.float32)


def energy_peaks(rms: np.ndarray, top: int = 10, window: int = 8) -> list[Peak]:
    if rms.size < window * 3:
        return []
    db = 20 * np.log10(rms + 1e-6)
    smooth = np.convolve(db, np.ones(window) / window, mode="same")
    base_w = min(120, db.size)  # ~2 min local baseline (shorter for short sources)
    baseline = np.convolve(db, np.ones(base_w) / base_w, mode="same")
    excess = smooth - baseline
    order = np.argsort(excess)[::-1]
    peaks: list[Peak] = []
    hi = float(excess[order[0]]) or 1.0
    for idx in order:
        if len(peaks) >= top or excess[idx] <= 3.0:  # need >3 dB above local baseline
            break
        if any(abs(p.start - idx) < 60 for p in peaks):
            continue
        peaks.append(Peak(max(0, idx - window), idx + window, float(min(1.0, excess[idx] / hi)), "loud"))
    return sorted(peaks, key=lambda p: p.start)
