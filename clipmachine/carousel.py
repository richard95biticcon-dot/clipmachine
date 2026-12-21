"""Carousels: one long video -> an Instagram carousel mixing screenshot slides and captioned clips.

    cover  - a strong frame + the hook headline + "SWIPE"
    quote  - a screenshot of the speaker + the key line, word for word
    clip   - a short captioned video (Instagram: 3-60 s per video slide)
    cta    - follow / save / full-episode credit

Instagram crops every slide to the first slide's shape, so everything is 4:5 (1080x1350).
Planning is one Claude call over the whole transcript; frames, images and clips render locally (free).
"""
from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont
from sqlmodel import select

from . import costs
from .config import settings
from .db import Carousel, CarouselSlide, Creator, Niche, Source, session, utcnow
from .transcript import Word, fmt_ts, load_words, parse_ts, slice_words, to_timed_text

log = logging.getLogger(__name__)

SLIDE_W, SLIDE_H = 1080, 1350
MAX_SLIDES = 10  # Instagram allows 20; engagement reportedly drops after ~8
MIN_CLIP, MAX_CLIP = 3.0, 60.0  # Instagram video-slide limits

# --- 1. Which videos are worth a carousel (free heuristic) ------------------------------

_LIST_TITLE = re.compile(
    r"\b(\d+|three|four|five|six|seven|eight|nine|ten)\s+(?:[\w'-]+\s+){0,2}(ways|rules|lessons|mistakes|things|tips|habits|steps|signs|books|"
    r"questions|secrets|truths|reasons|laws|principles|stages|keys|skills|ideas|strategies|myths)\b")
_TEACH_WORDS = ("how to", "lesson", "advice", "rules", "mistake", "secret", "explained", "framework", "strategy", "guide",
                "truth about", "why ", "what i learned", "habits", "mindset", "money", "business", "investing")


def carousel_signals(title: str, chapters: Optional[list] = None, duration: float = 0.0) -> tuple[int, list[str]]:
    """(score, reasons). 3+ means 'carousel-friendly': the video naturally breaks into a list or a story."""
    t = (title or "").lower()
    score, why = 0, []
    if _LIST_TITLE.search(t):
        score += 2
        why.append("list-style title")
    if any(k in t for k in _TEACH_WORDS):
        score += 1
        why.append("teaching / advice topic")
    if chapters and len(chapters) >= 4:
        score += 2
        why.append(f"{len(chapters)} chapters")
    if duration >= 15 * 60:
        score += 1
        why.append("long-form")
    if any(k in t for k in ("podcast", "interview", "episode", " ep ", "ep.", "| ")):
        score += 1
        why.append("interview / podcast")
    return score, why


# --- 2. Planning (one Claude call) ------------------------------------------------------------

SYSTEM_PROMPT = """You are a social editor who turns long videos into Instagram carousels that people save and share.
A carousel mixes SCREENSHOT slides (a frame of the speaker + their key line, word for word) and short CAPTIONED CLIPS.

Build a carousel with one clear angle (a list, a framework, a story arc or a debate):
- cover: the hook headline (max 10 words) that promises the payoff, and the timestamp of a strong, expressive frame
- 4-8 content slides in a logical order; slide 2 must already deliver on the cover's promise
- "quote" slides: the speaker's actual words (max 30 words, verbatim or trimmed, never invented) + a 2-6 word headline
- "clip" slides: 8-45 seconds, self-contained moments where tone/delivery matters (max 3 clips)
- cta: one short line (follow for more / save this) and credit to the speaker/show
- caption: 2-4 short lines that add context and ask a question; hashtags without '#'

Use timestamps exactly in the transcript's format. Skip sponsor reads, intros and moments that need visuals you can't see.
Score honestly (0-100) how well this video works as a carousel; if it doesn't have a clear list/story, score low and say why."""

CAROUSEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "description": "0-100: how well this video supports a carousel"},
        "reason": {"type": "string"},
        "angle": {"type": "string", "description": "the carousel's angle in a few words"},
        "cover_headline": {"type": "string"},
        "cover_time": {"type": "string"},
        "slides": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": ["quote", "clip"]},
                    "start": {"type": "string"},
                    "end": {"type": "string"},
                    "headline": {"type": "string"},
                    "text": {"type": "string"},
                },
                "required": ["type", "start", "end", "headline", "text"],
                "additionalProperties": False,
            },
        },
        "cta": {"type": "string"},
        "credit": {"type": "string", "description": "speaker / show name for the credit line"},
        "caption": {"type": "string"},
        "hashtags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["score", "reason", "angle", "cover_headline", "cover_time", "slides", "cta", "credit", "caption", "hashtags"],
    "additionalProperties": False,
}


def _user_prompt(src: Source, words: list[Word], niche: Optional[Niche], creator: Optional[Creator]) -> str:
    parts = [f"Niche: {niche.name if niche else 'general'}",
             f"Video: {src.title}" + (f" (creator: {creator.name if creator else src.channel})" if (creator or src.channel) else "")]
    if niche and niche.style_prompt:
        parts.append(f"What performs in this niche:\n{niche.style_prompt}")
    if creator and creator.campaign_rules:
        parts.append(f"Campaign rules:\n{creator.campaign_rules}")
    chapters = src.meta.get("chapters") or []
    if chapters:
        parts.append("Chapters:\n" + "\n".join(f"- {fmt_ts(c.get('start_time', 0))} {c.get('title', '')}" for c in chapters[:40]))
    parts.append("<transcript>\n" + to_timed_text(words) + "\n</transcript>")
    return "\n\n".join(parts)


def _snap_start(words: list[Word], t: float) -> float:
    after = [w.start for w in words if w.start >= t - 0.5]
    return max(0.0, (after[0] if after else t) - 0.1)


def _snap_end(words: list[Word], t: float) -> float:
    before = [w.end for w in words if w.end <= t + 0.5]
    return (before[-1] if before else t) + 0.25


def plan_carousel(carousel_id: int, call: Optional[Callable[[str, str], tuple[dict, dict]]] = None) -> int:
    """Transcript -> Claude plan -> slide rows. Returns the number of slides. Rendering happens next."""
    from .llm import structured_call
    from .pipeline import prepare_source, work_dir

    with session() as s:
        car = s.get(Carousel, carousel_id)
        src = s.get(Source, car.source_id)
        niche = s.get(Niche, src.niche_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
    _set(car, status="planning", error="")

    words = load_words(work_dir(src.id) / "words.json")
    if not words:
        prep = prepare_source(src, status_after=src.status)
        if prep.live:
            raise RuntimeError("This stream is still live: make the carousel from the recording after it ends.")
        words = prep.words
    if not words:
        raise RuntimeError("No transcript for this video.")

    costs.check_budget()
    call = call or (lambda system, user: structured_call(system, user, CAROUSEL_SCHEMA))
    usage: dict = {}
    try:
        plan, usage = call(SYSTEM_PROMPT, _user_prompt(src, words, niche, creator))
    except Exception as e:
        usage = getattr(e, "usage", {}) or usage
        raise
    finally:
        costs.record("carousel", src.id, usage or {})

    duration = words[-1].end if words else src.duration
    rows: list[CarouselSlide] = []

    def t(v: str, default: float) -> float:
        try:
            return min(max(0.0, parse_ts(v)), duration)
        except (ValueError, TypeError):
            return default

    rows.append(CarouselSlide(kind="cover", start=t(plan.get("cover_time", "0"), 0.0),
                              headline=plan.get("cover_headline", "").strip(), body=plan.get("angle", "").strip()))
    clips = 0
    for sl in plan.get("slides", [])[: MAX_SLIDES - 2]:
        start, end = t(sl.get("start"), 0.0), t(sl.get("end"), 0.0)
        kind = sl.get("type", "quote")
        if kind == "clip":
            start, end = _snap_start(words, start), _snap_end(words, end)
            if clips >= 3 or not (MIN_CLIP <= end - start <= MAX_CLIP):
                kind = "quote"  # too long / too many clips -> keep the moment as a quote slide
            else:
                clips += 1
        if kind == "quote":
            end = max(end, start)
        rows.append(CarouselSlide(kind=kind, start=start, end=end, headline=sl.get("headline", "").strip(),
                                  body=sl.get("text", "").strip()))
    credit = plan.get("credit", "").strip() or (creator.name if creator else src.channel)
    rows.append(CarouselSlide(kind="cta", start=rows[0].start, headline=plan.get("cta", "").strip() or "Follow for more",
                              body=f"Full episode: {credit}" if credit else ""))

    with session() as s:
        for old in s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id)).all():
            s.delete(old)
        for i, r in enumerate(rows, 1):
            r.carousel_id, r.position = car.id, i
            s.add(r)
        c = s.get(Carousel, car.id)
        c.title = plan.get("angle", "").strip() or src.title
        c.caption_text = plan.get("caption", "").strip()
        tags = [h.lstrip("#").strip() for h in plan.get("hashtags", []) if h.strip()]
        tags += [h.lstrip("#") for h in (niche.default_hashtags if niche else "").split() if h]
        c.hashtags = " ".join(dict.fromkeys(tags))
        c.score, c.reason = float(plan.get("score", 0)), plan.get("reason", "").strip()
        c.status = "rendering"
        s.add(c)
        s.commit()
    return len(rows)


def _set(car: Carousel, **fields) -> None:
    with session() as s:
        row = s.get(Carousel, car.id)
        for k, v in fields.items():
            setattr(row, k, v)
        s.add(row)
        s.commit()


# --- 3. Rendering ------------------------------------------------------------------------

_FONT_CANDIDATES = {
    True: ["C:/Windows/Fonts/arialbd.ttf", "C:/Windows/Fonts/seguisb.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
           "/Library/Fonts/Arial Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
           "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"],
    False: ["C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
            "/Library/Fonts/Arial.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/TTF/DejaVuSans.ttf"],
}
_font_cache: dict[tuple[bool, int], Any] = {}


def font(bold: bool, size: int):
    key = (bold, size)
    if key not in _font_cache:
        for path in _FONT_CANDIDATES[bold]:
            if Path(path).exists():
                _font_cache[key] = ImageFont.truetype(path, size)
                break
        else:
            _font_cache[key] = ImageFont.load_default(size)
    return _font_cache[key]


_UNDRAWABLE = re.compile("[\U00010000-\U0010FFFF\u2600-\u27BF\uFE0F\u200D]")


def clean(text: str) -> str:
    """System fonts can't draw emoji: drop them instead of printing empty boxes."""
    return re.sub(r"\s+", " ", _UNDRAWABLE.sub("", text or "")).strip()


def wrap(draw: ImageDraw.ImageDraw, text: str, fnt, max_w: int) -> list[str]:
    lines: list[str] = []
    for para in text.split("\n"):
        cur = ""
        for word in para.split():
            trial = f"{cur} {word}".strip()
            if draw.textlength(trial, font=fnt) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = word
        if cur:
            lines.append(cur)
    return lines


def fit(draw, text: str, bold: bool, max_w: int, max_h: int, start: int, minimum: int = 28, spacing: float = 1.18):
    """Largest font size (<= start) at which the wrapped text fits the box. Returns (font, lines, line_height)."""
    size = start
    while True:
        fnt = font(bold, size)
        lines = wrap(draw, text, fnt, max_w)
        line_h = int(size * spacing)
        if len(lines) * line_h <= max_h or size <= minimum:
            return fnt, lines, line_h
        size -= 4


def cover_crop(img: Image.Image, w: int, h: int, focus_y: float = 0.35) -> Image.Image:
    scale = max(w / img.width, h / img.height)
    im = img.resize((max(w, int(img.width * scale + 0.5)), max(h, int(img.height * scale + 0.5))), Image.LANCZOS)
    x = (im.width - w) // 2
    y = int((im.height - h) * focus_y)
    return im.crop((x, y, x + w, y + h))


def _hex(color: str) -> tuple[int, int, int]:
    c = (color or "#FFD400").lstrip("#")
    try:
        return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (255, 212, 0)


def _gradient(w: int, h: int, top_alpha: int, bottom_alpha: int) -> Image.Image:
    g = Image.new("L", (1, h))
    for y in range(h):
        g.putpixel((0, y), int(top_alpha + (bottom_alpha - top_alpha) * y / max(1, h - 1)))
    return g.resize((w, h))


def _pill(draw, xy: tuple[int, int], text: str, fnt, fill, color, pad=(18, 8), anchor_right=False) -> None:
    tw = int(draw.textlength(text, font=fnt))
    x, y = xy
    if anchor_right:
        x -= tw + pad[0] * 2
    h = fnt.size + pad[1] * 2
    draw.rounded_rectangle((x, y, x + tw + pad[0] * 2, y + h), radius=h // 2, fill=fill)
    draw.text((x + pad[0], y + pad[1] - 2), text, font=fnt, fill=color)


def compose_slide(kind: str, frame: Optional[Path], headline: str, body: str, index: int, total: int,
                  handle: str, credit: str, accent: str, out: Path) -> Path:
    W, H = SLIDE_W, SLIDE_H  # noqa: N806
    acc = _hex(accent)
    white, grey, dark = (255, 255, 255), (170, 172, 180), (14, 14, 17)
    base = Image.open(frame).convert("RGB") if frame and Path(frame).exists() else Image.new("RGB", (W, H), (40, 40, 48))
    headline, body, handle, credit = clean(headline), clean(body), clean(handle), clean(credit)
    m = 72  # side margin

    if kind == "cover":
        img = cover_crop(base, W, H)
        shade = Image.new("RGB", (W, H), (0, 0, 0))
        img = Image.composite(shade, img, _gradient(W, H, 30, 235))
        draw = ImageDraw.Draw(img)
        fnt, lines, lh = fit(draw, headline.upper(), True, W - 2 * m, int(H * 0.36), 104, 48, 1.08)
        y = H - 210 - len(lines) * lh
        draw.rectangle((m, y - 26, m + 120, y - 16), fill=acc)
        for line in lines:
            draw.text((m, y), line, font=fnt, fill=white, stroke_width=3, stroke_fill=(0, 0, 0))
            y += lh
        if body:
            draw.text((m, H - 190), body[:70], font=font(False, 34), fill=acc, stroke_width=2, stroke_fill=(0, 0, 0))
        _pill(draw, (W - m, H - 118), "SWIPE  >", font(True, 32), acc, dark, anchor_right=True)
        if credit:
            draw.text((m, H - 104), f"via {credit}"[:60], font=font(False, 28), fill=grey)
    elif kind == "cta":
        img = cover_crop(base, W, H).filter(ImageFilter.GaussianBlur(28))
        img = Image.blend(img, Image.new("RGB", (W, H), dark), 0.72)
        draw = ImageDraw.Draw(img)
        fnt, lines, lh = fit(draw, headline, True, W - 2 * m, int(H * 0.34), 84, 40, 1.12)
        y = int(H * 0.36) - len(lines) * lh // 2
        for line in lines:
            draw.text(((W - draw.textlength(line, font=fnt)) // 2, y), line, font=fnt, fill=white)
            y += lh
        draw.rectangle((W // 2 - 60, y + 28, W // 2 + 60, y + 36), fill=acc)
        if handle:
            hf = font(True, 56)
            draw.text(((W - draw.textlength(handle, font=hf)) // 2, y + 80), handle, font=hf, fill=acc)
        sub = body or ""
        if sub:
            sf, slines, slh = fit(draw, sub, False, W - 2 * m, 160, 36, 26)
            yy = y + 190
            for line in slines:
                draw.text(((W - draw.textlength(line, font=sf)) // 2, yy), line, font=sf, fill=grey)
                yy += slh
        hint = "Save this post for later"
        draw.text(((W - draw.textlength(hint, font=font(False, 30))) // 2, H - 150), hint, font=font(False, 30), fill=grey)
    else:  # quote (also used as the still for a clip slide's poster)
        img = Image.new("RGB", (W, H), dark)
        top_h = int(H * 0.56)
        img.paste(cover_crop(base, W, top_h), (0, 0))
        fade = Image.new("RGB", (W, 220), dark)
        img.paste(fade, (0, top_h - 220), _gradient(W, 220, 0, 255))
        draw = ImageDraw.Draw(img)
        y = top_h - 40
        if headline:
            hf, hlines, hlh = fit(draw, headline.upper(), True, W - 2 * m, 130, 52, 34, 1.1)
            for line in hlines:
                draw.text((m, y), line, font=hf, fill=acc)
                y += hlh
            y += 18
        quote_box_h = H - y - 150
        qf, qlines, qlh = fit(draw, f"\u201c{body}\u201d" if body else "", False, W - 2 * m, quote_box_h, 50, 28, 1.28)
        for line in qlines:
            draw.text((m, y), line, font=qf, fill=white)
            y += qlh
        if credit:
            draw.text((m, H - 120), f"- {credit}"[:60], font=font(True, 30), fill=grey)

    draw = ImageDraw.Draw(img)
    if kind != "cover" and total > 1:
        _pill(draw, (W - m, 56), f"{index}/{total}", font(True, 28), (0, 0, 0), white, anchor_right=True)
    if handle and kind != "cta":
        draw.text((m, 62), handle, font=font(True, 30), fill=white, stroke_width=3, stroke_fill=(0, 0, 0))
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(out, "JPEG", quality=92)
    return out


def _frame(src: Source, t: float, cache_dir: Path) -> Path:
    """A still frame at time t (downloads ~2 s around it for online videos)."""
    from .ingest import download_section
    from .pipeline import is_local, local_path

    cache_dir.mkdir(parents=True, exist_ok=True)
    out = cache_dir / f"frame_{int(t * 10)}.jpg"
    if out.exists():
        return out
    if is_local(src.url):
        inp, at = local_path(src.url), t
    else:
        inp, at = download_section(src.url, max(0.0, t - 0.5), t + 1.5, cache_dir / f"frame_{int(t * 10)}_src.mp4"), 0.5
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(inp), "-frames:v", "1", "-q:v", "2", str(out)],
                   check=True)
    return out


def render_carousel(carousel_id: int, force: bool = False) -> int:
    """Render every slide that isn't rendered yet (or all with force). Returns the number rendered."""
    from .ingest import download_section
    from .pipeline import is_local, local_path, work_dir
    from .render import RenderSpec, render

    with session() as s:
        car = s.get(Carousel, carousel_id)
        src = s.get(Source, car.source_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
        slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id)
                        .order_by(CarouselSlide.position)).all()
    _set(car, status="rendering", error="")
    words = load_words(work_dir(src.id) / "words.json")
    out_dir = settings.renders_dir / "carousels" / f"c{car.id}"
    cache = work_dir(src.id) / "frames"
    credit = (creator.name if creator else src.channel) or ""
    total, done, failed = len(slides), 0, 0
    for idx, sl in enumerate(slides, 1):
        if not force and sl.status == "rendered" and Path(sl.render_path).exists():
            continue
        try:
            if sl.kind == "clip":
                pad = 1.0
                if is_local(src.url):
                    inp, offset = local_path(src.url), 0.0
                else:
                    offset = max(0.0, sl.start - pad)
                    inp = download_section(src.url, offset, sl.end + pad, cache / f"clip_{sl.id}.mp4")
                seg = [Word(w.start - offset, w.end - offset, w.text) for w in slice_words(words, sl.start, sl.end)]
                path = render(RenderSpec(input_path=inp, output_path=out_dir / f"slide_{sl.id}.mp4",
                                         start=sl.start - offset, end=sl.end - offset, words=seg, hook=clean(sl.headline),
                                         layout=creator.default_layout if creator else "auto", size=(SLIDE_W, SLIDE_H),
                                         facecam_rect=creator.facecam_rect if creator else ""))
            else:
                frame = _frame(src, sl.start, cache)
                path = compose_slide(sl.kind, frame, sl.headline, sl.body, idx, total, car.handle, credit, car.accent,
                                     out_dir / f"slide_{sl.id}.jpg")
            with session() as s:  # edited while we were rendering? leave it pending for the next pass
                row = s.get(CarouselSlide, sl.id)
                changed = row is None or (row.kind, row.start, row.end, row.headline, row.body) != (
                    sl.kind, sl.start, sl.end, sl.headline, sl.body)
            if changed:
                continue
            _set_slide(sl.id, status="rendered", render_path=str(path), error="")
            done += 1
        except Exception as e:
            log.exception("carousel slide %s failed", sl.id)
            _set_slide(sl.id, status="failed", error=str(e)[-500:])
            failed += 1
    _set(car, status="ready" if not failed else ("partial" if done or total > failed else "failed"),
         error=f"{failed} slide(s) failed: see the slide for details" if failed else "")
    return done


def _set_slide(slide_id: int, **fields) -> None:
    with session() as s:
        row = s.get(CarouselSlide, slide_id)
        for k, v in fields.items():
            setattr(row, k, v)
        s.add(row)
        s.commit()


def plan_and_render(carousel_id: int, call=None) -> str:
    n = plan_carousel(carousel_id, call=call)
    done = render_carousel(carousel_id, force=True)
    return f"{n} slides planned, {done} rendered"


# --- 4. Export ---------------------------------------------------------------------------------


def export_carousel(carousel_id: int) -> Path:
    """Numbered files in posting order + caption.txt, zipped. Post them in this order on Instagram."""
    from .db import RIGHTS

    with session() as s:
        car = s.get(Carousel, carousel_id)
        src = s.get(Source, car.source_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
        slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id)
                        .order_by(CarouselSlide.position)).all()
    from .pipeline import source_rights

    rights = source_rights(src, creator)
    if rights not in RIGHTS:
        raise PermissionError(f"No clipping rights recorded for this creator ({rights}). Mark them campaign/permission/own first.")
    missing = [s.position for s in slides if s.status != "rendered" or not Path(s.render_path).exists()]
    if missing:
        raise RuntimeError(f"Slides {missing} aren't rendered yet")
    folder = settings.exports_dir / "carousels" / f"carousel_{car.id}"
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    for i, sl in enumerate(slides, 1):
        ext = Path(sl.render_path).suffix
        shutil.copyfile(sl.render_path, folder / f"{i:02d}_{sl.kind}{ext}")
    credit = (creator.name if creator else src.channel) or ""
    if rights == "cc_by":
        credit = f"{credit or 'original video'} · {src.url} (CC BY)"
    from .rules import add_required_tags, parse

    body, tag_list = add_required_tags(parse(creator.campaign_rules if creator else ""),
                                       "\n\n".join(x for x in (car.caption_text, f"Credit: {credit}" if credit else "") if x),
                                       [t.lstrip("#") for t in car.hashtags.split() if t])
    tags = " ".join(f"#{t}" for t in tag_list)
    caption = "\n\n".join(x for x in (body, tags) if x)
    (folder / "caption.txt").write_text(caption + "\n", encoding="utf-8")
    zip_path = Path(shutil.make_archive(str(folder), "zip", folder))
    _set(car, export_path=str(zip_path), exported_at=utcnow())
    return zip_path


__all__ = ["carousel_signals", "compose_slide", "export_carousel", "plan_and_render", "plan_carousel",
           "render_carousel"]
