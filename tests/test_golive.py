"""Going live: checklist to hands-free, Start with Windows, keep-awake, per-page connection test."""
from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import autostart
from clipmachine.db import Account, Niche, session
from clipmachine.publish import check
from clipmachine.web.app import app


def test_start_with_windows_switch(monkeypatch, tmp_path):
    monkeypatch.setattr(autostart, "supported", lambda: True)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    ran = []

    def fake_run(cmd, **kw):
        ran.append(cmd)
        autostart.startup_link().write_text("lnk")  # what PowerShell's shortcut would create

    monkeypatch.setattr(autostart.subprocess, "run", fake_run)
    with TestClient(app) as client:
        page = client.get("/settings").text
        assert "Start with Windows" in page and "Turn on" in page
        assert "Start Clip Machine with Windows" in client.get("/").text  # a checklist step until done
        r = client.post("/settings/autostart", data={"on": "1"}, follow_redirects=False)
        assert "starts+by+itself" in r.headers["location"] or "starts%20by%20itself" in r.headers["location"]
        script = ran[0][-1]
        assert "start.bat" in script and "Arguments='/boot'" in script and "WindowStyle=7" in script
        assert autostart.enabled() and "Turn off" in client.get("/settings").text
        client.post("/settings/autostart", data={"on": "0"})
    assert not autostart.enabled()


def test_keep_awake_only_on_windows(monkeypatch):
    assert autostart.keep_awake() is False  # this test machine isn't Windows
    monkeypatch.setattr(autostart, "supported", lambda: True)
    monkeypatch.setenv("CM_KEEP_AWAKE", "0")
    assert autostart.keep_awake() is False  # switched off


def test_checklist_runs_to_hands_free(monkeypatch):
    monkeypatch.setenv("CM_DISCORD_WEBHOOK", "https://discord.example/hook")
    with session() as s:
        n = Niche(name="Live", autopilot=True, auto_publish=True)
        s.add(n); s.commit()
    from clipmachine.web.app import _checklist

    steps = {x["text"]: x["done"] for x in _checklist()}
    assert steps["Get alerts on your phone (Discord or Telegram)"]
    assert steps["Turn on Autopilot + auto-posting for a niche (it then runs by itself)"]


def test_connection_test_button(monkeypatch):
    with session() as s:
        n = Niche(name="Conn")
        s.add(n); s.commit(); s.refresh(n)
        fb = Account(niche_id=n.id, platform="facebook", handle="Biz Page", publisher="meta_facebook",
                     access_token="tok", external_id="123")
        ig = Account(niche_id=n.id, platform="instagram", handle="@biz", publisher="meta_instagram",
                     access_token="tok", external_id="1784")
        manual = Account(niche_id=n.id, platform="tiktok", handle="@m")
        for a in (fb, ig, manual):
            s.add(a)
        s.commit()
        for a in (fb, ig, manual):
            s.refresh(a)
    from clipmachine.publish import meta

    def graph(method, path, token, **params):
        if path == "123":
            return {"name": "Biz Page"}
        if path == "1784":
            return {"username": "biz"}
        if path == "1784/content_publishing_limit":
            return {"data": [{"quota_usage": 7, "config": {"quota_total": 100}}]}
        raise meta.MetaError("Meta API: login expired", 190)

    monkeypatch.setattr(meta, "graph", graph)
    assert check.test_account(fb) == (True, 'Facebook OK: Page "Biz Page" can post Reels.')
    assert check.test_account(ig)[1] == "Instagram OK: @biz can post (7 of 100 API posts used in the last 24 h)."
    assert check.test_account(manual)[0] and "download & post" in check.test_account(manual)[1]
    with session() as s:
        bad = Account(niche_id=n.id, platform="instagram", handle="@old", publisher="meta_instagram",
                      access_token="x", external_id="999")
        s.add(bad); s.commit(); s.refresh(bad)
    ok, msg = check.test_account(bad)
    assert not ok and "login expired" in msg
    with TestClient(app) as client:
        r = client.post(f"/accounts/{ig.id}/test", follow_redirects=False)
        assert r.headers["location"].startswith("/connections?ok=") and r.headers["location"].endswith(f"#acc{ig.id}")
        r = client.post(f"/accounts/{bad.id}/test", follow_redirects=False)
        assert r.headers["location"].startswith("/connections?err=")
        page = client.get("/connections").text
        assert 'action="/accounts/%d/test"' % ig.id in page and "🎵 TikTok" in page and "developers.tiktok.com" in page
