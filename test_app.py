import os, tempfile, pytest

os.environ.update(
    SW_ROOT=tempfile.mkdtemp(),
    NTFY_ENABLED="true",
    WATCH_PROVIDER="Netflix",
    NTFY_TOKEN="",
    TMDB_API_TOKEN="",
)
import core as c, app as web
from fastapi.testclient import TestClient
import re


@pytest.fixture(autouse=True)
def fake(monkeypatch):
    c.sql("delete from series")
    c.sql("delete from users")
    c.sql("insert into users(name) values('test')")
    c.sql("delete from settings")
    values = {0: True, 1: False}

    def api(path, *args, **kwargs):
        if path == "watch/providers/tv":
            return dict(results=[dict(provider_name="Netflix", provider_id=99)])
        if path.startswith("search"):
            return dict(results=[dict(name="Dark", original_name="Dark", id=2)])
        if path == "tv/2":
            return dict(
                name="Dark",
                original_name="Dark",
                overview="",
                genres=[],
                vote_average=8,
                status="Ended",
                seasons=[
                    dict(id=n, season_number=n, episode_count=2, air_date="2020-04-04")
                    for n in values
                ],
            )
        n = int(path.split("/")[3])
        if path.endswith("providers"):
            if values[n] == "error":
                raise TimeoutError()
            if values[n] == None:
                return {"results": {}}
            return dict(
                results=dict(
                    DE=dict(flatrate=[dict(provider_id=99 if values[n] else 5)])
                )
            )
        return dict(episodes=[dict(id=11, episode_number=1, name="Der weiße Teufel")])

    monkeypatch.setattr(c, "api", api)
    return values


def events():
    return c.sql("select * from notifications")


@pytest.mark.parametrize(
    "row,expected",
    [
        ({"US": {"flatrate": [{"provider_id": 99}]}}, None),
        ({"DE": {"buy": [{"provider_id": 99}]}}, None),
        ({"DE": {"rent": [{"provider_id": 99}]}}, None),
        ({"DE": {"flatrate": [{"provider_id": 5}]}}, False),
        ({"DE": {"flatrate": [{"provider_id": 99}]}}, True),
        ({"DE": {}}, None),
        ({}, None),
    ],
)
def test_regions(row, expected):
    assert c.listed({"results": row}, "DE", {99}) is expected


def test_baseline(fake):
    fake[1] = True
    c.refresh(2)
    assert not events() and len(c.sql("select * from seasons")) == 1


def test_new(fake):
    fake[1] = True
    s, _ = c.refresh(2)
    c.sql("update series set status='Abgeschlossen'")
    fake[2] = False
    c.refresh(2)
    assert not events()
    fake[2] = True
    c.refresh(2)
    c.refresh(2)
    assert (
        len(events()) == 1
        and c.one("select status from series")["status"] == "In Bearbeitung"
    )


def test_immediate(fake):
    fake[1] = True
    c.refresh(2)
    fake[2] = True
    c.refresh(2)
    assert len(events()) == 1


@pytest.mark.parametrize("bad", [None, "error"])
def test_error(fake, bad):
    fake[1] = True
    c.refresh(2)
    fake[1] = bad
    c.refresh(2)
    assert c.one("select available from seasons")["available"] is None
    fake[1] = True
    c.refresh(2)
    assert not events()


def test_return(fake):
    for v in (True, False, True):
        fake[1] = v
        c.refresh(2)
    assert events()[0]["kind"] == "Wieder verfügbar"


def test_retry(fake, monkeypatch):
    c.refresh(2)
    fake[1] = True
    c.refresh(2)

    def fail(*a):
        raise TimeoutError()

    monkeypatch.setattr(c, "publish", fail)
    c.deliver()
    assert events()[0]["state"] == "Fehler"
    monkeypatch.setattr(c, "publish", lambda *a: None)
    c.deliver()
    c.deliver()
    assert events()[0]["attempts"] == 2


raw = "﻿Titel;Datum\nDark: Staffel 1: Der weiße Teufel;04.03.2024".encode()


def test_import():
    rows = c.preview(raw)
    assert rows[0]["chosen"] == 2
    c.ingest(rows, {"Dark": 2})
    assert c.one("select e from watch_history")["e"]
    c.sql("update series set manual=1,lastdate='2020-01-01'")
    c.sql("insert into watch_progress select id,1,null from episodes")
    c.ingest(rows, {"Dark": 2})
    c.engine.dispose()
    assert (
        len(c.sql("select * from watch_history")) == 1
        and c.one("select lastdate from series")["lastdate"] == "2020-01-01"
    )
    assert c.one("select seen from watch_progress")["seen"] and not c.complete(
        c.one("select * from seasons")
    )
    assert c.preview(raw)[0]["state"] == "Bereits vorhanden"


def test_english():
    assert (
        next(c.parse(b"Title,Date\nStar: Wars: Season 2: Episode 3,04/30/24"))["name"]
        == "Star: Wars"
    )


def test_ambiguous(monkeypatch):
    monkeypatch.setattr(
        c,
        "search",
        lambda q: [dict(name="Dark", original_name="Dark", id=i) for i in [1, 2]],
    )
    assert c.preview(raw)[0]["state"] == "Mehrdeutig"


def test_backup():
    c.refresh(2)
    obj = web.export()
    c.sql("delete from series")
    web.restore(obj)
    assert c.one("select title from series")["title"] == "Dark"


def test_pages():
    c.sql("delete from users")
    client = TestClient(web.app)
    assert client.post("/", data={"op": "test"}).status_code == 403

    def csrf():
        return re.search(r'name=csrf value="([^"]+)', client.get("/").text)[1]

    client.post(
        "/",
        data=dict(csrf=csrf(), op="login", name="admin", password="testpassword123"),
    )
    s, _ = c.refresh(2)
    for i in range(len(web.pages)):
        assert web.pages[i] in client.get(f"/?p={i}").text
    assert "Der weiße Teufel" in client.get(f"/?s={s}").text
    assert (
        "Erkannt"
        in client.post(
            "/",
            data=dict(csrf=csrf(), op="preview", p=4),
            files={"file": ("a.csv", raw)},
        ).text
    )


def test_announced_is_not_availability(fake, monkeypatch):
    c.refresh(2)
    original = c.api
    fake[2] = False

    def future(path, *args, **kwargs):
        result = original(path, *args, **kwargs)
        if path == "tv/2":
            result["seasons"][-1]["air_date"] = "2099-12-01"
        return result

    monkeypatch.setattr(c, "api", future)
    c.refresh(2)
    assert [e["kind"] for e in events()] == ["Angekündigt", "Termin bekannt"]
    assert all(e["state"] == "Nur Verlauf" for e in events())


def test_missing_first_observation(fake):
    fake[1] = None
    c.refresh(2)
    fake[1] = True
    c.refresh(2)
    assert events() == []


def test_seen_suppresses(fake):
    c.refresh(2)
    c.sql("update watch_progress set seen=1")
    c.sql("insert into watch_progress select id,1,null from episodes")
    c.sql("insert into episodes(k,n,title) select id,2,'Ende' from seasons")
    c.sql("insert or ignore into watch_progress select id,1,null from episodes")
    fake[1] = True
    c.refresh(2)
    assert not events()


def test_full_restore(fake):
    c.refresh(2)
    f = c.backup()
    c.sql("delete from series")
    with c.sqlite3.connect(f) as db:
        db.row_factory = c.sqlite3.Row
        web.restore(
            {
                t: [dict(x) for x in db.execute("select * from " + t)]
                for t in web.tables + ["settings"]
            },
            True,
        )
    assert c.one("select title from series")["title"] == "Dark"


def test_partial_ui(fake):
    fake[1] = True
    c.refresh(2)
    season = web.library(c.settings())[0]["seasons"][0]
    assert season["new"] and not season["done"] and len(season["eps"]) < season["total"]


def queue_ids():
    return [a["id"] for a in web.make_plan(web.library(c.settings()))[0]]


def add_show(title, started=True):
    s = c.sql(
        "insert into series(title,original,genres,baseline) values(?,?,'',1)",
        title,
        title,
    )
    k = c.sql(
        "insert into seasons(s,n,total,known,available,ever) values(?,1,1,1,1,1)", s
    )
    e = c.sql("insert into episodes(k,n,title) values(?,1,'Pilot')", k)
    if started:
        c.sql("insert into watch_progress(e,seen) values(?,1)", e)
    return s


def release(s, n=2):
    k = c.sql("insert into seasons(s,n,total,known,available) values(?,?,1,0,0)", s, n)
    e = c.sql("insert into episodes(k,n,title) values(?,1,'Neustart')", k)
    c.observe(
        c.one("select * from seasons where id=?", k), True, c.settings(), "Start", True
    )
    return e


def test_priority_fifo_and_retained_wishlist():
    normal = add_show("Z", False)
    first = add_show("Beta")
    second = add_show("Alpha")
    later = add_show("A", False)
    for s in (normal, second, later, normal):
        c.remember(s)
    assert queue_ids() == [normal, later]
    e = release(first)
    release(second)
    release(first, 3)
    c.engine.dispose()
    assert queue_ids() == [first, second, normal, later]
    c.sql("insert into watch_progress(e,seen) values(?,1)", e)
    assert queue_ids() == [second, first, normal, later]
    assert [a["id"] for a in web.make_plan(web.library(c.settings()))[1]] == [
        normal,
        second,
        later,
    ]


@pytest.mark.parametrize(
    "reason", ["Pausiert", "Abgebrochen", "archive", "tracked", "never-started"]
)
def test_priority_exclusions(reason):
    s = add_show("Serie", reason != "never-started")
    if reason == "archive":
        c.sql("update series set archive=1")
    elif reason == "tracked":
        c.sql("update series set tracked=0")
    else:
        c.sql("update series set status=?", reason)
    release(s)
    assert not queue_ids()
    assert not c.sql("select * from plan_priority")


def test_plan_from_playback_without_wishlist(fake):
    fake[1] = True
    c.ingest(c.preview(raw), {"Dark": 2})
    s = c.one("select id from series")["id"]
    assert not queue_ids()
    fake[2] = False
    c.refresh(2)
    assert not queue_ids()
    fake[2] = True
    c.refresh(2)
    assert queue_ids() == [s]
    fake[2] = "error"
    c.refresh(2)
    assert queue_ids() == [s]
    fake[2] = True
    c.refresh(2)
    assert len(c.sql("select * from plan_priority")) == 1
    assert not c.sql("select * from watch_progress")


def test_plan_caught_up_and_new_season(fake):
    fake[1] = True
    s, _ = c.refresh(2)
    c.remember(s)
    assert queue_ids() == [s]
    c.sql("insert into episodes(k,n) select id,2 from seasons")
    c.sql("insert into watch_progress(e,seen) select id,1 from episodes")
    assert not queue_ids()
    fake[2] = True
    c.refresh(2)
    plan, wishlist = web.make_plan(web.library(c.settings()))
    assert plan == wishlist and plan[0]["priority"]["n"] == 2
    c.sql("delete from series")
    assert not c.sql("select * from watchlist") and not c.sql(
        "select * from plan_priority"
    )


def test_plan_restore_legacy_and_new():
    s = add_show("Test")
    c.remember(s)
    release(s)
    obj = web.export()
    web.restore(dict(obj, settings=[]), True)
    assert queue_ids() == [s]
    del obj["watchlist"], obj["plan_priority"]
    web.restore(obj)
    assert c.one("select s from watchlist")["s"] == s


def test_plan_forms():
    c.sql("delete from users")
    client = TestClient(web.app)

    def submit(op, **params):
        csrf = re.search(r'name=csrf value="([^"]+)', client.get("/").text)[1]
        return client.post("/", data=dict(csrf=csrf, op=op, **params))

    submit("login", name="admin", password="testpassword123")
    submit("add", tmdb=2)
    s = c.one("select id from series")["id"]
    assert queue_ids() == [s]
    assert "Dark" in client.get("/?p=10").text
    submit("forget", s=s, p=10)
    assert not queue_ids()
    submit("remember", s=s)
    assert queue_ids() == [s]
    submit("dismiss", s=s, p=9)
    assert not queue_ids()
    assert c.one("select id from series")["id"] == s


def test_plan_hides_future_episodes_until_release():
    s = add_show("Serie")
    c.remember(s)
    c.sql("update seasons set total=2")
    e = c.sql("insert into episodes(k,n,air) select id,2,'2099-12-31' from seasons")
    assert not queue_ids()
    c.sql("update episodes set air='2020-01-01' where id=?", e)
    assert queue_ids() == [s]


def test_upgrade_existing_watchlist(tmp_path):
    engine = c.create_engine(f"sqlite:///{tmp_path / 'legacy.db'}")
    with engine.begin() as conn:
        config = c.Config("alembic.ini")
        config.attributes["connection"] = conn
        c.command.upgrade(config, "001")
        conn.exec_driver_sql("insert into users(name) values('admin')")
        conn.exec_driver_sql(
            "insert into series(title,status) values ('Z','Merkliste'), ('B','Pausiert'), ('A','Merkliste')"
        )
        c.command.upgrade(config, "head")
        assert conn.exec_driver_sql(
            "select s from watchlist order by id"
        ).scalars().all() == [1, 3]
        assert conn.exec_driver_sql("select count(*) from series").scalar() == 3
