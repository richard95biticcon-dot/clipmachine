"""Vertical 9:16 rendering with ffmpeg + libass.

Layouts
  blur  - full frame centred over a blurred, zoomed copy (safe default for any source)
  crop  - fill the frame, horizontal focus point `crop_x` (0 = left, 1 = right)
  stack - streamer layout: facecam on top, gameplay below (needs a facecam rect)

Captions are word-by-word "karaoke" (active word highlighted), the hook sits on top.
"""
from __future__ import annotations

import logging
import re
import subprocess
from dataclasses import dataclass
from typing import Optional
from pathlib import Path

from .config import settings
from .transcript import Word

log = logging.getLogger(__name__)

W, H = 1080, 1920  # default output: 9:16 Shorts / Reels / TikTok
STACK_TOP_RATIO = 0.4  # facecam band height in the stack layout, as a share of the height


@dataclass
class RenderSpec:
    input_path: Path
    output_path: Path
    start: float  # seconds into input_path
    end: float
    words: list[Word]  # timestamps on the input_path timeline
    hook: str = ""
    layout: str = "auto"  # auto = find the speaker's face (facecrop.py), else blur
    crop_x: float = 0.5
    facecam_rect: str = ""  # "x,y,w,h" fractions of the source frame
    size: tuple[int, int] = (W, H)  # (1080, 1350) for 4:5 carousel slides
    captions: bool = True
    tighten: bool = False  # cut pauses between sentences (jump cuts); needs word timings
    zoom: bool = False  # punch-in: alternate ~10% closer framing at each sentence / cut
    caption_style: str = "karaoke"  # see CAPTION_STYLES
    emphasis: tuple = ()  # key words for the "keywords" / "pop" styles
    watermark: str = ""  # e.g. your @handle, small in a corner
    font: str = ""
    highlight_bgr: str = "00E5FF"  # ASS colours are BGR: this is a warm yellow
    caption_lines: Optional[list] = None  # [(start, end, text)]: translated subtitles (input timeline); [] = none
    note: str = ""  # filled by render(): why the auto layout chose what it chose


# --- ASS subtitles -------------------------------------------------------------


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _esc(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


def group_words(words: list[Word], max_words: int = 3, max_chars: int = 18, max_gap: float = 0.6) -> list[list[Word]]:
    groups: list[list[Word]] = []
    cur: list[Word] = []
    for w in words:
        if cur:
            chars = sum(len(x.text) + 1 for x in cur) + len(w.text)
            gap = w.start - cur[-1].end
            if len(cur) >= max_words or chars > max_chars or gap > max_gap or cur[-1].text[-1:] in ".?!,":
                groups.append(cur)
                cur = []
        cur.append(w)
    if cur:
        groups.append(cur)
    return groups


CAPTION_STYLES = {
    "karaoke": "Karaoke: 3 words, the spoken word lights up",
    "pop": "Pop: one big word at a time, pops in",
    "keywords": "Keywords: key words in color and bigger",
    "clean": "Clean: calm lines, no effects",
}
EMPHASIS_BGR = "7FFF00"  # ASS is BGR: a bright green for key words
_NUMBERISH = re.compile(r"^[$€£]?\d[\d,.]*[%kKmMbB]?$|^\$")


def _is_emphasis(word: str, emphasis: set[str]) -> bool:
    w = re.sub(r"[^\w$%']", "", word).lower()
    return bool(w) and (w in emphasis or bool(_NUMBERISH.match(w)))


def build_ass(words: list[Word], duration: float, hook: str, layout: str, font: str, highlight_bgr: str,
              size: tuple[int, int] = (W, H), style: str = "karaoke", emphasis: tuple[str, ...] = (),
              watermark: str = "") -> str:
    w, h = size
    # Vertical placement: under the video for blur, at the seam for stack, lower third for crop.
    stack_top = int(h * STACK_TOP_RATIO)
    cap_margin = {"blur": int(h * 0.27), "stack": h - stack_top - 110, "crop": int(h * 0.22)}.get(layout, int(h * 0.27))
    hook_size = 60 if layout == "stack" else 72
    hook_margin = int(h * 0.078)
    cap_size = {"pop": 104, "clean": 66}.get(style, 84)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{font},{cap_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,-1,0,0,0,100,100,0,0,1,{5 if style == "clean" else 7},3,2,60,60,{cap_margin},1
Style: Hook,{font},{hook_size},&H00101010,&H00101010,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,16,0,8,90,90,{hook_margin},1
Style: Mark,{font},38,&H66FFFFFF,&H66FFFFFF,&H99000000,&H00000000,-1,0,0,0,100,100,0,0,1,2,0,7,40,40,{int(h * 0.025)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    emph = {e.lower().strip() for e in emphasis if e.strip()}
    lines: list[str] = []
    if hook.strip():
        lines.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(duration)},Hook,,0,0,0,,{_esc(hook.strip())}")
    if watermark.strip():
        lines.append(f"Dialogue: 2,{_ass_time(0)},{_ass_time(duration)},Mark,,0,0,0,,{_esc(watermark.strip())}")

    def key(word: str, text: str, scale: int = 115) -> str:
        return f"{{\\c&H00{EMPHASIS_BGR}&\\fscx{scale}\\fscy{scale}}}{text}{{\\r}}" if _is_emphasis(word, emph) else text

    if style == "pop":
        for i, wd in enumerate(words):
            t1 = words[i + 1].start if i + 1 < len(words) and words[i + 1].start - wd.end < 0.6 else wd.end + 0.15
            if t1 <= wd.start:
                continue
            text = _esc(wd.text.upper())
            text = key(wd.text, text, 100) if _is_emphasis(wd.text, emph) else text
            lines.append(f"Dialogue: 0,{_ass_time(wd.start)},{_ass_time(t1)},Cap,,0,0,0,,"
                         f"{{\\fscx70\\fscy70\\t(0,90,\\fscx100\\fscy100)}}{text}")
        return header + "\n".join(lines) + "\n"

    groups = group_words(words, max_words=5, max_chars=30) if style == "clean" else group_words(words)
    for group in groups:
        g_end = group[-1].end
        if style in ("clean", "keywords"):  # whole line at once, no word-by-word highlight
            text = " ".join(key(x.text, _esc(x.text if style == "clean" else x.text.upper())) for x in group)
            lines.append(f"Dialogue: 0,{_ass_time(group[0].start)},{_ass_time(g_end)},Cap,,0,0,0,,{text}")
            continue
        for i, wd in enumerate(group):
            t0 = wd.start
            t1 = group[i + 1].start if i + 1 < len(group) else g_end
            if t1 <= t0:
                continue
            parts = []
            for j, x in enumerate(group):
                word = _esc(x.text.upper())
                if j == i:
                    parts.append(f"{{\\c&H00{highlight_bgr}&\\fscx112\\fscy112}}{word}{{\\r}}")
                else:
                    parts.append(word)
            lines.append(f"Dialogue: 0,{_ass_time(t0)},{_ass_time(t1)},Cap,,0,0,0,,{' '.join(parts)}")
    return header + "\n".join(lines) + "\n"


def zoom_filter(boundaries: list[float], duration: float, size: tuple[int, int], amount: float = 0.1,
                src: str = "[v0]", out: str = "[vz]") -> str:
    """Punch-in: alternate between normal and ~10% closer framing at each sentence / cut."""
    w, h = size
    edges = [0.0] + [b for b in boundaries if 0.3 < b < duration - 0.3] + [duration]
    terms = [f"between(t,{a:.3f},{b:.3f})" for i, (a, b) in enumerate(zip(edges, edges[1:])) if i % 2 == 1][:60]
    if not terms:
        return f"{src}null{out}"
    z = f"(1+{amount}*({'+'.join(terms)}))"
    return (f"{src}scale=w='trunc(iw*{z}/2)*2':h='trunc(ih*{z}/2)*2':eval=frame,"
            f"crop={w}:{h}:(iw-{w})/2:(ih-{h})*0.4,setsar=1{out}")


def sentence_breaks(words: list[Word], min_len: float = 1.8) -> list[float]:
    """Times between sentences (punctuation or a pause), at least min_len seconds apart."""
    out, last = [], 0.0
    for a, b in zip(words, words[1:]):
        if (a.text[-1:] in ".?!" or b.start - a.end > 0.45) and b.start - last >= min_len:
            t = (a.end + b.start) / 2
            out.append(t)
            last = t
    return out


# --- ffmpeg filter graphs ------------------------------------------------------


def _parse_rect(rect: str) -> tuple[float, float, float, float] | None:
    try:
        x, y, w, h = (float(v) for v in rect.split(","))
    except ValueError:
        return None
    if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1):
        return None
    return x, y, w, h


def video_filter(layout: str, crop_x: float = 0.5, facecam_rect: str = "", size: tuple[int, int] = (W, H),
                 src: str = "[0:v]") -> str:
    W, H = size  # noqa: N806 - local frame size
    stack_top = int(H * STACK_TOP_RATIO)
    crop_x = min(1.0, max(0.0, crop_x))
    if layout == "crop":
        return (
            f"{src}scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H}:(iw-ow)*{crop_x:.3f}:(ih-oh)/2,setsar=1[v0]"
        )
    if layout == "stack":
        rect = _parse_rect(facecam_rect)
        if rect:
            fx, fy, fw, fh = rect
            bot_h = H - stack_top
            return (
                f"{src}split=2[a][b];"
                f"[a]crop=iw*{fw}:ih*{fh}:iw*{fx}:ih*{fy},"
                f"scale={W}:{stack_top}:force_original_aspect_ratio=increase,crop={W}:{stack_top}[top];"
                f"[b]scale=-2:{bot_h},crop={W}:{bot_h}:(iw-{W})/2:0[bot];"
                "[top][bot]vstack=inputs=2,setsar=1[v0]"
            )
        log.warning("stack layout without a valid facecam rect, falling back to blur")
    # blur (default)
    return (
        f"{src}split=2[a][b];"
        f"[a]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},boxblur=28:2,eq=brightness=-0.10[bg];"
        f"[b]scale={W}:{H}:force_original_aspect_ratio=decrease[fg];"
        f"[bg][fg]overlay=(W-w)/2:(H-h)/2-{int(H * 0.057)},setsar=1[v0]"
    )


def speech_segments(words: list[Word], duration: float, max_gap: float = 0.35, pad: float = 0.08) -> list[tuple[float, float]]:
    """Kept ranges for 'tighten pauses': speech with pauses longer than max_gap cut out (clip-relative times)."""
    spans: list[list[float]] = []
    for w in sorted(words, key=lambda w: w.start):
        a, b = max(0.0, w.start - pad), min(duration, w.end + pad)
        if spans and a - spans[-1][1] <= max_gap:
            spans[-1][1] = max(spans[-1][1], b)
        else:
            spans.append([a, b])
    if spans:
        spans[0][0] = 0.0 if spans[0][0] < 0.6 else spans[0][0]  # keep a natural start
        spans[-1][1] = duration if duration - spans[-1][1] < 0.8 else min(duration, spans[-1][1] + 0.3)  # let the last word land
    return [(a, b) for a, b in spans if b - a > 0.05]


def remap_words(words: list[Word], segments: list[tuple[float, float]]) -> list[Word]:
    out, removed, prev_end = [], 0.0, 0.0
    for a, b in segments:
        removed += a - prev_end
        for w in words:
            if a - 1e-6 <= w.start < b:
                out.append(Word(w.start - removed, min(w.end, b) - removed, w.text))
        prev_end = b
    return out


def line_words(lines: list) -> list[Word]:
    """Spread each subtitle line's words over its time (longer words get more time) so every caption style works."""
    out = []
    for a, b, text in lines:
        toks = str(text).split()
        if not toks or b <= a:
            continue
        total = sum(len(t) + 1 for t in toks)
        t = a
        for tok in toks:
            d = (b - a) * (len(tok) + 1) / total
            out.append(Word(t, t + d, tok))
            t += d
    return out


def render(spec: RenderSpec) -> Path:
    duration = spec.end - spec.start
    if duration <= 0:
        raise ValueError("clip end must be after start")
    if spec.layout == "auto":
        from .facecrop import resolve

        spec.layout, spec.crop_x, spec.note = resolve("auto", spec.input_path, spec.start, spec.end, spec.size, spec.crop_x)
    spec.output_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path = spec.output_path.with_suffix(".ass")
    rel_words = [
        Word(max(0.0, w.start - spec.start), min(duration, w.end - spec.start), w.text)
        for w in spec.words
        if w.end > spec.start and w.start < spec.end
    ]
    segments: list[tuple[float, float]] = []
    if spec.tighten and rel_words and has_audio(spec.input_path):
        segments = speech_segments(rel_words, duration)
        cut = duration - sum(b - a for a, b in segments)
        if cut < 0.4 or not segments:
            segments = []  # not worth it
        else:
            rel_words = remap_words(rel_words, segments)
            spec.note = (spec.note + "; " if spec.note else "") + f"tightened: cut {cut:.1f}s of pauses"
    out_duration = sum(b - a for a, b in segments) if segments else duration
    caption_words = rel_words
    if spec.caption_lines is not None:  # translated subtitles (never the original words); cuts follow the speech
        caption_words = [Word(max(0.0, w.start - spec.start), min(duration, w.end - spec.start), w.text)
                         for w in line_words(spec.caption_lines) if w.end > spec.start and w.start < spec.end]
        if segments:
            caption_words = remap_words(caption_words, segments)
    ass = build_ass(
        caption_words if spec.captions else [],
        out_duration,
        spec.hook,
        spec.layout,
        spec.font or settings.caption_font,
        spec.highlight_bgr,
        spec.size,
        style=spec.caption_style,
        emphasis=tuple(spec.emphasis),
        watermark=spec.watermark,
    )
    zoom = ""
    if spec.zoom and spec.layout != "stack":
        if segments:  # jump cuts: zoom changes exactly at each cut
            cuts, acc = [], 0.0
            for a, b in segments[:-1]:
                acc += b - a
                cuts.append(acc)
        else:
            cuts = sentence_breaks(rel_words)
        zoom = ";" + zoom_filter(cuts, out_duration, spec.size)
        if zoom == ";[v0]null[vz]":
            zoom = ""
    ass_path.write_text(ass, encoding="utf-8")

    loudnorm = "loudnorm=I=-14:TP=-1.5:LRA=11"
    if segments:
        parts = "".join(
            f"[0:v]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[v{i}];"
            f"[0:a]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS[a{i}];"
            for i, (a, b) in enumerate(segments))
        joined = "".join(f"[v{i}][a{i}]" for i in range(len(segments)))
        graph = (parts + f"{joined}concat=n={len(segments)}:v=1:a=1[vc][ac];"
                 + video_filter(spec.layout, spec.crop_x, spec.facecam_rect, spec.size, src="[vc]")
                 + zoom + f";{'[vz]' if zoom else '[v0]'}ass={ass_path.name}[v];[ac]{loudnorm}[aout]")
        maps = ["-map", "[v]", "-map", "[aout]"]
        audio_filter: list[str] = []
    else:
        graph = (video_filter(spec.layout, spec.crop_x, spec.facecam_rect, spec.size) + zoom
                 + f";{'[vz]' if zoom else '[v0]'}ass={ass_path.name}[v]")
        maps = ["-map", "[v]", "-map", "0:a?"]
        audio_filter = ["-af", loudnorm]
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{spec.start:.3f}", "-t", f"{duration:.3f}", "-i", str(spec.input_path.resolve()),
        "-filter_complex", graph,
        *maps,
        "-r", "30", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
        *audio_filter,
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
        "-movflags", "+faststart",
        str(spec.output_path.resolve()),
    ]
    # Run from the .ass directory so the subtitle path needs no filter escaping.
    proc = subprocess.run(cmd, cwd=ass_path.parent, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr.strip()[-1500:]}")
    thumbnail(spec.output_path, spec.output_path.with_suffix(".jpg"), at=min(1.5, out_duration / 2))
    return spec.output_path


def has_audio(path: Path) -> bool:
    try:
        return any(st.get("codec_type") == "audio" for st in probe(path).get("streams", []))
    except Exception:
        return False


def thumbnail(video: Path, out: Path, at: float = 1.0) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(video), "-frames:v", "1", "-q:v", "3", str(out)],
        check=True,
    )
    return out


def probe(path: Path) -> dict:
    import json

    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return json.loads(out)
