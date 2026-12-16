"""Live clipping: watch, record, detect, capture.

Every `check_every` seconds: which creators marked `live_clip` are live right now (yt-dlp, no
API keys). For each live stream (up to CM_LIVE_MAX_STREAMS): a rolling recorder, a Twitch chat
spike detector and a loudness detector. Moments become LiveEvents; "Clip that" presses in the
dashboard do too. Each event is cut from the recording into a `capture` Source and pushed
through analyze -> render at high priority, so a ready-to-post clip lands in the queue
a couple of minutes after the moment.

Runs inside `python -m clipmachine serve` (default) or alone with `python -m clipmachine live`.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from sqlmodel import select

from ..config import settings
from ..db import RIGHTS, Creator, LiveEvent, Source, enqueue, session, utcnow
from .chat import TwitchChat
from .detector import ChatSpikeDetector, LoudnessDetector, Trigger
from .recorder import Recorder, segment_loudness

log = logging.getLogger(__name__)
LIVE_PRIORITY = 10
MERGE_WINDOW = 40.0  # events closer than this to an existing one are the same moment


def live_url(c: Creator) -> str:
    ref = c.channel_ref.strip()
    if c.platform == "twitch":
        return f"https://www.twitch.tv/{ref.lower()}"
    if c.platform == "kick":
        return f"https://kick.com/{ref.lower()}"
    if ref.startswith("http"):
        return ref.rstrip("/") + ("" if ref.rstrip("/").endswith("/live") else "/live")
    if ref.startswith("@"):
        return f"https://www.youtube.com/{ref}/live"
    return f"https://www.youtube.com/channel/{ref}/live"


def probe_live(c: Creator) -> Optional[dict]:
    """Ask yt-dlp whether the creator is live. Offline channels raise, which means 'not live'."""
    import yt_dlp

    from ..ingest import ydl_opts

    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            info = ydl.extract_info(live_url(c), download=False)
    except Exception as e:
        log.debug("%s not live: %s", c.name, e)
        return None
    if not info or not info.get("is_live"):
        return None
    return {
        "url": info.get("webpage_url") or live_url(c),
        "title": info.get("title") or info.get("description") or "",
        "viewers": int(info.get("concurrent_view_count") or 0),
        "thumbnail": info.get("thumbnail") or "",
        "channel": info.get("channel") or info.get("uploader") or c.name,
    }


def _ts(d: datetime) -> float:
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


@dataclass
class LiveSession:
    source_id: int
    creator: Creator
    url: str
    title: str
    recorder: Recorder
    stop: threading.Event = field(default_factory=threading.Event)
    chat: Optional[TwitchChat] = None
    chat_det: ChatSpikeDetector = field(default_factory=ChatSpikeDetector)
    loud_det: LoudnessDetector = field(default_factory=LoudnessDetector)
    seen_segments: set = field(default_factory=set)
    last_triggers: list = field(default_factory=list)
    failures: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def on_chat(self, ts: float, text: str) -> None:
        with self.lock:
            self.chat_det.add(ts, text)


class LiveManager:
    def __init__(self, check_every: float = 120.0, max_streams: Optional[int] = None, buffer_seconds: float = 1800.0,
                 segment_time: float = 4.0, probe: Callable[[Creator], Optional[dict]] = probe_live,
                 recorder_factory: Optional[Callable[[str, Path], Recorder]] = None, chat_enabled: bool = True):
        self.check_every = check_every
        self.max_streams = max_streams or int(os.environ.get("CM_LIVE_MAX_STREAMS", "3"))
        self.buffer_seconds, self.segment_time = buffer_seconds, segment_time
        self.probe = probe
        self.recorder_factory = recorder_factory or (
            lambda url, d: Recorder(url, d, segment_time=segment_time, buffer_seconds=buffer_seconds))
        self.chat_enabled = chat_enabled
        self.sessions: dict[int, LiveSession] = {}
        self._sessions_lock = threading.RLock()
        self._misses: dict[int, int] = {}  # source id -> live checks in a row that didn't see the stream
        self._last_check = 0.0
        self._checking = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=4)
        self.status_path = settings.data_dir / "live_status.json"
        self.live_dir = settings.work_dir / "live"

    # --- who is live -------------------------------------------------------------

    def watch_list(self) -> list[Creator]:
        with session() as s:
            cs = s.exec(select(Creator).where(Creator.live_clip == True, Creator.active == True)).all()  # noqa: E712
        return sorted((c for c in cs if c.rights in RIGHTS), key=lambda c: c.cpm_usd, reverse=True)

    def refresh_live(self) -> None:
        if not self._checking.acquire(blocking=False):
            return
        try:
            creators = self.watch_list()
            results = list(self._pool.map(self.probe, creators))
            live_ids = set()
            for c, info in zip(creators, results):
                if not info:
                    continue
                src = self._upsert_live_source(c, info)
                live_ids.add(src.id)
                self._misses.pop(src.id, None)
                with self._sessions_lock:
                    if src.id not in self.sessions and len(self.sessions) < self.max_streams:
                        self.start_session(src, c)
            for sid in list(self.sessions):
                if sid in live_ids:
                    continue
                # One failed check (rate limit, network blip) must not end a recording mid-stream.
                self._misses[sid] = self._misses.get(sid, 0) + 1
                if self._misses[sid] >= 3:
                    self._misses.pop(sid, None)
                    self.end_session(sid, "stream ended")
        finally:
            self._last_check = time.time()
            self._checking.release()

    def _upsert_live_source(self, c: Creator, info: dict) -> Source:
        with session() as s:
            src = s.exec(select(Source).where(Source.niche_id == c.niche_id, Source.url == info["url"])).first()
            if src is None:
                src = Source(niche_id=c.niche_id, creator_id=c.id, url=info["url"], platform=c.platform,
                             discovered_via="live_watch", published_at=utcnow())
            src.kind, src.title, src.viewers = "live", info["title"] or src.title, info["viewers"]
            src.thumbnail, src.channel = info["thumbnail"] or src.thumbnail, info["channel"] or src.channel
            s.add(src)
            s.commit()
            s.refresh(src)
            return src

    # --- sessions ------------------------------------------------------------------

    def start_session(self, src: Source, c: Creator) -> LiveSession:
        rec = self.recorder_factory(src.url, self.live_dir / f"src{src.id}" / "buffer")
        rec.start()
        sess = LiveSession(source_id=src.id, creator=c, url=src.url, title=src.title, recorder=rec)
        if self.chat_enabled and c.platform == "twitch":
            sess.chat = TwitchChat(c.channel_ref, sess.on_chat, sess.stop)
            sess.chat.start()
        self.sessions[src.id] = sess
        log.info("live: recording %s (%s)", c.name, src.url)
        return sess

    def end_session(self, source_id: int, reason: str) -> None:
        with self._sessions_lock:
            sess = self.sessions.pop(source_id, None)
        if not sess:
            return
        sess.stop.set()
        sess.recorder.stop()
        with session() as s:
            src = s.get(Source, source_id)
            if src and src.kind == "live":
                # A YouTube live URL becomes the VOD; Twitch/Kick channel URLs go offline (VODs arrive via discovery).
                src.kind, src.viewers = ("vod", 0) if "youtube.com/watch" in src.url else ("offline", 0)
                s.add(src)
                s.commit()
        log.info("live: stopped %s (%s)", sess.creator.name, reason)

    # --- the loop -----------------------------------------------------------------

    def _record_trigger(self, sess: LiveSession, trig: Trigger) -> None:
        at = datetime.fromtimestamp(trig.at, timezone.utc)
        with session() as s:
            near = s.exec(select(LiveEvent).where(
                LiveEvent.source_id == sess.source_id,
                LiveEvent.at >= at - timedelta(seconds=MERGE_WINDOW), LiveEvent.at <= at + timedelta(seconds=MERGE_WINDOW),
            )).first()
            if near:
                near.detail = (near.detail + " + " + trig.detail)[:500]
                near.score = max(near.score, trig.score)
                s.add(near)
            else:
                s.add(LiveEvent(source_id=sess.source_id, kind=trig.kind, at=at, score=trig.score, detail=trig.detail))
            s.commit()
        sess.last_triggers = (sess.last_triggers + [f"{time.strftime('%H:%M:%S', time.localtime(trig.at))} {trig.detail}"])[-5:]
        log.info("live: %s -> %s", sess.creator.name, trig.detail)

    def _detect(self, sess: LiveSession, now: float) -> None:
        with sess.lock:
            trig = sess.chat_det.check(now)
        if trig:
            self._record_trigger(sess, trig)
        for seg in sess.recorder.complete_segments():
            if seg.path.name in sess.seen_segments:
                continue
            sess.seen_segments.add(seg.path.name)
            level = segment_loudness(seg.path)
            if level is not None:
                trig = sess.loud_det.add(seg.start, seg.end, level)
                if trig:
                    self._record_trigger(sess, trig)
        if len(sess.seen_segments) > 2000:
            sess.seen_segments = {p.path.name for p in sess.recorder.segments()}

    def _capture_due(self, now: float) -> None:
        with session() as s:
            events = s.exec(select(LiveEvent).where(LiveEvent.status == "requested")).all()
        for ev in events:
            sess = self.sessions.get(ev.source_id)
            if sess is None:
                self._finish_event(ev, "failed", error="that stream is not being recorded")
                continue
            at = _ts(ev.at)
            if now < at + ev.post_roll + self.segment_time + 1:
                continue  # wait until the moment's aftermath is fully recorded
            try:
                cap_id = self.capture(sess, ev)
                self._finish_event(ev, "captured", capture_source_id=cap_id)
            except Exception as e:
                log.exception("live capture failed")
                self._finish_event(ev, "failed", error=str(e))

    def _finish_event(self, ev: LiveEvent, status: str, **fields) -> None:
        with session() as s:
            row = s.get(LiveEvent, ev.id)
            row.status = status
            for k, v in fields.items():
                setattr(row, k, v)
            s.add(row)
            s.commit()

    def capture(self, sess: LiveSession, ev: LiveEvent) -> int:
        at = _ts(ev.at)
        out = self.live_dir / f"src{sess.source_id}" / f"capture_{ev.id}.ts"
        path, t0 = sess.recorder.capture(at - ev.pre_roll, at + ev.post_roll, out)
        c = sess.creator
        meta = {
            "trigger_offset": max(0.0, at - t0), "trigger_kind": ev.kind, "detail": ev.detail,
            "live_source_id": sess.source_id, "event_id": ev.id, "auto_render": True, "rights": c.rights,
        }
        with session() as s:
            live_src = s.get(Source, sess.source_id)
            when = time.strftime("%H:%M", time.localtime(at))
            cap = Source(
                niche_id=c.niche_id, creator_id=c.id, url=str(path), platform=c.platform, kind="capture",
                title=f"LIVE {when} · {(live_src.title if live_src else sess.title)[:70]}",
                channel=live_src.channel if live_src else c.name, discovered_via=f"live:{ev.kind}",
                status="queued", meta_json=json.dumps(meta), published_at=utcnow(),
            )
            s.add(cap)
            s.commit()
            s.refresh(cap)
        enqueue("analyze_source", cap.id, priority=LIVE_PRIORITY)
        return cap.id

    def tick(self) -> None:
        now = time.time()
        if now - self._last_check >= self.check_every:
            self._last_check = now
            self._pool.submit(self.refresh_live)
        for sid, sess in list(self.sessions.items()):
            if not sess.recorder.alive():
                with self._sessions_lock:
                    if sid not in self.sessions or sess.stop.is_set():
                        continue  # ended by the live check meanwhile: don't resurrect it
                    sess.failures += 1
                    if sess.failures > 3:
                        self.end_session(sid, "recorder keeps failing")
                        continue
                    log.warning("live: recorder for %s died, restarting (%s)", sess.creator.name, sess.failures)
                    sess.recorder.start()
                continue
            try:
                self._detect(sess, now)
            except Exception:
                log.exception("live detection error")
            sess.recorder.prune()
        self._capture_due(now)
        self.write_status()

    def write_status(self) -> None:
        now = time.time()
        rows = []
        for sid, sess in list(self.sessions.items()):
            with sess.lock:
                rate, normal = sess.chat_det.stats(now)
            rows.append({
                "source_id": sid, "creator": sess.creator.name, "platform": sess.creator.platform, "url": sess.url,
                "title": sess.title, "recording_for": int(now - sess.recorder.started_at),
                "buffer_seconds": int(sess.recorder.buffered_seconds()),
                "chat": None if sess.chat is None else {
                    "connected": sess.chat.connected, "messages": sess.chat.messages,
                    "rate": rate, "normal": round(normal, 1),
                },
                "last_triggers": sess.last_triggers,
            })
        tmp = self.status_path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"updated": now, "max_streams": self.max_streams, "sessions": rows}))
        try:
            tmp.replace(self.status_path)
        except PermissionError:  # Windows: the dashboard is reading it right now; next tick will write it
            pass

    def run(self, stop: threading.Event, every: float = 1.0) -> None:
        log.info("live manager started (max %s streams)", self.max_streams)
        while not stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("live manager tick failed")
            stop.wait(every)
        for sid in list(self.sessions):
            self.end_session(sid, "shutdown")


def read_status() -> dict:
    path = settings.data_dir / "live_status.json"
    try:
        data = json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {"updated": 0, "sessions": [], "running": False}
    data["running"] = time.time() - data.get("updated", 0) < 15
    return data


_thread: Optional[threading.Thread] = None


def start_background() -> threading.Event:
    global _thread
    stop = threading.Event()
    _thread = threading.Thread(target=LiveManager().run, args=(stop,), name="clipmachine-live", daemon=True)
    _thread.start()
    return stop


def wait_stopped(timeout: float = 15.0) -> None:
    """Give the live thread time to stop its recorders (ffmpeg/yt-dlp) before the app exits."""
    if _thread is not None:
        _thread.join(timeout)
