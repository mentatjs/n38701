"""FastAPI service behind the N38701 engine-monitor dashboard.

Every endpoint reads the analysis database built by ``app.etl`` and
``app.analysis``.  Aggregation happens at build time, so the only query that
touches the 1.8 M-row `samples` table is the per-flight series read, and that
one is index-backed and decimated before it leaves the process.

    uv run python -m app            # serve on http://127.0.0.1:8701
"""
from __future__ import annotations

import json
import os
import sqlite3
from functools import lru_cache

import numpy as np
import pandas as pd
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.ads_api import router as ads_router
from app.params import (BY_KEY, FAULT_CODES, GATES, GROUPS, LIMITS, PARAMS,
                        DEFAULT_SERIES)

DB = os.environ.get("N38701_DB", "n38701_analysis.db")
STATIC = os.path.join(os.path.dirname(__file__), "static")

app = FastAPI(title="N38701 Engine Monitor", version="1.0")
app.include_router(ads_router)


def db():
    if not os.path.exists(DB):
        raise HTTPException(503, f"{DB} not found - run `uv run python -m app.etl` first")
    conn = sqlite3.connect(DB, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def rows(sql, params=()):
    with db() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def frame(sql, params=()):
    with db() as conn:
        return pd.read_sql(sql, conn, params=params)


def clean(obj):
    """NaN/Inf are not valid JSON; turn them into null."""
    if isinstance(obj, dict):
        return {k: clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [clean(v) for v in obj]
    if isinstance(obj, float) and not np.isfinite(obj):
        return None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, (np.floating,)):
        return None if not np.isfinite(obj) else float(obj)
    return obj


# --------------------------------------------------------------------------- #
# downsampling
# --------------------------------------------------------------------------- #
def bucket_ids(n: int, n_out: int) -> np.ndarray:
    """Assign each sample to one of ~n_out/2 equal buckets."""
    nb = max(2, n_out // 2)
    return (np.arange(n, dtype=np.int64) * nb) // n


def envelope(df: pd.DataFrame, keys: list[str], n_out: int) -> dict[str, np.ndarray]:
    """Decimate by keeping each bucket's minimum and maximum sample.

    Plain stride sampling drops the single-sample CHT spike that matters most
    here, and LTTB -- which keeps the shape well -- costs ~0.25 s per channel in
    Python, so a fourteen-channel request took four seconds.  Min/max per bucket
    is one vectorised pass for every channel at once, and it preserves every
    excursion exactly rather than approximately: if a reading touched 462 F for
    one sample, that sample survives.
    """
    n = len(df)
    if n <= n_out:
        keep = np.arange(n)
        return {k: keep for k in keys}
    bid = bucket_ids(n, n_out)
    pos = pd.RangeIndex(n)
    sub = df[keys].set_axis(pos)
    grouped = sub.groupby(bid, sort=True)
    lo, hi = grouped.idxmin(), grouped.idxmax()
    ends = np.array([0, n - 1], dtype=np.int64)

    out = {}
    for k in keys:
        a = lo[k].to_numpy(dtype="float64")
        b = hi[k].to_numpy(dtype="float64")
        idx = np.concatenate([a[np.isfinite(a)], b[np.isfinite(b)], ends]).astype(np.int64)
        out[k] = np.unique(idx)
    return out


# --------------------------------------------------------------------------- #
# metadata
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=1)
def dead_channels() -> tuple:
    """Channels that never carry a real reading in this dataset (the GPS feed
    is not wired to this unit)."""
    cols = [p["key"] for p in PARAMS if p["kind"] in ("num", "hm", "tank")]
    with db() as conn:
        have = {r[1] for r in conn.execute("PRAGMA table_info(samples)")}
        cols = [c for c in cols if c in have]
        sel = ", ".join(f'count(nullif("{c}",0)) AS "{c}"' for c in cols)
        r = conn.execute(f"SELECT {sel} FROM samples").fetchone()
    return tuple(c for c in cols if not r[c])


@app.get("/api/meta")
def meta():
    f = rows("SELECT * FROM flights ORDER BY flight_number LIMIT 1")
    dead = set(dead_channels())
    params = []
    for p in PARAMS:
        if p["kind"] == "text":
            continue
        lim = LIMITS.get(p["key"]) or {}
        params.append(dict(
            key=p["key"], label=p["label"], unit=p["unit"], group=p["group"],
            kind=p["kind"], dead=p["key"] in dead,
            limits={k: v for k, v in lim.items() if k != "note"} or None,
            limit_note=lim.get("note"),
            limit_verified=lim.get("verified") if lim else None))
    span = rows("SELECT min(local_start) a, max(local_start) b, count(*) n FROM flights")[0]
    return clean(dict(
        aircraft=dict(
            tail=(f[0]["aircraft_id"] if f else "N38701"),
            type="Piper PA-28R-201T Turbo Arrow",
            engine="Continental TSIO-360-FB",
            recorder="Electronics International CGR-30P",
            unit_id=(f[0]["unit_id"] if f else None),
            sw_version=(f[0]["sw_version"] if f else None)),
        params=params, groups=GROUPS, default_series=DEFAULT_SERIES,
        fault_codes=FAULT_CODES, dead_channels=sorted(dead),
        first_flight=span["a"], last_flight=span["b"], n_flights=span["n"]))


# --------------------------------------------------------------------------- #
# dashboard
# --------------------------------------------------------------------------- #
@app.get("/api/overview")
def overview():
    f = frame("""SELECT f.*, s.engine_run_s, s.max_cht_h, s.max_turbo_inlet_t,
                        s.max_oil_temp, s.min_oil_press, s.min_volts, s.fuel_used_gal,
                        s.mean_gph, s.n_warning, s.n_caution, s.n_events, s.worst_severity
                 FROM flights f LEFT JOIN flight_summary s USING(flight_number)
                 ORDER BY f.flight_number""")
    f["date"] = pd.to_datetime(f["local_start"])
    hours = f["engine_run_s"].fillna(0) / 3600.0

    by_month = (f.assign(h=hours, m=f["date"].dt.to_period("M").astype(str))
                  .groupby("m")
                  .agg(hours=("h", "sum"), flights=("flight_number", "count"))
                  .reset_index())

    ev = frame("""SELECT e.*, f.local_start FROM flight_events e
                  JOIN flights f USING(flight_number)""")
    by_kind = (ev.groupby(["category", "kind", "severity"]).size()
                 .reset_index(name="n").sort_values("n", ascending=False))
    by_param = (ev[ev.param.notna()].groupby(["param", "severity"]).size()
                  .reset_index(name="n"))

    airborne = f[f.flight_status == "flight"]
    return clean(dict(
        kpis=dict(
            flights=len(f),
            airborne=int((f.flight_status == "flight").sum()),
            ground_only=int((f.flight_status != "flight").sum()),
            engine_hours=float(hours.sum()),
            hobbs_span=[float(f.hobbs_start.min()), float(f.hobbs_start.max())],
            tach_span=[float(f.tach_start.min()), float(f.tach_start.max())],
            samples=int(f.n_samples.sum()),
            first=f.local_start.min(), last=f.local_start.max(),
            warnings=int(f.n_warning.fillna(0).sum()),
            cautions=int(f.n_caution.fillna(0).sum()),
            flights_with_warning=int((f.n_warning.fillna(0) > 0).sum()),
            fuel_gal=float(f.fuel_used_gal.fillna(0).sum()),
            mean_gph=float(airborne.mean_gph.dropna().mean()) if len(airborne) else None),
        by_month=by_month.to_dict("records"),
        by_status=f.groupby("flight_status").size().reset_index(name="n").to_dict("records"),
        events_by_kind=by_kind.to_dict("records"),
        events_by_param=by_param.to_dict("records"),
        fleet_events=rows("SELECT * FROM fleet_events ORDER BY severity DESC, id"),
        calendar=(f.assign(h=hours, d=f["date"].dt.strftime("%Y-%m-%d"))
                   .groupby("d").agg(hours=("h", "sum"), flights=("flight_number", "count"),
                                     warnings=("n_warning", "sum"))
                   .reset_index().to_dict("records"))))


@app.get("/api/trend")
def trend(metric: str = Query("max_cht_h"), status: str = Query("flight")):
    """One summary metric per flight, ordered by date - the wear/trend view."""
    with db() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(flight_summary)")}
    if metric not in cols:
        raise HTTPException(400, f"unknown metric {metric!r}")
    sql = (f'SELECT f.flight_number, f.local_start, f.flight_status, f.hobbs_start, '
           f's."{metric}" AS value FROM flights f JOIN flight_summary s USING(flight_number)')
    params = ()
    if status and status != "all":
        sql += " WHERE f.flight_status = ?"
        params = (status,)
    sql += " ORDER BY f.local_start"
    df = frame(sql, params)
    return clean(dict(metric=metric, points=df.to_dict("records")))


@app.get("/api/trend/cylinders")
def cylinder_trend(prefix: str = Query("cht", pattern="^(cht|egt)$"),
                   status: str = Query("flight")):
    """Peak per-cylinder temperature for every flight - the view that shows a
    cylinder drifting away from its neighbours over months."""
    cols = ", ".join(f's.max_{prefix}{i} AS c{i}' for i in range(1, 7))
    sql = (f"SELECT f.flight_number, f.local_start, f.hobbs_start, {cols} "
           f"FROM flights f JOIN flight_summary s USING(flight_number)")
    params = ()
    if status and status != "all":
        sql += " WHERE f.flight_status = ?"
        params = (status,)
    df = frame(sql + " ORDER BY f.local_start", params)
    return clean(dict(prefix=prefix, points=df.to_dict("records")))


# --------------------------------------------------------------------------- #
# flights
# --------------------------------------------------------------------------- #
@app.get("/api/flights")
def flights(status: str | None = None, severity: str | None = None,
            q: str | None = None, limit: int = 1000):
    sql = """SELECT f.flight_number, f.local_start, f.zulu_start, f.flight_status,
                    f.hobbs_start, f.tach_start, f.n_samples, f.duration_s, f.source_file,
                    s.engine_run_s, s.max_rpm, s.max_mp, s.max_cht_h, s.max_cht_d,
                    s.max_turbo_inlet_t, s.max_oil_temp, s.min_oil_press, s.min_volts,
                    s.fuel_used_gal, s.mean_gph, s.n_events, s.n_warning, s.n_caution,
                    s.worst_severity
             FROM flights f LEFT JOIN flight_summary s USING(flight_number) WHERE 1=1"""
    p: list = []
    if status and status != "all":
        sql += " AND f.flight_status = ?"; p.append(status)
    if severity == "warning":
        sql += " AND s.n_warning > 0"
    elif severity == "caution":
        sql += " AND (s.n_warning > 0 OR s.n_caution > 0)"
    if q:
        sql += " AND (CAST(f.flight_number AS TEXT) LIKE ? OR f.local_start LIKE ?)"
        p += [f"%{q}%", f"%{q}%"]
    sql += " ORDER BY f.flight_number DESC LIMIT ?"; p.append(limit)
    return clean(rows(sql, tuple(p)))


@app.get("/api/flights/{fn}")
def flight(fn: int):
    f = rows("SELECT * FROM flights WHERE flight_number=?", (fn,))
    if not f:
        raise HTTPException(404, f"no flight {fn}")
    s = rows("SELECT * FROM flight_summary WHERE flight_number=?", (fn,))
    nb = rows("""SELECT flight_number, local_start, flight_status FROM flights
                 WHERE flight_number IN (
                   (SELECT max(flight_number) FROM flights WHERE flight_number < ?),
                   (SELECT min(flight_number) FROM flights WHERE flight_number > ?))
                 ORDER BY flight_number""", (fn, fn))
    return clean(dict(
        flight=f[0], summary=(s[0] if s else None),
        events=rows("""SELECT * FROM flight_events WHERE flight_number=?
                       ORDER BY CASE severity WHEN 'warning' THEN 0 WHEN 'caution'
                       THEN 1 ELSE 2 END, t_start""", (fn,)),
        issues=rows("SELECT * FROM ingest_issues WHERE flight_number=?", (fn,)),
        prev=next((r for r in nb if r["flight_number"] < fn), None),
        next=next((r for r in nb if r["flight_number"] > fn), None)))


@app.get("/api/flights/{fn}/series")
def series(fn: int, params: str = Query(...), max_points: int = 3000,
           align: bool = False):
    keys = [k for k in params.split(",") if k in BY_KEY and BY_KEY[k]["kind"] != "text"]
    if not keys:
        raise HTTPException(400, "no valid parameters requested")
    cols = ", ".join(f'"{k}"' for k in keys)
    df = frame(f"SELECT t, ts, {cols} FROM samples WHERE flight_number=? ORDER BY seq", (fn,))
    if df.empty:
        raise HTTPException(404, f"no samples for flight {fn}")

    t = df["t"].to_numpy(dtype=float)
    picks = envelope(df, keys, max_points)
    if align:
        # The table view needs every channel on one row, so all channels are
        # read at the same sample indices.  The union of the per-channel picks
        # keeps each channel's own extremes while making the rows line up.
        common = np.unique(np.concatenate(list(picks.values())))
        if len(common) > max_points:
            common = common[np.linspace(0, len(common) - 1, max_points).astype(np.int64)]
        picks = {k: common for k in keys}
    out = {}
    for k in keys:
        y = df[k].to_numpy(dtype=float)
        idx = picks[k]
        out[k] = dict(t=np.round(t[idx], 2).tolist(),
                      y=[None if not np.isfinite(v) else round(float(v), 3) for v in y[idx]],
                      label=BY_KEY[k]["label"], unit=BY_KEY[k]["unit"],
                      group=BY_KEY[k]["group"], limits=LIMITS.get(k))
    return JSONResponse(clean(dict(
        flight_number=fn, n_samples=len(df), returned=len(out[keys[0]]["t"]),
        aligned=align, start=df["ts"].iloc[0], series=out)))


@app.get("/api/compare")
def compare(flights: str = Query(...), param: str = Query("cht_h"), max_points: int = 1500):
    """The same channel from several flights on a shared elapsed-time axis."""
    if param not in BY_KEY:
        raise HTTPException(400, f"unknown parameter {param!r}")
    nums = [int(x) for x in flights.split(",") if x.strip().lstrip("-").isdigit()][:12]
    if not nums:
        raise HTTPException(400, "no flights given")
    out = []
    for fn in nums:
        df = frame(f'SELECT t, "{param}" AS y FROM samples WHERE flight_number=? ORDER BY seq',
                   (fn,))
        if df.empty:
            continue
        t = df["t"].to_numpy(dtype=float); y = df["y"].to_numpy(dtype=float)
        idx = envelope(df, ["y"], max_points)["y"]
        out.append(dict(flight_number=fn, t=np.round(t[idx], 1).tolist(),
                        y=[None if not np.isfinite(v) else round(float(v), 2) for v in y[idx]]))
    return JSONResponse(clean(dict(param=param, label=BY_KEY[param]["label"],
                                   unit=BY_KEY[param]["unit"], limits=LIMITS.get(param),
                                   series=out)))


# --------------------------------------------------------------------------- #
# statistics and correlation
# --------------------------------------------------------------------------- #
REGIMES = {
    "all":     (None, "the whole recording"),
    "running": ("running", "engine running"),
    "cruise":  ("cruise", "above 1200 RPM"),
    "power":   ("power", "above 2000 RPM"),
}


def regime_mask(rpm: np.ndarray, regime: str) -> np.ndarray:
    """Restrict a window to an engine regime.

    Statistics over a whole recording are usually the wrong answer: a recording
    starts and ends with the engine stopped, so an unfiltered median oil
    pressure is really a median of "off".
    """
    gate = REGIMES.get(regime, (None, ""))[0]
    if gate is None:
        return np.ones(len(rpm), dtype=bool)
    return np.nan_to_num(rpm) > GATES[gate]


def numeric_keys(params: str) -> list[str]:
    keys = [k for k in params.split(",") if k in BY_KEY and BY_KEY[k]["kind"] != "text"]
    if not keys:
        raise HTTPException(400, "no valid channels requested")
    return keys


def pearson(a: np.ndarray, b: np.ndarray):
    """Linear correlation; None when either side is constant (undefined)."""
    if a.size < 2 or a.std() == 0 or b.std() == 0:
        return None
    return float(np.corrcoef(a, b)[0, 1])


def spearman(a: np.ndarray, b: np.ndarray):
    """Rank correlation - catches a monotonic relationship that is not a
    straight line, which is the usual shape for fuel pressure against power."""
    if a.size < 2:
        return None
    return pearson(pd.Series(a).rank().to_numpy(), pd.Series(b).rank().to_numpy())


def describe(v: np.ndarray, dt: np.ndarray, limits: dict | None) -> dict:
    ok = np.isfinite(v)
    x = v[ok]
    if not x.size:
        return dict(n=0, missing=int((~ok).sum()))
    q = np.percentile(x, [5, 25, 50, 75, 95])
    out = dict(
        n=int(x.size), missing=int((~ok).sum()),
        min=float(x.min()), p05=float(q[0]), q1=float(q[1]), median=float(q[2]),
        mean=float(x.mean()), q3=float(q[3]), p95=float(q[4]), max=float(x.max()),
        std=float(x.std(ddof=1)) if x.size > 1 else 0.0,
        range=float(x.max() - x.min()),
        first=float(x[0]), last=float(x[-1]),
    )
    # Seconds spent outside each band, which is more useful than a peak alone:
    # a one-sample touch of the red line is not the same as four minutes on it.
    for bound in ("amber", "red", "lo_amber", "lo_red"):
        thr = (limits or {}).get(bound)
        if thr is None:
            continue
        over = (v > thr) if not bound.startswith("lo") else (v < thr)
        out[f"secs_{bound}"] = float(dt[ok & over].sum())
        out[f"threshold_{bound}"] = float(thr)
    return out


@app.get("/api/flights/{fn}/stats")
def stats(fn: int, params: str = Query(...), regime: str = "running"):
    """Descriptive statistics per channel, over every sample in the window.

    Computed on the full series, never on the decimated one the chart draws -
    a median taken from 3000 plotted points is not the median.
    """
    keys = numeric_keys(params)
    cols = ", ".join(f'"{k}"' for k in dict.fromkeys(keys + ["rpm"]))
    df = frame(f"SELECT t, {cols} FROM samples WHERE flight_number=? ORDER BY seq", (fn,))
    if df.empty:
        raise HTTPException(404, f"no samples for flight {fn}")

    t = df["t"].to_numpy(dtype=float)
    mask = regime_mask(df["rpm"].to_numpy(dtype=float), regime)
    dt = np.diff(t, prepend=t[0] if len(t) else 0.0)

    faults = frame("""SELECT param, code, sum(n_samples) n FROM sensor_faults
                      WHERE flight_number=? GROUP BY param, code""", (fn,))
    by_param: dict = {}
    for r in faults.itertuples():
        by_param.setdefault(r.param, {})[r.code] = int(r.n)

    out = []
    for k in keys:
        v = df[k].to_numpy(dtype=float)[mask]
        d = describe(v, dt[mask], LIMITS.get(k))
        d.update(key=k, label=BY_KEY[k]["label"], unit=BY_KEY[k]["unit"],
                 group=BY_KEY[k]["group"], faults=by_param.get(k, {}),
                 limits=LIMITS.get(k))
        out.append(d)
    return JSONResponse(clean(dict(
        flight_number=fn, regime=regime, regime_label=REGIMES.get(regime, ("", ""))[1],
        window_s=float(dt[mask].sum()), n_window=int(mask.sum()), n_total=len(df),
        channels=out)))


@app.get("/api/flights/{fn}/scatter")
def scatter(fn: int, x: str = Query(...), y: str = Query(...),
            regime: str = "running", max_points: int = 6000, bins: int = 60):
    """Two channels against each other, with correlation and a least-squares fit.

    No scaling is applied: each axis carries its own units, which is the whole
    point of a scatter.  A density grid is returned alongside the sampled points
    because 24 000 samples overplot into a solid blob.
    """
    for k in (x, y):
        if k not in BY_KEY or BY_KEY[k]["kind"] == "text":
            raise HTTPException(400, f"unknown channel {k!r}")
    cols = ", ".join(f'"{k}"' for k in dict.fromkeys([x, y, "rpm"]))
    df = frame(f"SELECT t, {cols} FROM samples WHERE flight_number=? ORDER BY seq", (fn,))
    if df.empty:
        raise HTTPException(404, f"no samples for flight {fn}")

    mask = regime_mask(df["rpm"].to_numpy(dtype=float), regime)
    xv = df[x].to_numpy(dtype=float)
    yv = df[y].to_numpy(dtype=float)
    tv = df["t"].to_numpy(dtype=float)
    ok = mask & np.isfinite(xv) & np.isfinite(yv)
    xv, yv, tv = xv[ok], yv[ok], tv[ok]

    if xv.size < 3:
        return JSONResponse(clean(dict(n=int(xv.size), x=x, y=y, points=None,
                                       message="Not enough paired samples in this window.")))

    slope = intercept = None
    if xv.std() > 0:
        slope, intercept = (float(v) for v in np.polyfit(xv, yv, 1))

    step = max(1, xv.size // max_points)
    sx, sy, st = xv[::step], yv[::step], tv[::step]

    H, xe, ye = np.histogram2d(xv, yv, bins=min(bins, 120))

    return JSONResponse(clean(dict(
        flight_number=fn, regime=regime, regime_label=REGIMES.get(regime, ("", ""))[1],
        x=dict(key=x, label=BY_KEY[x]["label"], unit=BY_KEY[x]["unit"]),
        y=dict(key=y, label=BY_KEY[y]["label"], unit=BY_KEY[y]["unit"]),
        n=int(xv.size), shown=int(sx.size),
        pearson=pearson(xv, yv), spearman=spearman(xv, yv),
        slope=slope, intercept=intercept,
        points=dict(x=np.round(sx, 3).tolist(), y=np.round(sy, 3).tolist(),
                    t=np.round(st, 1).tolist()),
        density=dict(z=H.T.astype(int).tolist(),
                     x=np.round((xe[:-1] + xe[1:]) / 2, 3).tolist(),
                     y=np.round((ye[:-1] + ye[1:]) / 2, 3).tolist()))))

# --------------------------------------------------------------------------- #
# fleet-wide analysis
# --------------------------------------------------------------------------- #
# Pooled queries scan the whole 1.8 M-row sample table (~1.5 s for two columns),
# so results are cached by query.  They are computed exactly rather than from a
# subsample: a median is the reason you asked.
FLEET_CACHE_SIZE = 96


def fleet_where(status: str | None, date_from: str | None, date_to: str | None):
    """SQL fragment + params restricting `samples` to a set of recordings."""
    sql, args = "", []
    if status and status != "all":
        sql += " AND f.flight_status = ?"; args.append(status)
    if date_from:
        sql += " AND f.local_start >= ?"; args.append(date_from)
    if date_to:
        sql += " AND f.local_start <= ?"; args.append(date_to + " 23:59:59")
    return sql, args


def fleet_frame(cols: tuple, status, date_from, date_to, regime):
    """Every sample of `cols` across the selected recordings, in the regime."""
    need = list(dict.fromkeys(list(cols) + ["rpm"]))
    sel = ", ".join(f's."{c}"' for c in need)
    where, args = fleet_where(status, date_from, date_to)
    gate = REGIMES.get(regime, (None, ""))[0]
    rpm_sql = f" AND s.rpm > {GATES[gate]}" if gate else ""
    df = frame(f"""SELECT s.flight_number, s.t, {sel}
                   FROM samples s JOIN flights f USING(flight_number)
                   WHERE 1=1{where}{rpm_sql} ORDER BY s.flight_number, s.seq""", tuple(args))
    if df.empty:
        return df, np.zeros(0, dtype=bool), np.zeros(0)
    mask = regime_mask(df["rpm"].to_numpy(dtype=float), regime)
    # Sample spacing, reset at every flight boundary, so time-outside-limit is
    # not inflated by the gap between one recording and the next.
    t = df["t"].to_numpy(dtype=float)
    dt = np.diff(t, prepend=t[0])
    starts = np.flatnonzero(df["flight_number"].to_numpy()[1:]
                            != df["flight_number"].to_numpy()[:-1]) + 1
    dt[0] = 0.0
    dt[starts] = 0.0
    dt[dt < 0] = 0.0
    return df, mask, dt


def channel_stat_frame(keys: tuple, regime, status, date_from, date_to) -> pd.DataFrame:
    """Per-recording statistics for the selected channels, already computed."""
    where, args = fleet_where(status, date_from, date_to)
    marks = ",".join("?" * len(keys))
    return frame(f"""SELECT c.*, f.local_start, f.flight_status, f.hobbs_start
                     FROM channel_stats c JOIN flights f USING(flight_number)
                     WHERE c.regime = ? AND c.param IN ({marks}){where}
                     ORDER BY f.local_start""",
                 tuple([regime, *keys, *args]))


def pool(g: pd.DataFrame) -> dict:
    """Combine per-recording statistics into fleet figures.

    Count, mean, standard deviation, min and max stay exact because the
    per-recording rows carry sum and sum-of-squares.  Percentiles are reported
    *across recordings* rather than pooled over samples: pooling weights a
    three-hour flight sixty times a three-minute run-up, and the spread between
    recordings is the figure that shows an engine changing.
    """
    n = float(g["n"].sum())
    if n <= 0:
        return dict(n=0)
    mean = float(g["sum"].sum() / n)
    var = max(float(g["sumsq"].sum() / n) - mean ** 2, 0.0)
    out = dict(
        n=int(n), n_flights=int(g["flight_number"].nunique()),
        mean=mean, std=float(np.sqrt(var * n / (n - 1))) if n > 1 else 0.0,
        min=float(g["min"].min()), max=float(g["max"].max()),
        secs=float(g["secs"].sum()),
    )
    # Distribution of each recording's own median / peak.
    for col, label in (("median", "median"), ("p95", "p95"), ("max", "peak")):
        v = g[col].dropna().to_numpy()
        if v.size:
            q = np.percentile(v, [5, 50, 95])
            out[f"flight_{label}"] = dict(p05=float(q[0]), median=float(q[1]),
                                          p95=float(q[2]), min=float(v.min()),
                                          max=float(v.max()))
    for bound in ("amber", "red", "lo_amber", "lo_red"):
        col = f"secs_{bound}"
        if col in g and g[col].notna().any():
            out[col] = float(g[col].sum())
            out[f"flights_{bound}"] = int((g[col].fillna(0) > 0).sum())
    return out


@lru_cache(maxsize=FLEET_CACHE_SIZE)
def _fleet_stats(keys: tuple, status, date_from, date_to, regime) -> str:
    df = channel_stat_frame(keys, regime, status, date_from, date_to)
    if df.empty:
        return json.dumps(dict(channels=[], n_flights=0, n_window=0, window_s=0.0,
                               regime=regime,
                               regime_label=REGIMES.get(regime, ("", ""))[1]))
    out = []
    for k in keys:
        g = df[df["param"] == k]
        if g.empty:
            continue
        d = pool(g)
        lim = LIMITS.get(k)
        d.update(key=k, label=BY_KEY[k]["label"], unit=BY_KEY[k]["unit"],
                 group=BY_KEY[k]["group"], limits=lim,
                 limit_verified=(lim or {}).get("verified"))
        out.append(d)
    window = df.drop_duplicates("flight_number")["secs"].sum()
    return json.dumps(clean(dict(
        channels=out, n_flights=int(df["flight_number"].nunique()),
        n_window=int(max((c.get("n", 0) for c in out), default=0)),
        window_s=float(window), regime=regime,
        regime_label=REGIMES.get(regime, ("", ""))[1],
        first=df["local_start"].min(), last=df["local_start"].max())))


@app.get("/api/fleet/stats")
def fleet_stats(params: str = Query(...), regime: str = "power",
                status: str | None = "flight",
                date_from: str | None = None, date_to: str | None = None):
    return JSONResponse(json.loads(
        _fleet_stats(tuple(numeric_keys(params)), status, date_from, date_to, regime)))


@lru_cache(maxsize=FLEET_CACHE_SIZE)
def _fleet_scatter(x, y, status, date_from, date_to, regime, bins, max_points) -> str:
    df, mask, _ = fleet_frame((x, y), status, date_from, date_to, regime)
    if df.empty:
        return json.dumps(dict(n=0, points=None, message="No recordings match these filters."))

    xv = df[x].to_numpy(dtype=float)[mask]
    yv = df[y].to_numpy(dtype=float)[mask]
    fn = df["flight_number"].to_numpy()[mask]
    ok = np.isfinite(xv) & np.isfinite(yv)
    xv, yv, fn = xv[ok], yv[ok], fn[ok]
    if xv.size < 3:
        return json.dumps(dict(n=int(xv.size), points=None,
                               message="Not enough paired samples."))

    slope = intercept = None
    if xv.std() > 0:
        slope, intercept = (float(v) for v in np.polyfit(xv, yv, 1))
    H, xe, ye = np.histogram2d(xv, yv, bins=min(bins, 140))

    # Dates carried through so the points view can shade by when the sample was
    # recorded -- that is what turns a blob into a drift.
    dates = dict(frame("SELECT flight_number, substr(local_start,1,10) d FROM flights")
                 .itertuples(index=False, name=None))
    step = max(1, xv.size // max_points)
    sx, sy, sfn = xv[::step], yv[::step], fn[::step]
    sd = pd.to_datetime(pd.Series([dates.get(int(v)) for v in sfn]))
    days = ((sd - sd.min()).dt.days).to_numpy() if len(sd) else np.zeros(0)

    return json.dumps(clean(dict(
        x=dict(key=x, label=BY_KEY[x]["label"], unit=BY_KEY[x]["unit"]),
        y=dict(key=y, label=BY_KEY[y]["label"], unit=BY_KEY[y]["unit"]),
        n=int(xv.size), shown=int(sx.size), n_flights=int(len(set(fn.tolist()))),
        pearson=pearson(xv, yv), spearman=spearman(xv, yv),
        slope=slope, intercept=intercept,
        regime=regime, regime_label=REGIMES.get(regime, ("", ""))[1],
        points=dict(x=np.round(sx, 3).tolist(), y=np.round(sy, 3).tolist(),
                    day=days.tolist(), flight=sfn.astype(int).tolist(),
                    first_date=(str(sd.min().date()) if len(sd) else None),
                    last_date=(str(sd.max().date()) if len(sd) else None)),
        density=dict(z=H.T.astype(int).tolist(),
                     x=np.round((xe[:-1] + xe[1:]) / 2, 3).tolist(),
                     y=np.round((ye[:-1] + ye[1:]) / 2, 3).tolist()))))


@app.get("/api/fleet/scatter")
def fleet_scatter(x: str = Query(...), y: str = Query(...), regime: str = "power",
                  status: str | None = "flight", date_from: str | None = None,
                  date_to: str | None = None, bins: int = 70, max_points: int = 8000):
    for k in (x, y):
        if k not in BY_KEY or BY_KEY[k]["kind"] == "text":
            raise HTTPException(400, f"unknown channel {k!r}")
    return JSONResponse(json.loads(
        _fleet_scatter(x, y, status, date_from, date_to, regime, bins, max_points)))


@lru_cache(maxsize=FLEET_CACHE_SIZE)
def _fleet_distribution(param, status, date_from, date_to, regime) -> str:
    """Per-recording percentile band over time.

    A peak-per-flight line says a cylinder touched 400 F once; this says where
    the whole recording sat, which is what shows a slow drift.
    """
    df = channel_stat_frame((param,), regime, status, date_from, date_to)
    df = df[df["n"] >= 30]           # a twelve-sample recording has no distribution
    if df.empty:
        return json.dumps(dict(points=[], param=param, label=BY_KEY[param]["label"],
                               unit=BY_KEY[param]["unit"], regime=regime,
                               regime_label=REGIMES.get(regime, ("", ""))[1]))
    df = df.assign(mean=df["sum"] / df["n"])
    cols = ["flight_number", "local_start", "flight_status", "hobbs_start",
            "n", "min", "p05", "q1", "median", "mean", "q3", "p95", "max"]
    return json.dumps(clean(dict(
        param=param, label=BY_KEY[param]["label"], unit=BY_KEY[param]["unit"],
        limits=LIMITS.get(param), regime=regime,
        regime_label=REGIMES.get(regime, ("", ""))[1],
        points=df[cols].to_dict("records"))))


@app.get("/api/fleet/distribution")
def fleet_distribution(param: str = Query(...), regime: str = "power",
                       status: str | None = "flight",
                       date_from: str | None = None, date_to: str | None = None):
    if param not in BY_KEY or BY_KEY[param]["kind"] == "text":
        raise HTTPException(400, f"unknown channel {param!r}")
    return JSONResponse(json.loads(
        _fleet_distribution(param, status, date_from, date_to, regime)))


SUMMARY_SKIP = {"flight_number", "n_samples", "engine_started", "worst_severity"}


@app.get("/api/fleet/metrics")
def fleet_metrics():
    """Which per-recording aggregates can be put on an axis."""
    with db() as conn:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(flight_summary)")]
    out = []
    for c in cols:
        if c in SUMMARY_SKIP:
            continue
        stat, _, key = c.partition("_")
        base = BY_KEY.get(key)
        if stat in ("max", "mean", "min") and base:
            out.append(dict(key=c, label=f"{stat.capitalize()} {base['label'].lower()}",
                            unit=base["unit"], group=base["group"]))
        else:
            out.append(dict(key=c, label=c.replace("_", " ").capitalize(),
                            unit="s" if c.endswith("_s") else "", group="flight"))
    extra = [dict(key="hobbs_start", label="Hobbs at start", unit="h", group="flight"),
             dict(key="tach_start", label="Tach at start", unit="h", group="flight")]
    return clean(out + extra)


@app.get("/api/fleet/flights")
def fleet_flight_scatter(x: str = Query(...), y: str = Query(...),
                         status: str | None = "flight",
                         date_from: str | None = None, date_to: str | None = None):
    """One point per recording - the view where 303 flights fit on one chart."""
    with db() as conn:
        summary_cols = {r[1] for r in conn.execute("PRAGMA table_info(flight_summary)")}
        flight_cols = {r[1] for r in conn.execute("PRAGMA table_info(flights)")}
    def qualify(k):
        if k in summary_cols:
            return f's."{k}"'
        if k in flight_cols:
            return f'f."{k}"'
        raise HTTPException(400, f"unknown metric {k!r}")

    where, args = fleet_where(status, date_from, date_to)
    df = frame(f"""SELECT f.flight_number, f.local_start, f.flight_status,
                          {qualify(x)} AS x, {qualify(y)} AS y
                   FROM flights f LEFT JOIN flight_summary s USING(flight_number)
                   WHERE 1=1{where} ORDER BY f.local_start""", tuple(args))
    df = df.dropna(subset=["x", "y"])
    xv = df["x"].to_numpy(dtype=float)
    yv = df["y"].to_numpy(dtype=float)
    slope = intercept = None
    if xv.size > 1 and xv.std() > 0:
        slope, intercept = (float(v) for v in np.polyfit(xv, yv, 1))
    labels = {m["key"]: m for m in fleet_metrics()}
    return JSONResponse(clean(dict(
        x=labels.get(x, dict(key=x, label=x, unit="")),
        y=labels.get(y, dict(key=y, label=y, unit="")),
        n=int(len(df)), pearson=pearson(xv, yv), spearman=spearman(xv, yv),
        slope=slope, intercept=intercept,
        points=df.to_dict("records"))))

# --------------------------------------------------------------------------- #
# discrepancies
# --------------------------------------------------------------------------- #
@app.get("/api/events")
def events(category: str | None = None, severity: str | None = None,
           param: str | None = None, kind: str | None = None, limit: int = 500):
    sql = """SELECT e.*, f.local_start, f.flight_status FROM flight_events e
             JOIN flights f USING(flight_number) WHERE 1=1"""
    p: list = []
    for col, val in (("e.category", category), ("e.severity", severity),
                     ("e.param", param), ("e.kind", kind)):
        if val and val != "all":
            sql += f" AND {col} = ?"; p.append(val)
    sql += (" ORDER BY CASE e.severity WHEN 'warning' THEN 0 WHEN 'caution' THEN 1 "
            "ELSE 2 END, f.local_start DESC LIMIT ?")
    p.append(limit)
    return clean(rows(sql, tuple(p)))


@app.get("/api/quality")
def quality():
    """What the recorder and the ingest could not give us."""
    dead = dead_channels()
    return clean(dict(
        dead_channels=[dict(key=k, label=BY_KEY[k]["label"], group=BY_KEY[k]["group"])
                       for k in dead],
        ingest_issues=rows("SELECT * FROM ingest_issues"),
        header_variants=rows("""SELECT header_line, count(*) n FROM flights
                                GROUP BY header_line ORDER BY n DESC"""),
        fault_totals=rows("""SELECT param, code, count(*) episodes, sum(n_samples) samples
                             FROM sensor_faults GROUP BY param, code
                             ORDER BY samples DESC"""),
        unverified_limits=[dict(key=k, label=BY_KEY[k]["label"], note=v.get("note"))
                           for k, v in LIMITS.items() if not v.get("verified")],
        fleet_events=rows("SELECT * FROM fleet_events ORDER BY id")))


# --------------------------------------------------------------------------- #
@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


app.mount("/", StaticFiles(directory=STATIC), name="static")
