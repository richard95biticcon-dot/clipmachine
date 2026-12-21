"""Web dashboard: watchlists, source feed, clip review, publish queue."""
from __future__ import annotations

import json
import logging
import os
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import func, select

from ..config import settings
from .. import costs
from ..carousel import carousel_signals
from ..db import (LAYOUTS, PUBLISH_PLATFORMS, RIGHTS, RIGHTS_ALL, RIGHTS_LABELS, Account, Carousel, CarouselSlide, Clip, Creator, Job,
                  LiveEvent, Niche, Post, Source, Suggestion, engine, enqueue, session, utcnow)
from ..presets import PRESETS
from ..publish import PUBLISHERS
from ..transcript import fmt_ts, parse_ts

log = logging.getLogger(__name__)
HERE = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    engine()
    stops = []
    if os.environ.get("CM_RUN_WORKER", "1") != "0":
        from ..worker import start_background

        stops.append(start_background())
    if os.environ.get("CM_RUN_LIVE", "1") != "0":
        from ..live.manager import start_background as start_live

        stops.append(start_live())
    yield
    for stop in stops:
        stop.set()
    if os.environ.get("CM_RUN_LIVE", "1") != "0":
        from ..live.manager import wait_stopped

        wait_stopped()


app = FastAPI(title="Clip Machine", lifespan=lifespan)


def lan_ip() -> str:
    """This computer's address on the home network (what a phone on the same Wi-Fi would open)."""
    import socket

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(("10.255.255.255", 1))  # no packet is sent; just picks the outgoing interface
            return sk.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def _is_loopback(host: str | None) -> bool:
    return host in ("127.0.0.1", "::1", "localhost", "testclient") or (host or "").startswith("127.")


@app.middleware("http")
async def phone_password(request: Request, call_next):
    """Requests from other devices (your phone) need the app password (browser login prompt)."""
    client = request.client.host if request.client else None
    if not _is_loopback(client):
        import base64
        import hmac

        from fastapi.responses import PlainTextResponse

        pw = os.environ.get("CM_APP_PASSWORD", "")
        if not pw:
            return PlainTextResponse("Set an app password in Settings (on the computer) to use Clip Machine from your phone.",
                                     status_code=403)
        auth = request.headers.get("authorization", "")
        ok = False
        if auth.lower().startswith("basic "):
            try:
                _user, _, given = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
                ok = hmac.compare_digest(given.encode("utf-8"), pw.encode("utf-8"))
            except Exception:
                ok = False
        if not ok:
            return PlainTextResponse("Password required", status_code=401,
                                     headers={"WWW-Authenticate": 'Basic realm="Clip Machine", charset="UTF-8"'})
    return await call_next(request)


@app.middleware("http")
async def same_site_only(request: Request, call_next):
    """Refuse form posts coming from other websites (they could spend credits or publish while this app is open)."""
    if request.method == "POST":
        from urllib.parse import urlparse

        origin = request.headers.get("origin") or request.headers.get("referer") or ""
        if origin and origin != "null":
            host = urlparse(origin).hostname or ""
            allowed = {"localhost", "127.0.0.1", "::1", urlparse(settings.base_url).hostname or "",
                       (request.url.hostname or "")}
            if host not in allowed:
                from fastapi.responses import PlainTextResponse

                return PlainTextResponse("Blocked: this request came from another website.", status_code=403)
    return await call_next(request)
settings.ensure_dirs()
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
# Only rendered clips and export packages are served, never tokens or the DB.
app.mount("/media/renders", StaticFiles(directory=settings.renders_dir), name="renders")
app.mount("/media/exports", StaticFiles(directory=settings.exports_dir), name="exports")

templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["ts"] = fmt_ts
templates.env.filters["ago"] = lambda d: _ago(d)
templates.env.filters["usd"] = costs.usd
templates.env.filters["estimate"] = lambda seconds: costs.usd(costs.estimate_analyze(seconds or 0))
from ..translate import LANGUAGES  # noqa: E402

templates.env.globals["LANGUAGES"] = LANGUAGES
templates.env.filters["rehook_cost"] = lambda seconds: costs.usd(costs.estimate_rehook(seconds or 60))


def _compact(n: int | float | None) -> str:
    n = float(n or 0)
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + unit
    return str(int(n))


templates.env.filters["compact"] = _compact
templates.env.filters["carousel_cost"] = lambda seconds: costs.usd(costs.estimate_carousel(seconds or 0))


def _carousel_hint(title: str, chapters=None, duration: float = 0.0) -> str:
    """Tooltip text if the video looks carousel-friendly, else ''."""
    score, why = carousel_signals(title or "", chapters or [], duration or 0)
    return ", ".join(why) if score >= 3 else ""


def _media_url(path: str) -> str:
    """URL for a file under renders/ or exports/, with a version stamp so browsers show re-renders."""
    p = Path(path)
    for base, prefix in ((settings.renders_dir, "/media/renders/"), (settings.exports_dir, "/media/exports/")):
        try:
            rel = p.resolve().relative_to(base.resolve())
        except ValueError:
            continue
        stamp = int(p.stat().st_mtime) if p.exists() else 0
        return prefix + rel.as_posix() + f"?v={stamp}"
    return ""


def _ready(account) -> bool:
    from ..publish import ready

    return ready(account)


def _local(d) -> str:
    from ..schedule import local_label

    return local_label(d)


from ..render import CAPTION_STYLES  # noqa: E402

templates.env.globals.update(carousel_hint=_carousel_hint, media_url=_media_url, account_ready=_ready,
                             CAPTION_STYLES=CAPTION_STYLES)
templates.env.filters["local"] = _local
def _rules_summary(text: str) -> str:
    from ..rules import parse

    return parse(text).summary()


def _rights_of(src: Source, creator: Creator | None) -> str:
    from ..pipeline import source_rights

    return source_rights(src, creator)


def _evidence(creator: Creator):
    from ..permissions import evidence

    return evidence(creator)


templates.env.globals.update(RIGHTS=RIGHTS, RIGHTS_ALL=RIGHTS_ALL, LAYOUTS=LAYOUTS, PUBLISHERS=PUBLISHERS,
                             PUBLISH_PLATFORMS=PUBLISH_PLATFORMS, PRESETS=PRESETS, RIGHTS_LABELS=RIGHTS_LABELS,
                             rights_of=_rights_of, evidence=_evidence, rules_summary=_rules_summary)


def _ago(d: datetime | None) -> str:
    if not d:
        return ""
    secs = int((utcnow() - d).total_seconds())
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= n:
            return f"{secs // n}{unit} ago"
    return "just now"


def _back(request: Request, fallback: str = "/") -> RedirectResponse:
    return RedirectResponse(request.headers.get("referer") or fallback, status_code=303)


async def _form(request: Request) -> dict[str, str]:
    return {k: str(v).strip() for k, v in (await request.form()).items()}


def _get(model, id_: int):
    with session() as s:
        row = s.get(model, id_)
    if row is None:
        raise HTTPException(404, f"{model.__name__} {id_} not found")
    return row


def embed_info(src: Source) -> dict:
    """What the review page needs to preview a source at a timestamp."""
    if src.platform == "youtube":
        m = re.search(r"(?:v=|youtu\.be/|/live/|/shorts/)([\w-]{11})", src.url)
        if m:
            return {"type": "youtube", "id": m.group(1)}
    if src.platform == "twitch":
        m = re.search(r"/videos/(\d+)", src.url)
        if m:
            return {"type": "twitch", "id": m.group(1)}
    return {"type": "link", "url": src.url}


# --- Dashboard & niches --------------------------------------------------------


@app.get("/")
def dashboard(request: Request):
    with session() as s:
        niches = s.exec(select(Niche).order_by(Niche.id)).all()
        stats = {}
        for n in niches:
            src_ids = select(Source.id).where(Source.niche_id == n.id)
            stats[n.id] = {
                "live": s.exec(select(func.count()).select_from(Source).where(Source.niche_id == n.id, Source.kind == "live")).one(),
                "new": s.exec(select(func.count()).select_from(Source).where(Source.niche_id == n.id, Source.status == "new")).one(),
                "suggested": s.exec(select(func.count()).select_from(Clip).where(Clip.source_id.in_(src_ids), Clip.status == "suggested")).one(),
                "rendered": s.exec(select(func.count()).select_from(Clip).where(Clip.source_id.in_(src_ids), Clip.status == "rendered")).one(),
                "creators": s.exec(select(func.count()).select_from(Creator).where(Creator.niche_id == n.id)).one(),
                "accounts": s.exec(select(func.count()).select_from(Account).where(Account.niche_id == n.id)).one(),
            }
        jobs = s.exec(select(Job).order_by(Job.id.desc()).limit(12)).all()
    from ..publish.youtube import client_config

    try:
        google_ready = client_config() is not None
    except (ValueError, OSError):
        google_ready = False
    return templates.TemplateResponse(request, "dashboard.html", {"niches": niches, "stats": stats, "jobs": jobs,
                                                                  "settings": settings, "google_ready": google_ready,
                                                                  "spend": costs.summary(), "checklist": _checklist(),
                                                                  **_results_context()})


def _checklist() -> list[dict]:
    """First-run steps, computed from what exists. Hidden once everything is done."""
    from .. import autostart
    from ..publish import ready

    with session() as s:
        niches = s.exec(select(Niche)).all()
        creators = s.exec(select(Creator)).all()
        accounts = s.exec(select(Account)).all()
        analyzed = s.exec(select(Source).where(Source.status == "ready")).first()
        posted = s.exec(select(Post).where(Post.status.in_(("posted", "exported")))).first()
    first_niche = f"/niches/{niches[0].id}" if niches else "/"
    return [
        {"done": bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")),
         "text": "Add your Claude API key", "href": "/settings"},
        {"done": bool(niches), "text": "Create a niche (use a preset)", "href": "#new-niche"},
        {"done": any(c.rights in RIGHTS for c in creators),
         "text": "Add a creator you're allowed to clip (campaign / permission / own)", "href": first_niche},
        {"done": any(ready(a) for a in accounts), "text": "Connect a page (YouTube, Instagram, Facebook or TikTok)",
         "href": "/connections"},
        {"done": bool(analyzed), "text": "Analyze a video and approve a clip", "href": first_niche},
        {"done": bool(posted), "text": "Publish your first clip", "href": "/queue"},
        {"done": bool(os.environ.get("CM_DISCORD_WEBHOOK") or os.environ.get("CM_TELEGRAM_BOT_TOKEN")),
         "text": "Get alerts on your phone (Discord or Telegram)", "href": "/settings"},
        {"done": any(n.autopilot and n.auto_publish for n in niches),
         "text": "Turn on Autopilot + auto-posting for a niche (it then runs by itself)", "href": first_niche},
        *([{"done": autostart.enabled(), "text": "Start Clip Machine with Windows (runs after every restart)",
            "href": "/settings#autostart"}] if autostart.supported() else []),
    ]


def _results_context() -> dict:
    from .. import housekeeping, stats

    res = stats.summary(30)
    with session() as s:
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_([p.clip_id for p in res["top"]]))).all()}
    from .. import guard, insights

    return {"results": res, "top_accounts": accounts, "top_clips": clips, "hook_tests": stats.hook_tests(),
            "safety": guard.summary(),
            "insights": insights.report(),
            "disk": housekeeping.human(housekeeping.disk_usage()), "keep_days": housekeeping.keep_days()}


@app.post("/stats/refresh")
def refresh_stats(request: Request):
    from ..stats import refresh_all

    n = refresh_all()
    return RedirectResponse((request.headers.get("referer") or "/posts").split("?")[0] + f"?ok=Updated+views+on+{n}+post(s)",
                            status_code=303)


@app.post("/cleanup")
def run_cleanup(request: Request):
    from ..housekeeping import cleanup, human

    freed = cleanup()
    return RedirectResponse(f"/?ok=Cleanup+freed+{human(freed).replace(' ', '+')}", status_code=303)


SETTING_DEFAULTS = {
    "CM_CLAUDE_MODEL": "claude-opus-5-5", "CM_CLAUDE_EFFORT": "medium", "CM_CLAUDE_DAILY_CAP_USD": "10",
    "CM_LANGUAGE": "en", "CM_REGION": "US", "CM_DISCOVERY_MINUTES": "30", "CM_POST_WINDOW": "9-23",
    "CM_WHISPER_MODEL": "small", "CM_WORKERS": "2", "CM_FAST_MODE_MINUTES": "75", "CM_LIVE_MAX_STREAMS": "3",
    "CM_MIN_CLIP_SECONDS": "15", "CM_MAX_CLIP_SECONDS": "90", "CM_CANDIDATES_PER_SOURCE": "8", "CM_KEEP_DAYS": "7",
}


@app.get("/settings")
def settings_page(request: Request, saved: str | None = None):
    from .. import settings_store as st

    phone_on = os.environ.get("CM_PHONE_ACCESS", "").lower() in ("on", "1", "yes", "true") and os.environ.get("CM_APP_PASSWORD")
    from .. import autostart

    return templates.TemplateResponse(request, "settings.html", {
        "autostart_supported": autostart.supported(), "autostart_on": autostart.enabled(),
        "phone_url": f"http://{lan_ip()}:{request.url.port or 8000}" if phone_on else "",
        "sections": st.SECTIONS, "values": st.current(), "masked": st.masked, "defaults": SETTING_DEFAULTS,
        "saved": None if saved is None else [k for k in saved.split(",") if k],
    })


@app.post("/settings/autostart")
async def set_autostart(request: Request):
    from urllib.parse import quote

    from .. import autostart

    f = await _form(request)
    try:
        if f.get("on") == "1":
            autostart.enable()
            msg = "Clip Machine now starts by itself when you log in to Windows (minimized, no browser tab)."
        else:
            autostart.disable()
            msg = "Clip Machine no longer starts with Windows."
    except Exception as e:  # noqa: BLE001
        return RedirectResponse(f"/settings?err={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/settings?ok={quote(msg)}", status_code=303)


@app.post("/settings")
async def save_settings(request: Request):
    from .. import settings_store as st

    form = await request.form()
    updates: dict[str, str | None] = {}
    for key, field in st.ALL_FIELDS.items():
        raw = str(form.get(key) or "").strip()
        if field.secret:
            if form.get(f"clear_{key}"):
                updates[key] = None
            elif raw:
                updates[key] = raw
        elif key in form:
            updates[key] = raw or None
    changed = st.save(updates)
    return RedirectResponse("/settings?saved=" + ",".join(changed), status_code=303)


@app.get("/setup/check")
def setup_check(request: Request):
    from ..setup_check import run_all

    return templates.TemplateResponse(request, "setup_check.html", {"checks": run_all()})


@app.post("/niches")
async def create_niche(request: Request):
    f = await _form(request)
    data = dict(PRESETS.get(f.get("preset", ""), {}))
    for k in ("name", "description", "style_prompt", "keywords", "default_hashtags"):
        if f.get(k):
            data[k] = f[k]
    if not data.get("name"):
        raise HTTPException(400, "name required")
    with session() as s:
        n = Niche(**data)
        s.add(n)
        s.commit()
        s.refresh(n)
    from ..discovery.suggest import start_background as start_suggest

    start_suggest(n.id)  # free: YouTube/Twitch search, results appear on the niche page
    return RedirectResponse(f"/niches/{n.id}", status_code=303)


@app.get("/niches/{niche_id}")
def niche_page(request: Request, niche_id: int, show: str = "active"):
    niche = _get(Niche, niche_id)
    with session() as s:
        creators = s.exec(select(Creator).where(Creator.niche_id == niche_id).order_by(Creator.cpm_usd.desc())).all()
        accounts = s.exec(select(Account).where(Account.niche_id == niche_id)).all()
        q = select(Source).where(Source.niche_id == niche_id)
        q = q.where(Source.kind != "capture")
        if show == "active":
            q = q.where(Source.status != "skipped")
        sources = s.exec(q.order_by(Source.kind != "live", Source.created_at.desc()).limit(150)).all()
        counts = dict(s.exec(
            select(Clip.source_id, func.count()).where(Clip.source_id.in_([x.id for x in sources]), Clip.status == "suggested").group_by(Clip.source_id)
        ).all())
        sugg = s.exec(select(Suggestion).where(Suggestion.niche_id == niche_id, Suggestion.status == "new")).all()
    from ..discovery import suggest as sg

    cmap = {c.id: c for c in creators}
    return templates.TemplateResponse(request, "niche.html", {
        "niche": niche, "creators": creators, "accounts": accounts, "sources": sources, "cmap": cmap,
        "counts": counts, "show": show, "settings": settings,
        "sugg_live": sorted((x for x in sugg if x.kind == "live"), key=lambda x: -x.viewers)[:12],
        "sugg_channels": sorted((x for x in sugg if x.kind == "channel"), key=lambda x: -x.subscribers)[:12],
        "sugg_videos": sorted((x for x in sugg if x.kind == "video"), key=lambda x: -x.views)[:12],
        "suggest_running": sg.is_running(niche_id), "suggest_errors": sg.last_errors(niche_id),
        "quota": sg.quota_estimate(len(sg.terms_for(niche))), "per_hour": costs.estimate_analyze(3600),
        **_autopilot_context(niche, sources, cmap),
        "checking_permissions": bool(_pending_jobs("check_permissions", niche_id)),
    })


def _pending_jobs(kind: str, ref_id: int) -> int:
    with session() as s:
        return len(s.exec(select(Job).where(Job.kind == kind, Job.ref_id == ref_id, Job.status.in_(("pending", "running")))).all())


def _autopilot_context(niche: Niche, sources: list, cmap: dict) -> dict:
    from .. import autopilot, insights

    from ..pipeline import source_rights

    eligible = [s for s in sources if s.status == "new" and s.kind in ("vod", "upload", "clip")
                and source_rights(s, cmap.get(s.creator_id)) in RIGHTS]
    return {
        "eligible_new": len(eligible), "eligible_cost": sum(costs.estimate_analyze(s.duration) for s in eligible),
        "direct_pages": len(autopilot.direct_accounts(niche.id)), "autopilot_ceiling": autopilot.daily_cost_ceiling(niche),
        "analyzed_today": autopilot.analyzed_today(niche.id), "insights": insights.report(niche.id),
    }


@app.post("/niches/{niche_id}/suggest")
async def run_suggest(request: Request, niche_id: int):
    from ..discovery.suggest import start_background as start_suggest

    f = await _form(request)
    start_suggest(niche_id, f.get("query", ""), cc=f.get("cc") == "1")
    return _back(request)


@app.post("/niches/{niche_id}/check-permissions")
def check_permissions(request: Request, niche_id: int):
    """Free: read every creator's channel text for clipping permission + find Creative Commons videos."""
    _get(Niche, niche_id)
    enqueue("check_permissions", niche_id, priority=5)
    return _back(request)


@app.post("/suggestions/{sid}/add")
def add_suggestion(request: Request, sid: int):
    """Add the suggestion's channel to the watchlist as 'unverified' (no publishing until you have rights)."""
    with session() as s:
        x = s.get(Suggestion, sid)
        if x is None:
            raise HTTPException(404)
        exists = s.exec(select(Creator).where(Creator.niche_id == x.niche_id, Creator.platform == x.platform,
                                              Creator.channel_ref == x.channel_ref)).first()
        if exists is None and x.channel_ref:
            from ..permissions import CAMPAIGN_LINK

            link = CAMPAIGN_LINK.search(x.permission_quote or "")
            s.add(Creator(niche_id=x.niche_id, name=x.channel or x.channel_ref, platform=x.platform,
                          channel_ref=x.channel_ref, rights="unverified", permission_hint=x.permission,
                          permission_evidence=json.dumps({"verdict": x.permission, "quote": x.permission_quote,
                                                          "where": "channel description",
                                                          "campaign_url": link.group(0) if link else ""})
                          if x.permission else ""))
        for same in s.exec(select(Suggestion).where(Suggestion.niche_id == x.niche_id,
                                                    Suggestion.channel_ref == x.channel_ref,
                                                    Suggestion.kind.in_(("channel", "live")))).all():
            same.status = "added"
            s.add(same)
        if x.kind == "video":
            x.status = "new"  # adding the channel keeps the video available to analyze
            s.add(x)
        s.commit()
    return _back(request)


@app.post("/suggestions/{sid}/dismiss")
def dismiss_suggestion(request: Request, sid: int):
    with session() as s:
        x = s.get(Suggestion, sid)
        if x:
            x.status = "dismissed"
            s.add(x)
            s.commit()
    return _back(request)


@app.post("/suggestions/{sid}/analyze")
def analyze_suggestion(sid: int):
    with session() as s:
        x = s.get(Suggestion, sid)
        if x is None or x.kind != "video":
            raise HTTPException(400, "only videos can be analyzed")
        creator = s.exec(select(Creator).where(Creator.niche_id == x.niche_id, Creator.platform == x.platform,
                                               Creator.channel_ref == x.channel_ref)).first()
        src = s.exec(select(Source).where(Source.niche_id == x.niche_id, Source.url == x.ref)).first()
        if src is None:
            src = Source(niche_id=x.niche_id, creator_id=creator.id if creator else None, url=x.ref, platform=x.platform,
                         title=x.title, channel=x.channel, thumbnail=x.thumbnail, duration=x.duration, viewers=x.views,
                         discovered_via=f"search:{x.query}",
                         meta_json=json.dumps({"rights": "cc_by" if x.license == "creativeCommon" else "unverified",
                                               "license": x.license or None}))
        src.status, src.error = "queued", ""
        x.status = "added"
        s.add(src)
        s.add(x)
        s.commit()
        s.refresh(src)
    enqueue("analyze_source", src.id)
    return RedirectResponse(f"/sources/{src.id}", status_code=303)


@app.post("/niches/{niche_id}/edit")
async def edit_niche(request: Request, niche_id: int):
    f = await _form(request)
    with session() as s:
        n = s.get(Niche, niche_id)
        for k in ("name", "description", "style_prompt", "keywords", "default_hashtags"):
            if k in f:
                setattr(n, k, f[k])
        if "tighten_present" in f:
            n.tighten_pauses = f.get("tighten_pauses") == "on"
            n.punch_in = f.get("punch_in") == "on"
        for k in ("caption_style", "watermark"):
            if k in f:
                setattr(n, k, f[k])
        s.add(n)
        s.commit()
    return _back(request)


@app.post("/niches/{niche_id}/creators")
async def add_creator(request: Request, niche_id: int):
    f = await _form(request)
    ref = f.get("channel_ref", "")
    if f.get("platform") in ("twitch", "kick"):
        ref = ref.rstrip("/").split("/")[-1]  # accept full URLs
    with session() as s:
        s.add(Creator(
            niche_id=niche_id, name=f.get("name") or ref, platform=f.get("platform", "youtube"), channel_ref=ref,
            rights=f.get("rights", "unverified"), campaign_url=f.get("campaign_url", ""),
            cpm_usd=float(f.get("cpm_usd") or 0), campaign_rules=f.get("campaign_rules", ""),
            default_layout=f.get("default_layout", "blur"), facecam_rect=f.get("facecam_rect", ""),
            live_clip=f.get("live_clip") == "on",
        ))
        s.commit()
    return _back(request)


@app.post("/creators/{creator_id}/resume")
def resume_creator(request: Request, creator_id: int):
    from .. import guard

    _get(Creator, creator_id)
    n = guard.resume(creator_id)
    return _back(request) if not n else RedirectResponse(f"/calendar?ok=Released+{n}+held+post(s)", status_code=303)


@app.post("/creators/{creator_id}/block")
def block_creator(request: Request, creator_id: int):
    from .. import guard

    _get(Creator, creator_id)
    guard.block(creator_id)
    return _back(request)


@app.post("/creators/{creator_id}")
async def update_creator(request: Request, creator_id: int):
    f = await _form(request)
    with session() as s:
        c = s.get(Creator, creator_id)
        if f.get("action") == "delete":
            s.delete(c)
        else:
            if f.get("rights") and f["rights"] not in RIGHTS_ALL:
                raise HTTPException(400, "unknown rights")
            for k in ("name", "channel_ref", "rights", "campaign_url", "campaign_rules", "default_layout", "facecam_rect"):
                if k in f:
                    setattr(c, k, f[k])
            if "cpm_usd" in f:
                c.cpm_usd = float(f["cpm_usd"] or 0)
            if "active_present" in f:
                c.active = f.get("active") == "on"
                c.live_clip = f.get("live_clip") == "on"
            s.add(c)
        s.commit()
    return _back(request)


@app.post("/niches/{niche_id}/accounts")
async def add_account(request: Request, niche_id: int):
    f = await _form(request)
    with session() as s:
        s.add(Account(
            niche_id=niche_id, platform=f.get("platform", "youtube"), handle=f.get("handle", ""), angle=f.get("angle", ""),
            creator_id=int(f["creator_id"]) if f.get("creator_id") else None, publisher=f.get("publisher", "manual"),
            daily_cap=int(f.get("daily_cap") or 3),
        ))
        s.commit()
    return _back(request)


@app.post("/accounts/{account_id}")
async def update_account(request: Request, account_id: int):
    f = await _form(request)
    with session() as s:
        a = s.get(Account, account_id)
        if f.get("action") == "delete":
            s.delete(a)
        else:
            for k in ("handle", "angle", "publisher"):
                if k in f:
                    setattr(a, k, f[k])
            if f.get("niche_id"):
                a.niche_id = int(f["niche_id"])
            if "daily_cap" in f:
                a.daily_cap = int(f["daily_cap"] or 3)
            if "language" in f:
                from ..translate import LANGUAGES

                a.language = f["language"] if f["language"] in LANGUAGES else ""
            if "active_present" in f:
                a.active = f.get("active") == "on"
            s.add(a)
        s.commit()
    return _back(request)


@app.get("/accounts/{account_id}/connect")
def connect_account(account_id: int):
    from ..publish.youtube import auth_url

    acct = _get(Account, account_id)
    if acct.publisher != "youtube_api":
        raise HTTPException(400, "Only YouTube API accounts use OAuth here")
    try:
        return RedirectResponse(auth_url(account_id))
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.get("/oauth/google/callback")
def google_callback(request: Request, state: str = "", error: str = ""):
    from ..publish.youtube import finish_auth

    def drop_placeholder() -> None:
        try:
            aid = int(state.removeprefix("acct"))
        except ValueError:
            return
        with session() as s:
            a = s.get(Account, aid)
            if a is not None and not a.token_file:
                s.delete(a)
                s.commit()

    if error:
        drop_placeholder()
        return RedirectResponse(f"/connections?err=Google+sign-in+cancelled+({error})", status_code=303)
    try:
        account_id, token_path, title, channel_id, avatar = finish_auth(state, str(request.url))
    except Exception as e:
        drop_placeholder()
        return RedirectResponse(f"/connections?err=Google+sign-in+failed:+{str(e)[:150]}", status_code=303)
    with session() as s:
        a = s.get(Account, account_id)
        a.token_file = str(token_path)
        a.external_id, a.avatar = channel_id or a.external_id, avatar or a.avatar
        if title:
            a.handle = title
        s.add(a)
        s.commit()
    return RedirectResponse("/connections?connected=youtube", status_code=303)


@app.post("/niches/{niche_id}/discover")
def run_discover(request: Request, niche_id: int):
    enqueue("discover", niche_id)
    return _back(request)


@app.post("/niches/{niche_id}/live-search")
def live_search(request: Request, niche_id: int):
    from ..discovery import find_live_now

    report = find_live_now(niche_id)
    log.info("live search: %s", report)
    return _back(request)


@app.post("/niches/{niche_id}/sources")
async def add_source(request: Request, niche_id: int):
    f = await _form(request)
    from ..pipeline import clean_input

    url = clean_input(f.get("url", ""))
    if not url:
        raise HTTPException(400, "url required")
    platform = next((p for p in ("youtube", "twitch", "kick") if p in url or (p == "youtube" and "youtu.be" in url)), "other")
    with session() as s:
        src = s.exec(select(Source).where(Source.niche_id == niche_id, Source.url == url)).first()
        if src is None:
            src = Source(niche_id=niche_id, url=url, platform=platform, discovered_via="manual",
                         creator_id=int(f["creator_id"]) if f.get("creator_id") else None,
                         meta_json=json.dumps({"rights": f.get("rights", "unverified")}))
            s.add(src)
            s.commit()
            s.refresh(src)
    if platform == "youtube" and not src.creator_id:
        from ..permissions import mark_creative_commons

        mark_creative_commons(niche_id)  # free: a video licensed Creative Commons can be posted with credit
        src = _get(Source, src.id)
    if f.get("analyze", "on") == "on":
        src.status = "queued"
        with session() as s:
            s.add(src)
            s.commit()
        enqueue("analyze_source", src.id)
    return RedirectResponse(f"/sources/{src.id}", status_code=303)


# --- Sources & clip review -------------------------------------------------------


@app.post("/sources/{source_id}/analyze")
def analyze(request: Request, source_id: int):
    with session() as s:
        src = s.get(Source, source_id)
        src.status, src.error = "queued", ""
        s.add(src)
        s.commit()
    enqueue("analyze_source", source_id)
    return _back(request)


@app.post("/sources/{source_id}/skip")
def skip(request: Request, source_id: int):
    with session() as s:
        src = s.get(Source, source_id)
        src.status = "skipped" if src.status != "skipped" else "new"
        s.add(src)
        s.commit()
    return _back(request)


@app.get("/sources/{source_id}")
def source_page(request: Request, source_id: int):
    src = _get(Source, source_id)
    with session() as s:
        clips = s.exec(select(Clip).where(Clip.source_id == source_id).order_by(Clip.status == "rejected", Clip.score.desc())).all()
        creator = s.get(Creator, src.creator_id) if src.creator_id else None
        niche = s.get(Niche, src.niche_id)
        jobs = s.exec(select(Job).where(Job.kind == "analyze_source", Job.ref_id == source_id).order_by(Job.id.desc()).limit(1)).all()
        rehooking = {j.ref_id for j in s.exec(select(Job).where(Job.kind == "rehook_clip", Job.status.in_(("pending", "running")),
                                                                 Job.ref_id.in_([c.id for c in clips]))).all()}
    return templates.TemplateResponse(request, "source.html", {
        "rehooking": rehooking,
        "src": src, "clips": clips, "creator": creator, "niche": niche, "embed": embed_info(src), "job": jobs[0] if jobs else None,
        "spent": costs.spent_on_source(source_id),
        "carousels": _carousels_for(source_id),
    })


def _carousels_for(source_id: int) -> list:
    with session() as s:
        return s.exec(select(Carousel).where(Carousel.source_id == source_id).order_by(Carousel.id.desc())).all()


@app.post("/sources/{source_id}/clips")
async def add_manual_clip(request: Request, source_id: int):
    f = await _form(request)
    src = _get(Source, source_id)
    creator = _get(Creator, src.creator_id) if src.creator_id else None
    with session() as s:
        s.add(Clip(source_id=source_id, start=parse_ts(f["start"]), end=parse_ts(f["end"]), title=f.get("title", ""),
                   hook=f.get("hook", ""), origin="manual", score=50, layout=creator.default_layout if creator else "auto"))
        s.commit()
    return _back(request)


@app.post("/sources/{source_id}/approve-top")
async def approve_top(request: Request, source_id: int):
    f = await _form(request)
    n = int(f.get("n") or 3)
    with session() as s:
        clips = s.exec(select(Clip).where(Clip.source_id == source_id, Clip.status == "suggested").order_by(Clip.score.desc()).limit(n)).all()
        for c in clips:
            c.status = "approved"
            s.add(c)
        s.commit()
    for c in clips:
        enqueue("render_clip", c.id)
    return _back(request)


@app.post("/clips/{clip_id}/translate")
def translate_clip(request: Request, clip_id: int):
    _get(Clip, clip_id)
    enqueue("translate_clip", clip_id, priority=5)
    return _back(request)


@app.post("/clips/{clip_id}/rehook")
def rehook_clip(request: Request, clip_id: int):
    _get(Clip, clip_id)
    enqueue("rehook_clip", clip_id, priority=5)
    return _back(request)


@app.post("/clips/{clip_id}")
async def update_clip(request: Request, clip_id: int):
    f = await _form(request)
    action = f.get("action", "save")
    with session() as s:
        c = s.get(Clip, clip_id)
        from ..pipeline import clip_hooks

        old_hooks = clip_hooks(c)
        if "alt_hooks" in f:  # browsers send CRLF; store one clean hook per line
            f["alt_hooks"] = "\n".join(h.strip() for h in f["alt_hooks"].splitlines() if h.strip())
        for k in ("title", "hook", "context_note", "caption_text", "hashtags", "layout", "caption_style", "emphasis",
                  "alt_hooks"):
            if k in f:
                setattr(c, k, f[k])
        if clip_hooks(c)[1:] != old_hooks[1:]:
            from ..pipeline import drop_variant_renders

            drop_variant_renders(clip_id)
        if f.get("start"):
            c.start = parse_ts(f["start"])
        if f.get("end"):
            c.end = parse_ts(f["end"])
        if "crop_x" in f:
            c.crop_x = float(f["crop_x"] or 0.5)
        if "captions_present" in f:
            c.captions = f.get("captions") == "on"
            c.tighten = f.get("tighten") == "on"
            c.zoom = f.get("zoom") == "on"
        if action == "approve":
            c.status = "approved"
        elif action == "reject":
            c.status = "rejected"
        elif action == "restore":
            c.status = "suggested"
        s.add(c)
        s.commit()
    if action in ("approve", "rerender"):
        enqueue("render_clip", clip_id)
    return _back(request)


# --- Publish queue & posts ----------------------------------------------------------


@app.get("/queue")
def queue(request: Request, err: str = "", ok: str = ""):
    with session() as s:
        clips = s.exec(select(Clip).where(Clip.status.in_(("approved", "rendering", "rendered", "failed"))).order_by(Clip.id.desc()).limit(60)).all()
        sources = {x.id: x for x in s.exec(select(Source).where(Source.id.in_([c.source_id for c in clips]))).all()}
        creators = {x.id: x for x in s.exec(select(Creator)).all()}
        accounts = s.exec(select(Account).where(Account.active == True)).all()  # noqa: E712
        posts = s.exec(select(Post).where(Post.clip_id.in_([c.id for c in clips]))).all()
    posted: dict[int, list[Post]] = {}
    for p in posts:
        posted.setdefault(p.clip_id, []).append(p)
    with session() as s:
        niches = {n.id: n for n in s.exec(select(Niche)).all()}
    unposted = [c for c in clips if c.status == "rendered" and c.id not in posted]
    from .. import translate

    niche_langs: dict[int, set] = {}
    for a in accounts:
        if translate.needs_translation(a.language):
            niche_langs.setdefault(a.niche_id, set()).add(a.language)
    with session() as s:
        translating = {j.ref_id for j in s.exec(select(Job).where(Job.kind == "translate_clip", Job.status.in_(("pending", "running")))).all()}
    langs: dict[int, dict] = {}
    for c in clips:
        if c.status != "rendered":
            continue
        have = translate.existing(c.id)
        src = sources.get(c.source_id)
        missing = sorted(niche_langs.get(src.niche_id, set()) - set(have)) if src else []
        if have or missing:
            langs[c.id] = {"have": {k: _media_url(str(v)) for k, v in have.items()}, "missing": missing,
                           "cost": translate.estimate(c.duration) * len(missing), "busy": c.id in translating}
    from ..pipeline import rendered_seconds
    from ..rules import parse, problems

    rule_notes: dict[int, dict] = {}
    for c in clips:
        src = sources.get(c.source_id)
        cr = creators.get(src.creator_id) if src and src.creator_id else None
        r = parse(cr.campaign_rules if cr else "")
        if c.status == "rendered" and not r.empty:
            secs = rendered_seconds(c) if (r.min_seconds or r.max_seconds) else c.duration
            rule_notes[c.id] = {"summary": r.summary(), "issues": problems(r, secs)}
    return templates.TemplateResponse(request, "queue.html", {
        "langs": langs, "rule_notes": rule_notes,
        "clips": clips, "sources": sources, "creators": creators, "accounts": accounts, "posted": posted,
        "amap": {a.id: a for a in accounts}, "err": err, "ok": ok, "niches": niches, "unposted": unposted,
    })


def _parse_when(when: str):
    """'' = now, 'auto' = each account's next free slot, else an ISO time with offset from the browser."""
    when = (when or "").strip()
    if not when:
        return utcnow()
    if when == "auto":
        return "auto"
    d = datetime.fromisoformat(when)
    return (d if d.tzinfo else d.astimezone()).astimezone(timezone.utc)


def _create_posts(account_ids: list[int], when, clip_id: int = 0, carousel_id: int | None = None, trial: bool = False,
                  ab: bool = False) -> int:
    from ..pipeline import clip_hooks
    from ..schedule import clip_times, next_slot, stagger_for

    avoid = clip_times(clip_id) if clip_id else []
    gap = stagger_for(len(account_ids))
    n_hooks = 1
    if ab and clip_id:
        with session() as s:
            clip = s.get(Clip, clip_id)
        n_hooks = len(clip_hooks(clip)) if clip else 1
    made = 0
    for i, aid in enumerate(account_ids):
        with session() as s:
            a = s.get(Account, aid)
            if a is None:
                continue
            run_after = next_slot(a.id, a.daily_cap, avoid=avoid, avoid_gap=gap) if when == "auto" else when
            avoid.append(run_after)
            p = Post(clip_id=clip_id, carousel_id=carousel_id, account_id=aid, scheduled_at=run_after,
                     trial=trial and a.platform == "instagram", hook_variant=i % n_hooks if n_hooks > 1 else 0)
            s.add(p)
            s.commit()
            s.refresh(p)
        enqueue("publish_post", p.id, run_after=run_after)
        made += 1
    return made


@app.post("/clips/{clip_id}/publish")
async def publish_clip(request: Request, clip_id: int):
    form = await request.form()
    account_ids = [int(x) for x in form.getlist("account_id")]
    if not account_ids:
        return RedirectResponse(f"/queue?err=Pick+at+least+one+account#clip{clip_id}", status_code=303)
    n = _create_posts(account_ids, _parse_when(str(form.get("when") or "")), clip_id=clip_id,
                      trial=form.get("trial") == "on", ab=form.get("ab") == "on")
    return RedirectResponse(f"/queue?ok={n}+post(s)+scheduled#clip{clip_id}", status_code=303)


@app.post("/carousels/{cid}/publish")
async def publish_carousel(request: Request, cid: int):
    form = await request.form()
    account_ids = [int(x) for x in form.getlist("account_id")]
    if not account_ids:
        return RedirectResponse(f"/carousels/{cid}?err=Pick+at+least+one+Instagram+account", status_code=303)
    n = _create_posts(account_ids, _parse_when(str(form.get("when") or "")), carousel_id=cid)
    return RedirectResponse(f"/carousels/{cid}?ok={n}+post(s)+scheduled", status_code=303)


@app.post("/queue/auto-schedule")
async def auto_schedule_all(request: Request):
    """Mass posting: every rendered clip that has no posts yet -> next free slots on the chosen accounts."""
    from ..autopilot import schedule_clip

    form = await request.form()
    account_ids = [int(x) for x in form.getlist("account_id")]
    with session() as s:
        accounts = [a for a in (s.get(Account, i) for i in account_ids) if a]
        posted_ids = {p.clip_id for p in s.exec(select(Post)).all()}
        clips = s.exec(select(Clip).where(Clip.status == "rendered")).all()
    if not accounts:
        return RedirectResponse("/queue?err=Pick+at+least+one+account", status_code=303)
    made = 0
    for c in clips:
        if c.id not in posted_ids:
            made += len(schedule_clip(c.id, accounts, auto=False, trial=form.get("trial") == "on", ab=form.get("ab") == "on"))
    return RedirectResponse(f"/queue?ok={made}+post(s)+spread+across+your+pages", status_code=303)


CSV_COLUMNS = ["posted (local time)", "status", "platform", "account", "niche", "creator", "rights", "title", "hook",
               "link", "views", "likes", "rate per 1k ($)", "est. earned ($)", "submitted", "paid ($)", "post id"]


def posts_csv_rows(campaign_only: bool = False) -> list[list]:
    from ..stats import creator_for_post, earnings

    with session() as s:
        posts = s.exec(select(Post).where(Post.status.in_(("posted", "exported"))).order_by(Post.posted_at)).all()
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_({p.clip_id for p in posts}))).all()}
        cars = {c.id: c for c in s.exec(select(Carousel).where(Carousel.id.in_({p.carousel_id for p in posts if p.carousel_id}))).all()}
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
        niches = {n.id: n for n in s.exec(select(Niche)).all()}
    cache: dict = {}
    rows = []
    for p in posts:
        creator = creator_for_post(p, cache)
        if campaign_only and not (creator and creator.rights == "campaign"):
            continue
        a = accounts.get(p.account_id)
        item = cars.get(p.carousel_id) if p.carousel_id else clips.get(p.clip_id)
        when = p.posted_at.astimezone().strftime("%Y-%m-%d %H:%M") if p.posted_at else ""
        rows.append([when, p.status, a.platform if a else "", a.handle if a else "", niches[a.niche_id].name if a and a.niche_id in niches else "",
                     creator.name if creator else "", creator.rights if creator else "", item.title if item else "",
                     p.hook_used or (getattr(item, "hook", "") if item else ""), p.external_url, p.views, p.likes,
                     creator.cpm_usd if creator and creator.rights == "campaign" else "", round(earnings(p, cache), 2),
                     "yes" if p.submitted else "", p.paid_usd or "", p.id])
    return rows


@app.get("/posts/export.csv")
def posts_csv(campaign: int = 0):
    import csv
    import io

    from fastapi.responses import Response

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in posts_csv_rows(bool(campaign)):
        w.writerow(["'" + c if isinstance(c, str) and c[:1] in ("=", "+", "-", "@") else c for c in r])  # no formulas in Excel
    name = f"clipmachine-{'campaign-' if campaign else ''}posts-{datetime.now().strftime('%Y-%m-%d')}.csv"
    return Response("\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.get("/posts")
def posts_page(request: Request):
    with session() as s:
        posts = s.exec(select(Post).order_by(Post.id.desc()).limit(200)).all()
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_([p.clip_id for p in posts]))).all()}
        cars = {c.id: c for c in s.exec(select(Carousel).where(Carousel.id.in_([p.carousel_id for p in posts if p.carousel_id]))).all()}
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
    exports, zips = {}, {}
    for p in posts:
        if p.carousel_id and p.carousel_id in cars and cars[p.carousel_id].export_path:
            zips[p.id] = _media_url(cars[p.carousel_id].export_path)
        elif p.status == "exported":
            a = accounts.get(p.account_id)
            from ..publish.manual import _slug

            folder = f"{a.platform}_{_slug(a.handle)}" if a else ""
            exports[p.id] = f"/media/exports/{folder}/post{p.id}_clip{p.clip_id}"
    from ..stats import earnings

    cache: dict = {}
    earn = {p.id: earnings(p, cache) for p in posts if p.views}
    return templates.TemplateResponse(request, "posts.html", {"posts": posts, "clips": clips, "accounts": accounts,
                                                              "exports": exports, "cars": cars, "zips": zips, "earn": earn})


@app.post("/posts/{post_id}")
async def update_post(request: Request, post_id: int):
    f = await _form(request)
    with session() as s:
        p = s.get(Post, post_id)
        if f.get("external_url"):
            p.external_url = f["external_url"]
            p.status = "posted"
        if f.get("views"):
            p.views = int(f["views"])
        if f.get("action") == "retry":
            p.status, p.error = "queued", ""
            enqueue("publish_post", p.id)
        s.add(p)
        s.commit()
    return _back(request, "/posts")


@app.get("/jobs")
def jobs_page(request: Request):
    with session() as s:
        jobs = s.exec(select(Job).order_by(Job.id.desc()).limit(200)).all()
    return templates.TemplateResponse(request, "jobs.html", {"jobs": jobs})


@app.post("/jobs/{job_id}/retry")
def retry_job(request: Request, job_id: int):
    with session() as s:
        j = s.get(Job, job_id)
        j.status, j.attempts, j.run_after = "pending", 0, utcnow()
        s.add(j)
        s.commit()
    return _back(request, "/jobs")


# --- Live clipping -------------------------------------------------------------------


def _live_clips(limit: int = 30) -> list[dict]:
    with session() as s:
        caps = s.exec(select(Source).where(Source.kind == "capture").order_by(Source.id.desc()).limit(limit)).all()
        clips = s.exec(select(Clip).where(Clip.source_id.in_([c.id for c in caps]))).all() if caps else []
    by_src = {c.source_id: c for c in clips}
    out = []
    for cap in caps:
        clip = by_src.get(cap.id)
        out.append({
            "source_id": cap.id, "title": cap.title, "trigger": cap.meta.get("detail", ""), "kind": cap.meta.get("trigger_kind", ""),
            "source_status": cap.status, "error": cap.error, "clip_id": clip.id if clip else None,
            "clip_status": clip.status if clip else None, "clip_title": clip.title if clip else "",
            "created": cap.created_at.isoformat(),
        })
    return out


@app.get("/live")
def live_page(request: Request):
    from ..live.manager import read_status

    with session() as s:
        watch = s.exec(select(Creator).where(Creator.live_clip == True)).all()  # noqa: E712
        events = s.exec(select(LiveEvent).order_by(LiveEvent.id.desc()).limit(25)).all()
        live_srcs = {x.id: x for x in s.exec(select(Source).where(Source.id.in_([e.source_id for e in events]))).all()} if events else {}
    return templates.TemplateResponse(request, "live.html", {
        "status": read_status(), "watch": watch, "events": events, "live_srcs": live_srcs, "clips": _live_clips(),
        "max_streams": os.environ.get("CM_LIVE_MAX_STREAMS", "3"),
        "per_live": costs.estimate_live_moment(), "live_today": costs.spent_today("live"),
    })


@app.get("/api/live")
def api_live():
    from ..live.manager import read_status

    return {"status": read_status(), "clips": _live_clips(15)}


@app.post("/live/{source_id}/clip")
async def clip_that(request: Request, source_id: int):
    f = await _form(request)
    seconds = max(10.0, min(180.0, float(f.get("seconds") or 60)))
    with session() as s:
        s.add(LiveEvent(source_id=source_id, kind="manual", at=utcnow(), pre_roll=seconds, post_roll=3.0,
                        score=100, detail=f"manual: last {int(seconds)}s"))
        s.commit()
    return _back(request, "/live")


# --- Carousels --------------------------------------------------------------------------


def _restamp_carousel(carousel_id: int, all_images: bool = True) -> None:
    """Slide numbers (2/7) are drawn on the images: after adding/removing/moving slides re-render the stills."""
    with session() as s:
        for sl in s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == carousel_id)).all():
            if all_images and sl.kind != "clip":
                sl.status = "pending"
                s.add(sl)
        s.commit()
    enqueue("render_carousel", carousel_id, requeue=True)


def _renumber(s, carousel_id: int) -> None:
    rows = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == carousel_id).order_by(CarouselSlide.position)).all()
    for i, r in enumerate(rows, 1):
        r.position = i
        s.add(r)


@app.post("/sources/{source_id}/carousel")
def make_carousel(source_id: int):
    src = _get(Source, source_id)
    with session() as s:
        ig = s.exec(select(Account).where(Account.niche_id == src.niche_id, Account.platform == "instagram")).first()
        car = Carousel(niche_id=src.niche_id, source_id=src.id, title=src.title, handle=ig.handle if ig else "")
        s.add(car)
        s.commit()
        s.refresh(car)
    enqueue("plan_carousel", car.id)
    return RedirectResponse(f"/carousels/{car.id}", status_code=303)


@app.get("/carousels")
def carousels_page(request: Request):
    with session() as s:
        cars = s.exec(select(Carousel).order_by(Carousel.id.desc()).limit(100)).all()
        srcs = {x.id: x for x in s.exec(select(Source).where(Source.id.in_([c.source_id for c in cars]))).all()} if cars else {}
        covers = {}
        for c in cars:
            first = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == c.id).order_by(CarouselSlide.position)).first()
            covers[c.id] = first
    return templates.TemplateResponse(request, "carousels.html", {"cars": cars, "srcs": srcs, "covers": covers})


@app.get("/carousels/{cid}")
def carousel_page(request: Request, cid: int):
    car = _get(Carousel, cid)
    with session() as s:
        slides = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == cid).order_by(CarouselSlide.position)).all()
        src = s.get(Source, car.source_id)
        creator = s.get(Creator, src.creator_id) if src and src.creator_id else None
    with session() as s:
        accounts = s.exec(select(Account).where(Account.active == True)).all()  # noqa: E712
        niches = {n.id: n for n in s.exec(select(Niche)).all()}
        posts = s.exec(select(Post).where(Post.carousel_id == cid)).all()
    return templates.TemplateResponse(request, "carousel.html", {
        "car": car, "slides": slides, "src": src, "creator": creator, "spent": costs.spent_on_source(car.source_id),
        "zip_url": _media_url(car.export_path) if car.export_path else "", "accounts": accounts, "niches": niches,
        "posts": posts, "amap": {a.id: a for a in accounts},
    })


@app.post("/carousels/{cid}")
async def update_carousel(request: Request, cid: int):
    f = await _form(request)
    action = f.get("action", "save")
    if action == "delete":
        with session() as s:
            for sl in s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == cid)).all():
                s.delete(sl)
            s.delete(s.get(Carousel, cid))
            s.commit()
        return RedirectResponse("/carousels", status_code=303)
    with session() as s:
        car = s.get(Carousel, cid)
        style_changed = any(k in f and f[k] != getattr(car, k) for k in ("handle", "accent"))
        for k in ("title", "caption_text", "hashtags", "handle", "accent", "post_url"):
            if k in f:
                setattr(car, k, f[k])
        if action == "export":
            car.error = ""
        s.add(car)
        s.commit()
    if action == "replan":
        enqueue("plan_carousel", cid)
    elif action == "rerender" or style_changed:
        with session() as s:
            for sl in s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == cid)).all():
                sl.status = "pending"
                s.add(sl)
            s.commit()
        enqueue("render_carousel", cid, requeue=True)
    elif action == "export":
        from ..carousel import export_carousel

        try:
            export_carousel(cid)
        except (PermissionError, RuntimeError) as e:
            with session() as s:
                car = s.get(Carousel, cid)
                car.error = str(e)
                s.add(car)
                s.commit()
    return RedirectResponse(f"/carousels/{cid}", status_code=303)


@app.post("/slides/{sid}")
async def update_slide(request: Request, sid: int):
    f = await _form(request)
    action = f.get("action", "save")
    with session() as s:
        sl = s.get(CarouselSlide, sid)
        if sl is None:
            raise HTTPException(404)
        cid = sl.carousel_id
        if action == "delete":
            s.delete(sl)
            s.commit()
            _renumber(s, cid)
            s.commit()
            _restamp_carousel(cid)
            return RedirectResponse(f"/carousels/{cid}", status_code=303)
        if action in ("up", "down"):
            rows = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == cid).order_by(CarouselSlide.position)).all()
            i = next(k for k, r in enumerate(rows) if r.id == sid)
            j = i - 1 if action == "up" else i + 1
            if 0 <= j < len(rows):
                rows[i].position, rows[j].position = rows[j].position, rows[i].position
                s.add(rows[i])
                s.add(rows[j])
                s.commit()
                _restamp_carousel(cid)
            return RedirectResponse(f"/carousels/{cid}#slide{sid}", status_code=303)
        for k in ("headline", "body", "kind"):
            if k in f:
                setattr(sl, k, f[k])
        if f.get("start"):
            sl.start = parse_ts(f["start"])
        if f.get("end"):
            sl.end = parse_ts(f["end"])
        if sl.kind == "clip" and not (3 <= sl.end - sl.start <= 60):
            sl.end = sl.start + min(60.0, max(3.0, sl.end - sl.start))
        sl.status, sl.error = "pending", ""
        s.add(sl)
        s.commit()
    enqueue("render_carousel", cid, requeue=True)
    return RedirectResponse(f"/carousels/{cid}#slide{sid}", status_code=303)


@app.post("/carousels/{cid}/slides")
async def add_slide(request: Request, cid: int):
    f = await _form(request)
    with session() as s:
        rows = s.exec(select(CarouselSlide).where(CarouselSlide.carousel_id == cid).order_by(CarouselSlide.position)).all()
        pos = rows[-1].position if rows and rows[-1].kind == "cta" else len(rows) + 1  # keep the CTA last
        for r in rows:
            if r.position >= pos:
                r.position += 1
                s.add(r)
        start = parse_ts(f.get("start") or "0")
        end = parse_ts(f["end"]) if f.get("end") else start + 15
        s.add(CarouselSlide(carousel_id=cid, position=pos, kind=f.get("kind", "quote"), start=start, end=end,
                            headline=f.get("headline", ""), body=f.get("body", "")))
        s.commit()
    _restamp_carousel(cid)
    return RedirectResponse(f"/carousels/{cid}", status_code=303)


# --- Connections ----------------------------------------------------------------------------


@app.get("/connections")
def connections(request: Request, meta: str = "", niche_id: int | None = None, err: str = "", connected: str = ""):
    from ..publish import meta as meta_pub
    from ..publish import tiktok as tiktok_pub
    from ..publish.youtube import client_config

    with session() as s:
        accounts = s.exec(select(Account).order_by(Account.platform, Account.id)).all()
        niches = s.exec(select(Niche).order_by(Niche.id)).all()
    try:
        google_ready = client_config() is not None
    except (ValueError, OSError):
        google_ready = False
    known = {(a.platform, a.external_id) for a in accounts if a.external_id}
    found = [dict(f, already=(f["platform"], f["external_id"]) in known) for f in meta_pub.found_pages.get(meta, [])]
    return templates.TemplateResponse(request, "connections.html", {
        "accounts": accounts, "niches": niches, "nmap": {n.id: n for n in niches}, "google_ready": google_ready,
        "meta_ready": meta_pub.configured(), "found": found, "meta_state": meta, "err": err, "connected": connected,
        "tiktok_ready": tiktok_pub.configured(), "tiktok_mode": tiktok_pub.mode(), "redirect_tiktok": tiktok_pub.redirect_uri(),
        "default_niche": niche_id or (niches[0].id if niches else None), "redirect_meta": meta_pub.redirect_uri(),
        "redirect_google": settings.base_url.rstrip("/") + "/oauth/google/callback",
    })


@app.post("/connections/youtube")
async def connect_youtube(request: Request):
    f = await _form(request)
    with session() as s:
        a = Account(niche_id=int(f["niche_id"]), platform="youtube", handle="YouTube (connecting...)", publisher="youtube_api",
                    daily_cap=int(f.get("daily_cap") or 3))
        s.add(a)
        s.commit()
        s.refresh(a)
    return RedirectResponse(f"/accounts/{a.id}/connect", status_code=303)


@app.get("/connections/tiktok")
def connect_tiktok(niche_id: int):
    from urllib.parse import quote

    from ..publish.tiktok import TikTokError, login_url

    try:
        return RedirectResponse(login_url(niche_id))
    except TikTokError as e:
        return RedirectResponse(f"/connections?err={quote(str(e))}", status_code=303)


@app.get("/oauth/tiktok/callback")
def tiktok_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    from urllib.parse import quote

    from ..publish.tiktok import finish_login, retry_login_without_extras

    if error or not code:
        if "scope" in f"{error} {error_description}".lower():  # the app lacks an optional permission: ask without it
            again = retry_login_without_extras(state)
            if again:
                return RedirectResponse(again, status_code=303)
        why = quote(f"TikTok login cancelled: {error_description or error or 'no code'}")
        return RedirectResponse(f"/connections?err={why}", status_code=303)
    try:
        account, created = finish_login(code, state)
    except Exception as e:  # noqa: BLE001 - network or TikTok error: show it instead of a crash page
        return RedirectResponse(f"/connections?err={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/connections?connected={quote(account.handle)}+on+TikTok", status_code=303)


@app.post("/accounts/{account_id}/test")
def test_account(account_id: int):
    from urllib.parse import quote

    from ..publish.check import test_account as run_test

    ok, msg = run_test(_get(Account, account_id))
    return RedirectResponse(f"/connections?{'ok' if ok else 'err'}={quote(msg)}#acc{account_id}", status_code=303)


@app.get("/connections/meta")
def connect_meta(niche_id: int):
    from ..publish.meta import MetaError, login_url

    try:
        return RedirectResponse(login_url(niche_id))
    except MetaError as e:
        return RedirectResponse(f"/connections?err={str(e)}", status_code=303)


@app.get("/oauth/meta/callback")
def meta_callback(code: str = "", state: str = "", error_description: str = "", error: str = ""):
    from ..publish.meta import MetaError, finish_login

    if error or not code:
        from urllib.parse import quote

        return RedirectResponse(f"/connections?err={quote('Facebook login cancelled: ' + (error_description or error))}",
                                status_code=303)
    try:
        state, niche_id = finish_login(code, state)
    except Exception as e:  # noqa: BLE001 - network or Meta error: show it instead of a crash page
        from urllib.parse import quote

        return RedirectResponse(f"/connections?err={quote(str(e))}", status_code=303)
    return RedirectResponse(f"/connections?meta={state}&niche_id={niche_id}", status_code=303)


@app.post("/connections/meta/add")
async def add_meta_pages(request: Request):
    from ..publish import meta as meta_pub

    form = await request.form()
    state = str(form.get("state") or "")
    niche_id = int(form.get("niche_id") or 0)
    chosen = set(form.getlist("pick"))
    added = 0
    for f in meta_pub.found_pages.get(state, []):
        key = f"{f['platform']}:{f['external_id']}"
        if key not in chosen:
            continue
        with session() as s:
            a = s.exec(select(Account).where(Account.platform == f["platform"], Account.external_id == f["external_id"])).first()
            if a is None:
                a = Account(niche_id=niche_id, platform=f["platform"], handle=f["handle"], daily_cap=3)
            a.publisher = "meta_instagram" if f["platform"] == "instagram" else "meta_facebook"
            a.access_token, a.external_id, a.page_id = f["token"], f["external_id"], f["page_id"]
            a.avatar, a.handle, a.active = f.get("avatar", ""), f["handle"], True
            s.add(a)
            s.commit()
        added += 1
    meta_pub.found_pages.pop(state, None)
    return RedirectResponse(f"/connections?connected={added}+page(s)", status_code=303)


@app.post("/connections/manual")
async def add_manual_account(request: Request):
    f = await _form(request)
    if not f.get("handle"):
        return RedirectResponse("/connections?err=Handle+required", status_code=303)
    with session() as s:
        s.add(Account(niche_id=int(f["niche_id"]), platform=f.get("platform", "tiktok"), handle=f["handle"],
                      publisher="manual", daily_cap=int(f.get("daily_cap") or 3)))
        s.commit()
    return RedirectResponse("/connections?connected=1+page", status_code=303)


# --- Autopilot & bulk ----------------------------------------------------------------------


@app.post("/niches/{niche_id}/autopilot")
async def save_autopilot(request: Request, niche_id: int):
    f = await _form(request)
    with session() as s:
        n = s.get(Niche, niche_id)
        n.autopilot = f.get("autopilot") == "on"
        n.auto_publish = f.get("auto_publish") == "on"
        n.auto_min_score = max(0, min(100, int(f.get("auto_min_score") or 75)))
        n.auto_per_source = max(1, min(10, int(f.get("auto_per_source") or 3)))
        n.auto_daily_analyses = max(0, min(200, int(f.get("auto_daily_analyses") or 10)))
        s.add(n)
        s.commit()
    if f.get("autopilot") == "on":
        from ..worker import _last_autopilot

        _last_autopilot[0] = 0.0  # run on the next worker pass
    return _back(request)


@app.post("/niches/{niche_id}/min-score")
async def set_min_score(request: Request, niche_id: int):
    f = await _form(request)
    with session() as s:
        n = s.get(Niche, niche_id)
        n.auto_min_score = max(0, min(100, int(f.get("score") or n.auto_min_score)))
        s.add(n)
        s.commit()
    return _back(request)


@app.post("/niches/{niche_id}/analyze-all")
def analyze_all(request: Request, niche_id: int):
    """Analyze every new video from creators you have rights to."""
    with session() as s:
        creators = {c.id: c for c in s.exec(select(Creator).where(Creator.niche_id == niche_id)).all()}
        rows = s.exec(select(Source).where(Source.niche_id == niche_id, Source.status == "new",
                                           Source.kind.in_(("vod", "upload", "clip")))).all()
        from ..pipeline import source_rights

        ids = []
        for src in rows:
            if source_rights(src, creators.get(src.creator_id)) in RIGHTS:
                src.status = "queued"
                s.add(src)
                ids.append(src.id)
        s.commit()
    for i in ids:
        enqueue("analyze_source", i)
    return _back(request)


@app.post("/sources/{source_id}/approve-above")
async def approve_above(request: Request, source_id: int):
    f = await _form(request)
    floor = float(f.get("min_score") or 70)
    with session() as s:
        clips = s.exec(select(Clip).where(Clip.source_id == source_id, Clip.status == "suggested", Clip.score >= floor)).all()
        for c in clips:
            c.status = "approved"
            s.add(c)
        s.commit()
    for c in clips:
        enqueue("render_clip", c.id)
    return _back(request)


# --- Campaigns ----------------------------------------------------------------------------


def _campaign_rows() -> list[dict]:
    from ..stats import creator_for_post

    with session() as s:
        creators = s.exec(select(Creator).where(Creator.rights == "campaign")).all()
        niches = {n.id: n for n in s.exec(select(Niche)).all()}
        posts = s.exec(select(Post).where(Post.status.in_(("posted", "exported"))).order_by(Post.id.desc())).all()
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_([p.clip_id for p in posts]))).all()}
        cars = {c.id: c for c in s.exec(select(Carousel).where(Carousel.id.in_([p.carousel_id for p in posts if p.carousel_id]))).all()}
    cache: dict = {}
    by_creator: dict[int, list[Post]] = {}
    for p in posts:
        c = creator_for_post(p, cache)
        if c and c.rights == "campaign":
            by_creator.setdefault(c.id, []).append(p)
    rows = []
    for c in creators:
        ps = by_creator.get(c.id, [])
        earned = sum(p.views for p in ps) / 1000 * (c.cpm_usd or 0)
        rows.append({
            "creator": c, "niche": niches.get(c.niche_id), "posts": ps, "views": sum(p.views for p in ps),
            "earned": earned, "paid": sum(p.paid_usd for p in ps), "submitted": sum(1 for p in ps if p.submitted),
            "unsubmitted": [p for p in ps if not p.submitted and p.external_url],
            "missing_link": [p for p in ps if not p.external_url], "accounts": accounts, "clips": clips, "cars": cars,
        })
    return sorted(rows, key=lambda r: (-r["earned"], r["creator"].name))


@app.get("/campaigns")
def campaigns_page(request: Request):
    rows = _campaign_rows()
    totals = {k: sum(r[k] for r in rows) for k in ("views", "earned", "paid")}
    return templates.TemplateResponse(request, "campaigns.html", {"rows": rows, "totals": totals})


@app.post("/posts/{post_id}/campaign")
async def post_campaign(request: Request, post_id: int):
    f = await _form(request)
    with session() as s:
        p = s.get(Post, post_id)
        if "submitted_present" in f:
            p.submitted = f.get("submitted") == "on"
        if f.get("paid_usd") not in (None, ""):
            p.paid_usd = float(f["paid_usd"])
        if f.get("views"):
            p.views = int(f["views"])
        if f.get("external_url"):
            p.external_url = f["external_url"]
        s.add(p)
        s.commit()
    return _back(request, "/campaigns")


@app.post("/campaigns/{creator_id}/submit-all")
def campaign_submit_all(request: Request, creator_id: int):
    for row in _campaign_rows():
        if row["creator"].id == creator_id:
            with session() as s:
                for p in row["unsubmitted"]:
                    rp = s.get(Post, p.id)
                    rp.submitted = True
                    s.add(rp)
                s.commit()
    return _back(request, "/campaigns")


# --- Calendar ---------------------------------------------------------------------------------


@app.get("/calendar")
def calendar_page(request: Request, week: str = ""):
    from datetime import date, timedelta

    today = datetime.now().astimezone().date()
    try:
        start = date.fromisoformat(week) if week else today - timedelta(days=today.weekday())
    except ValueError:
        start = today - timedelta(days=today.weekday())
    start = start - timedelta(days=start.weekday())
    lo = datetime.combine(start, datetime.min.time()).astimezone()
    hi = lo + timedelta(days=7)
    with session() as s:
        posts = s.exec(select(Post).where(Post.status.not_in(("cancelled",)))).all()
        accounts = {a.id: a for a in s.exec(select(Account)).all()}
        clips = {c.id: c for c in s.exec(select(Clip).where(Clip.id.in_([p.clip_id for p in posts]))).all()}
        cars = {c.id: c for c in s.exec(select(Carousel)).all()}
    days = [{"date": start + timedelta(days=i), "items": []} for i in range(7)]
    for p in posts:
        t = p.posted_at or p.scheduled_at
        if not t:
            continue
        local = (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone()
        if lo <= local < hi:
            days[(local.date() - start).days]["items"].append({"post": p, "time": local})
    for d in days:
        d["items"].sort(key=lambda x: x["time"])
    return templates.TemplateResponse(request, "calendar.html", {
        "days": days, "today": today, "accounts": accounts, "clips": clips, "cars": cars,
        "prev": (start - timedelta(days=7)).isoformat(), "next": (start + timedelta(days=7)).isoformat(),
        "label": f"{start.strftime('%b %d')} – {(start + timedelta(days=6)).strftime('%b %d, %Y')}",
    })


@app.post("/posts/{post_id}/reschedule")
async def reschedule_post(request: Request, post_id: int):
    f = await _form(request)
    action = f.get("action", "move")
    with session() as s:
        p = s.get(Post, post_id)
        job = s.exec(select(Job).where(Job.kind == "publish_post", Job.ref_id == post_id, Job.status == "pending")).first()
        if p is None or p.status not in ("queued", "failed", "held"):
            return _back(request, "/calendar")
        if action == "cancel":
            p.status, p.error = "cancelled", "cancelled by you"
            if job:
                job.status, job.error = "done", "cancelled"
                s.add(job)
            s.add(p)
            s.commit()
            return _back(request, "/calendar")
        when = utcnow() if action == "now" else _parse_when(f.get("when", ""))
        if when == "auto":
            from ..schedule import next_slot

            a = s.get(Account, p.account_id)
            when = next_slot(a.id, a.daily_cap)
        p.scheduled_at, p.status, p.error = when, "queued", ""
        s.add(p)
        if job:
            job.run_after = when
            s.add(job)
        s.commit()
    if not job:
        enqueue("publish_post", post_id, run_after=when, requeue=True)
    return _back(request, "/calendar")


@app.post("/settings/test-notify")
def test_notify(request: Request):
    from .. import notify

    if not notify.configured():
        return RedirectResponse("/settings?err=Add+a+Discord+webhook+or+Telegram+bot+first+(then+restart)", status_code=303)
    errs = notify.send("👋 Clip Machine test: notifications work.", wait=True)
    if errs:
        return RedirectResponse("/settings?err=" + "+".join(errs[0].split())[:200], status_code=303)
    return RedirectResponse("/settings?ok=Test+notification+sent", status_code=303)


@app.get("/api/status")
def api_status():
    with session() as s:
        return {
            "pending_jobs": s.exec(select(func.count()).select_from(Job).where(Job.status.in_(("pending", "running")))).one(),
            "running": [f"{j.kind}#{j.ref_id}" for j in s.exec(select(Job).where(Job.status == "running")).all()],
            "ai_today": round(costs.spent_today(), 4),
        }
