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
    for i in range(9):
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
