# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Analysis and dashboard for Electronics International CGR-30P engine-monitor
recordings from **N38701**, a Piper PA-28R-201T Turbo Arrow with a Continental
TSIO-360-FB. 303 CSV exports in `scratch/`, 1.8 M samples, Feb 2023 – Aug 2025.

Use `uv` (Python 3.11). `uv run` sets up `.venv` from `uv.lock` by itself; change
dependencies with `uv add` / `uv remove`, never pip. `README.md` documents the data
findings in detail.

## Commands

```bash
uv run python cli.py --build            # scratch/*.csv -> n38701_analysis.db (~2 min)
uv run python cli.py --serve            # http://127.0.0.1:8701
uv run python -m app.etl --csv-dir scratch --db n38701_analysis.db   # ingest only
uv run python -m app.analysis --db n38701_analysis.db                # findings only
```

Tests — **always scope to `test_pipeline.py`**:

```bash
uv run python -m unittest discover -s tests -p 'test_pipeline.py'
uv run python -m unittest tests.test_pipeline.TestFindings          # one class
uv run python -m unittest tests.test_pipeline.TestFindings.test_stuck_probe_is_detected
uv run python -m unittest tests.test_ads                           # AD tracker
node --test tests/test_frontend.mjs                                  # dashboard
```

Run the Node tests by file, not `node --test tests/` — that tries to execute the
Python files in the same directory.

A bare `discover -s tests` also picks up `tests/test_data_services.py`, which is
the author's original scratch file: it asserts `False` and reads `../data/`,
which does not exist. Those two failures are pre-existing and not yours.

## Architecture

Four stages, each depending on the one before. **`app/params.py` is the single
source of truth** — every other module derives its column list, units, limits and
plausibility bounds from it.

```
app/params.py  channel catalogue: 66 channels, CSV header text, units, groups,
               LIMITS, GATES, PLAUSIBLE, FAULT_CODES
      |
app/etl.py     CSV -> typed, indexed SQLite  (flights, samples, sensor_faults,
               ingest_issues)
      |
app/analysis.py  reads samples -> flight_summary, flight_events, fleet_events,
               channel_stats
      |
app/api.py     FastAPI; serves the precomputed tables + decimated series
      |
app/static/    index.html + app.css + app.js (hash-routed SPA, no build step)
```

**Everything is aggregated at build time.** `api.py` must never scan the 1.8 M-row
`samples` table to answer a dashboard query. `samples` is a 62-column row store,
so reading even two columns costs a full scan (~3 s) — column count does not help.
Two endpoints touch it deliberately: the per-flight series read (index-backed,
decimated) and `/api/fleet/scatter` (cached, user-initiated). Everything else
reads `flight_summary` (303 rows) or `channel_stats` (44 662 rows).
If you add a dashboard metric, compute it in `analysis.py` and store it.

**`channel_stats` holds per-recording statistics per regime per channel.** It
stores `sum` and `sumsq`, not just the mean, so `pool()` in `api.py` returns an
*exact* pooled mean and standard deviation for any subset of recordings —
verified against a raw scan in the tests. Percentiles cannot be pooled that way,
so the fleet views report the distribution **across recordings** instead, which
is also the more meaningful figure: pooling weights a three-hour flight sixty
times a three-minute run-up.

**Changing `params.py` requires a rebuild.** Limits and gates are read by
`analysis.py`, so edit then re-run `uv run python -m app.analysis` (limits only) or
`uv run python cli.py --build` (if `PLAUSIBLE`, `FAULT_CODES` or the channel list changed).

### Two parallel pipelines — do not conflate them

| | Original | Current |
|---|---|---|
| Code | `services/data_services.py`, invoked by `cli.py --load-*` | `app/` |
| Writes | `n38701.db` (592 MB, untyped, no indexes) | `n38701_analysis.db` (625 MB) |

The original is left working and untouched deliberately. New work goes in `app/`.
Both databases are gitignored, as is `app/static/vendor/plotly.min.js` (re-fetch
command is in `.gitignore`).

## AD tracker (`app/ads*.py`, `app/static/ads.js`)

Separate from the engine pipeline: own database (`n38701_ads.db`, because
`etl.build` deletes the analysis one), own routes under `/api/ads`, and the only
write endpoints in the app. There is no login; add one before hosting it.

Three kinds of data stay apart: **FAA facts** (`ad`, `ad_component`, rewritten by
sync), **readings** (`app/ad_reviews.json`, versioned) and **owner records**
(`compliance`, `track`, `component`, `setting`, `extra_search`). Sync must never
write an owner table, apart from `last_sync`.

**Missing information never looks like compliance.** No record, no tach at last
compliance, or an unread AD must never evaluate to `ok`.

**FAA search traps** (`ads_faa.py`): make and model match exactly and a near miss
returns zero results with HTTP 200; results are 25 per page; make names are
inconsistent, so search by model and use make only as a cross-check.

**Hours** are all held as tach. Time in service for each component is its
reference hours plus tach since the reference date. Negative tach values are
valid: they come from airframe totals logged before this tach.

**Reading a new AD** (when the owner asks): `uv run python -m app.ads pending` lists them.
Read the document in `ad_documents/`, not just the `.txt`: serial tables and
formulas are often images. Add an entry to `ad_reviews.json` in the existing
shape, with the `sha256` of the document file (the `ad` table has it) and a
`quote` that appears word for word in the AD. Judge applicability against the
serial numbers in the `component` table; use `check`, not a guess, when it turns
on an installed part or a service bulletin list. A changed document makes the AD
unread again.

**Logbook scans** live in `.logs/` (PDFs, page images and transcripts are ignored by git: they
hold signatures and personal details). `/logbook-check` reads new pages and compares
them with the tracker; `app/logbook_pages.py` keeps track of which pages were read.
Findings and open questions are in `.logs/ad_cross_check.md`.

## Domain rules that are not obvious from the code

**Limits carry a `gate`** — the engine regime they apply in (`running` RPM>500,
`cruise` >1200, `power` >2000). 25 psi of oil pressure at idle is normal and the
same reading in cruise is not. Adding a limit without the right gate produces
thousands of meaningless findings; oil pressure and volts alone produced ~1600
before gating.

**Limits carry `verified`.** `True` means a published TSIO-360-FB figure. `False`
means the bound was derived from N38701's own cruise distribution because no red
line is published (CHT/EGT spread, volts, amps, fuel flow). Never present an
unverified bound as an airworthiness limit; the Data quality page lists them.

**Rows with fewer than 65 of 66 fields are discarded, never padded.** The recorder
drops fields mid-line in 1183 rows; padding shifts every later channel (a
flight-hours reading lands in oil temperature), which is where the 8722 °F CHT and
26018 °F TIT in the original database came from.

**Other recorder quirks** handled in `etl.py`, each with a regression test:
the channel header is on line 15 or 16 and is located by content; `A2D`/`OVR`/
`REF` appear inside numeric columns and are extracted to `sensor_faults`; `99:59`
in an H:M field means "no estimate", not a fault; samples are stamped to the whole
second but logged at 0.3 s, so sub-second times are reconstructed; recordings can
cross local midnight.

**The GPS feed is not wired to this unit.** `gps_altitude` and `ground_speed` are
0 in all 1.8 M rows and lat/lon are garbage. Nine channels are empty as a result.
No map, groundspeed or distance feature is possible from this data — `/api/meta`
reports them as `dead_channels`.

## Charting rules in `app/static/app.js`

- **No dual-axis plots.** Channels are grouped into stacked panels sharing one
  x-axis. `panelOf()` decides the grouping: by unit, except CHT and EGT get their
  own panels despite both being °F.
- **Colour is bound to the channel** (`COLOR_OF`), so filtering never repaints the
  remaining series. Per-cylinder channels take the palette slot for their cylinder
  number, so hue means "cylinder 3" across both the CHT and EGT panels.
- **The palette is eight slots and is never cycled** — `MAX_PER_PANEL` enforces it.
- The light-mode palette puts three hues below 3:1 on the surface, so every chart
  ships a text legend and a table view. Do not remove either.
- **Never write `innerHTML` onto a plot container.** Plotly keeps its state as
  properties on the graph element, so replacing the children leaves a div that
  still claims to hold a chart; the next `Plotly.react` tries to update nodes
  that are gone, throws, and — with no catch on the loader — the panel sits on
  "Loading..." forever. Use `plotMessage()`, which purges first, and wrap panel
  fetches in `panel()`, which dims rather than replacing and always surfaces a
  failure. `tests/test_frontend.mjs` fails if a raw write reappears.
- **`Math.min(...arr)` throws on a long series** (it passes every element as an
  argument). Use `minOf`/`maxOf`.
- Series are decimated server-side by `envelope()` in `api.py`, which keeps each
  bucket's min and max so single-sample excursions survive. It replaced an LTTB
  implementation that cost 0.25 s per channel in Python.
- **Statistics are never computed from the decimated series.** `/stats` reads the
  full sample set; a median taken from 3000 plotted points is not the median.
- **Statistics and scatter are scoped by an engine regime** (`regime_mask`), for
  the same reason limits are gated: an unfiltered median oil pressure is mostly
  describing a stopped engine.
- **The "Overlaid" mode rescales by z-score or min-max, not softmax.** Softmax is
  exponential and normalises across the whole vector, so on a 20 000-sample
  series every value collapses towards zero and the largest few absorb the mass.
  z-score and min-max are monotonic, so the shape being compared survives.
- **The scatter applies no scaling at all** - each axis carries its own units.
