"""What's-working insights, CSV export, translated versions for pages in other languages."""
import csv
import io
import json
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlmodel import select

from clipmachine import insights, pipeline, translate
from clipmachine.db import Account, ApiUsage, Clip, Creator, Niche, Post, Source, Translation, session, utcnow
from clipmachine.render import line_words, probe
from clipmachine.transcript import Word, save_words
from clipmachine.web.app import app


def _posted(n_id, src_id, acc_id, score, views, hour_offset=0, **clip_kw):
    with session() as s:
        c = Clip(source_id=src_id, start=0, end=clip_kw.pop("dur", 30), score=score, title=f"s{score}", hook="h",
                 status="rendered", **clip_kw)
        s.add(c); s.commit(); s.refresh(c)
        p = Post(clip_id=c.id, account_id=acc_id, status="posted", views=views,
                 posted_at=utcnow() - timedelta(days=1, hours=hour_offset))
        s.add(p); s.commit()
    return c


def _niche(name="Insights"):
    with session() as s:
        n = Niche(name=name)
        s.add(n); s.commit(); s.refresh(n)
        cr = Creator(niche_id=n.id, name="Kai", channel_ref="kai", rights="campaign", cpm_usd=1.5)
        s.add(cr); s.commit(); s.refresh(cr)
        src = Source(niche_id=n.id, creator_id=cr.id, url="https://www.youtube.com/watch?v=iiiiiiiiiii")
        s.add(src); s.commit(); s.refresh(src)
        a = Account(niche_id=n.id, platform="youtube", handle="@pg")
        s.add(a); s.commit(); s.refresh(a)
    return n, src, a


def test_insights_need_data_then_suggest_a_score():
    n, src, a = _niche()
    for sc, v in ((92, 9000), (95, 12000), (85, 8000), (88, 7000)):
        _posted(n.id, src.id, a.id, sc, v)
    rep = insights.report(n.id)
    assert not rep.ready and rep.posts_with_views == 4
    for sc, v in ((72, 6000), (75, 5800), (60, 400), (65, 300)):
        _posted(n.id, src.id, a.id, sc, v, tighten=True)
    rep = insights.report(n.id)
    assert rep.ready
    by = {i.title: i for i in rep.insights}
    score = by["AI score vs real views"]
    assert [g.label for g in score.groups] == ["under 70", "70-79", "80-89", "90+"]
    assert next(g for g in score.groups if g.best).label == "90+"
    assert rep.suggested_min_score == 80  # 80-89 keeps 71% of the top's views; 70-79 only 56%
    assert "Jump cuts (tighten pauses)" in by
    with TestClient(app) as client:
        page = client.get(f"/niches/{n.id}").text
        assert "What's working" in page and "Use 80" in page
        client.post(f"/niches/{n.id}/min-score", data={"score": "80"})
        assert "What's working" in client.get("/").text
    with session() as s:
        assert s.get(Niche, n.id).auto_min_score == 80


def test_csv_export_has_links_views_and_earnings():
    n, src, a = _niche("CSV")
    c = _posted(n.id, src.id, a.id, 90, 20000)
    with session() as s:
        p = s.exec(select(Post).where(Post.clip_id == c.id)).one()
        p.external_url, p.submitted, p.hook_used = "https://youtube.com/shorts/abcdefghijk", True, "=HYPERLINK(1)"
        s.add(p); s.commit()
    with TestClient(app) as client:
        r = client.get("/posts/export.csv?campaign=1")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    mine = next(row for row in rows[1:] if row[-1] == str(p.id))
    rec = dict(zip(rows[0], mine))
    assert rec["views"] == "20000" and rec["est. earned ($)"] == "30.0" and rec["submitted"] == "yes"
    assert rec["link"].endswith("abcdefghijk") and rec["creator"] == "Kai"
    assert rec["hook"].startswith("'=")  # spreadsheet formulas are neutralised


WORDS = [Word(1.2, 1.5, "He"), Word(1.5, 1.8, "lost"), Word(1.8, 2.3, "everything."), Word(3.2, 3.5, "Then"),
         Word(3.5, 3.9, "he"), Word(3.9, 4.4, "rebuilt"), Word(4.4, 5.0, "it.")]


def test_chunks_and_fit():
    spans = translate.chunks(WORDS)
    assert [s[2] for s in spans] == ["He lost everything.", "Then he rebuilt it."]
    assert translate.fit(["Lo perdió todo.", "Luego lo reconstruyó."], spans)[1] == (3.2, 5.0, "Luego lo reconstruyó.")
    assert translate.fit([], []) == []
    merged = translate.fit(["Lo perdió todo. Luego lo reconstruyó."], spans)  # wrong count: spread by time
    assert len(merged) == 2 and " ".join(t for _, _, t in merged) == "Lo perdió todo. Luego lo reconstruyó."
    lw = line_words([(1.0, 2.0, "uno dos")])
    assert lw[0].start == 1.0 and abs(lw[-1].end - 2.0) < 1e-9


def _clip_for_translation(sample_video, language="es"):
    with session() as s:
        n = Niche(name="Lang")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url=str(sample_video), meta_json='{"rights": "own"}')
        s.add(src); s.commit(); s.refresh(src)
        clip = Clip(source_id=src.id, start=1, end=6, title="He lost it all", hook="Lost everything", alt_hooks="Then this",
                    caption_text="Wild story", context_note="Founder story", status="rendered", render_path=str(sample_video))
        s.add(clip); s.commit(); s.refresh(clip)
        en = Account(niche_id=n.id, platform="tiktok", handle="@en", daily_cap=20)
        es = Account(niche_id=n.id, platform="tiktok", handle="@es", daily_cap=20, language=language)
        s.add(en); s.add(es); s.commit(); s.refresh(en); s.refresh(es)
    save_words(WORDS, pipeline.work_dir(src.id) / "words.json")
    return n, src, clip, en, es


CALLS = []


def fake_es(system, user, schema):
    CALLS.append(json.loads(user))
    assert "Spanish" in system
    return ({"lines": ["Lo perdió todo.", "Luego lo reconstruyó."], "hooks": ["Lo perdió todo"],
             "title": "Lo perdió todo", "caption": "Historia loca", "context_note": "Historia de un fundador",
             "emphasis": ["todo"]}, {"input_tokens": 1500, "output_tokens": 900})


def test_translation_is_cached_and_billed(sample_video):
    n, src, clip, en, es = _clip_for_translation(sample_video)
    CALLS.clear()
    tr = translate.get(clip.id, "es", call=fake_es)
    assert CALLS[0]["subtitle_lines"] == ["He lost everything.", "Then he rebuilt it."]
    assert CALLS[0]["hooks"] == ["Lost everything", "Then this"]
    assert tr["hooks"] == ["Lo perdió todo", "Lo perdió todo"]  # one came back for two: padded
    assert translate.get(clip.id, "es", call=fake_es) == tr and len(CALLS) == 1  # cached
    with session() as s:
        c = s.get(Clip, clip.id)
        c.title = "Changed"
        s.add(c); s.commit()
    translate.get(clip.id, "es", call=fake_es)
    assert len(CALLS) == 2  # the clip changed: translated again
    with session() as s:
        assert len(s.exec(select(Translation).where(Translation.clip_id == clip.id)).all()) == 1
        assert len(s.exec(select(ApiUsage).where(ApiUsage.purpose == "translate", ApiUsage.ref_id == src.id)).all()) == 2
    assert translate.languages_for(clip) == ["es"]
    assert not translate.needs_translation("") and not translate.needs_translation("en")


def test_spanish_page_gets_translated_render(sample_video, monkeypatch):
    n, src, clip, en, es = _clip_for_translation(sample_video)
    import clipmachine.llm

    monkeypatch.setattr(clipmachine.llm, "structured_call", lambda system, user, schema, **kw: fake_es(system, user, schema))
    with TestClient(app) as client:
        client.post(f"/accounts/{es.id}", data={"language": "pt", "niche_id": str(n.id)})
        with session() as s:
            assert s.get(Account, es.id).language == "pt"
        client.post(f"/accounts/{es.id}", data={"language": "es", "niche_id": str(n.id)})
        assert "Make ES version" in client.get("/queue").text
        client.post(f"/clips/{clip.id}/publish", data={"account_id": [str(en.id), str(es.id)], "when": ""})
    with session() as s:
        posts = {p.account_id: p for p in s.exec(select(Post).where(Post.clip_id == clip.id)).all()}
    pipeline.publish_post(posts[es.id].id)
    pipeline.publish_post(posts[en.id].id)
    out = translate.existing(clip.id)["es"]
    assert out.exists()
    ass = out.with_suffix(".ass").read_text()
    assert "Lo perdió todo" in ass and "perdió" in ass and "everything" not in ass
    v = next(x for x in probe(out)["streams"] if x["codec_type"] == "video")
    assert (v["width"], v["height"]) == (1080, 1920)
    with session() as s:
        p_es, p_en = s.get(Post, posts[es.id].id), s.get(Post, posts[en.id].id)
    assert p_es.status == "exported" and p_es.hook_used == "Lost everything"  # A/B groups by the original idea
    assert p_en.status == "exported"
    with TestClient(app) as client:
        assert "ES ▶" in client.get("/queue").text


# --- review fixes -------------------------------------------------------------------------------


def test_translated_hooks_keep_their_positions(sample_video):
    n, src, clip, en, es = _clip_for_translation(sample_video)
    with session() as s:
        c = s.get(Clip, clip.id)
        c.hook, c.alt_hooks = "", "Alt one\nAlt two"  # a hand-made clip without a main hook
        s.add(c); s.commit()

    def reply(system, user, schema):
        return ({"lines": ["Lo perdió todo.", "Luego lo reconstruyó."], "hooks": ["", "Uno"], "title": "t",
                 "caption": "c", "context_note": "", "emphasis": []}, {"input_tokens": 10, "output_tokens": 10})

    tr = translate.get(clip.id, "es", call=reply)
    assert tr["hooks"] == ["", "Uno", "Uno"]  # no hook stays no hook; a missing one reuses a translated one


def test_fit_spreads_evenly_to_the_end():
    spans = [(float(i), i + 1.0, "x") for i in range(10)]
    out = translate.fit(["one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen"], spans)
    counts = [len(t.split()) for _, _, t in out]
    assert sum(counts) == 15 and min(counts) >= 1 and counts[-1] >= 1


def test_no_subtitles_back_is_an_error(sample_video):
    from clipmachine.errors import LLMError

    n, src, clip, en, es = _clip_for_translation(sample_video)

    def empty(system, user, schema):
        return ({"lines": [], "hooks": ["x"], "title": "t", "caption": "", "context_note": "", "emphasis": []},
                {"input_tokens": 10, "output_tokens": 10})

    try:
        translate.get(clip.id, "es", call=empty)
        raise AssertionError("should fail")
    except LLMError:
        pass


def test_parallel_publishes_translate_and_render_once(sample_video, monkeypatch):
    import threading

    import clipmachine.llm

    n, src, clip, en, es = _clip_for_translation(sample_video)
    calls = []

    def slow(system, user, schema, **kw):
        calls.append(1)
        import time
        time.sleep(0.3)
        return fake_es(system, user, schema)

    monkeypatch.setattr(clipmachine.llm, "structured_call", slow)
    renders = []
    real = pipeline.render_clip
    monkeypatch.setattr(pipeline, "render_clip", lambda *a, **k: renders.append(1) or real(*a, **k))
    out = []
    threads = [threading.Thread(target=lambda: out.append(translate.ensure_render(clip.id, "es"))) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1 and len(renders) == 1 and len({p for _, p in out}) == 1 and out[0][1].exists()
    old = out[0][1]
    with session() as s:  # the clip changes: new translation, new file name, the old video is never reused
        c = s.get(Clip, clip.id)
        c.title = "New title"
        s.add(c); s.commit()
    _, new = translate.ensure_render(clip.id, "es")
    assert new != old and new.exists() and not old.exists()


def test_translated_post_waits_when_ai_cap_is_reached(sample_video, monkeypatch):
    from clipmachine import costs

    n, src, clip, en, es = _clip_for_translation(sample_video)
    with session() as s:
        p = Post(clip_id=clip.id, account_id=es.id)
        s.add(p); s.commit(); s.refresh(p)

    def capped():
        raise costs.BudgetExceeded("cap")

    monkeypatch.setattr(costs, "check_budget", capped)
    assert pipeline.publish_post(p.id) == "deferred"
    with session() as s:
        row = s.get(Post, p.id)
    assert row.status == "queued" and "AI cap" in row.error and row.scheduled_at > utcnow()


def test_no_transcript_uses_render_words_and_never_original_captions(sample_video, tmp_path):
    from clipmachine.render import RenderSpec, render

    n, src, clip, en, es = _clip_for_translation(sample_video)
    (pipeline.work_dir(src.id) / "words.json").unlink()
    assert translate.chunks(translate._clip_words(clip)) == []
    save_words(WORDS, pipeline.work_dir(src.id) / f"clip{clip.id}_words.json")  # what the main render transcribed
    assert [s[2] for s in translate.chunks(translate._clip_words(clip))] == ["He lost everything.", "Then he rebuilt it."]
    spec = RenderSpec(sample_video, tmp_path / "x.mp4", 1, 6, WORDS, hook="Hola", layout="blur", caption_lines=[])
    render(spec)
    ass = (tmp_path / "x.ass").read_text()
    assert "everything" not in ass and "Hola" in ass


def test_saving_a_clip_keeps_ab_renders_unless_hooks_change(sample_video):
    n, src, clip, en, es = _clip_for_translation(sample_video)
    with session() as s:
        c = s.get(Clip, clip.id)
        c.alt_hooks = "Alt one\nAlt two"
        s.add(c); s.commit()
    v1 = pipeline.variant_path(clip.id, 1)
    v1.parent.mkdir(parents=True, exist_ok=True)
    v1.write_bytes(b"x")
    with TestClient(app) as client:
        client.post(f"/clips/{clip.id}", data={"title": "New", "alt_hooks": "Alt one\r\nAlt two\r\n", "action": "save"})
        assert v1.exists()  # browsers send CRLF: same hooks, keep the video
        client.post(f"/clips/{clip.id}", data={"alt_hooks": "Alt one\r\nDifferent", "action": "save"})
    assert not v1.exists()
    with session() as s:
        assert s.get(Clip, clip.id).alt_hooks == "Alt one\nDifferent"


def test_phone_password_with_accents(monkeypatch):
    import base64

    monkeypatch.setenv("CM_APP_PASSWORD", "contraseña")
    with TestClient(app, client=("192.168.1.50", 5000)) as phone:
        ok = {"Authorization": "Basic " + base64.b64encode("me:contraseña".encode()).decode()}
        assert phone.get("/", headers=ok).status_code == 200


def test_settings_keep_quotes_in_values(tmp_path):
    from clipmachine.config import parse_dotenv
    from clipmachine.settings_store import save

    env = tmp_path / ".env"
    save({"CM_APP_PASSWORD": 'my"pass word'}, env)
    assert parse_dotenv(env.read_text())["CM_APP_PASSWORD"] == 'my"pass word'


def test_duplicates_any_language_and_no_stacked_warnings():
    ru = "я вложил все деньги в эту сделку и банк позвонил мне в воскресенье и сказал что перевод не прошел"
    assert pipeline.similarity(ru, "ну " + ru) > 0.8
    with session() as s:
        n = Niche(name="Re")
        s.add(n); s.commit(); s.refresh(n)
        src = Source(niche_id=n.id, url="https://www.youtube.com/watch?v=rrrrrrrrrrr")
        s.add(src); s.commit(); s.refresh(src)
        old = Clip(source_id=src.id, start=0, end=20, transcript=ru, status="rendered", title="old")
        new = Clip(source_id=src.id, start=50, end=70, transcript=ru, title="new", reason="why")
        s.add(old); s.add(new); s.commit(); s.refresh(new)
    assert pipeline.mark_duplicates(n.id, [new.id]) == 1
    assert pipeline.mark_duplicates(n.id, [new.id]) == 0  # re-analyze: already flagged, not again
    with session() as s:
        assert s.get(Clip, new.id).reason.count("Repeats clip") == 1
