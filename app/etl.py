"""Re-ingest the CGR-30P CSV exports into a typed, indexed analysis database.

Differences from the original loader:

  * The column header is located by content rather than by a fixed
    ``skiprows=14`` -- 23 of the 303 exports carry an extra blank line in the
    preamble, so the header sits on line 16 instead of 15.
  * The header is checked against the expected channel list, so a firmware
    change that reorders columns is reported instead of silently mis-labelling
    every reading.
  * Probe fault sentinels (A2D / OVR / REF ...) are pulled out into their own
    table instead of being left as text inside numeric columns.
  * Readings outside a physically plausible range are nulled and recorded --
    the raw data contains a 8722 F CHT and a 26018 F TIT.
  * "H:M" durations become seconds and "TOTAL : 49.34" becomes a float.
  * Sub-second sample times are reconstructed: the recorder logs at 0.3 s but
    stamps every sample with a whole-second clock time.
  * Indices are created, so a per-flight query no longer scans the whole table.

Usage:
    uv run python -m app.etl --csv-dir scratch --db n38701_analysis.db
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from app.params import COLUMNS, FAULT_CODES, NUMERIC, PARAMS, PLAUSIBLE, BY_KEY

logger = logging.getLogger("etl")

CONTROL_CHARS = re.compile(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F"]')
STATUS_FROM_SUFFIX = {"F": "flight", "E": "engine_on_only", "P": "power_on_only"}
HM = re.compile(r"^\s*(\d+):(\d{2})\s*$")
# The trip computer writes 99:59 (359940 s) to mean "no estimate available".
HM_NA = 99 * 3600 + 59 * 60

# Columns kept in `samples`.  The text channels are dropped -- see the data
# quality notes: the GPS feed is not wired to this unit, so latitude/longitude/
# waypoint contain only zeros and mojibake.
SAMPLE_COLS = [c for c in NUMERIC]
TEXT_COLS = [p["key"] for p in PARAMS if p["kind"] == "text" and p["key"] != "wall_time"]

SCHEMA = """
PRAGMA journal_mode = OFF;
PRAGMA synchronous  = OFF;

CREATE TABLE IF NOT EXISTS flights (
    flight_number   INTEGER PRIMARY KEY,
    tracking_number INTEGER,
    aircraft_id     TEXT,
    unit_id         TEXT,
    sw_version      TEXT,
    edc_models      TEXT,
    log_interval_s  REAL,
    local_start     TEXT,
    zulu_start      TEXT,
    tz_offset_min   INTEGER,
    hobbs_start     REAL,
    tach_start      REAL,
    flight_status   TEXT,
    source_file     TEXT,
    n_samples       INTEGER,
    duration_s      REAL,
    header_line     INTEGER,
    header_ok       INTEGER,
    short_rows      INTEGER,
    dropped_rows    INTEGER,
    ingested_at     TEXT
);

CREATE TABLE IF NOT EXISTS sensor_faults (
    flight_number INTEGER,
    param         TEXT,
    code          TEXT,
    t_start       REAL,
    t_end         REAL,
    n_samples     INTEGER
);

CREATE TABLE IF NOT EXISTS ingest_issues (
    flight_number INTEGER,
    source_file   TEXT,
    kind          TEXT,
    detail        TEXT
);
"""


@dataclass
class Header:
    """The key/value preamble above the column header."""
    values: dict = field(default_factory=dict)
    header_line: int = -1
    columns: list = field(default_factory=list)

    def get(self, label, default=None):
        return self.values.get(label, default)


def _read_text(path: str) -> list[str]:
    raw = open(path, "rb").read().decode("utf-8", errors="ignore")
    return CONTROL_CHARS.sub("", raw).splitlines()


def parse_header(lines: list[str]) -> Header:
    """Find the column header by content and parse the preamble above it."""
    h = Header()
    for i, line in enumerate(lines[:40]):
        if line.startswith("TIME,"):
            h.header_line = i
            h.columns = [c.strip() for c in line.split(",")]
            break
    if h.header_line < 0:
        raise ValueError("no column header row (expected a line starting 'TIME,')")

    for line in lines[: h.header_line]:
        if ":" not in line:
            continue
        label, _, rest = line.partition(":")
        label = label.rstrip(".").strip()
        h.values[label] = rest.strip()
    return h


def _num(text, default=None):
    if text is None:
        return default
    m = re.search(r"-?\d+(?:\.\d+)?", str(text))
    return float(m.group()) if m else default


def _tz_offset_minutes(local: str, zulu: str):
    try:
        lt = pd.to_datetime(local, format="%Y/%m/%d %H:%M:%S")
        zt = pd.to_datetime(zulu, format="%Y/%m/%d %H:%M:%S")
    except (ValueError, TypeError):
        return None
    return int(round((lt - zt).total_seconds() / 60.0))


def flight_status_from_name(file_name: str) -> str:
    """Exports are named Flt0803_20250823F.csv - the letter after the date says
    whether the recording is a flight, an engine run or a power-on check.

    The letter must follow a digit: a bare `[FEP]\\.csv$` also matches the "e"
    in any name ending "...e.csv", which would label an unrelated file as an
    engine run.
    """
    m = re.search(r"\d([FEP])\.csv$", file_name)
    return STATUS_FROM_SUFFIX.get(m.group(1), "unknown") if m else "unknown"


def _hm_to_seconds(s: pd.Series) -> pd.Series:
    """' 2:35' -> 9300.  Values already numeric (some firmware writes seconds)
    are passed through."""
    ex = s.str.extract(HM)
    out = pd.to_numeric(ex[0], errors="coerce") * 3600 + pd.to_numeric(ex[1], errors="coerce") * 60
    plain = pd.to_numeric(s, errors="coerce")
    return out.fillna(plain)


def _sample_times(wall: pd.Series, base_date: pd.Timestamp):
    """Rebuild fractional sample times.

    The recorder logs every ~0.3 s but stamps each sample with a whole-second
    clock.  Spreading each second's samples evenly across that second gives a
    monotonic time axis instead of staircase steps.
    """
    tod = pd.to_timedelta(wall.str.strip(), errors="coerce")
    secs = tod.dt.total_seconds()
    # A recording that runs past local midnight wraps; add a day at each wrap.
    day = (secs.diff().fillna(0) < -3600).cumsum() * 86400.0
    secs = secs + day

    grp = secs.groupby(secs)
    frac = grp.cumcount() / grp.transform("size").clip(lower=1)
    abs_s = secs + frac
    t = abs_s - abs_s.iloc[0]
    ts = base_date.normalize() + pd.to_timedelta(abs_s, unit="s")
    return t.to_numpy(), ts


def load_csv(path: str):
    """Parse one export.  Returns (flight_row, samples_df, faults_df, issues)."""
    lines = _read_text(path)
    issues = []
    hdr = parse_header(lines)

    expected = [p["csv"] for p in PARAMS]
    header_ok = len(hdr.columns) == len(expected) and all(
        a.replace(" ", "") == b.replace(" ", "") for a, b in zip(hdr.columns, expected)
    )
    if not header_ok:
        issues.append(("header_mismatch",
                       f"{len(hdr.columns)} columns; first difference at "
                       f"{next((i for i, (a, b) in enumerate(zip(hdr.columns, expected)) if a.replace(' ','') != b.replace(' ','')), len(hdr.columns))}"))

    body = lines[hdr.header_line + 1:]
    body = [ln for ln in body if ln.strip()]
    if not body:
        raise ValueError("no data rows")

    split = [ln.split(",") for ln in body]
    width = len(COLUMNS)

    # A well-formed row has all 66 fields, or 65 -- most exports simply stop
    # after Latitude and never write the trailing Longitude field.  Anything
    # narrower means the recorder dropped a field *inside* the row, which
    # shifts every channel after the drop: an oil-temperature reading lands in
    # the TIT column and a flight-hours reading lands in oil temperature.
    # Padding those rows out to 66 would invent readings, so they are dropped
    # and counted instead.
    good = [r for r in split if len(r) >= width - 1]
    dropped = len(split) - len(good)
    if dropped:
        widths = sorted({len(r) for r in split if len(r) < width - 1})
        issues.append(("malformed_rows",
                       f"{dropped} of {len(split)} rows carried only "
                       f"{', '.join(map(str, widths))} of {width} fields - the recorder "
                       f"dropped fields mid-row, which would shift every channel after "
                       f"the gap, so these samples were discarded rather than realigned"))
    if not good:
        raise ValueError("every data row was malformed")

    rows = [(r + [""] * width)[:width] for r in good]
    df = pd.DataFrame(rows, columns=COLUMNS, dtype="object")
    short = sum(1 for r in good if len(r) < width)

    flight_number = int(_num(hdr.get("Flight Number"), -1))
    status = flight_status_from_name(path)
    local = hdr.get("Local Time")
    zulu = hdr.get("Zulu Time")
    base = pd.to_datetime(local, format="%Y/%m/%d %H:%M:%S", errors="coerce")
    if pd.isna(base):
        raise ValueError(f"unparseable Local Time {local!r}")

    t, ts = _sample_times(df["wall_time"].astype(str), base)

    # ---- numeric conversion, pulling fault sentinels aside ------------------
    out = pd.DataFrame({"flight_number": flight_number,
                        "seq": np.arange(len(df), dtype=np.int64),
                        "t": t,
                        "ts": ts.dt.strftime("%Y-%m-%d %H:%M:%S.%f").str[:-3]})
    fault_rows = []

    for key in SAMPLE_COLS:
        spec = BY_KEY[key]
        raw = df[key].astype(str).str.strip()
        # Blank, "nan", and all-punctuation fills ("----", "****") are the
        # recorder saying "nothing here", not a probe failure.
        blank = raw.eq("") | raw.eq("nan") | raw.str.fullmatch(r"[*\-._]+").fillna(False)

        if spec["kind"] == "hm":
            val = _hm_to_seconds(raw)
        elif spec["kind"] == "tank":
            val = pd.to_numeric(raw.str.replace(r"^[A-Z]+\s*:\s*", "", regex=True),
                                errors="coerce")
        else:
            val = pd.to_numeric(raw, errors="coerce")

        # Anything present that failed to parse is either a known fault code
        # or an unrecognised token -- record both, never silently drop them.
        bad = val.isna() & ~blank
        if bad.any():
            codes = raw[bad].str.upper().str.extract(
                r"(" + "|".join(FAULT_CODES) + r")", expand=False)
            codes = codes.fillna("UNPARSED")
            for code, idx in codes.groupby(codes).groups.items():
                fault_rows.extend(_episodes(flight_number, key, code,
                                            np.asarray(idx, dtype=np.int64), t))

        if spec["kind"] == "hm":
            val = val.mask(val >= HM_NA)     # 99:59 == "no estimate available"

        # Physically impossible readings -> null + record as CORRUPT.
        lo, hi = PLAUSIBLE.get(key, (None, None))
        if lo is not None:
            impossible = val.notna() & ((val < lo) | (val > hi))
            if impossible.any():
                idx = np.flatnonzero(impossible.to_numpy())
                fault_rows.extend(_episodes(flight_number, key, "CORRUPT", idx, t))
                val = val.mask(impossible)

        out[key] = val.to_numpy(dtype="float64")

    flight = dict(
        flight_number=flight_number,
        tracking_number=int(_num(hdr.get("Tracking Number"), 0)),
        aircraft_id=hdr.get("Aircraft ID"),
        unit_id=hdr.get("Unit ID"),
        sw_version=hdr.get("SW Version"),
        edc_models=hdr.get("EDC Models"),
        log_interval_s=_num(hdr.get("Data Logging Interval")),
        local_start=base.strftime("%Y-%m-%d %H:%M:%S"),
        zulu_start=(pd.to_datetime(zulu, format="%Y/%m/%d %H:%M:%S", errors="coerce")
                    or pd.NaT).strftime("%Y-%m-%d %H:%M:%S") if zulu else None,
        tz_offset_min=_tz_offset_minutes(local, zulu),
        hobbs_start=_num(hdr.get("Engine Hours")),
        tach_start=_num(hdr.get("Tach Time")),
        flight_status=status,
        source_file=os.path.basename(path),
        n_samples=len(out),
        duration_s=float(t[-1]) if len(t) else 0.0,
        header_line=hdr.header_line,
        header_ok=int(header_ok),
        short_rows=short,
        dropped_rows=dropped,
        ingested_at=time.strftime("%Y-%m-%d %H:%M:%S"),
    )

    faults = pd.DataFrame(fault_rows, columns=[
        "flight_number", "param", "code", "t_start", "t_end", "n_samples"])
    return flight, out, faults, issues


def _episodes(flight_number, param, code, idx, t, max_gap=4):
    """Collapse scattered sample indices into contiguous episodes."""
    if len(idx) == 0:
        return []
    idx = np.sort(idx)
    breaks = np.flatnonzero(np.diff(idx) > max_gap)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks, [len(idx) - 1]))
    return [(flight_number, param, code,
             float(t[idx[s]]), float(t[idx[e]]), int(idx[e] - idx[s] + 1))
            for s, e in zip(starts, ends)]


def build(csv_dir: str, db_path: str, rebuild: bool = True):
    if rebuild and os.path.exists(db_path):
        os.remove(db_path)
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)

    cols_sql = ",\n    ".join(f'"{c}" REAL' for c in SAMPLE_COLS)
    conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS samples (
            flight_number INTEGER NOT NULL,
            seq           INTEGER NOT NULL,
            t             REAL,
            ts            TEXT,
            {cols_sql},
            PRIMARY KEY (flight_number, seq)
        ) WITHOUT ROWID;
    """)

    files = sorted(f for f in os.listdir(csv_dir) if f.lower().endswith(".csv"))
    logger.info("ingesting %d files from %s", len(files), csv_dir)

    ok = 0
    for n, name in enumerate(files, 1):
        path = os.path.join(csv_dir, name)
        try:
            flight, samples, faults, issues = load_csv(path)
        except Exception as exc:                       # noqa: BLE001 - report, continue
            logger.error("FAILED %s: %s", name, exc)
            conn.execute("INSERT INTO ingest_issues VALUES (?,?,?,?)",
                         (None, name, "parse_error", str(exc)))
            continue

        pd.DataFrame([flight]).to_sql("flights", conn, if_exists="append", index=False)
        samples.to_sql("samples", conn, if_exists="append", index=False,
                       chunksize=20000)
        if len(faults):
            faults.to_sql("sensor_faults", conn, if_exists="append", index=False)
        for kind, detail in issues:
            conn.execute("INSERT INTO ingest_issues VALUES (?,?,?,?)",
                         (flight["flight_number"], name, kind, detail))
        conn.commit()
        ok += 1
        if n % 25 == 0 or n == len(files):
            logger.info("  %d/%d  (%s, %d samples)", n, len(files), name, len(samples))

    logger.info("creating indices")
    conn.executescript("""
        CREATE INDEX IF NOT EXISTS ix_samples_flight   ON samples(flight_number);
        CREATE INDEX IF NOT EXISTS ix_samples_ts       ON samples(ts);
        CREATE INDEX IF NOT EXISTS ix_faults_flight    ON sensor_faults(flight_number);
        CREATE INDEX IF NOT EXISTS ix_faults_param     ON sensor_faults(param, code);
        CREATE INDEX IF NOT EXISTS ix_flights_start    ON flights(local_start);
        CREATE INDEX IF NOT EXISTS ix_flights_status   ON flights(flight_status);
    """)
    conn.commit()
    conn.close()
    logger.info("ingested %d/%d files into %s", ok, len(files), db_path)
    return ok


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S")
    ap = argparse.ArgumentParser(prog="n38701-etl")
    ap.add_argument("--csv-dir", default="scratch")
    ap.add_argument("--db", default="n38701_analysis.db")
    ap.add_argument("--append", action="store_true",
                    help="add to an existing database instead of rebuilding")
    args = ap.parse_args()
    build(args.csv_dir, args.db, rebuild=not args.append)


if __name__ == "__main__":
    main()
