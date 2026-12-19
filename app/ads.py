"""Airworthiness Directive tracker: storage, FAA sync and due-date logic.

State lives in its own database because ``cli.py --build`` deletes the analysis
database, and compliance records cannot be regenerated.  Three kinds of data are
kept apart so that none can overwrite another:

  FAA facts      tables ad, ad_component     rewritten by every sync
  readings       app/ad_reviews.json         summaries and intervals, versioned
  owner records  compliance, track, ...      only ever written by the owner

Every owner write also refreshes a JSON backup next to the database.

The rule behind every status: missing information never looks like compliance.

    uv run python -m app.ads sync      refresh from the FAA
    uv run python -m app.ads pending   ADs nobody has read yet, with their text files
    uv run python -m app.ads status    what is due
    uv run python -m app.ads restore FILE   load a backup into an empty tracker
"""
from __future__ import annotations

import calendar
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from app import ads_faa

REVIEWS = os.path.join(os.path.dirname(__file__), "ad_reviews.json")
KINDS = ("airframe", "engine", "propeller")
APPLICABILITY = ("applies", "check", "not_applicable")
SPAR_LIMIT = 5000.0
_sync_lock = threading.Lock()


def db_path() -> str:
    return os.environ.get("N38701_ADS_DB", "n38701_ads.db")


def docs_dir() -> str:
    return os.environ.get("N38701_ADS_DOCS",
                          os.path.join(os.path.dirname(os.path.abspath(db_path())), "ad_documents"))


def backup_path() -> str:
    return os.path.splitext(os.path.abspath(db_path()))[0] + "_backup.json"


SCHEMA = """
CREATE TABLE IF NOT EXISTS component (
    kind TEXT PRIMARY KEY, make TEXT, model TEXT, serial TEXT,
    ref_date TEXT, ref_tach REAL, ref_hours REAL, hours_label TEXT);
CREATE TABLE IF NOT EXISTS extra_search (
    id INTEGER PRIMARY KEY, component TEXT NOT NULL, model TEXT, ad_number TEXT);
CREATE TABLE IF NOT EXISTS setting (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS ad (
    ad_number TEXT PRIMARY KEY, doc_id TEXT, doc_unique_id TEXT, heading TEXT,
    subject TEXT, effective_date TEXT, faa_status TEXT, make TEXT, models TEXT,
    product_type TEXT, superseded_by TEXT, faa_url TEXT, file TEXT, text_file TEXT,
    sha256 TEXT, first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS ad_component (
    ad_number TEXT, component TEXT, current INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (ad_number, component));
CREATE TABLE IF NOT EXISTS track (
    ad_number TEXT PRIMARY KEY, applicability TEXT, note TEXT,
    confirmed_by TEXT, confirmed_on TEXT, confirmed_key TEXT);
CREATE TABLE IF NOT EXISTS compliance (
    id INTEGER PRIMARY KEY, ad_number TEXT NOT NULL, task TEXT NOT NULL,
    date TEXT NOT NULL, tach REAL, tach_source TEXT, part_hours REAL,
    method TEXT, logbook_ref TEXT, performed_by TEXT, notes TEXT,
    terminates INTEGER NOT NULL DEFAULT 0, created_at TEXT);
CREATE INDEX IF NOT EXISTS ix_compliance_ad ON compliance(ad_number, task, date);
"""
OWNER_TABLES = ("component", "extra_search", "setting", "track", "compliance")

# First-run values.  Hours are from the 11 Mar 2026 annual; the recorder's tach
# read 1633.67 on both sides of it, so 1633.7 is the tach reading that the other
# totals were taken at.  Everything here is editable on the AD page.
SEED = [
    ("airframe", "Piper Aircraft Inc.", "PA-28R-201T", "28R-7703260",
     "2026-03-11", 1633.7, 7778.4, "total time"),
    ("engine", "Continental Motors", "TSIO-360-FB", "232820-R",
     "2026-03-11", 1633.7, 236.7, "since major overhaul"),
    ("propeller", "Hartzell Propeller, Inc.", "PHC-C3Y", "QG1021B",
     "2026-03-11", 1633.7, 479.3, "total time"),
]
DEFAULTS = {"alert_hours": "25", "alert_days": "60"}


@contextlib.contextmanager
def connect(path: str | None = None):
    conn = sqlite3.connect(path or db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(SCHEMA)
        if not conn.execute("SELECT 1 FROM component").fetchone():
            conn.executemany("INSERT INTO component VALUES (?,?,?,?,?,?,?,?)", SEED)
        conn.executemany("INSERT OR IGNORE INTO setting VALUES (?,?)", DEFAULTS.items())
        conn.commit()
        with conn:
            yield conn
    finally:
        conn.close()


def _rows(conn, sql, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params)]


# --------------------------------------------------------------------------- #
# backup of what cannot be downloaded again
# --------------------------------------------------------------------------- #
def write_backup(conn) -> None:
    data = {t: _rows(conn, f"SELECT * FROM {t}") for t in OWNER_TABLES}
    tmp = backup_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, backup_path())


def restore(path: str) -> None:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    with connect() as conn:
        if conn.execute("SELECT 1 FROM compliance UNION SELECT 1 FROM track").fetchone():
            raise SystemExit("This tracker already holds records; restore needs an empty one.")
        for t in OWNER_TABLES:
            cols = [r["name"] for r in conn.execute(f"PRAGMA table_info({t})")]
            conn.execute(f"DELETE FROM {t}")
            conn.executemany(
                f"INSERT INTO {t} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [[r.get(c) for c in cols] for r in data.get(t, [])])
        write_backup(conn)


# --------------------------------------------------------------------------- #
# hours
# --------------------------------------------------------------------------- #
def recorded_tach(analysis_db: str, on: str | None = None) -> dict | None:
    """Tach from the engine-monitor headers: the latest, or as of a date.

    A header carries the tach at the *start* of a recording.  Where a later
    recording exists its header gives the exact figure; after the last one the
    run time is converted at the fleet's own tach/Hobbs ratio and marked as an
    estimate.  Reads only the 1-row-per-recording table, never `samples`.
    """
    if not os.path.exists(analysis_db):
        return None
    conn = sqlite3.connect(f"file:{os.path.abspath(analysis_db)}?mode=ro", uri=True)
    try:
        f = conn.execute("""SELECT substr(local_start,1,10), tach_start, hobbs_start, duration_s
                            FROM flights WHERE tach_start > 0
                            ORDER BY local_start, flight_number""").fetchall()
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if not f or (on and on < f[0][0]):
        return None
    if on:
        later = next((r for r in f if r[0] > on), None)
        if later:
            return dict(tach=later[1], date=on, estimated=False)
    d, tach, hobbs, dur = f[-1]
    span = (hobbs or 0) - (f[0][2] or 0)
    ratio = (tach - f[0][1]) / span if span > 0 else 1.0
    return dict(tach=round(tach + (dur or 0) / 3600 * min(ratio, 1.0), 1), date=d, estimated=True)


def current_tach(settings: dict, recorded: dict | None) -> dict | None:
    """The owner's own reading wins unless a later recording exists."""
    if settings.get("tach") and settings.get("tach_date"):
        if not recorded or settings["tach_date"] >= recorded["date"]:
            return dict(tach=float(settings["tach"]), date=settings["tach_date"],
                        estimated=False, source="entered")
    return dict(recorded, source="recorder") if recorded else None


def component_hours(c: dict, tach: float | None) -> float | None:
    if tach is None or c["ref_hours"] is None or c["ref_tach"] is None:
        return None
    return round(c["ref_hours"] + tach - c["ref_tach"], 1)


def factored_spar_hours(total: float, inspections_100h: int) -> float:
    """AD 2020-26-16 figure 1: (N x 100) + [T - (N x 100)] / 17."""
    commercial = inspections_100h * 100
    return commercial + (total - commercial) / 17


# --------------------------------------------------------------------------- #
# what is due
# --------------------------------------------------------------------------- #
def add_months(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


RANK = {"overdue": 0, "unread": 1, "due_soon": 2, "no_record": 3, "verify": 4,
        "ok": 5, "event": 6, "complied": 7, "terminated": 8, "not_applicable": 9}
ALERTING = ("overdue", "due_soon", "unread", "no_record", "verify")


def evaluate(task: dict, applicability: str, records: list[dict], *, today: date,
             tach: float | None, total: float | None, alert_hours: float,
             alert_days: int, spar_n: int | None = None) -> dict:
    """Status and next due point for one task.  `records` may be in any order."""
    out = dict(status=None, due_date=None, due_tach=None, hours_left=None,
               days_left=None, message="")

    def done(status, message=""):
        out.update(status=status, message=message)
        return out

    if applicability == "not_applicable":
        return done("not_applicable")
    records = sorted(records, key=lambda r: (r["date"], r["id"]))
    last = records[-1] if records else None
    if last and last["terminates"]:
        return done("terminated", "Closed by terminating action")

    if task["type"] == "spar" and not last:
        if spar_n is None or total is None:
            return done("no_record", "Enter the number of 100-hour inspections to calculate")
        f = factored_spar_hours(total, spar_n)
        if f >= SPAR_LIMIT:
            return done("overdue", f"{f:,.0f} factored hours: inspection due within 100 h of "
                                   f"reaching {SPAR_LIMIT:,.0f}")
        return done("ok", f"{f:,.0f} of {SPAR_LIMIT:,.0f} factored hours")

    if not last:
        if applicability == "check":
            return done("verify", "Confirm whether this applies")
        return done("no_record", "No compliance recorded")
    if task["type"] in ("one_time", "spar"):
        return done("complied")
    if task["type"] == "event":
        return done("event", task.get("trigger") or "")

    missing = []
    if task.get("hours"):
        if last["tach"] is None:
            missing.append("the tach at last compliance")
        elif tach is None:
            missing.append("the current tach")
        else:
            out["due_tach"] = round(last["tach"] + task["hours"] - (last["part_hours"] or 0), 1)
            out["hours_left"] = round(out["due_tach"] - tach, 1)
    if task.get("months"):
        due = add_months(date.fromisoformat(last["date"]), task["months"])
        out["due_date"] = due.isoformat()
        out["days_left"] = (due - today).days
    h, d = out["hours_left"], out["days_left"]
    if (h is not None and h < 0) or (d is not None and d < 0):
        return done("overdue")
    if missing:
        return done("no_record", "Cannot calculate: enter " + " and ".join(missing))
    if (h is not None and h <= alert_hours) or (d is not None and d <= alert_days):
        return done("due_soon")
    return done("ok")


# --------------------------------------------------------------------------- #
# readings
# --------------------------------------------------------------------------- #
def load_reviews() -> dict:
    with open(REVIEWS, encoding="utf-8") as f:
        return json.load(f)


def review_key(review: dict) -> str:
    """Changes when the reading or the document changes, voiding a sign-off."""
    return hashlib.sha256(json.dumps(review, sort_keys=True).encode()).hexdigest()[:16]


UNREAD_TASK = dict(key="main", title="Not read yet", type="one_time")


def snapshot(analysis_db: str, today: date | None = None) -> dict:
    """Everything the tracker page shows."""
    today = today or date.today()
    reviews = load_reviews()
    with connect() as conn:
        components = _rows(conn, "SELECT * FROM component")
        settings = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM setting")}
        ads = _rows(conn, "SELECT * FROM ad")
        links = _rows(conn, "SELECT * FROM ad_component")
        tracks = {r["ad_number"]: r for r in _rows(conn, "SELECT * FROM track")}
        records = _rows(conn, "SELECT * FROM compliance ORDER BY date DESC, id DESC")
        searches = _rows(conn, "SELECT * FROM extra_search")

    now = current_tach(settings, recorded_tach(analysis_db))
    tach = now["tach"] if now else None
    components.sort(key=lambda c: KINDS.index(c["kind"]))
    for c in components:
        c["hours"] = component_hours(c, tach)
    total = next((c["hours"] for c in components if c["kind"] == "airframe"), None)
    spar_n = settings.get("spar_100h_inspections")

    items = []
    for ad in ads:
        n = ad["ad_number"]
        mine = [l for l in links if l["ad_number"] == n]
        recs = [r for r in records if r["ad_number"] == n]
        listed = any(l["current"] for l in mine)
        if not listed and not recs:
            continue                       # FAA dropped it and nothing was logged
        kinds = sorted((l["component"] for l in mine), key=KINDS.index)
        rv, tr = reviews.get(n), tracks.get(n) or {}
        stale = bool(rv and rv["sha256"] != ad["sha256"])
        read = bool(rv) and not stale
        section = rv["section"] if rv and rv["section"] in kinds else kinds[0]
        applies = tr.get("applicability") or (rv["applicability"] if rv else "check")
        superseded = not listed or ad["faa_status"].lower() != "current"
        tasks = []
        for t in (rv["tasks"] if rv else [UNREAD_TASK]):
            mine_recs = [r for r in recs if r["task"] == t["key"]]
            ev = evaluate(t, applies, mine_recs, today=today, tach=tach, total=total,
                          alert_hours=float(settings["alert_hours"]),
                          alert_days=int(settings["alert_days"]),
                          spar_n=int(spar_n) if spar_n not in (None, "") else None)
            if superseded:
                ev.update(status="not_applicable",
                          message="No longer current at the FAA; check what replaced it")
            elif not read and tr.get("applicability") != "not_applicable":
                ev.update(status="unread", message="FAA document changed since it was read"
                          if stale else "New: not read yet")
            tasks.append(dict(t, **ev, last=mine_recs[0] if mine_recs else None,
                              records=mine_recs))
        confirmed = bool(read and tr.get("confirmed_key") == review_key(rv))
        items.append(dict(
            ad_number=n, section=section, also=[k for k in kinds if k != section],
            heading=ad["heading"], subject=ad["subject"], effective_date=ad["effective_date"],
            faa_url=ad["faa_url"], has_document=bool(ad["file"]),
            document_type=os.path.splitext(ad["file"] or "")[1].lstrip("."),
            superseded=superseded, read=read,
            summary=rv["summary"] if rv else None, quote=rv["quote"] if rv else None,
            applicability=applies, applicability_source="owner" if tr.get("applicability") else "reading",
            reason=rv["reason"] if rv else None, note=tr.get("note"),
            confirmed=confirmed, confirmed_by=tr.get("confirmed_by") if confirmed else None,
            confirmed_on=tr.get("confirmed_on") if confirmed else None,
            tasks=tasks, status=min((t["status"] for t in tasks), key=RANK.get)))
    items.sort(key=lambda i: (KINDS.index(i["section"]), RANK[i["status"]],
                              [-int(x) for x in re.findall(r"\d+", i["effective_date"] or "0")]))
    counts = {s: sum(t["status"] == s for i in items for t in i["tasks"]) for s in RANK}
    return dict(today=today.isoformat(), tach=now, components=components, settings=settings,
                searches=searches, items=items, counts=counts)


def alerts(analysis_db: str, today: date | None = None) -> dict:
    s = snapshot(analysis_db, today)
    urgent = [dict(ad_number=i["ad_number"], subject=i["subject"], title=t["title"],
                   **{k: t[k] for k in ("status", "message", "due_date", "due_tach",
                                        "hours_left", "days_left")})
              for i in s["items"] for t in i["tasks"]
              if t["status"] in ("overdue", "due_soon", "unread")]
    urgent.sort(key=lambda u: RANK[u["status"]])
    return dict(urgent=urgent, counts=s["counts"], synced=s["settings"].get("last_sync"),
                total=len(s["items"]))


# --------------------------------------------------------------------------- #
# sync
# --------------------------------------------------------------------------- #
def _squash(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _save_document(client, ad_number: str, doc_id: str) -> dict:
    ext, data = client.download(doc_id)
    stem = re.sub(r"[^A-Za-z0-9-]", "_", ad_number)
    os.makedirs(docs_dir(), exist_ok=True)
    path = os.path.join(docs_dir(), f"{stem}.{ext}")
    with open(path + ".part", "wb") as f:
        f.write(data)
    os.replace(path + ".part", path)
    try:
        text = ads_faa.extract_text(path)
    except (OSError, ValueError) as e:
        text = f"[text extraction failed: {e}]"
    except Exception as e:                     # a bad PDF must not stop a sync
        text = f"[text extraction failed: {type(e).__name__}]"
    with open(os.path.join(docs_dir(), f"{stem}.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    return dict(file=f"{stem}.{ext}", text_file=f"{stem}.txt",
                sha256=hashlib.sha256(data).hexdigest())


def sync(client=None) -> dict:
    """Refresh FAA facts.  Never touches an owner table other than last_sync."""
    if not _sync_lock.acquire(blocking=False):
        raise ads_faa.FAAError("a sync is already running")
    try:
        return _sync(client or ads_faa.Client())
    finally:
        _sync_lock.release()


def _sync(client) -> dict:
    report = dict(new=[], changed=[], dropped=[], warnings=[], found=0)
    now = datetime.now().isoformat(timespec="seconds")
    with connect() as conn:
        components = _rows(conn, "SELECT * FROM component")
        extras = _rows(conn, "SELECT * FROM extra_search")
        known = {r["ad_number"]: r for r in _rows(conn, "SELECT * FROM ad")}

    hits: dict[str, dict] = {}
    by_component: dict[str, set] = {}
    incomplete = set()                  # a failed search must not drop anything
    for c in components:
        kind = c["kind"]
        by_component[kind] = set()
        wanted = [dict(model=c["model"])] if c["model"] else []
        wanted += [dict(ad_number=e["ad_number"]) if e["ad_number"] else dict(model=e["model"])
                   for e in extras if e["component"] == kind]
        for w in wanted:
            label = w.get("model") or w.get("ad_number")
            try:
                found = client.search(**w)
            except ads_faa.FAAError as e:
                report["warnings"].append(f"{kind} search '{label}' failed: {e}")
                incomplete.add(kind)
                continue
            if not found:
                report["warnings"].append(
                    f"{kind} search '{label}' found nothing. The FAA matches names exactly, "
                    "so check the spelling.")
                incomplete.add(kind)
            elif w.get("model") == c["model"] and c["make"] and not any(
                    _squash(c["make"]) in _squash(d["make"]) for d in found):
                report["warnings"].append(
                    f"{kind}: no AD for '{label}' names the make '{c['make']}'. "
                    "Check that the model is right.")
            for d in found:
                hits[d["ad_number"]] = d
                by_component[kind].add(d["ad_number"])
    report["found"] = len(hits)

    def stale(d):
        k = known.get(d["ad_number"])
        return (not k or not k["file"] or k["doc_id"] != d["doc_id"]
                or k["doc_unique_id"] != d["doc_unique_id"]
                or k["effective_date"] != d["effective_date"]
                or not os.path.exists(os.path.join(docs_dir(), k["file"])))

    def fetch(d):
        try:
            return d["ad_number"], _save_document(client, d["ad_number"], d["doc_id"])
        except (ads_faa.FAAError, OSError) as e:
            return d["ad_number"], e

    files = {}
    with ThreadPoolExecutor(3) as pool:          # gentle on a public service
        for n, result in pool.map(fetch, [d for d in hits.values() if stale(d)]):
            if isinstance(result, Exception):
                report["warnings"].append(f"{n}: document not saved ({result})")
            else:
                files[n] = result

    with connect() as conn:
        for n, d in hits.items():
            k = known.get(n)
            f = files.get(n) or {x: k[x] if k else None for x in ("file", "text_file", "sha256")}
            if not k:
                report["new"].append(n)
            elif f["sha256"] != k["sha256"]:
                report["changed"].append(n)
            row = dict(d, **f, first_seen=k["first_seen"] if k else now, last_seen=now)
            cols = ",".join(row)
            conn.execute(f"INSERT OR REPLACE INTO ad ({cols}) VALUES "
                         f"({','.join(':' + c for c in row)})", row)
        for kind, numbers in by_component.items():
            if kind not in incomplete:
                old = {r["ad_number"] for r in conn.execute(
                    "SELECT ad_number FROM ad_component WHERE component=? AND current=1", (kind,))}
                for n in sorted(old - numbers):
                    report["dropped"].append(n)
                    conn.execute("UPDATE ad_component SET current=0 "
                                 "WHERE ad_number=? AND component=?", (n, kind))
            conn.executemany("INSERT OR REPLACE INTO ad_component VALUES (?,?,1)",
                             [(n, kind) for n in numbers])
        if not incomplete:
            conn.execute("INSERT OR REPLACE INTO setting VALUES ('last_sync', ?)", (now,))
        write_backup(conn)
    reviews = load_reviews()
    report["unread"] = sorted(n for n in hits if n not in reviews)
    return report


# --------------------------------------------------------------------------- #
# owner writes
# --------------------------------------------------------------------------- #
def tasks_for(ad_number: str) -> list[dict]:
    rv = load_reviews().get(ad_number)
    return rv["tasks"] if rv else [UNREAD_TASK]


def add_compliance(analysis_db: str, *, ad_number: str, task: str, date_: date,
                   tach: float | None = None, airframe_total: float | None = None,
                   part_hours: float | None = None, method: str = "", logbook_ref: str = "",
                   performed_by: str = "", notes: str = "", terminates: bool = False) -> int:
    if date_ > date.today() + timedelta(days=1):
        raise ValueError("the compliance date is in the future")
    if task not in {t["key"] for t in tasks_for(ad_number)}:
        raise ValueError(f"{ad_number} has no task '{task}'")
    with connect() as conn:
        if not conn.execute("SELECT 1 FROM ad WHERE ad_number=?", (ad_number,)).fetchone():
            raise ValueError(f"unknown AD {ad_number}")
        source = "entered" if tach is not None else None
        if tach is None and airframe_total is not None:
            c = conn.execute("SELECT * FROM component WHERE kind='airframe'").fetchone()
            if c["ref_hours"] is None or c["ref_tach"] is None:
                raise ValueError("airframe hours need a reference tach first")
            # Negative before the current tach was installed, which is fine:
            # only differences between readings are ever used.
            tach, source = round(airframe_total - c["ref_hours"] + c["ref_tach"], 1), "total time"
        if tach is None:
            r = recorded_tach(analysis_db, date_.isoformat())
            if r:
                tach, source = r["tach"], "recorder"
        cur = conn.execute(
            """INSERT INTO compliance (ad_number, task, date, tach, tach_source, part_hours,
                   method, logbook_ref, performed_by, notes, terminates, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (ad_number, task, date_.isoformat(), tach, source, part_hours, method, logbook_ref,
             performed_by, notes, int(terminates), datetime.now().isoformat(timespec="seconds")))
        write_backup(conn)
        return cur.lastrowid


def owner_write(sql: str, params=()) -> int:
    """One owner-table change plus its backup; returns rows affected."""
    with connect() as conn:
        n = conn.execute(sql, params).rowcount
        write_backup(conn)
        return n


def main(argv=None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    cmd = argv[0] if argv else "status"
    analysis_db = os.environ.get("N38701_DB", "n38701_analysis.db")
    if cmd == "sync":
        print(json.dumps(sync(), indent=1))
    elif cmd == "pending":
        for i in snapshot(analysis_db)["items"]:
            if not i["read"]:
                stem = re.sub(r"[^A-Za-z0-9-]", "_", i["ad_number"])
                print(f"{i['ad_number']:12} {i['section']:9} {i['heading'][:70]}\n"
                      f"             {os.path.join(docs_dir(), stem)}.{i['document_type']} (+ .txt)")
    elif cmd == "restore" and len(argv) == 2:
        restore(argv[1])
    elif cmd == "status":
        s = snapshot(analysis_db)
        print(s["tach"], {k: v for k, v in s["counts"].items() if v})
        for i in s["items"]:
            for t in i["tasks"]:
                if t["status"] in ALERTING:
                    print(f"{t['status']:10} {i['ad_number']:12} {t['title']}: {t['message']}")
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
