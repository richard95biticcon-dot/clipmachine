"""Rolling recorder for live streams.

yt-dlp pulls the live stream (Twitch / Kick / YouTube) and pipes MPEG-TS into ffmpeg, which
cuts it into short segments named after their wall-clock start time. We keep the last
`buffer_seconds` and stitch segments back together when a moment needs capturing.
"""
from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

SEG_PATTERN = "seg_%Y%m%dT%H%M%S.ts"  # written in UTC (TZ=UTC0 for ffmpeg): no clashes when clocks change


@dataclass
class Segment:
    path: Path
    start: float  # unix time
    end: float


def _seg_start(path: Path) -> Optional[float]:
    """Segment start (unix time) from its name. ffmpeg is asked to write UTC names; if this platform's ffmpeg ignored
    that and wrote local time, pick whichever reading matches the file's modification time."""
    try:
        naive = datetime.strptime(path.stem, "seg_%Y%m%dT%H%M%S")
    except ValueError:
        return None
    as_utc = naive.replace(tzinfo=timezone.utc).timestamp()
    as_local = naive.timestamp()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return as_utc
    return min((as_utc, as_local), key=lambda t: abs(mtime - t))


class Recorder:
    def __init__(self, url: str, out_dir: Path, max_height: int = 720, segment_time: float = 4.0,
                 buffer_seconds: float = 1800.0, producer_cmd: Optional[list[str]] = None):
        self.url, self.out_dir, self.max_height = url, out_dir, max_height
        self.segment_time, self.buffer_seconds = segment_time, buffer_seconds
        self.producer_cmd = producer_cmd
        self._producer: Optional[subprocess.Popen] = None
        self._segmenter: Optional[subprocess.Popen] = None
        self.started_at = 0.0
        self.restarts = 0

    def start(self) -> None:
        self.out_dir.mkdir(parents=True, exist_ok=True)
        from ..ingest import cookie_args

        producer = self.producer_cmd or [
            sys.executable, "-m", "yt_dlp", "-q", "--no-warnings", "--no-part", "--hls-use-mpegts", *cookie_args(),
            "-f", f"best[height<={self.max_height}]/best", "-o", "-", self.url,
        ]
        log_file = open(self.out_dir / "recorder.log", "ab")
        self._producer = subprocess.Popen(producer, stdout=subprocess.PIPE, stderr=log_file)
        self._segmenter = subprocess.Popen(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-map", "0:v:0?", "-map", "0:a:0?",
             "-c", "copy", "-f", "segment", "-segment_time", str(self.segment_time), "-segment_format", "mpegts",
             "-strftime", "1", str(self.out_dir / SEG_PATTERN)],
            stdin=self._producer.stdout, stderr=log_file, env={**os.environ, "TZ": "UTC0"},
        )
        assert self._producer.stdout is not None
        self._producer.stdout.close()  # segmenter owns the pipe now
        log_file.close()
        self.started_at = time.time()

    def alive(self) -> bool:
        return self._segmenter is not None and self._segmenter.poll() is None

    def stop(self) -> None:
        for p in (self._producer, self._segmenter):
            if p is not None and p.poll() is None:
                p.terminate()
        for p in (self._producer, self._segmenter):
            if p is not None:
                try:
                    p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    p.kill()

    def segments(self) -> list[Segment]:
        files = [(p, _seg_start(p)) for p in self.out_dir.glob("seg_*.ts")]
        files = sorted(((p, s) for p, s in files if s is not None), key=lambda x: x[1])
        out: list[Segment] = []
        for i, (p, s) in enumerate(files):
            if i + 1 < len(files):
                end = files[i + 1][1]
            else:
                end = time.time() if self.alive() else s + self.segment_time
            out.append(Segment(p, s, end))
        return out

    def complete_segments(self) -> list[Segment]:
        segs = self.segments()
        return segs[:-1] if self.alive() else segs  # the newest one is still being written

    def buffered_seconds(self) -> float:
        segs = self.segments()
        return segs[-1].end - segs[0].start if segs else 0.0

    def prune(self) -> None:
        cutoff = time.time() - self.buffer_seconds
        for seg in self.complete_segments():
            if seg.end < cutoff:
                seg.path.unlink(missing_ok=True)

    def capture(self, t0: float, t1: float, out_path: Path) -> tuple[Path, float]:
        """Stitch segments covering [t0, t1] into one file. Returns (path, wall time of its first frame)."""
        segs = [s for s in self.complete_segments() if s.end > t0 and s.start < t1]
        if not segs:
            raise RuntimeError("nothing recorded for that moment (buffer empty or moment too old)")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Segments of one continuous MPEG-TS stream can simply be concatenated byte for byte.
        with open(out_path, "wb") as out:
            for s in segs:
                with open(s.path, "rb") as f:
                    shutil.copyfileobj(f, out)
        return out_path, segs[0].start


def segment_loudness(path: Path) -> Optional[float]:
    """Loudness of a segment in dB (90th percentile of 1-second RMS), or None without audio."""
    import numpy as np

    from ..signals import audio_energy

    rms = audio_energy(path)
    if rms.size == 0 or float(rms.max()) <= 0:
        return None
    return float(np.percentile(20 * np.log10(rms + 1e-6), 90))
