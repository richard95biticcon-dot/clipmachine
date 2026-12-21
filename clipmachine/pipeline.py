"""The three heavy steps: analyze a source, render a clip, publish a post."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
import re
from datetime import timedelta
from pathlib import Path
from typing import Optional

from sqlmodel import func, select

from . import costs, highlights
from . import rules as campaign_rules
from .config import settings
from .db import RIGHTS, Account, Clip, Creator, Niche, Post, Source, enqueue, session, utcnow
from .ingest import download_audio, download_section, fetch_info, platform_transcript
from .render import RenderSpec, probe, render
from .signals import Peak, audio_energy, energy_peaks, heatmap_peaks
from .transcript import Word, load_words, save_words, whisper_transcribe

log = logging.getLogger(__name__)
LIVE_RECHECK = timedelta(minutes=20)
LIVE_PRIORITY = 10


def is_channel_link(src: Source) -> bool:
    """twitch.tv/<name> or kick.com/<name>: a channel, not a recording we can analyze."""
    if src.platform not in ("twitch", "kick") or is_local(src.url):
        return False
    return not re.search(r"/(videos?|clip|clips)/|clips\.twitch\.tv", src.url)


def is_local(url: str) -> bool:
    """A file on this machine: file:// URLs, /unix/paths, C:\\windows\\paths and \\\\server\\shares."""
    url = clean_input(url)
    return url.startswith(("file://", "/", "\\\\")) or bool(re.match(r"^[A-Za-z]:[\\/]", url))


def clean_input(url: str) -> str:
    """Trim whitespace and the quotes Windows' 'Copy as path' adds."""
    return (url or "").strip().strip('"').strip("'").strip()


def local_path(url: str) -> Path:
    url = clean_input(url)
    if url.startswith("file://"):
        from urllib.parse import unquote, urlparse
        from urllib.request import url2pathname

        p = urlparse(url)
        path = url2pathname(unquote(p.path)) if os.name == "nt" else unquote(p.path)
        if os.name == "nt" and p.netloc:  # file://server/share/...
            path = f"\\\\{p.netloc}{path}"
        return Path(path)
    return Path(url)


def work_dir(source_id: int) -> Path:
    d = settings.work_dir / f"source_{source_id}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save(obj) -> None:
    with session() as s:
        s.add(obj)
        s.commit()


def rendered_seconds(clip: Clip) -> float:
    """Length of the finished video (jump cuts make it shorter than end - start)."""
    try:
        return float(probe(Path(clip.render_path))["format"]["duration"])
    except Exception:  # noqa: BLE001 - not rendered / unreadable: fall back to the planned length
        return clip.duration


def credit_line(src: Source, creator: Optional[Creator], rights: str) -> str:
    name = creator.name if creator else src.channel
    if rights == "cc_by":  # the license requires credit: name, source and license
        return f"🎥 {name or 'Original video'} · {src.url} (CC BY)"
    return f"🎥 {name}" if name else ""


def source_rights(src: Source, creator: Optional[Creator]) -> str:
    """The creator's rights, else this video's own (e.g. Creative Commons). A blocked creator is never clipped."""
    if creator and (creator.rights == "blocked" or creator.rights in RIGHTS):
        return creator.rights
    per_video = src.meta.get("rights", "unverified")
    if per_video in RIGHTS:
        return per_video
    return creator.rights if creator else per_video


# --- 1. Analyze -----------------------------------------------------------------


@dataclass
class Prepared:
    words: list[Word]
    heatmap: list[dict]
    peaks: list
    live: bool = False


def prepare_source(src: Source, status_after: str = "analyzing") -> Prepared:
    """Metadata + word-timed transcript for a source. Free: platform captions, else local speech-to-text.
    Saves words.json, so a second use (clips, then a carousel) costs nothing and takes no time."""
    wd = work_dir(src.id)
    words_path = wd / "words.json"
    words: list[Word] = load_words(words_path)
    meta = src.meta
    heatmap: list[dict] = meta.get("heatmap", [])
    peaks = []

    if is_local(src.url):
        path = local_path(src.url)
        src.duration = float(probe(path)["format"]["duration"])
        src.title = src.title or path.stem
        if not words:
            words = whisper_transcribe(path, settings.whisper_model, settings.whisper_device)
        peaks += energy_peaks(audio_energy(path))
    else:
        info = fetch_info(src.url)
        if info.is_live:
            return Prepared([], [], [], live=True)
        heatmap = info.heatmap
        src.title = src.title or info.title
        src.channel = src.channel or info.channel
        src.thumbnail = src.thumbnail or info.thumbnail
        src.duration = info.duration or src.duration
        src.platform = info.platform if src.platform in ("", "other") else src.platform
        meta.update(heatmap=heatmap, chapters=info.chapters, **{k: v for k, v in info.raw.items() if v is not None})
        src.meta_json = json.dumps(meta)
        _save(src)
        if not words:
            words = platform_transcript(info)
        if not words:
            # No usable captions (none, translated only, or YouTube rate-limited them): transcribe locally.
            minutes = max(1, int(src.duration / 60 / 4))
            src.status = "transcribing"
            src.error = (f"No captions from {src.platform}: transcribing the audio on this computer "
                         f"(about {minutes}-{minutes * 2} min for this video; free, no AI cost).")
            _save(src)
            try:
                audio = download_audio(src.url, wd)
            except Exception:
                src.status, src.error = status_after, ""
                _save(src)
                raise
            loud = energy_peaks(audio_energy(audio), top=max(10, int(src.duration / 600)))
            fast_after = float(os.environ.get("CM_FAST_MODE_MINUTES", "75") or 0) * 60
            if fast_after and src.duration > fast_after:
                hints = loud + heatmap_peaks(heatmap) + _community_clip_peaks(src.id)
                regions = hot_regions(hints, src.duration)
                covered = sum(b - a for a, b in regions)
                src.error = (f"Long video: transcribing only the {len(regions)} hottest parts "
                             f"({int(covered / 60)} of {int(src.duration / 60)} min: loud moments, most-replayed, viewer clips). "
                             "Set CM_FAST_MODE_MINUTES=0 in Settings to always transcribe everything.")
                _save(src)
                try:
                    words = transcribe_regions(audio, regions, wd)
                except Exception:
                    src.status, src.error = status_after, ""
                    _save(src)
                    raise
                meta = src.meta
                meta["fast_mode"] = [[round(a, 1), round(b, 1)] for a, b in regions]
                src.meta_json = json.dumps(meta)
            else:
                try:
                    words = whisper_transcribe(audio, settings.whisper_model, settings.whisper_device)
                except Exception:
                    src.status, src.error = status_after, ""
                    _save(src)
                    raise
            peaks += loud
            src.status, src.error = status_after, ""
            _save(src)
        peaks += heatmap_peaks(heatmap)
    save_words(words, words_path)
    return Prepared(words, heatmap, peaks)


def _community_clip_peaks(source_id: int) -> list[Peak]:
    with session() as s:
        clips = s.exec(select(Clip).where(Clip.source_id == source_id, Clip.origin == "community_clip")).all()
    return [Peak(c.start, c.end, 1.0, "viewer clip") for c in clips]


def hot_regions(hints: list[Peak], duration: float, budget: float = 40 * 60, before: float = 90.0,
                after: float = 45.0) -> list[tuple[float, float]]:
    """Strongest hints first, padded (the setup comes before the reaction), merged, until ~40 min are covered."""
    regions: list[list[float]] = []
    for p in sorted(hints, key=lambda p: p.strength, reverse=True):
        if sum(b - a for a, b in regions) >= budget:
            break
        regions.append([max(0.0, p.start - before), min(duration or p.end + after, p.end + after)])
        regions.sort()
        merged: list[list[float]] = []
        for r in regions:
            if merged and r[0] <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], r[1])
            else:
                merged.append(r)
        regions = merged
    if not regions:  # nothing stood out: take evenly spread samples rather than nothing
        step = max(1.0, duration / 8)
        regions = [[t, min(duration, t + 300)] for t in [i * step for i in range(8)]]
    return [(a, b) for a, b in regions]


def transcribe_regions(audio: Path, regions: list[tuple[float, float]], wd: Path) -> list[Word]:
    """Speech-to-text only inside the given time ranges; word times stay on the full video's timeline."""
    import subprocess

    words: list[Word] = []
    for i, (a, b) in enumerate(regions):
        seg = wd / f"region_{i}.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.2f}", "-t", f"{b - a:.2f}", "-i", str(audio),
                        "-ac", "1", "-ar", "16000", str(seg)], check=True)
        try:
            for w in whisper_transcribe(seg, settings.whisper_model, settings.whisper_device):
                words.append(Word(w.start + a, w.end + a, w.text))
        finally:
            seg.unlink(missing_ok=True)
    return words


def _shingles(text: str, n: int = 3) -> set:
    toks = re.findall(r"[\w']+", (text or "").lower())  # any language
    return {" ".join(toks[i:i + n]) for i in range(max(0, len(toks) - n + 1))}


def similarity(a: str, b: str) -> float:
    """How much two transcripts overlap (0..1): shared word 3-grams over the shorter one. Re-uploads and repeats score high."""
    sa, sb = _shingles(a), _shingles(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / min(len(sa), len(sb))


def mark_duplicates(niche_id: int, clip_ids: list[int], threshold: float = 0.6) -> int:
    """Flag new clips that repeat a moment already clipped in this niche (approved, rendered or posted)."""
    with session() as s:
        src_ids = [x.id for x in s.exec(select(Source).where(Source.niche_id == niche_id)).all()]
        older = s.exec(select(Clip).where(Clip.source_id.in_(src_ids), Clip.id.not_in(clip_ids),
                                          Clip.status.in_(("approved", "rendering", "rendered", "archived")))).all()
        fresh = s.exec(select(Clip).where(Clip.id.in_(clip_ids), Clip.duplicate_of == None)).all()  # noqa: E711
        flagged = 0
        for c in fresh:
            best = max(older, key=lambda o: similarity(c.transcript, o.transcript), default=None)
            if best is not None and similarity(c.transcript, best.transcript) >= threshold:
                c.duplicate_of = best.id
                c.reason = f"⚠ Repeats clip #{best.id} (\"{best.title[:40]}\"). " + c.reason
                s.add(c)
                flagged += 1
        s.commit()
    return flagged


def niche_winners(niche_id: int, limit: int = 5) -> str:
    """Top clips by views across this niche's posts, as short lines for the clip-picker prompt."""
    with session() as s:
        src_ids = [x.id for x in s.exec(select(Source).where(Source.niche_id == niche_id)).all()]
        if not src_ids:
            return ""
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.source_id.in_(src_ids))).all()}
        posts = s.exec(select(Post).where(Post.clip_id.in_(list(clips)), Post.views > 0)).all()
    best: dict[int, Post] = {}
    for p in posts:
        if p.clip_id not in best or p.views > best[p.clip_id].views:
            best[p.clip_id] = p
    lines = []
    for cid, p in sorted(best.items(), key=lambda kv: kv[1].views, reverse=True)[:limit]:
        c = clips[cid]
        hooks = clip_hooks(c)
        hook = p.hook_used or (hooks[p.hook_variant] if p.hook_variant < len(hooks) else c.hook)  # the hook that won
        lines.append(f"- {p.views:,} views · {int(c.duration)}s · title \"{c.title}\" · hook \"{hook}\"")
    return "\n".join(lines)


def rehook_clip(clip_id: int, call=None) -> str:
    """Ask Claude for fresh hooks for one clip; they become the clip's A/B alternatives (main hook stays)."""
    from .errors import LLMError

    costs.check_budget()
    with session() as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise ValueError(f"clip {clip_id} not found")
        src = s.get(Source, clip.source_id)
        niche = s.get(Niche, src.niche_id) if src else None
    try:
        hooks, emphasis, usage = highlights.rehook(clip.title, clip.transcript, clip_hooks(clip),
                                                   niche.name if niche else "",
                                                   niche_winners(niche.id) if niche else "", call=call)
    except LLMError as e:
        costs.record("rehook", clip.source_id, e.usage)
        raise
    cost = costs.record("rehook", clip.source_id, usage)
    if not hooks:
        return "no new hooks"
    drop_variant_renders(clip_id)
    with session() as s:
        c = s.get(Clip, clip_id)
        c.alt_hooks = "\n".join(hooks)
        if not c.emphasis and emphasis:
            c.emphasis = ", ".join(emphasis)
        s.add(c)
        s.commit()
    return f"{len(hooks)} new hooks ({costs.usd(cost)})"


def analyze_source(source_id: int, picker=highlights.pick_clips) -> int:
    with session() as s:
        src = s.get(Source, source_id)
        if src is None:
            raise ValueError(f"source {source_id} not found")
        niche = s.get(Niche, src.niche_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
    src.status, src.error = "analyzing", ""
    _save(src)
    if src.kind == "capture":
        return analyze_capture(src, niche, creator, picker)
    if is_channel_link(src):
        from .errors import NonRetryable

        src.status, src.error = "skipped", ""
        _save(src)
        raise NonRetryable("This is a live channel link, not a video: turn on 🔴 live clipping for this creator to clip "
                           "the stream as it happens; the full recording shows up in the feed after the stream ends.")

    prep = prepare_source(src)
    if prep.live:
        src.status, src.kind = "live_wait", "live"
        _save(src)
        enqueue("analyze_source", src.id, run_after=utcnow() + LIVE_RECHECK, requeue=True)
        log.info("source %s is still live; re-checking in %s", src.id, LIVE_RECHECK)
        return 0
    words, heatmap, peaks = prep.words, prep.heatmap, prep.peaks

    costs.check_budget()
    limits = campaign_rules.limits_for(campaign_rules.parse(creator.campaign_rules if creator else ""),
                                       settings.min_clip_seconds, settings.max_clip_seconds)
    pick_req = highlights.PickRequest(
        words=words,
        source_title=src.title,
        creator=creator.name if creator else src.channel,
        niche_name=niche.name if niche else "",
        niche_style=niche.style_prompt if niche else "",
        campaign_rules=creator.campaign_rules if creator else "",
        peaks=peaks,
        heatmap=heatmap,
        max_clips=settings.candidates_per_source,
        min_seconds=limits[0],
        max_seconds=limits[1],
        winners=niche_winners(src.niche_id),
    )
    try:
        cands = picker(pick_req)
    finally:
        costs.record("analyze", src.id, pick_req.usage)
    default_tags = [t.strip().lstrip("#") for t in (niche.default_hashtags if niche else "").replace(",", " ").split() if t.strip()]
    with session() as s:
        for c in cands:
            s.add(Clip(
                source_id=src.id, start=c.start, end=c.end, title=c.title, hook=c.hook, reason=c.reason,
                context_note=c.context_note, transcript=c.transcript, score=c.score, origin="ai",
                layout=creator.default_layout if creator else "auto",
                caption_text=c.caption, hashtags=" ".join(dict.fromkeys(c.hashtags + default_tags)),
            ))
        src.status = "ready"
        s.add(src)
        s.commit()
        new_ids = [c.id for c in s.exec(select(Clip).where(Clip.source_id == src.id, Clip.status == "suggested")).all()]
    mark_duplicates(src.niche_id, new_ids)
    from . import autopilot

    autopilot.after_analysis(src.id)
    return len(cands)


def analyze_capture(src: Source, niche: Optional[Niche], creator: Optional[Creator], picker=highlights.pick_clips) -> int:
    """A ~1 minute piece of a live stream around a detected moment: trim it to the best clip.

    With a transcript (faster-whisper) Claude picks the exact cut and writes the hook. Without one,
    the moment is kept as a raw clip around the trigger so nothing is lost; trim it on the review page.
    """
    path = local_path(src.url)
    meta = src.meta
    duration = float(probe(path)["format"]["duration"])
    trig = float(meta.get("trigger_offset", max(0.0, duration - 20)))
    src.duration = duration
    words_path = work_dir(src.id) / "words.json"
    words = load_words(words_path)
    if not words:
        try:
            words = whisper_transcribe(path, settings.whisper_model, settings.whisper_device)
            save_words(words, words_path)
        except RuntimeError as e:
            log.warning("live capture %s without transcript: %s", src.id, e)

    cands: list[highlights.Candidate] = []
    try:
        costs.check_budget()
    except costs.BudgetExceeded as e:
        log.warning("live capture %s: %s (keeping a raw cut)", src.id, e)
        words_for_ai: list = []
    else:
        words_for_ai = words
    if words_for_ai:
        pick_req = highlights.PickRequest(
            words=words, source_title=src.title, creator=creator.name if creator else src.channel,
            niche_name=niche.name if niche else "", niche_style=niche.style_prompt if niche else "",
            campaign_rules=creator.campaign_rules if creator else "",
            peaks=[Peak(max(0.0, trig - 6), trig + 6, 1.0, f"live trigger: {meta.get('detail', '')}")],
            max_clips=1, min_seconds=min(10, settings.min_clip_seconds),
            max_seconds=min(60, settings.max_clip_seconds),
        )
        try:
            cands = picker(pick_req)
        except Exception as e:  # never lose a live moment because the picker failed
            log.warning("picker failed on live capture %s: %s", src.id, e)
        finally:
            costs.record("live", src.id, pick_req.usage)
    default_tags = " ".join(t.strip().lstrip("#") for t in (niche.default_hashtags if niche else "").replace(",", " ").split())
    if cands:
        c = cands[0]
        clip = Clip(source_id=src.id, start=c.start, end=c.end, title=c.title, hook=c.hook, reason=c.reason,
                    context_note=c.context_note, transcript=c.transcript, score=c.score, origin="live",
                    layout=creator.default_layout if creator else "auto", caption_text=c.caption,
                tighten=bool(niche and niche.tighten_pauses), zoom=bool(niche and niche.punch_in),
                emphasis=", ".join(c.emphasis), alt_hooks="\n".join(c.alt_hooks),
                    hashtags=" ".join(dict.fromkeys(c.hashtags + default_tags.split())))
    else:
        start, end = max(0.0, trig - 25), min(duration, trig + 15)
        name = creator.name if creator else (src.channel or "Live")
        clip = Clip(source_id=src.id, start=start, end=end, title=f"{name} live moment", hook="",
                    reason=f"Live trigger: {meta.get('detail', '')} (raw cut: trim it before posting)",
                    score=60, origin="live", layout=creator.default_layout if creator else "auto",
                    captions=bool(words), hashtags=default_tags)
    auto = bool(meta.get("auto_render"))
    clip.status = "approved" if auto else "suggested"
    with session() as s:
        s.add(clip)
        src.status = "ready"
        s.add(src)
        s.commit()
        s.refresh(clip)
    if auto:
        enqueue("render_clip", clip.id, priority=LIVE_PRIORITY)
    return 1


# --- 2. Render ------------------------------------------------------------------


def clip_hooks(clip: Clip) -> list[str]:
    """The main hook plus the A/B alternatives (variant 0, 1, 2...)."""
    return [clip.hook] + [h.strip() for h in (clip.alt_hooks or "").splitlines() if h.strip()]


def variant_path(clip_id: int, variant: int) -> Path:
    return settings.renders_dir / (f"clip_{clip_id}.mp4" if variant == 0 else f"clip_{clip_id}_v{variant}.mp4")


def drop_variant_renders(clip_id: int) -> int:
    """The alternative hooks changed: old A/B videos show the old text, so delete them (re-rendered when needed)."""
    n = 0
    for f in settings.renders_dir.glob(f"clip_{clip_id}_v*.*"):
        try:
            f.unlink()
            n += 1
        except OSError:
            pass
    return n


def render_clip(clip_id: int, variant: int = 0, lang: str = "", translation: dict | None = None) -> Path:
    """Render a clip. variant > 0 renders the same clip with an alternative hook (A/B test) without touching
    the clip's status."""
    with session() as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise ValueError(f"clip {clip_id} not found")
        src = s.get(Source, clip.source_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
        niche = s.get(Niche, src.niche_id)
    hooks = clip_hooks(clip)
    hook = hooks[variant] if 0 <= variant < len(hooks) else clip.hook
    emphasis = tuple(e.strip() for e in clip.emphasis.split(",") if e.strip())
    lines: list | None = None
    if lang:  # a translated version for pages in another language
        from . import translate

        tr = translation or translate.get(clip.id, lang)
        hook = tr["hooks"][variant] if 0 <= variant < len(tr["hooks"]) else (tr["hooks"] or [""])[0]
        emphasis, lines = tuple(tr["emphasis"]), [tuple(x) for x in tr["lines"]]
    side = bool(variant or lang)  # an extra version: the clip's own status and file stay as they are
    if not side:
        clip.status, clip.error = "rendering", ""
        _save(clip)

    wd = work_dir(src.id)
    all_words = load_words(wd / "words.json")
    if is_local(src.url):
        input_path, offset = local_path(src.url), 0.0
    else:
        pad = 2.0
        sec_start = max(0.0, clip.start - pad)
        section = wd / f"clip{clip.id}_section.mp4"
        reuse = [p for p in wd.glob(f"clip{clip.id}_section.*") if p.suffix in (".mp4", ".mkv", ".webm")]
        input_path = reuse[0] if side and reuse else download_section(src.url, sec_start, clip.end + pad, section)
        offset = sec_start
    words = [Word(w.start - offset, w.end - offset, w.text) for w in all_words if w.end > clip.start and w.start < clip.end]
    if clip.captions and not words:
        try:  # no transcript for this source yet (e.g. a Twitch community clip): transcribe just this piece
            words = whisper_transcribe(input_path, settings.whisper_model, settings.whisper_device)
            words = [w for w in words if w.end > clip.start - offset and w.start < clip.end - offset]
            if words and not side:  # kept for translated versions (video timeline)
                save_words([Word(w.start + offset, w.end + offset, w.text) for w in words], wd / f"clip{clip.id}_words.json")
        except RuntimeError as e:
            log.warning("rendering clip %s without captions: %s", clip.id, e)

    if lang:
        from .translate import lang_path

        out = lang_path(clip.id, lang, tr["key"], variant)
    else:
        out = variant_path(clip.id, variant)
    spec = RenderSpec(
        input_path=input_path, output_path=out, start=clip.start - offset, end=clip.end - offset, words=words,
        hook=hook, layout=clip.layout, crop_x=clip.crop_x,
        facecam_rect=creator.facecam_rect if creator else "", captions=clip.captions, tighten=clip.tighten,
        zoom=clip.zoom, caption_style=clip.caption_style or (niche.caption_style if niche else "karaoke"),
        emphasis=emphasis, watermark=niche.watermark if niche else "",
        caption_lines=None if lines is None else [(a - offset, b - offset, t) for a, b, t in lines],
    )
    render(spec)
    if side:
        return out
    if clip.layout == "auto":
        clip.crop_x = spec.crop_x  # what auto chose (the layout stays "auto" so re-renders decide again)
    clip.render_path, clip.status = str(out), "rendered"
    _save(clip)
    for old in settings.renders_dir.glob(f"clip_{clip.id}_*.*"):  # A/B + translated versions: re-rendered on demand
        try:
            old.unlink()
        except OSError:
            pass  # open somewhere (uploading): cleanup removes it later
    if src.kind == "capture":
        from . import notify

        notify.send(f"🔴 Live clip ready: {clip.title or src.title} ({int(clip.duration)}s): open the Publish queue to post it")
    from . import autopilot

    autopilot.after_render(clip.id)
    return out


# --- 3. Publish -----------------------------------------------------------------


def posted_today(account_id: int) -> int:
    """Posts already published on this account today (this computer's local day), the same rule the scheduler uses."""
    from datetime import datetime, timezone

    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with session() as s:
        return s.exec(
            select(func.count()).select_from(Post).where(
                Post.account_id == account_id, Post.status.in_(("posted", "exported", "inbox")), Post.posted_at >= start,
            )
        ).one()


posted_last_24h = posted_today  # old name


def publish_post(post_id: int) -> str:
    from .publish import get_publisher, ready

    with session() as s:
        post = s.get(Post, post_id)
        account = s.get(Account, post.account_id)
    if account is None:
        raise PermissionError("The account for this post was removed.")
    if post.status in ("cancelled", "posted", "exported", "inbox", "held", "removed"):
        return post.status  # nothing to do (cancelled, held by the takedown guard, or already out)
    if post.status == "publishing":
        # A previous attempt got as far as uploading and then died (crash, network). It may already be live:
        # never repeat it automatically, that could post the same video twice.
        from .errors import NonRetryable

        raise NonRetryable(f"Publishing was interrupted: check {account.platform} {account.handle} first. "
                           "If the post isn't there, click Retry on the Posts page.")
    if not ready(account):
        raise PermissionError(f"{account.platform} {account.handle} isn't connected: open Connections and connect it, then Retry.")
    if post.carousel_id:
        return _publish_carousel_post(post, account)

    with session() as s:
        clip = s.get(Clip, post.clip_id)
        src = s.get(Source, clip.source_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
        niche = s.get(Niche, src.niche_id)

    rights = source_rights(src, creator)
    if rights not in RIGHTS:
        raise PermissionError(
            f"No clipping rights recorded for this creator ({rights}). Mark the creator as campaign/permission/own first."
        )
    if clip.status != "rendered" or not Path(clip.render_path).exists():
        raise RuntimeError("clip is not rendered yet")
    rules = campaign_rules.parse(creator.campaign_rules if creator else "")
    issues = campaign_rules.problems(rules, rendered_seconds(clip), account.platform)
    if issues:
        from .errors import NonRetryable

        raise NonRetryable("Not posted, it wouldn't count for the campaign: " + "; ".join(issues)
                           + ". Change the clip's start/end (or the campaign rules) and click Retry.")
    if _defer_if_capped(post, account):
        return "deferred"

    hooks = clip_hooks(clip)
    variant = post.hook_variant if post.hook_variant < len(hooks) else 0
    hook_used = hooks[variant]  # the idea tested, in the clip's own language (A/B results group by it)
    from . import translate

    if translate.needs_translation(account.language):  # this page speaks another language
        try:
            tr, vpath = translate.ensure_render(clip.id, account.language, variant)
        except costs.BudgetExceeded:
            return _defer_to_tomorrow(post, account, "Daily AI cap reached before translating this clip")
        clip = clip.model_copy(update={
            "render_path": str(vpath), "hook": tr["hooks"][variant] if variant < len(tr["hooks"]) else clip.hook,
            "title": tr["title"], "caption_text": tr["caption"], "context_note": tr["context_note"]})
    elif variant:  # A/B test: this page gets the clip with an alternative hook
        vpath = variant_path(clip.id, variant)
        if not vpath.exists():
            render_clip(clip.id, variant)
        clip = clip.model_copy(update={"render_path": str(vpath), "hook": hooks[variant]})
    tags = list(dict.fromkeys(t.lstrip("#") for t in (clip.hashtags + " " + (niche.default_hashtags if niche else "")).replace(",", " ").split() if t))
    credit = credit_line(src, creator, rights)
    description = "\n\n".join(x for x in (clip.caption_text, clip.context_note, credit) if x)
    description, tags = campaign_rules.add_required_tags(rules, description, tags)
    post.status = "publishing"
    post.hook_used = hook_used
    post.caption = "\n\n".join(x for x in (clip.title if account.platform == "tiktok" else "", description,
                                            " ".join(f"#{t}" for t in tags)) if x)
    _save(post)
    from .errors import TryLater

    try:
        result = _guarded(post, lambda: get_publisher(account.publisher).publish(clip, account, post, clip.title, description, tags))
    except TryLater as e:  # nothing went out: back in the queue (a few minutes, or tomorrow's first free slot)
        if e.seconds is None:
            return _defer_to_tomorrow(post, account, str(e))
        when = utcnow() + timedelta(seconds=e.seconds)
        post.status, post.scheduled_at, post.error = "queued", when, str(e)
        _save(post)
        enqueue("publish_post", post.id, run_after=when, requeue=True)
        return "deferred"
    post.status, post.external_url, post.error = result.status, result.external_url, ""
    post.external_id = result.external_id
    post.posted_at = utcnow()
    _save(post)
    from . import notify

    if result.status == "posted":
        notify.send(f"✅ Posted to {account.platform} {account.handle}: {clip.title}\n{result.external_url}")
    elif result.status == "inbox":
        notify.send(f"🎵 TikTok draft ready on {account.handle}: open TikTok, tap the inbox notification, paste this "
                    f"caption and Post:\n\n{post.caption}")
    else:
        notify.send(f"📦 Ready to post on {account.platform} {account.handle}: {clip.title} (download it on the Posts page)")
    return result.status


def _guarded(post: Post, publish):
    """Run a publisher once. On failure keep the real error and stop: an upload may have gone through, so a blind
    automatic retry could post the same thing twice. Retry is one click on the Posts page."""
    from .errors import NonRetryable

    from .errors import TryLater

    try:
        return publish()
    except (PermissionError, TryLater):
        raise
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"[-600:]
        raise NonRetryable(f"{msg}. Check the page: if it isn't posted, click Retry.") from e


def _defer_if_capped(post: Post, account: Account) -> bool:
    """Over today's limit: move the post to this page's next free slot (tomorrow or later), don't drop it."""
    if posted_today(account.id) < account.daily_cap:
        return False
    _defer_to_tomorrow(post, account, f"Daily limit of {account.daily_cap} reached")
    return True


def _defer_to_tomorrow(post: Post, account: Account, why: str) -> str:
    from datetime import datetime, timezone

    from .schedule import local_label, next_slot

    tomorrow = (datetime.now().astimezone() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    when = next_slot(account.id, account.daily_cap, after=tomorrow.astimezone(timezone.utc))
    post.status, post.scheduled_at = "queued", when
    post.error = f"{why}: moved to {local_label(when)}"
    _save(post)
    enqueue("publish_post", post.id, run_after=when, requeue=True)
    return "deferred"


def _publish_carousel_post(post: Post, account: Account) -> str:
    from .carousel import export_carousel
    from .db import Carousel, CarouselSlide
    from .publish import get_publisher

    with session() as s:
        car = s.get(Carousel, post.carousel_id)
        src = s.get(Source, car.source_id)
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
        slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == car.id).order_by(CarouselSlide.position)).all()
    zip_path = export_carousel(car.id)  # checks rights + that every slide is rendered
    if account.platform != "instagram":
        raise PermissionError("Carousels go to Instagram accounts only.")
    if _defer_if_capped(post, account):
        return "deferred"
    credit = (creator.name if creator else src.channel) or ""
    if source_rights(src, creator) == "cc_by":
        credit = f"{credit or 'original video'} · {src.url} (CC BY)"
    rules = campaign_rules.parse(creator.campaign_rules if creator else "")
    body, car_tags = campaign_rules.add_required_tags(
        rules, "\n\n".join(x for x in (car.caption_text, f"Credit: {credit}" if credit else "") if x),
        [t.lstrip("#") for t in car.hashtags.split() if t])
    caption = "\n\n".join(x for x in (body, " ".join(f"#{t}" for t in car_tags)) if x)
    post.status = "publishing"
    _save(post)
    publisher = get_publisher(account.publisher)
    if hasattr(publisher, "publish_carousel"):
        result = _guarded(post, lambda: publisher.publish_carousel(car, [Path(sl.render_path) for sl in slides], account, caption))
        post.status, post.external_url, post.external_id = result.status, result.external_url, result.external_id
    else:  # download & post: the ZIP is the package
        post.status, post.external_url = "exported", ""
        post.error = ""
        _save(post)
        log.info("carousel %s exported for manual posting: %s", car.id, zip_path)
    post.posted_at, post.error = utcnow(), ""
    _save(post)
    return post.status
