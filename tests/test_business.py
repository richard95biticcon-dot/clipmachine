"""Campaign tracking, notifications, calendar."""
from datetime import timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import notify, pipeline, worker
from clipmachine.db import Account, Clip, Creator, Job, Niche, Post, Source, enqueue, session, utcnow
from clipmachine.web.app import app


def _campaign_post(views=10_000, url="https://www.tiktok.com/@me/video/1", status="posted"):
    with session() as s:
        n = Niche(name="Biz")
        s.add(n); s.commit(); s.refresh(n)
        c = Creator(niche_id=n.id, name="Campaign Kai", channel_ref="ck", rights="campaign", cpm_usd=2.5,
                    campaign_url="https://contentrewards.com/c/x")
        s.add(c); s.commit(); s.refresh(c)
        src = Source(niche_id=n.id, creator_id=c.id, url="x")
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=0, end=10, title="Kai loses it")
        s.add(clip); s.commit(); s.refresh(clip)
        a = Account(niche_id=n.id, platform="tiktok", handle="@kaiclips")
        s.add(a); s.commit(); s.refresh(a)
        p = Post(clip_id=clip.id, account_id=a.id, status=status, views=views, external_url=url, posted_at=utcnow())
        s.add(p); s.commit(); s.refresh(p)
    return c, p


def test_campaigns_page_and_submission_flow():
    c, p = _campaign_post(views=40_000)
    with TestClient(app) as client:
        page = client.get("/campaigns").text
        assert "Campaign Kai" in page and "$100.00" in page and "not submitted yet" in page and p.external_url in page
        client.post(f"/campaigns/{c.id}/submit-all")
        client.post(f"/posts/{p.id}/campaign", data={"paid_usd": "87.50"})
        page = client.get("/campaigns").text
    with session() as s:
        row = s.get(Post, p.id)
    assert row.submitted and row.paid_usd == 87.5 and "paid $87.50" in page


def test_notifications_go_to_discord_and_telegram(monkeypatch):
    sent = []

    class R:
        status_code, text = 204, ""

    monkeypatch.setattr(notify.requests, "post", lambda url, json=None, timeout=None: sent.append((url, json)) or R())
    monkeypatch.setenv("CM_DISCORD_WEBHOOK", "https://discord.com/api/webhooks/1/x")
    monkeypatch.setenv("CM_TELEGRAM_BOT_TOKEN", "123:abc")
    monkeypatch.setenv("CM_TELEGRAM_CHAT_ID", "42")
    assert notify.send("hello", wait=True) == []
    assert sent[0] == ("https://discord.com/api/webhooks/1/x", {"content": "hello"})
    assert sent[1][0] == "https://api.telegram.org/bot123:abc/sendMessage" and sent[1][1]["chat_id"] == "42"
    text = worker.daily_summary()
    assert "last 24 h" in text and "views" in text


def test_publish_success_sends_notification(monkeypatch, sample_video):
    msgs = []
    monkeypatch.setattr(notify, "send", lambda text, wait=False: msgs.append(text) or [])
    with session() as s:
        n = Niche(name="N")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=0, end=5, status="rendered", render_path=str(sample_video), title="Moment")
        s.add(clip); s.commit(); s.refresh(clip)
        a = Account(niche_id=n.id, platform="tiktok", handle="@n", daily_cap=50)
        s.add(a); s.commit(); s.refresh(a)
        p = Post(clip_id=clip.id, account_id=a.id)
        s.add(p); s.commit(); s.refresh(p)
    assert pipeline.publish_post(p.id) == "exported"
    assert msgs and "Moment" in msgs[0]
    assert pipeline.publish_post(p.id) == "exported"  # a stray second run doesn't post again
    assert len(msgs) == 1


def test_calendar_and_reschedule(sample_video):
    _c, p = _campaign_post()
    with session() as s:
        q = Post(clip_id=p.clip_id, account_id=p.account_id, status="queued", scheduled_at=utcnow() + timedelta(hours=5))
        s.add(q); s.commit(); s.refresh(q)
    job = enqueue("publish_post", q.id, run_after=q.scheduled_at)
    with TestClient(app) as client:
        page = client.get("/calendar").text
        assert "Kai loses it" in page and "change" in page
        new_time = (utcnow() + timedelta(days=1)).astimezone().replace(microsecond=0).isoformat()
        client.post(f"/posts/{q.id}/reschedule", data={"action": "move", "when": new_time})
        with session() as s:
            j = s.get(Job, job.id)
            run_after = j.run_after if j.run_after.tzinfo else j.run_after.replace(tzinfo=timezone.utc)
        assert abs((run_after - (utcnow() + timedelta(days=1))).total_seconds()) < 5
        client.post(f"/posts/{q.id}/reschedule", data={"action": "cancel"})
    with session() as s:
        assert s.get(Post, q.id).status == "cancelled" and s.get(Job, job.id).status == "done"
    assert pipeline.publish_post(q.id) == "cancelled"


def test_settings_has_notifications_and_test_button():
    with TestClient(app) as client:
        page = client.get("/settings").text
        assert "Discord webhook URL" in page and "Send a test notification" in page
        r = client.post("/settings/test-notify", follow_redirects=False)
        assert r.status_code == 303


__all__ = ["select"]
