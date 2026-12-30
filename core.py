import os, secrets, base64, hashlib, time, threading, sqlite3, logging, re
from pathlib import Path
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from contextlib import contextmanager
import httpx
from sqlalchemy import create_engine, event
from alembic import command
from alembic.config import Config
from cryptography.fernet import Fernet

root = Path(os.getenv("SW_ROOT", "."))
data, logs, backups = [root / x for x in ("data", "logs", "backups")]
for d in data, logs, backups:
    d.mkdir(parents=True, exist_ok=True)
secret = os.getenv("APP_SECRET_KEY")
if not secret:
    p = data / "secret"
    if not p.exists():
        p.touch(mode=0o600)
        p.write_text(secrets.token_hex(32))
    secret = p.read_text()
if len(secret) < 32:
    raise RuntimeError("APP_SECRET_KEY zu kurz")
cipher = Fernet(base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest()))
db = data / "watch.db"
engine = create_engine(f"sqlite:///{db}", connect_args={"timeout": 30})


@event.listens_for(engine, "connect")
def setup(c, _):
    c.execute("pragma foreign_keys=on")
    c.execute("pragma journal_mode=WAL")


with engine.begin() as conn:
    cfg = Config("alembic.ini")
    cfg.attributes["connection"] = conn
    command.upgrade(cfg, "head")
local = threading.local()


@contextmanager
def tx():
    with engine.begin() as c:
        local.c = c
        try:
            yield
        finally:
            local.c = None


def sql(q, *a):
    def run(c):
        r = c.exec_driver_sql(q, a)
        return [dict(x) for x in r.mappings()] if r.returns_rows else r.lastrowid

    if getattr(local, "c", None) != None:
        return run(local.c)
    with engine.begin() as c:
        return run(c)


def one(q, *a):
    return next(iter(sql(q, *a)), {})


kinds = [
    "Neu verfügbar",
    "Angekündigt",
    "Termin bekannt",
    "Beendet",
    "Abgesetzt",
    "Wieder verfügbar",
    "Prüffehler",
]
defaults = dict(
    TZ="Europe/Berlin",
    TMDB_LANGUAGE="de-DE",
    WATCH_REGION="DE",
    WATCH_PROVIDER="Netflix,Netflix Standard with Ads",
    CHECK_TIME="06:00",
    CHECK_DAYS="1",
    NTFY_ENABLED="false",
    NTFY_SERVER="https://ntfy.sh",
    NTFY_TOPIC="",
    NTFY_TOKEN="",
    PRIORITY="3",
    EVENTS="0",
    SPECIALS="false",
    THEME="Dunkel",
    BACKUP_DAYS="14",
)


def settings():
    x = {k: os.getenv(k, v) for k, v in defaults.items()}
    for r in sql("select * from settings"):
        x[r["key"]] = (
            cipher.decrypt(r["value"]).decode()
            if r["key"] == "NTFY_TOKEN"
            else r["value"]
        )
    return x


def now():
    return datetime.now(ZoneInfo(settings()["TZ"])).isoformat(timespec="seconds")


def log(msg):
    sql("insert into system_logs(created,message) values(?,?)", now(), msg)
    with (logs / "system.log").open("a") as f:
        print(now(), msg, file=f)


token = os.getenv("TMDB_API_TOKEN")
cache = {}
client = httpx.Client(timeout=12)


def api(path, fresh=False, **params):
    if not token:
        raise ValueError("TMDB_API_TOKEN fehlt")
    key = (path, str(params))
    if not fresh and cache.get(key, (0,))[0] > time.time():
        return cache[key][1]
    for i in range(3):
        try:
            r = client.get(
                "https://api.themoviedb.org/3/" + path,
                params=params,
                headers={"Authorization": "Bearer " + token},
            )
            r.raise_for_status()
            v = r.json()
            if not fresh:
                if len(cache) > 500:
                    cache.clear()
                cache[key] = (time.time() + 900, v)
            return v
        except httpx.HTTPError as ex:
            resp = getattr(ex, "response", None)
            if (
                i == 2
                or resp is not None
                and resp.status_code < 500
                and resp.status_code != 429
            ):
                raise
            delay = (
                int(resp.headers.get("Retry-After", 2**i)) if resp is not None else 2**i
            )
            if delay > 60:
                raise
            time.sleep(delay)


def search(q, kind="tv"):
    for lang in dict.fromkeys([settings()["TMDB_LANGUAGE"], "en-US"]):
        rows = api("search/" + kind, query=q, language=lang)["results"]
        if rows:
            return rows
    return []


def providers(c):
    names = {n.strip().casefold() for n in c["WATCH_PROVIDER"].split(",")}
    region = c["WATCH_REGION"]
    rows = api("watch/providers/tv", watch_region=region, language="en-US")["results"]
    matches = {
        r["provider_name"].casefold(): r["provider_id"]
        for r in rows
        if r["provider_name"].casefold() in names
    }
    if names != matches.keys():
        raise ValueError("Anbieternamen prüfen")
    for name, pid in matches.items():
        sql("insert or replace into watch_providers values(?,?,?)", region, name, pid)
    return set(matches.values())


def listed(result, region, ids):
    if not isinstance(result, dict) or not isinstance(result.get("results"), dict):
        return None
    row = result["results"].get(region)
    if not isinstance(row, dict):
        return None
    offers = row.get("flatrate")
    if not isinstance(offers, list) or any(
        not isinstance(i, dict) or not isinstance(i.get("provider_id"), int)
        for i in offers
    ):
        return None
    return bool(ids.intersection(i["provider_id"] for i in offers))


def episodes(k):
    return sql(
        "select episodes.*,coalesce(seen,0) seen from episodes left join watch_progress on e=episodes.id where k=? order by n",
        k,
    )


def complete(k):
    return k["total"] > 0 and sum(e["seen"] for e in episodes(k["id"])) >= k["total"]


def notice(s, i, msg):
    c = settings()
    state = (
        "Offen"
        if c["NTFY_ENABLED"] == "true" and str(i) in c["EVENTS"].split(",")
        else "Nur Verlauf"
    )
    sql(
        "insert into notifications(s,kind,message,created,state) values(?,?,?,?,?)",
        s,
        kinds[i],
        msg,
        now(),
        state,
    )


def remember(series_id):
    sql("insert or ignore into watchlist(s) values(?)", series_id)


def prioritize(k):
    # A playback counts as a start, but is never a completion.
    if k["n"] <= 1 or k["ever"]:
        return
    sql(
        """insert or ignore into plan_priority(k)
        select ? from series a
        where a.id=? and a.tracked=1 and a.archive=0
        and a.status not in ('Pausiert','Abgebrochen')
        and (exists(select 1 from watch_history where s=a.id)
          or exists(select 1 from seasons join episodes on k=seasons.id
                    join watch_progress on e=episodes.id where s=a.id and seen=1))""",
        k["id"],
        k["s"],
    )


def observe(k, value, c, msg, notify):
    if value is None:
        sql("update seasons set available=null where id=?", k["id"])
        return
    if value != k["known"]:
        sql(
            "insert into availability_history(k,region,providers,available,detected) values(?,?,?,?,?)",
            k["id"],
            c["WATCH_REGION"],
            c["WATCH_PROVIDER"],
            int(value),
            now(),
        )
        if value and notify and (k["known"] == 0 or k["novel"]) and not complete(k):
            prioritize(k)
            notice(
                k["s"],
                5 if k["ever"] else 0,
                msg + " · " + c["WATCH_PROVIDER"] + " (" + c["WATCH_REGION"] + ")",
            )
    sql(
        "update seasons set available=?,known=?,ever=max(ever,?),novel=0 where id=?",
        int(value),
        int(value),
        int(value),
        k["id"],
    )


def metadata(path, lang, fresh):
    a = api(path, fresh, language=lang)
    b = api(path, fresh, language="en-US") if lang != "en-US" else a
    for key in ["name", "overview"]:
        a[key] = a.get(key) or b.get(key, "")
    return a, b


def refresh(t, initial=False):
    c = settings()
    path = f"tv/{t}"
    a, _ = metadata(path, c["TMDB_LANGUAGE"], True)
    old = one("select * from series where tmdb=?", t)
    notify = bool(old.get("baseline") and old["tracked"])
    with tx():
        sql("insert or ignore into series(tmdb,status) values(?,'Nicht begonnen')", t)
        s = one("select id from series where tmdb=?", t)["id"]
        sql(
            "update series set title=?,original=?,description=?,poster=?,backdrop=?,genres=?,score=?,production=?,year=? where id=?",
            a["name"],
            a["original_name"],
            a["overview"],
            a.get("poster_path"),
            a.get("backdrop_path"),
            ", ".join(g["name"] for g in a["genres"]),
            a["vote_average"],
            a["status"],
            (a.get("first_air_date") or "")[:4],
            s,
        )
        if old and old["production"] != a["status"]:
            log(a["name"] + " · Produktionsstatus geändert")
            if notify and a["status"] in ["Ended", "Canceled"]:
                notice(s, 3 if a["status"] == "Ended" else 4, a["name"])
    try:
        ids = providers(c)
    except Exception:
        ids = set()
        log("Anbieterabgleich fehlgeschlagen")
    ok = bool(ids)
    for info in a["seasons"]:
        n = info["season_number"]
        if n == 0 and c["SPECIALS"] != "true":
            continue
        url = f"{path}/season/{n}"
        msg = f"{a['name']} · Staffel {n}"
        k = one("select * from seasons where s=? and n=?", s, n)
        air = info.get("air_date") or k.get("air")
        with tx():
            if not k:
                sql(
                    "insert into seasons(s,n,external,first_seen,novel) values(?,?,?,?,?)",
                    s,
                    n,
                    info["id"],
                    now(),
                    int(notify and n > 0),
                )
                if old.get("baseline") and n > 0:
                    log(msg + " neu erkannt")
                    if notify and (not air or air > now()[:10]):
                        notice(s, 1, msg)
            if notify and air and air >= now()[:10] and not k.get("air"):
                notice(s, 2, msg + " · International " + air)
            sql(
                "update seasons set total=?,air=? where s=? and n=?",
                info["episode_count"],
                air,
                s,
                n,
            )
            k = one("select * from seasons where s=? and n=?", s, n)
        try:
            detail, en = metadata(url, c["TMDB_LANGUAGE"], not initial)
            names = {e["episode_number"]: e["name"] for e in en["episodes"]}
            with tx():
                for e in detail["episodes"]:
                    num = e["episode_number"]
                    sql(
                        """insert into episodes(k,n,external,title,english,air,runtime) values(?,?,?,?,?,?,?)
     on conflict(k,n) do update set title=excluded.title,english=excluded.english,air=excluded.air,runtime=excluded.runtime""",
                        k["id"],
                        num,
                        e["id"],
                        e["name"] or names.get(num),
                        names.get(num),
                        e.get("air_date"),
                        e.get("runtime"),
                    )
        except Exception:
            ok = False
            log(msg + " · Episodendaten fehlen")
        result = {}
        try:
            if ids:
                result = api(url + "/watch/providers", True)
            value = listed(result, c["WATCH_REGION"], ids) if ids else None
            row = (result.get("results") or {}).get(c["WATCH_REGION"]) or {}
            link = row.get("link") or ""
            if link.startswith("https://www.themoviedb.org/"):
                sql("update seasons set link=? where id=?", link, k["id"])
        except Exception:
            value = None
            ok = False
            log(msg + " · Anbieter nicht erreichbar")
        with tx():
            observe(k, value, c, msg, notify)
            if value and not k["known"] and not complete(k):
                sql(
                    "update series set status='In Bearbeitung' where id=? and status in ('Auf aktuellem Stand','Abgeschlossen')",
                    s,
                )
    if ok:
        sql("update series set baseline=1,checked=? where id=?", now(), s)
    return s, ok


import csv, io


def parse(raw):
    text = raw.decode("utf-8-sig")
    rows = csv.reader(
        io.StringIO(text),
        delimiter=csv.Sniffer()
        .sniff(text.splitlines()[0], delimiters=",;\t|")
        .delimiter,
    )
    header = [x.strip().lower() for x in next(rows)]
    ti = next(i for i, x in enumerate(header) if x in ("titel", "title"))
    di = next(i for i, x in enumerate(header) if x in ("datum", "date"))
    for row in rows:
        if not row:
            continue
        title = row[ti].strip()
        for fmt in (
            "%Y-%m-%d",
            "%d.%m.%Y",
            "%d.%m.%y",
            "%m/%d/%y",
            "%m/%d/%Y",
            "%d/%m/%Y",
            "%d-%m-%Y",
        ):
            try:
                day = datetime.strptime(row[di].strip(), fmt).date().isoformat()
                break
            except ValueError:
                pass
        else:
            raise ValueError("Datum")
        m = re.fullmatch(r"(.+?):\s*(?:Staffel|Season)\s*(\d+):\s*(.+)", title, re.I)
        yield dict(
            title=title,
            day=day,
            name=m[1].strip() if m else title,
            n=int(m[2]) if m else None,
            ep=m[3] if m else "",
        )


def preview(raw):
    result = []
    seen = set()
    lookup = {}
    for r in parse(raw):
        name = r["name"]
        key = (r["title"], r["day"])
        r.update(options=[], chosen=None)
        if key in seen or one(
            "select id from watch_history where title=? and played=?", *key
        ):
            state = "Bereits vorhanden"
        elif r["n"] is None:
            state = (
                "Film"
                if any(
                    x["title"].casefold() == name.casefold()
                    for x in search(name, "movie")
                )
                else "Nicht erkannt"
            )
        else:
            if name not in lookup:
                lookup[name] = search(name)
            opts = lookup[name]
            exact = [
                x["id"]
                for x in opts
                if name.casefold()
                in (x["name"].casefold(), x["original_name"].casefold())
            ]
            chosen = one(
                "select tmdb from series join import_mappings on s=id where import_mappings.title=?",
                name,
            ).get("tmdb")
            r.update(
                options=opts, chosen=chosen or (exact[0] if len(exact) == 1 else None)
            )
            state = (
                "Erkannt" if r["chosen"] else "Mehrdeutig" if opts else "Nicht erkannt"
            )
        seen.add(key)
        result.append(dict(r, state=state))
    return result


def ingest(rows, choices):
    for name, t in choices.items():
        if not t:
            continue
        s = (
            one("select id from series where tmdb=?", t).get("id")
            or refresh(t, True)[0]
        )
        with tx():
            sql(
                "update series set status='In Bearbeitung' where id=? and status='Nicht begonnen'",
                s,
            )
            sql("insert or replace into import_mappings values(?,?)", name, s)
            for r in rows:
                if name != r["name"] or r["n"] is None:
                    continue
                k = one("select id from seasons where s=? and n=?", s, r["n"])
                m = re.fullmatch(r"(?:Folge|Episode)\s*(\d+)", r["ep"], re.I)
                hits = [
                    e["id"]
                    for e in episodes(k.get("id"))
                    if (
                        e["n"] == int(m[1])
                        if m
                        else r["ep"].casefold()
                        in [str(e[x]).casefold() for x in ("title", "english")]
                    )
                ]
                sql(
                    "insert or ignore into watch_history(s,e,title,played) values(?,?,?,?)",
                    s,
                    hits[0] if len(hits) == 1 else None,
                    r["title"],
                    r["day"],
                )
                sql(
                    "update series set lastdate=max(coalesce(lastdate,''),?) where id=? and manual=0",
                    r["day"],
                    s,
                )
    sql("insert into import_history(created,amount) values(?,?)", now(), len(rows))


from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

scheduler = BackgroundScheduler()
lock = threading.Lock()


def publish(title, message):
    c = settings()
    headers = {"Authorization": "Bearer " + c["NTFY_TOKEN"]} if c["NTFY_TOKEN"] else {}
    client.post(
        c["NTFY_SERVER"].rstrip("/") + "/",
        headers=headers,
        json=dict(
            topic=c["NTFY_TOPIC"],
            title="SeasonWatch · " + title,
            message=message,
            priority=int(c["PRIORITY"]),
        ),
    ).raise_for_status()


def deliver(manual=False):
    for r in sql("select * from notifications where state in ('Offen','Fehler')"):
        if settings()["NTFY_ENABLED"] != "true" or (not manual and r["attempts"] >= 5):
            continue
        try:
            publish(r["kind"], r["message"])
            state = "Gesendet"
        except Exception:
            state = "Fehler"
            log("ntfy-Versand fehlgeschlagen")
        sql(
            "update notifications set state=?,attempts=attempts+1 where id=?",
            state,
            r["id"],
        )


def backup():
    dest = backups / (datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".db")
    with sqlite3.connect(db) as src, sqlite3.connect(dest) as out:
        src.backup(out)
    for f in backups.glob("*.db"):
        if f.stat().st_mtime < time.time() - 86400 * int(settings()["BACKUP_DAYS"]):
            f.unlink()
    return dest


def check(t=None, auto=False):
    if auto and not token:
        return
    rows = (
        [t]
        if t
        else [
            x["tmdb"]
            for x in sql(
                "select tmdb from series"
                + (" where tracked=1" if auto else "")
                + " order by id"
            )
        ]
    )
    failed = 0
    for i, x in enumerate(rows):
        sql("update scheduled_jobs set progress=?", f"Prüfung {i + 1} / {len(rows)}")
        try:
            failed += not refresh(x)[1]
        except Exception as e:
            failed += 1
            log(f"TMDB {x} · {type(e).__name__}")
            sql(
                "update seasons set available=null where s=(select id from series where tmdb=?)",
                x,
            )
    if failed and auto:
        notice(None, 6, f"{failed} Serien mit Fehlern")
    if not failed and not t:
        sql("update scheduled_jobs set last=?", now())
    sql(
        "update scheduled_jobs set progress=?", f"{len(rows)} geprüft · {failed} Fehler"
    )
    deliver()


def tick():
    with lock:
        c = settings()
        job = one("select * from scheduled_jobs")
        if not job["next"] or job["next"] <= now():
            dt = datetime.fromisoformat(now())
            planned = dt.replace(
                hour=int(c["CHECK_TIME"][:2]), minute=int(c["CHECK_TIME"][3:]), second=0
            )
            if job["next"]:
                check(auto=True)
                planned += timedelta(days=int(c["CHECK_DAYS"]))
            if planned <= dt:
                planned += timedelta(days=int(c["CHECK_DAYS"]))
            sql(
                "update scheduled_jobs set next=?",
                planned.replace(tzinfo=ZoneInfo(c["TZ"])).isoformat(),
            )
        deliver()
