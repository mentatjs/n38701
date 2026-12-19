"""Derive per-flight summaries and flag discrepancies.

Everything here is recomputed from `samples` and written into summary tables so
the web app never has to aggregate 1.8 M rows on demand.

Three kinds of finding are produced:

  exceedance      a channel went outside the limits in app/params.py while the
                  engine was running, for longer than a debounce window
  sensor          probe faults (A2D/OVR/REF), corrupt samples, stuck probes
  recording       gaps in the log, missing flight numbers, Hobbs/Tach steps

Usage:
    uv run python -m app.analysis --db n38701_analysis.db
"""
from __future__ import annotations

import argparse
import logging
import sqlite3

import numpy as np
import pandas as pd

from app.params import (BY_KEY, FAULT_CODES, GATES, LIMITS, OIL_PRESS_CRUISE,
                        PARAMS)

logger = logging.getLogger("analysis")

RUNNING_RPM = 500      # engine considered running above this
CRUISE_RPM = 1200      # above this the alternator should be online
MIN_EVENT_S = 3.0      # ignore exceedances shorter than this
GAP_S = 5.0            # sample-to-sample gap that counts as a logging dropout
SHOCK_COOL_F_MIN = 60  # CHT fall rate that counts as shock cooling

SEV_ORDER = {"warning": 3, "caution": 2, "info": 1}

# Channels summarised for every flight (max, mean, and min where meaningful).
PEAK_PARAMS = ["rpm", "mp", "hp", "cht_h", "cht_d", "turbo_inlet_t", "egt_h",
               "egt_d", "oil_temp", "fuel_flow", "amps",
               "cht1", "cht2", "cht3", "cht4", "cht5", "cht6",
               "egt1", "egt2", "egt3", "egt4", "egt5", "egt6"]
FLOOR_PARAMS = ["oil_press", "volts", "fuel_pressure"]

# Channels profiled per recording per regime.  `samples` is a 62-column row
# store, so reading even two columns across all 1.8 M rows costs a full scan
# (~3 s).  These per-flight statistics are computed during the pass that
# already reads every flight, and any fleet-wide question then aggregates
# 60 000 rows instead of 1.8 million.
STAT_PARAMS = [p["key"] for p in PARAMS if p["kind"] in ("num", "hm", "tank")]
STAT_REGIMES = ("all", "running", "cruise", "power")

SCHEMA = """
DROP TABLE IF EXISTS channel_stats;
DROP TABLE IF EXISTS flight_summary;
DROP TABLE IF EXISTS flight_events;
DROP TABLE IF EXISTS fleet_events;

CREATE TABLE flight_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    flight_number INTEGER,
    category      TEXT,     -- exceedance | sensor | recording
    kind          TEXT,
    severity      TEXT,     -- warning | caution | info
    param         TEXT,
    t_start       REAL,
    t_end         REAL,
    duration_s    REAL,
    value         REAL,
    threshold     REAL,
    detail        TEXT
);

CREATE TABLE channel_stats (
    flight_number INTEGER,
    regime        TEXT,
    param         TEXT,
    n             INTEGER,
    sum           REAL,     -- sufficient statistics, so a pooled mean and
    sumsq         REAL,     -- standard deviation stay exact for any subset
    min           REAL,
    max           REAL,
    p05           REAL,
    q1            REAL,
    median        REAL,
    q3            REAL,
    p95           REAL,
    secs          REAL,     -- window length for this flight and regime
    secs_amber    REAL,
    secs_red      REAL,
    secs_lo_amber REAL,
    secs_lo_red   REAL
);

CREATE TABLE fleet_events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    kind      TEXT,
    severity  TEXT,
    ref       TEXT,
    detail    TEXT
);
"""


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _runs(mask: np.ndarray):
    """Yield (start_index, end_index_inclusive) for each True run."""
    if mask.size == 0:
        return
    m = mask.astype(np.int8)
    edges = np.diff(np.concatenate(([0], m, [0])))
    for s, e in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1) - 1):
        yield int(s), int(e)


def _event(fn, category, kind, severity, param, t, s, e, value, threshold, detail):
    return dict(flight_number=fn, category=category, kind=kind, severity=severity,
                param=param, t_start=float(t[s]), t_end=float(t[e]),
                duration_s=float(t[e] - t[s]), value=None if value is None else float(value),
                threshold=None if threshold is None else float(threshold), detail=detail)


# --------------------------------------------------------------------------- #
# per-flight
# --------------------------------------------------------------------------- #
def analyse_flight(fn: int, df: pd.DataFrame, faults: pd.DataFrame):
    """Return (summary_dict, [event dicts]) for one recording."""
    t = df["t"].to_numpy()
    rpm = df["rpm"].to_numpy()
    running = np.nan_to_num(rpm) > RUNNING_RPM
    events: list[dict] = []

    dt = np.diff(t, prepend=t[0] if len(t) else 0.0)
    engine_run_s = float(dt[running].sum())

    s: dict = dict(
        flight_number=fn,
        n_samples=len(df),
        duration_s=float(t[-1]) if len(t) else 0.0,
        engine_run_s=engine_run_s,
        engine_started=int(running.any()),
    )

    for p in PEAK_PARAMS:
        v = df[p].to_numpy(dtype=float)
        vr = v[running] if running.any() else v
        vr = vr[~np.isnan(vr)]
        s[f"max_{p}"] = float(np.max(vr)) if vr.size else None
        s[f"mean_{p}"] = float(np.mean(vr)) if vr.size else None

    for p in FLOOR_PARAMS:
        v = df[p].to_numpy(dtype=float)
        vr = v[running] if running.any() else v
        vr = vr[~np.isnan(vr)]
        s[f"min_{p}"] = float(np.min(vr)) if vr.size else None
        s[f"mean_{p}"] = float(np.mean(vr)) if vr.size else None

    # fuel ------------------------------------------------------------------
    ff = df["flight_fuel"].to_numpy(dtype=float)
    ff = ff[~np.isnan(ff)]
    s["fuel_used_gal"] = float(np.nanmax(ff)) if ff.size else None
    qty = df["fuel_quanty"].to_numpy(dtype=float)
    finite = qty[~np.isnan(qty)]
    s["fuel_start_gal"] = float(finite[0]) if finite.size else None
    s["fuel_end_gal"] = float(finite[-1]) if finite.size else None
    s["mean_gph"] = (s["fuel_used_gal"] / (engine_run_s / 3600.0)
                     if s["fuel_used_gal"] and engine_run_s > 600 else None)

    # ---- limit exceedances -------------------------------------------------
    checks = [(p, lim) for p, lim in LIMITS.items() if p in df.columns]
    checks.append(("oil_press", OIL_PRESS_CRUISE))
    for p, lim in checks:
        v = df[p].to_numpy(dtype=float)
        # A limit only counts inside the engine regime it belongs to.
        in_regime = np.nan_to_num(rpm) > GATES.get(lim.get("gate", "running"), RUNNING_RPM)
        for bound, severity, cmp in (("red", "warning", "gt"), ("amber", "caution", "gt"),
                                     ("lo_red", "warning", "lt"), ("lo_amber", "caution", "lt")):
            thr = lim.get(bound)
            if thr is None:
                continue
            over = (v > thr) if cmp == "gt" else (v < thr)
            over &= ~np.isnan(v) & in_regime
            for a, b in _runs(over):
                if t[b] - t[a] < MIN_EVENT_S:
                    continue
                seg = v[a:b + 1]
                peak = float(np.nanmax(seg) if cmp == "gt" else np.nanmin(seg))
                events.append(_event(
                    fn, "exceedance", f"{'above' if cmp == 'gt' else 'below'}_{bound}",
                    severity, p, t, a, b, peak, thr,
                    f"{BY_KEY[p]['label']} {'peaked at' if cmp=='gt' else 'dipped to'} "
                    f"{peak:g} {BY_KEY[p]['unit']} ({'limit' if 'red' in bound else 'caution'} "
                    f"{thr:g}) for {t[b]-t[a]:.0f} s"))
        # keep only the most severe overlapping band per parameter
    events = _dedupe_bands(events)

    # ---- alternator offline ------------------------------------------------
    volts = df["volts"].to_numpy(dtype=float)
    charging = np.nan_to_num(rpm) > CRUISE_RPM
    low = charging & ~np.isnan(volts) & (volts < 12.8)
    for a, b in _runs(low):
        if t[b] - t[a] < 20:
            continue
        events.append(_event(fn, "exceedance", "alternator_offline", "warning", "volts",
                             t, a, b, float(np.nanmin(volts[a:b + 1])), 12.8,
                             f"Bus volts held {np.nanmin(volts[a:b+1]):.1f} V with the engine "
                             f"above {CRUISE_RPM} RPM for {t[b]-t[a]:.0f} s - alternator not charging"))

    # ---- shock cooling -----------------------------------------------------
    cht = df["cht_h"].to_numpy(dtype=float)
    if len(cht) > 10:
        win = max(int(60.0 / max(np.median(dt[1:]) if len(dt) > 1 else 0.3, 0.05)), 5)
        rate = pd.Series(cht).diff(win).to_numpy()          # deg over ~60 s
        fast = (rate < -SHOCK_COOL_F_MIN) & running
        for a, b in _runs(np.nan_to_num(fast, nan=False).astype(bool)):
            if t[b] - t[a] < 10:
                continue
            events.append(_event(fn, "exceedance", "shock_cooling", "caution", "cht_h",
                                 t, a, b, float(np.nanmin(rate[a:b + 1])), -SHOCK_COOL_F_MIN,
                                 f"Hottest CHT fell {abs(np.nanmin(rate[a:b+1])):.0f} F/min "
                                 f"(guideline {SHOCK_COOL_F_MIN} F/min)"))

    # ---- stuck / dead probe ------------------------------------------------
    events += _stuck_probes(fn, df, running, t, "cht")
    events += _stuck_probes(fn, df, running, t, "egt")

    # ---- fuel totalizer reset ---------------------------------------------
    q = pd.Series(qty).ffill()
    jump = q.diff().to_numpy()
    for i in np.flatnonzero(np.nan_to_num(jump) > 1.0):
        events.append(_event(fn, "recording", "totalizer_step", "info", "fuel_quanty",
                             t, int(i), int(i), float(q.iloc[i]), None,
                             f"Selected tank quantity stepped up {jump[i]:.1f} gal "
                             f"({q.iloc[i-1]:.1f} -> {q.iloc[i]:.1f}) - fuel added or totalizer reset"))

    # ---- logging gaps ------------------------------------------------------
    for i in np.flatnonzero(dt > GAP_S):
        events.append(_event(fn, "recording", "logging_gap", "caution", None,
                             t, int(i) - 1, int(i), float(dt[i]), GAP_S,
                             f"{dt[i]:.0f} s with no samples recorded"))

    # ---- probe faults from the ETL ----------------------------------------
    for r in faults.itertuples():
        sev = "warning" if r.n_samples > 20 else "caution" if r.n_samples > 3 else "info"
        label = BY_KEY.get(r.param, {}).get("label", r.param)
        desc = FAULT_CODES.get(r.code, "Corrupt or unreadable sample"
                               if r.code == "CORRUPT" else "Unrecognised value")
        events.append(dict(flight_number=fn, category="sensor",
                           kind=f"probe_{r.code.lower()}", severity=sev, param=r.param,
                           t_start=r.t_start, t_end=r.t_end,
                           duration_s=r.t_end - r.t_start, value=r.n_samples, threshold=None,
                           detail=f"{label}: {r.code} on {r.n_samples} sample(s) - {desc}"))

    s["n_events"] = len(events)
    for sev in ("warning", "caution", "info"):
        s[f"n_{sev}"] = sum(1 for e in events if e["severity"] == sev)
    s["worst_severity"] = max((e["severity"] for e in events),
                              key=lambda x: SEV_ORDER[x], default=None)
    return s, events


def channel_stats(fn: int, df: pd.DataFrame) -> list[dict]:
    """Descriptive statistics for every channel, in each engine regime.

    Stored rather than computed on demand, and stored with `sum`/`sumsq` so a
    pooled mean and standard deviation over any subset of recordings remain
    exact.  Percentiles are per-recording: the spread *between* recordings is
    what shows an engine drifting, and it is the figure a pooled median hides.
    """
    cols = [c for c in STAT_PARAMS if c in df.columns]
    t = df["t"].to_numpy(dtype=float)
    dt = np.diff(t, prepend=t[0] if len(t) else 0.0)
    if len(dt):
        dt[0] = 0.0
    rpm = np.nan_to_num(df["rpm"].to_numpy(dtype=float))

    rows = []
    for regime in STAT_REGIMES:
        mask = (np.ones(len(df), dtype=bool) if regime == "all"
                else rpm > GATES[regime])
        if not mask.any():
            continue
        sub = df.loc[mask, cols].astype(float)
        wdt = dt[mask]
        secs = float(wdt.sum())

        n, tot = sub.count(), sub.sum()
        sq = (sub ** 2).sum()
        lo, hi = sub.min(), sub.max()
        q = sub.quantile([0.05, 0.25, 0.5, 0.75, 0.95])

        for k in cols:
            if not n[k]:
                continue
            row = dict(flight_number=fn, regime=regime, param=k, n=int(n[k]),
                       sum=float(tot[k]), sumsq=float(sq[k]),
                       min=float(lo[k]), max=float(hi[k]),
                       p05=float(q.loc[0.05, k]), q1=float(q.loc[0.25, k]),
                       median=float(q.loc[0.50, k]), q3=float(q.loc[0.75, k]),
                       p95=float(q.loc[0.95, k]), secs=secs,
                       secs_amber=None, secs_red=None,
                       secs_lo_amber=None, secs_lo_red=None)
            lim = LIMITS.get(k)
            if lim:
                v = sub[k].to_numpy(dtype=float)
                ok = np.isfinite(v)
                for bound in ("amber", "red", "lo_amber", "lo_red"):
                    thr = lim.get(bound)
                    if thr is None:
                        continue
                    over = (v < thr) if bound.startswith("lo") else (v > thr)
                    row[f"secs_{bound}"] = float(wdt[ok & over].sum())
            rows.append(row)
    return rows


def _dedupe_bands(events):
    """An amber and a red exceedance on the same channel at the same moment is
    one event; keep the more severe."""
    keep, drop = [], set()
    exc = [e for e in events if e["category"] == "exceedance"]
    for i, a in enumerate(exc):
        for b in exc[i + 1:]:
            if a["param"] != b["param"]:
                continue
            if a["t_start"] <= b["t_end"] and b["t_start"] <= a["t_end"]:
                loser = b if SEV_ORDER[a["severity"]] >= SEV_ORDER[b["severity"]] else a
                drop.add(id(loser))
    for e in events:
        if id(e) not in drop:
            keep.append(e)
    return keep


def _stuck_probes(fn, df, running, t, prefix):
    """A probe that barely moves while its five siblings swing is almost
    certainly failed, not cold."""
    cols = [f"{prefix}{i}" for i in range(1, 7)]
    if not running.any():
        return []
    sub = df.loc[running, cols].astype(float)
    if len(sub) < 200:
        return []
    sd = sub.std()
    if sd.isna().all():
        return []
    typical = float(sd.median())
    if typical < 10:                      # whole engine barely ran; nothing to say
        return []
    out = []
    for c in cols:
        if pd.notna(sd[c]) and sd[c] < max(3.0, 0.1 * typical):
            out.append(dict(
                flight_number=fn, category="sensor", kind="stuck_probe",
                severity="warning", param=c, t_start=0.0, t_end=float(t[-1]),
                duration_s=float(t[-1]), value=float(sd[c]), threshold=typical,
                detail=f"{BY_KEY[c]['label']} varied only {sd[c]:.1f} F while the other "
                       f"cylinders varied {typical:.0f} F - probe or lead likely failed"))
    return out


# --------------------------------------------------------------------------- #
# across flights
# --------------------------------------------------------------------------- #
def analyse_fleet(flights: pd.DataFrame, summary: pd.DataFrame):
    out = []
    f = flights.sort_values("flight_number").reset_index(drop=True)

    nums = f["flight_number"].to_numpy()
    expected = np.arange(nums.min(), nums.max() + 1)
    missing = sorted(set(expected.tolist()) - set(nums.tolist()))
    for run_start, run_end in _int_runs(missing):
        label = f"{run_start}" if run_start == run_end else f"{run_start}-{run_end}"
        out.append(dict(kind="missing_flight", severity="caution", ref=label,
                        detail=f"No export present for flight number {label}; the recorder "
                               f"numbers sequentially, so {run_end-run_start+1} recording(s) "
                               f"were never downloaded or were deleted"))

    for col, name in (("hobbs_start", "Hobbs"), ("tach_start", "Tach")):
        v = f[col].to_numpy(dtype=float)
        d = np.diff(v)
        for i in np.flatnonzero(d < -0.01):
            out.append(dict(kind=f"{col}_regression", severity="warning",
                            ref=f"{int(nums[i])}->{int(nums[i+1])}",
                            detail=f"{name} went backwards {v[i]:.2f} -> {v[i+1]:.2f} hrs "
                                   f"between flight {int(nums[i])} and {int(nums[i+1])}"))
        # A step larger than the wall-clock time between the two recordings is
        # impossible; a smaller unrecorded step just means a flight is missing.
        gap_h = (pd.to_datetime(f["local_start"]).diff().dt.total_seconds() / 3600.0).to_numpy()[1:]
        for i in np.flatnonzero((d > 0.05) & (d > gap_h + 0.05)):
            out.append(dict(kind=f"{col}_impossible_step", severity="warning",
                            ref=f"{int(nums[i])}->{int(nums[i+1])}",
                            detail=f"{name} advanced {d[i]:.2f} hrs but only {gap_h[i]:.2f} hrs "
                                   f"of wall-clock time passed between the recordings"))

    merged = f.merge(summary, on="flight_number", how="left", suffixes=("", "_s"))
    logged = merged["engine_run_s"].fillna(0) / 3600.0
    hobbs_step = merged["hobbs_start"].diff().shift(-1)
    shortfall = hobbs_step - logged
    for i in np.flatnonzero((shortfall > 0.25).to_numpy() & (hobbs_step > 0).to_numpy()):
        out.append(dict(kind="unlogged_engine_time", severity="caution",
                        ref=str(int(nums[i])),
                        detail=f"Hobbs advanced {hobbs_step.iloc[i]:.2f} hrs after flight "
                               f"{int(nums[i])} but only {logged.iloc[i]:.2f} hrs of engine "
                               f"running was recorded - {shortfall.iloc[i]:.2f} hrs unlogged"))
    return out


def _int_runs(values):
    runs = []
    for v in values:
        if runs and v == runs[-1][1] + 1:
            runs[-1][1] = v
        else:
            runs.append([v, v])
    return [tuple(r) for r in runs]


# --------------------------------------------------------------------------- #
def build(db_path: str):
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)

    flights = pd.read_sql("SELECT * FROM flights ORDER BY flight_number", conn)
    all_faults = pd.read_sql("SELECT * FROM sensor_faults", conn)
    logger.info("analysing %d flights", len(flights))

    summaries, events, chan = [], [], []
    for n, fn in enumerate(flights["flight_number"], 1):
        df = pd.read_sql("SELECT * FROM samples WHERE flight_number=? ORDER BY seq",
                         conn, params=(int(fn),))
        if df.empty:
            continue
        sm, ev = analyse_flight(int(fn), df, all_faults[all_faults.flight_number == fn])
        summaries.append(sm)
        events.extend(ev)
        chan.extend(channel_stats(int(fn), df))
        if n % 50 == 0 or n == len(flights):
            logger.info("  %d/%d flights", n, len(flights))

    summary = pd.DataFrame(summaries)
    summary.to_sql("flight_summary", conn, if_exists="replace", index=False)
    pd.DataFrame(events).to_sql("flight_events", conn, if_exists="append", index=False)
    pd.DataFrame(analyse_fleet(flights, summary)).to_sql(
        "fleet_events", conn, if_exists="append", index=False)
    pd.DataFrame(chan).to_sql("channel_stats", conn, if_exists="append",
                              index=False, chunksize=20000)

    conn.executescript("""
        CREATE INDEX IF NOT EXISTS ix_summary_flight ON flight_summary(flight_number);
        CREATE INDEX IF NOT EXISTS ix_events_flight  ON flight_events(flight_number);
        CREATE INDEX IF NOT EXISTS ix_events_sev     ON flight_events(severity, category);
        CREATE INDEX IF NOT EXISTS ix_chan_lookup    ON channel_stats(param, regime);
        CREATE INDEX IF NOT EXISTS ix_chan_flight    ON channel_stats(flight_number);
    """)
    conn.commit()
    logger.info("%d events, %d fleet findings, %d channel statistics",
                len(events), conn.execute("SELECT count(*) FROM fleet_events").fetchone()[0],
                len(chan))
    conn.close()


def main():
    logging.basicConfig(level=logging.INFO,
                        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
                        datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser(prog="n38701-analysis")
    ap.add_argument("--db", default="n38701_analysis.db")
    build(ap.parse_args().db)


if __name__ == "__main__":
    main()
