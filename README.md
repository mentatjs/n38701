# N38701 engine monitor

A dashboard over the Electronics International CGR-30P recordings from N38701
(Piper PA-28R-201T Turbo Arrow, Continental TSIO-360-FB).

303 exports, 1.8 million samples, February 2023 to August 2025.

```bash
uv run python cli.py --build      # ingest scratch/*.csv -> n38701_analysis.db  (~2 min)
uv run python cli.py --serve      # http://127.0.0.1:8701
```

[uv](https://docs.astral.sh/uv/) installs Python and the dependencies on first run.
Equivalently, `uv run python -m app.etl && uv run python -m app.analysis && uv run python -m app`.

---

## What the app shows

| Page | What it answers |
|---|---|
| **Dashboard** | How much flying, how often, and what went wrong. Engine hours per month, an activity calendar, findings broken down by channel and by type. |
| **Flights** | Every recording, sortable by peak CHT, minimum oil pressure, fuel burn, finding count. |
| **Flight** | The explorer: pick any channels and read them over time (**Stacked**, **Overlaid** or **Table**), with limits drawn in and findings marked. Below it, **channel statistics** and a **channel-against-channel scatter** with correlation. Every finding on that recording is listed, and clicking one moves the chart to it. |
| **Trends** | One summary metric per recording over two and a half years, plus peak temperature per cylinder — where a cylinder drifting away from its neighbours shows up. |
| **Fleet analysis** | The same statistics and scatter, across every recording at once: pooled channel statistics, where each recording *sat* rather than what it peaked at, any two channels over all 1.8 M samples, and one point per recording. |
| **Discrepancies** | Every finding across every recording, filterable by severity, category, channel and type. |
| **ADs** | Airworthiness directives for the engine, propeller and airframe: what each requires, whether it applies, when it was last complied with and when it is next due. |
| **Data quality** | What the recorder and the ingest could *not* give you. Read this before trusting anything else. |

### Charting

Engine data spans RPM (~2500), inHg (~35), °F (~1600) and psi (~45). Putting
two of those on one frame with two y-scales invents relationships that are not
in the data, so selected channels are grouped **by unit into stacked panels**
sharing one x-axis, one crosshair and one tooltip. Colour is bound to the
channel, so adding or removing a series never repaints the others. Every chart
has a table view.

**Stacked** puts each scale in its own panel. **Overlaid** rescales every channel
onto one axis — by z-score or min–max — so their *shapes* can be compared; the
tooltip still reports the real reading in its own units. Softmax is deliberately
not offered: it is exponential and normalises across the whole vector, so on a
20 000-sample series every value collapses towards zero and the few largest
samples absorb the mass, destroying the shape being compared.

### Statistics and correlation

Per channel: n, min, p5, median, mean, p95, max, standard deviation, plus
**seconds spent outside each limit** (a one-sample touch of a red line is not
four minutes on it) and any probe faults. Computed over every sample in the
window, never the decimated series the chart draws.

The **analysis window** selector scopes both the statistics and the scatter to
an engine regime, and it matters: on flight 807, minimum oil pressure reads
0 psi over the whole recording, 4 psi with the engine running, and 23 psi above
1200 RPM. Statistics that include a stopped engine are mostly describing "off".

The scatter plots any two channels against each other with Pearson r, Spearman ρ
and a least-squares fit, shaded by when in the recording each sample occurred,
with a density view for when 24 000 points overplot. **No rescaling is applied** —
each axis carries its own units, which is the point of a scatter. Fuel pressure
against manifold pressure on flight 807 gives r = 0.95, and ρ rises from 0.87 to
0.97 once idle is excluded.

### Across recordings

The Fleet page answers the same questions over the whole history, scoped by
recording type, engine regime and date:

* **Channel statistics** — count, mean, standard deviation, min and max pooled
  over every sample (**exact**, verified against a raw scan of 1.24 M samples),
  plus the spread of each recording's own median.
* **Where each recording sat** — per-recording median with 25–75 and 5–95
  percentile bands over time. A peak-per-flight line says a cylinder touched a
  number once; this says where it lived, which is what shows a slow drift.
* **Any two channels over every sample** — density-binned, with correlation, or
  as points shaded by date so a drift over the period is visible.
* **One point per recording** — any two per-flight aggregates against each
  other, clickable through to the flight.

Percentiles on the fleet page are reported **across recordings, not pooled over
samples**: pooling weights a three-hour flight sixty times a three-minute
run-up, so one long flight can carry the "fleet median" on its own.

**How it stays fast.** `samples` is a 62-column row store, so reading even two
columns across 1.8 M rows costs a full scan (~3 s). Per-recording statistics for
every channel in every regime are computed during the analysis pass that already
reads each flight, and stored with `sum` and `sum-of-squares` so a pooled mean
and standard deviation over any subset stay exact. Fleet statistics went from
6.45 s to **0.049 s**, the distribution chart from 4.55 s to **0.011 s**. Only
the pairwise sample scatter still scans, and it is cached.

Series are decimated server-side by keeping each bucket's minimum and maximum
sample, so a reading that touched 462 °F for a single sample still appears —
stride sampling would drop it. A fourteen-channel request against the longest
recording (57 k samples) returns in about 0.6 s.

---

## What the data actually contains

Findings from the raw exports that shape everything above:

| | |
|---|---|
| **The GPS feed is not connected.** | `gps_altitude` and `ground_speed` are 0 in all 1.8 M rows; latitude and longitude read `N 000 0.00` plus mojibake. No map, groundspeed or distance view is possible from this data. Nine channels are empty as a result and the app marks them. |
| **Probe faults live inside numeric columns.** | The recorder writes `A2D`, `OVR`, `REF` in place of a reading — 12 486 samples across 6 059 episodes. They are extracted into `sensor_faults` rather than left as text, so `max(cht4)` no longer returns `'OVR'`. |
| **1 183 rows drop fields mid-line.** | 0.065 % of rows carry 63 or 64 of 66 fields. Padding them to full width shifts every later channel — a flight-hours reading lands in oil temperature — which is where the 8 722 °F CHT and 26 018 °F TIT came from. Those rows are discarded and counted, not realigned. |
| **The channel header moves.** | 23 of 303 exports carry an extra blank line in the preamble, putting the header on line 16 instead of 15. It is located by content, not by a fixed skip count, and checked against the expected channel list. |
| **`99:59` means "no estimate".** | The trip computer's H:M fields use it as a null. Converted to seconds, with the sentinel becoming null rather than 359 940. |
| **Seven recordings are missing.** | Flight numbers run 498–807 with 303 present: 602, 644, 722, 758, 765, 787 and 802 were never downloaded. |
| **Recordings are stamped to the second.** | The unit logs at 0.3 s but writes a whole-second clock. Samples are spread evenly within each second to give a monotonic time axis. |

## Limits

`app/params.py` is the single place limits live. Each carries a `verified`
flag:

* **`verified=True`** — published figures for the TSIO-360-FB: CHT 460 °F,
  TIT 1650 °F, oil 240 °F / 10 psi, 2575 RPM, 41.0 inHg.
* **`verified=False`** — CHT and EGT spread, volts, amps and fuel flow have no
  published red line. Those bounds are set from **N38701's own cruise
  distribution**, so they flag departures from how this engine normally runs.
  They are listed on the Data quality page. **Confirm anything you intend to
  act on against the POH.**

Each limit also has a **`gate`** — the engine regime it applies in. 25 psi of
oil pressure at idle is normal and the same reading in cruise is not; without
a regime the oil-pressure and volts checks alone produced about 1 600
meaningless findings.

## Airworthiness directives

The **ADs** page searches the FAA's Dynamic Regulatory System by model, stores a
copy of every AD in `ad_documents/`, and works out what is due from the tach in
the engine-monitor headers. **Check FAA for updates** on that page, or:

```bash
uv run python -m app.ads sync      # refresh from the FAA
uv run python -m app.ads pending   # ADs nobody has read yet
uv run python -m app.ads status    # what needs attention
uv run python -m app.ads restore n38701_ads_backup.json   # into an empty tracker
```

**Printable list** on the ADs page gives every AD with its latest compliance, next
due and logbook page, laid out for letter paper, landscape.

It is a tracking aid, not an airworthiness record. Summaries in
`app/ad_reviews.json` were read by Claude from the FAA text, each with a quote
to check it against, and stay "not confirmed" until someone signs them off.
An AD with no compliance record never shows as OK.

To check new logbook scans against the tracker, put the PDFs in `.logs/` and ask Claude
Code for `/logbook-check`. It reads only pages it has not seen before.

Compliance records live in `n38701_ads.db`, separate from the analysis database
so that `--build` cannot delete them. Every change also rewrites
`n38701_ads_backup.json`; keep a copy of that file somewhere safe.

## Layout

```
app/
  params.py     channel catalogue, limits, gates, plausible ranges
  etl.py        CSV -> typed, indexed SQLite
  analysis.py   per-flight summaries; limit, sensor and record-keeping findings
  api.py        FastAPI endpoints + server-side decimation
  ads.py        AD tracker: storage, FAA sync, due dates
  ads_faa.py    client for the FAA site, text extraction
  ads_api.py    AD tracker endpoints (the only ones that write)
  ad_reviews.json  what each AD requires, as read from the FAA text
  static/       the dashboard (Plotly.js, no build step)
cli.py          original loader plus --build / --serve
services/       original loader, unchanged, still writes n38701.db
tests/          uv run python -m unittest discover -s tests
```

`n38701.db` (the original) is left untouched; the new pipeline writes
`n38701_analysis.db`.

## Tests

```bash
uv run python -m unittest discover -s tests -p 'test_pipeline.py' -v
uv run python -m unittest tests.test_ads -v
```

58 tests over header parsing, malformed-row handling, sentinel conversion,
sub-second timing, decimation, descriptive statistics, correlation, fleet
pooling and the finding rules — each against a small
synthetic export, so they run in about a second.
