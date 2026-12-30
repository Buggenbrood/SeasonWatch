from core import *
import json, hmac
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from fastapi.responses import RedirectResponse, Response, FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from starlette.concurrency import run_in_threadpool
from urllib.parse import urlsplit


@asynccontextmanager
async def lifespan(app):
    tick()
    scheduler.add_job(tick, "interval", minutes=1, id="tick", replace_existing=True)
    scheduler.add_job(
        backup,
        CronTrigger(hour=3, minute=15, timezone=settings()["TZ"]),
        id="backup",
        replace_existing=True,
    )
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=secret,
    same_site="strict",
    https_only=os.getenv("COOKIE_SECURE") == "true",
    max_age=86400,
)
app.mount("/static", StaticFiles(directory="static"))
views = Jinja2Templates(directory="templates")
pages = [
    "Dashboard",
    "Meine Serien",
    "Neu verfügbar",
    "Kalender",
    "Netflix-Import",
    "Benachrichtigungen",
    "Statistiken",
    "Einstellungen",
    "Systemprotokoll",
    "Serienplan",
    "Merkliste",
]
statuses = [
    "Merkliste",
    "In Bearbeitung",
    "Auf aktuellem Stand",
    "Pausiert",
    "Abgebrochen",
    "Nicht begonnen",
    "Abgeschlossen",
]
production = {
    "Ended": "Beendet",
    "Canceled": "Abgesetzt",
    "Returning Series": "Fortlaufend",
    "In Production": "In Produktion",
    "Planned": "Geplant",
    "Pilot": "Pilot",
}
filters = [
    "Alle Serien",
    "Favoriten",
    "Neue Staffeln verfügbar",
    "Noch nicht gesehen",
    "Auf aktuellem Stand",
    "Angekündigte Staffeln",
    "Warten auf Netflix",
    "Abgeschlossen",
    "Abgesetzt",
    "Pausiert",
    "Archiviert",
]
sorts = [
    "Alphabetisch",
    "Zuletzt angesehen",
    "Zuletzt hinzugefügt",
    "Neue Veröffentlichungen",
    "Bewertung",
    "Fortschritt",
]
labels = [
    "Zeitzone",
    "Metadatensprache",
    "Region",
    "Anbieter (englische Namen, mit Komma trennen)",
    "Prüfzeit",
    "Intervall in Tagen",
    "ntfy aktiv",
    "ntfy-Server",
    "Topic",
    "Access Token",
    "Priorität",
    "Ereignisse",
    "Specials anzeigen",
    "Design",
    "Backup-Aufbewahrung in Tagen",
]
tables = [
    "series",
    "seasons",
    "episodes",
    "watch_progress",
    "watch_history",
    "import_mappings",
    "import_history",
    "availability_history",
    "notifications",
    "watchlist",
    "plan_priority",
]


def export():
    return {t: sql("select * from " + t) for t in tables}


def restore(obj, full=False):
    backup()
    with tx():
        for t in reversed(tables):
            sql("delete from " + t)
        for t in tables:
            if t not in obj and t in ("watchlist", "plan_priority"):
                if t == "watchlist":
                    sql(
                        "insert into watchlist(s) select id from series where status='Merkliste' order by id"
                    )
                continue
            keys = [x["name"] for x in sql("pragma table_info(" + t + ")")]
            for row in obj[t]:
                if set(row) != set(keys):
                    raise ValueError()
                sql(
                    "insert into " + t + " values(" + ",".join("?" * len(keys)) + ")",
                    *[row[k] for k in keys],
                )
        sql("update notifications set state='Nur Verlauf' where state!='Gesendet'")
        if full:
            sql("delete from settings")
            for r in obj["settings"]:
                sql("insert into settings values(?,?)", r["key"], r["value"])
            settings()
        else:
            sql("update seasons set available=null,known=null,novel=0")


def save(f):
    c = {k: f.get(k, "").strip() for k in defaults}
    ZoneInfo(c["TZ"])
    datetime.strptime(c["CHECK_TIME"], "%H:%M")
    u = urlsplit(c["NTFY_SERVER"])
    if (
        not re.fullmatch(r"\d\d:\d\d", c["CHECK_TIME"])
        or not re.fullmatch("[A-Z]{2}", c["WATCH_REGION"])
        or not re.fullmatch("[a-z]{2}-[A-Z]{2}", c["TMDB_LANGUAGE"])
        or not c["WATCH_PROVIDER"]
        or u.scheme not in ("https", "http")
        or not u.hostname
        or u.username
        or not re.fullmatch("[a-zA-Z0-9_-]*", c["NTFY_TOPIC"])
        or c["NTFY_ENABLED"] == "true"
        and not c["NTFY_TOPIC"]
    ):
        raise ValueError()
    for k, m in [("CHECK_DAYS", 365), ("BACKUP_DAYS", 3650), ("PRIORITY", 5)]:
        if not 1 <= int(c[k]) <= m:
            raise ValueError()
    c["EVENTS"] = ",".join(f.getlist("event"))
    old = settings()
    with tx():
        if any(c[k] != old[k] for k in ("WATCH_REGION", "WATCH_PROVIDER")):
            sql("delete from plan_priority")
            sql("update series set baseline=0")
            sql("update seasons set known=null,available=null,ever=0,novel=0,link=null")
        for k, v in c.items():
            if k == "NTFY_TOKEN":
                if (
                    not v
                    and old["NTFY_SERVER"] == c["NTFY_SERVER"]
                    and not f.get("clear")
                ):
                    continue
                v = cipher.encrypt(v.encode())
            sql("insert or replace into settings values(?,?)", k, v)
        sql("update scheduled_jobs set next=null")


def library(c):
    items = sql("select * from series order by title collate nocase")
    today = now()[:10]
    for a in items:
        seasons = sql(
            "select * from seasons where s=? and n>=? order by n",
            a["id"],
            int(c["SPECIALS"] != "true"),
        )
        a.update(
            seasons=seasons,
            prod=production.get(a["production"], "Unbekannt"),
            seen=0,
            total=0,
            minutes=0,
            done=0,
            avail=0,
            latest="",
        )
        played = {
            r["e"]: r["d"]
            for r in sql(
                "select e,max(played) d from watch_history where s=? group by e",
                a["id"],
            )
        }
        for k in seasons:
            eps = episodes(k["id"])
            for e in eps:
                e["played"] = played.get(e["id"])
            seen = sum(e["seen"] for e in eps)
            done = seen >= k["total"] > 0
            future = not k["air"] or k["air"] > today
            k.update(
                eps=eps,
                seen=seen,
                done=done,
                future=future,
                new=k["available"] == 1 and not done,
                wait=k["available"] == 0 and not future,
            )
            a["minutes"] += sum(e["runtime"] or 45 for e in eps if e["seen"])
            a["done"] += done
            a["avail"] += k["available"] == 1
            a["seen"] += seen
            a["total"] += k["total"]
            a["latest"] = max(a["latest"], k["air"] or "")
        a.update(
            percent=round(100 * a["seen"] / max(1, a["total"])),
            new=any(k["new"] for k in seasons),
            future=any(k["future"] for k in seasons),
            wait=any(k["wait"] for k in seasons),
        )
    return items


def make_plan(items):
    positions = {r["s"]: r["id"] for r in sql("select * from watchlist")}
    arrivals = {r["k"]: r["id"] for r in sql("select * from plan_priority")}
    played = {r["s"] for r in sql("select distinct s from watch_history")}
    plan, wishlist = [], []
    today = now()[:10]
    for a in items:
        sid = a["id"]
        a["listed"] = sid in positions
        if a["listed"]:
            wishlist.append(a)
        a["priority"] = None
        a["planned"] = False
        if a["archive"] or a["status"] in ("Pausiert", "Abgebrochen"):
            continue
        # A failed check must not change queue order. Keep the last confirmed state.
        available = [k for k in a["seasons"] if k["known"] == 1]
        pending = []
        for k in available:
            if k["done"]:
                continue
            unseen = [e for e in k["eps"] if not e["seen"]]
            k["next_open"] = next(
                (e for e in unseen if not e["air"] or e["air"] <= today), None
            )
            # If the episode list is incomplete we cannot infer completion.
            if k["next_open"] or not unseen or len(k["eps"]) < k["total"]:
                pending.append(k)
        if a["tracked"] and (a["seen"] or sid in played):
            a["priority"] = min(
                (k for k in pending if k["id"] in arrivals),
                key=lambda k: arrivals[k["id"]],
                default=None,
            )
        if not (a["priority"] or a["listed"]):
            continue
        if not pending and (available or (a["total"] and a["seen"] >= a["total"])):
            continue
        if (
            not pending
            and a["done"]
            and not any(k["known"] is None and not k["done"] for k in a["seasons"])
        ):
            continue
        season = a["priority"] or next(iter(pending), None)
        a["next_season"] = season
        a["next_episode"] = season["next_open"] if season else None
        a["planned"] = True
        plan.append(a)
    plan.sort(
        key=lambda a: (
            (0, arrivals[a["priority"]["id"]])
            if a["priority"]
            else (1, positions[a["id"]])
        )
    )
    wishlist.sort(key=lambda a: positions[a["id"]])
    return plan, wishlist


def authenticated(r):
    u = one("select * from users")
    return bool(u and u["session"] and u["session"] == r.session.get("uid"))


@app.middleware("http")
async def protect(r, call_next):
    if (
        r.method == "POST"
        and not 0 < int(r.headers.get("content-length", 0)) <= 12 * 1024**2
    ):
        return Response("Datei zu groß", 413)
    res = await call_next(r)
    res.headers.update(
        {
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' https://image.tmdb.org; style-src 'self' 'unsafe-inline'; form-action 'self'; base-uri 'none'",
        }
    )
    return res


@app.get("/health")
def health():
    return one("select 1 as ok")


@app.get("/export/{fmt}")
def download(r: Request, fmt: str):
    if not authenticated(r):
        raise HTTPException(403)
    with lock:
        if fmt == "db":
            return FileResponse(backup(), filename="SeasonWatch.db")
        if fmt == "json":
            body = json.dumps(export(), ensure_ascii=False)
        elif fmt == "csv":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["Titel", "Status", "Bewertung", "Zuletzt", "Notizen"])
            for a in sql("select * from series"):
                w.writerow(
                    [
                        (
                            "'" + v
                            if isinstance(v, str)
                            and v.lstrip().startswith(("=", "+", "-", "@"))
                            else v
                        )
                        for v in [
                            a["title"],
                            a["status"],
                            a["rating"],
                            a["lastdate"],
                            a["notes"],
                        ]
                    ]
                )
            body = buf.getvalue()
        else:
            raise HTTPException(404)
        return Response(
            body,
            headers={"Content-Disposition": "attachment; filename=SeasonWatch." + fmt},
        )


pending = {}


def redirect(r, url, msg="Gespeichert"):
    r.session["msg"] = msg
    return RedirectResponse(url, 303)


def runcheck(t):
    try:
        check(t)
    finally:
        lock.release()


def password(p, salt):
    return hashlib.scrypt(
        p.encode(), salt=salt.encode(), n=2**15, r=8, p=2, maxmem=128 * 1024**2
    ).hex()


def action(r, f, bg):
    op = f["op"]
    s = int(f.get("s", 0))
    url = "/?p=" + str(int(f.get("p", 0)))
    if op == "login":
        with lock:
            u = one("select * from users")
            name = f["name"].strip()
            p = f["password"]
            if not u:
                if not name or len(p) < 12:
                    raise ValueError()
                salt = secrets.token_hex(16)
                sql(
                    "insert into users(name,password) values(?,?)",
                    name,
                    salt + password(p, salt),
                )
            elif (
                not hmac.compare_digest(
                    u["password"][32:], password(p, u["password"][:32])
                )
                or name != u["name"]
            ):
                time.sleep(1)
                return redirect(r, "/", "Anmeldung fehlgeschlagen")
            r.session.clear()
            r.session["uid"] = secrets.token_hex()
            sql("update users set session=?", r.session["uid"])
            return redirect(r, "/", "Willkommen")
    if not authenticated(r):
        raise HTTPException(403)
    if op == "check":
        if not lock.acquire(False):
            return redirect(r, url, "Prüfung läuft bereits")
        bg.add_task(runcheck, one("select tmdb from series where id=?", s).get("tmdb"))
        return redirect(r, url, "Prüfung gestartet")
    if not lock.acquire(False):
        return redirect(r, url, "Vorgang läuft. Bitte erneut versuchen.")
    try:
        if op == "logout":
            pending.clear()
            sql("update users set session=null")
            r.session.clear()
            return RedirectResponse("/", 303)
        elif op == "save":
            save(f)
        elif op == "test":
            return redirect(
                r,
                url,
                "TMDB verbunden · Anbieter-IDs " + str(sorted(providers(settings()))),
            )
        elif op == "ntfy":
            publish("Test", "Verbindung erfolgreich")
        elif op == "retry":
            deliver(True)
        elif op == "backup":
            backup()
        elif op == "restore":
            path = backups / f["file"]
            if path.parent != backups or path.suffix != ".db" or not path.is_file():
                raise ValueError()
            with sqlite3.connect(path) as src:
                src.row_factory = sqlite3.Row
                restore(
                    {
                        t: [dict(x) for x in src.execute("select * from " + t)]
                        for t in tables + ["settings"]
                        if src.execute(
                            "select 1 from sqlite_master where type='table' and name=?",
                            (t,),
                        ).fetchone()
                    },
                    True,
                )
        elif op == "json":
            restore(json.load(f["file"].file))
        elif op == "preview":
            rows = preview(f["file"].file.read())
            pending.clear()
            pending[r.session["uid"]] = rows
            return redirect(r, url, "Vorschau bereit")
        elif op == "import":
            rows = pending[r.session["uid"]]
            names = list(
                dict.fromkeys(
                    x["name"]
                    for x in rows
                    if x["n"] != None and x["state"] != "Bereits vorhanden"
                )
            )
            ingest(
                rows, {name: int(f.get(str(i)) or 0) for i, name in enumerate(names)}
            )
            pending.clear()
        elif op == "add":
            s = refresh(int(f["tmdb"]), True)[0]
            with tx():
                remember(s)
                sql(
                    "update series set status='Merkliste' where id=? and status='Nicht begonnen'",
                    s,
                )
        elif op in ("remember", "forget", "dismiss"):
            with tx():
                if op == "remember":
                    remember(s)
                    sql(
                        "update series set status='Merkliste' where id=? and status='Nicht begonnen'",
                        s,
                    )
                else:
                    sql("delete from watchlist where s=?", s)
                    sql(
                        "update series set status='Nicht begonnen' where id=? and status='Merkliste'",
                        s,
                    )
                    if op == "dismiss":
                        sql(
                            "delete from plan_priority where k in (select id from seasons where s=?)",
                            s,
                        )
            return redirect(r, url if int(f.get("p", 0)) in (9, 10) else f"/?s={s}")
        elif op == "remove":
            sql("delete from series where id=?", s)
            s = 0
        elif op == "edit":
            if f["status"] not in statuses or not 0 <= int(f["rating"]) <= 10:
                raise ValueError()
            last = f["lastdate"] or None
            if last:
                date.fromisoformat(last)
            with tx():
                if f["status"] == "Merkliste":
                    remember(s)
                sql(
                    "update series set status=?,favorite=?,tracked=?,archive=?,rating=?,notes=?,manual=case when lastdate is not ? then 1 else manual end,lastdate=? where id=?",
                    f["status"],
                    int("favorite" in f),
                    int("tracked" in f),
                    int("archive" in f),
                    int(f["rating"]),
                    f["notes"],
                    last,
                    last,
                    s,
                )
        elif op == "mark":
            k = int(f.get("k", 0))
            e = int(f.get("e", 0))
            v = int(f["value"])
            if v not in (0, 1):
                raise ValueError()
            with tx():
                sql(
                    """insert or replace into watch_progress select episodes.id,?,? from episodes join seasons on seasons.id=k where s=? and (?=0 or k=?) and (?=0 or episodes.id=?) and seasons.n>=?""",
                    v,
                    now(),
                    s,
                    k,
                    k,
                    e,
                    e,
                    int(settings()["SPECIALS"] != "true"),
                )
                if v:
                    sql(
                        "update series set lastdate=? where id=? and manual=0",
                        now()[:10],
                        s,
                    )
        else:
            raise ValueError()
        if op == "mark" and url == "/?p=9":
            return redirect(r, url, "Folge als gesehen markiert")
        return redirect(r, "/?s=" + str(s) if s else url)
    finally:
        lock.release()


@app.post("/")
async def submit(r: Request, bg: BackgroundTasks):
    try:
        async with r.form(max_fields=10000) as f:
            if not r.session.get("csrf") or f.get("csrf") != r.session["csrf"]:
                raise HTTPException(403)
            return await run_in_threadpool(action, r, f, bg)
    except HTTPException:
        raise
    except Exception as e:
        log("Aktion fehlgeschlagen · " + type(e).__name__)
        return redirect(
            r, "/", "Aktion fehlgeschlagen. Eingaben, API und Systemprotokoll prüfen."
        )


@app.get("/")
def index(
    r: Request,
    p: int = 0,
    s: int = 0,
    q: str = "",
    find: str = "",
    fil: int = 0,
    sort: int = 0,
    genre: str = "",
    table: int = 0,
):
    csrf = r.session.setdefault("csrf", secrets.token_hex())
    auth = authenticated(r)
    setup = not one("select id from users")
    msg = r.session.pop("msg", "")
    c = settings()
    if (
        not 0 <= p < len(pages)
        or not 0 <= fil < len(filters)
        or not 0 <= sort < len(sorts)
    ):
        raise HTTPException(404)
    if auth:
        job = one("select * from scheduled_jobs")
        items = library(c)
        plan, wishlist = make_plan(items)
        history = (
            sql("select * from watch_history where s=? order by played desc", s)
            if s
            else []
        )
        detail = next((x for x in items if x["id"] == s), None)
        active = [a for a in items if not a["archive"]]
        pairs = [(a, k) for a in active for k in a["seasons"]]
        new = [x for x in pairs if x[1]["new"]]
        soon = sorted(
            [x for x in pairs if x[1]["future"]], key=lambda x: x[1]["air"] or "z"
        )
        recent = sorted(
            [a for a in active if a["lastdate"]],
            key=lambda x: x["lastdate"],
            reverse=True,
        )
        metrics = [
            (sum(a["tracked"] for a in active), "Beobachtet"),
            (sum(a["done"] for a in active), "Staffeln"),
            (sum(a["seen"] for a in active), "Episoden"),
            (len(new), "Neu verfügbar"),
            (len(soon), "Angekündigt"),
            (sum(a["status"] == "Abgeschlossen" for a in active), "Abgeschlossen"),
            (str(sum(a["minutes"] for a in active) // 60) + " h", "Spielzeit ≈"),
        ]
        genres = sorted({g for a in items for g in a["genres"].split(", ") if g})
        shown = [
            a
            for a in items
            if bool(a["archive"]) == (fil == 10)
            and q.casefold() in (a["title"] + " " + a["original"]).casefold()
            and (not genre or genre in a["genres"].split(", "))
            and [
                True,
                a["favorite"],
                a["new"],
                not a["seen"],
                a["status"] == statuses[2],
                a["future"],
                a["wait"],
                a["status"] == statuses[-1],
                a["prod"] == "Abgesetzt",
                a["status"] == "Pausiert",
                True,
            ][fil]
        ]
        shown.sort(
            key=lambda a: [
                a["title"].casefold(),
                a["lastdate"] or "",
                a["id"],
                a["latest"],
                a["rating"],
                a["percent"],
            ][sort],
            reverse=bool(sort),
        )
        try:
            hits = search(find) if find else []
        except Exception:
            hits = []
            msg = "TMDB-Suche fehlgeschlagen"
        rows = pending.get(r.session["uid"], [])
        groups = {}
        for x in rows:
            if x["n"] != None and x["state"] != "Bereits vorhanden":
                groups.setdefault(x["name"], x)
        files = sorted([x.name for x in backups.glob("*.db")], reverse=True)
        events = sql("select * from notifications order by id desc limit 200")
        entries = sql("select * from system_logs order by id desc limit 200")
        changes = sql(
            "select title,n,availability_history.* from availability_history join seasons on k=seasons.id join series on s=series.id order by availability_history.id desc limit 100"
        )
    return views.TemplateResponse(
        request=r,
        name="main.html",
        context=dict(
            locals(),
            pages=pages,
            labels=labels,
            statuses=statuses,
            filters=filters,
            sorts=sorts,
            kinds=kinds,
            configured=bool(token),
        ),
    )


@app.get("/job")
def progress(r: Request):
    if not authenticated(r):
        raise HTTPException(403)
    return one("select progress,last,next from scheduled_jobs")
