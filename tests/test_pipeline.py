"""Tests for the ingest / analysis pipeline.

Each test builds a small synthetic CGR-30P export, so they run in well under a
second and do not need the 600 MB database.

    uv run python -m unittest discover -s tests -v
"""
import os
import sqlite3
import sys
import tempfile
import unittest

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import analysis, etl                                    # noqa: E402
from app.analysis import channel_stats                            # noqa: E402
from app.api import (describe, envelope, pearson, pool, regime_mask,  # noqa: E402
                     spearman)
from app.params import COLUMNS, PARAMS                           # noqa: E402

HEADER = ",".join(p["csv"] for p in PARAMS)
COL = {k: i for i, k in enumerate(COLUMNS)}


def preamble(flight=500, blank_line=False, local="2024/05/01 09:00:00"):
    lines = [
        "Electronics International Inc",
        "CGR-30P Flight Data Recording",
        "Aircraft ID....: N38701",
        "Unit ID........: 10001246",
        "EDC Models.....: P-4-6-F,,",
        "SW Version.....: 1.2",
        "Tracking Number: 450",
        f"Local Time: {local} ",
        f"Zulu Time.: 2024/05/01 16:00:00 ",
        f"Flight Number: {flight}",
        "Engine Hours.: 100.00 hrs",
        "Tach Time....: 1400.00 hrs",
        "Data Logging Interval: 0.3 sec",
    ]
    if blank_line:                       # 23 of the real exports look like this
        lines.insert(3, "")
    return lines


def row(clock, **vals):
    """One data row; anything not named gets a benign default."""
    f = ["0"] * len(COLUMNS)
    f[COL["wall_time"]] = clock
    f[COL["fuel_quanty"]] = "TOTAL   : 49.34"
    for k in ("flight_time", "time_to_empty", "time_to_dest", "time_at_dest"):
        f[COL[k]] = "99:59"
    for k, v in vals.items():
        f[COL[k]] = str(v)
    return ",".join(f)


def write_csv(path, rows, **kw):
    lines = preamble(**kw) + ["", HEADER] + rows
    open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    return path


class TestHeaderParsing(unittest.TestCase):
    def test_header_found_at_either_line(self):
        """The real exports put the channel header on line 15 or 16."""
        with tempfile.TemporaryDirectory() as d:
            for blank, expected in ((False, 14), (True, 15)):
                p = write_csv(os.path.join(d, f"Flt0500_2024F{blank}.csv"),
                              [row("09:00:00")], blank_line=blank)
                h = etl.parse_header(etl._read_text(p))
                self.assertEqual(h.header_line, expected)
                self.assertEqual(h.get("Flight Number"), "500")
                self.assertEqual(h.get("Engine Hours"), "100.00 hrs")

    def test_local_time_keeps_its_colons(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_csv(os.path.join(d, "Flt0500_20240501F.csv"), [row("09:00:00")])
            h = etl.parse_header(etl._read_text(p))
            self.assertEqual(h.get("Local Time"), "2024/05/01 09:00:00")

    def test_missing_header_is_an_error_not_a_guess(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "broken.csv")
            open(p, "w").write("Electronics International Inc\nnothing useful\n")
            with self.assertRaises(ValueError):
                etl.parse_header(etl._read_text(p))

    def test_flight_status_from_filename_suffix(self):
        self.assertEqual(etl.flight_status_from_name("Flt0500_20240501F.csv"), "flight")
        self.assertEqual(etl.flight_status_from_name("Flt0500_20240501E.csv"), "engine_on_only")
        self.assertEqual(etl.flight_status_from_name("Flt0500_20240501P.csv"), "power_on_only")
        self.assertEqual(etl.flight_status_from_name("nope.csv"), "unknown")
        self.assertEqual(etl.flight_status_from_name("archive.csv"), "unknown")
        self.assertEqual(etl.flight_status_from_name("Flt0500_20240501.csv"), "unknown")


class TestRowIntegrity(unittest.TestCase):
    def test_trailing_longitude_omitted_is_accepted(self):
        """83% of real rows stop after Latitude; that is not corruption."""
        with tempfile.TemporaryDirectory() as d:
            short = row("09:00:00", rpm=2400).rsplit(",", 1)[0]
            p = write_csv(os.path.join(d, "Flt0500_20240501F.csv"),
                          [short, row("09:00:01", rpm=2401)])
            flight, samples, _, issues = etl.load_csv(p)
            self.assertEqual(len(samples), 2)
            self.assertEqual(flight["dropped_rows"], 0)
            self.assertEqual(issues, [])
            self.assertEqual(list(samples["rpm"]), [2400.0, 2401.0])

    def test_interior_field_drop_discards_the_row(self):
        """A row missing fields mid-line would shift every later channel, so it
        must be dropped rather than padded."""
        with tempfile.TemporaryDirectory() as d:
            good = row("09:00:00", rpm=2400, turbo_inlet_t=1450)
            bad = ",".join(good.split(",")[:63])          # three fields short
            p = write_csv(os.path.join(d, "Flt0500_20240501F.csv"), [good, bad])
            flight, samples, _, issues = etl.load_csv(p)
            self.assertEqual(len(samples), 1)
            self.assertEqual(flight["dropped_rows"], 1)
            self.assertEqual(issues[0][0], "malformed_rows")
            self.assertEqual(samples["turbo_inlet_t"].iloc[0], 1450.0)

    def test_all_rows_malformed_raises(self):
        with tempfile.TemporaryDirectory() as d:
            p = write_csv(os.path.join(d, "Flt0500_20240501F.csv"), ["09:00:00,1,2"])
            with self.assertRaises(ValueError):
                etl.load_csv(p)


class TestValueConversion(unittest.TestCase):
    def _load(self, rows):
        with tempfile.TemporaryDirectory() as d:
            p = write_csv(os.path.join(d, "Flt0500_20240501F.csv"), rows)
            return etl.load_csv(p)

    def test_fault_codes_leave_the_numeric_column(self):
        _, samples, faults, _ = self._load([
            row("09:00:00", cht1=380), row("09:00:01", cht1="A2D"),
            row("09:00:02", cht1=381)])
        self.assertTrue(np.isnan(samples["cht1"].iloc[1]))
        self.assertEqual(list(faults[faults.param == "cht1"]["code"]), ["A2D"])

    def test_all_known_sentinels_are_recognised(self):
        _, _, faults, _ = self._load([
            row("09:00:00", cht1="A2D", cht2="OVR", cht3="REF", cht4="OPN")])
        self.assertEqual(set(faults["code"]), {"A2D", "OVR", "REF", "OPN"})

    def test_impossible_reading_is_nulled_and_recorded(self):
        """The real data contains an 8722 F CHT and a 26018 F TIT."""
        _, samples, faults, _ = self._load([
            row("09:00:00", cht2=380), row("09:00:01", cht2=8722)])
        self.assertTrue(np.isnan(samples["cht2"].iloc[1]))
        self.assertIn("CORRUPT", set(faults[faults.param == "cht2"]["code"]))

    def test_hm_durations_become_seconds(self):
        _, samples, _, _ = self._load([row("09:00:00", flight_time="2:35")])
        self.assertEqual(samples["flight_time"].iloc[0], 2 * 3600 + 35 * 60)

    def test_9959_means_no_estimate_not_a_probe_fault(self):
        _, samples, faults, _ = self._load([row("09:00:00")])   # defaults are 99:59
        self.assertTrue(np.isnan(samples["flight_time"].iloc[0]))
        self.assertEqual(len(faults[faults.param == "flight_time"]), 0)

    def test_blank_and_punctuation_fills_are_not_faults(self):
        _, _, faults, _ = self._load([row("09:00:00", oil_temp="", fuel_flow="----")])
        self.assertEqual(len(faults), 0)

    def test_tank_quantity_label_is_stripped(self):
        _, samples, _, _ = self._load([row("09:00:00")])
        self.assertAlmostEqual(samples["fuel_quanty"].iloc[0], 49.34)

    def test_subsecond_times_are_reconstructed(self):
        """The recorder logs at 0.3 s but stamps whole seconds."""
        _, samples, _, _ = self._load([
            row("09:00:00"), row("09:00:01"), row("09:00:01"), row("09:00:01"),
            row("09:00:02")])
        t = samples["t"].to_numpy()
        self.assertTrue(np.all(np.diff(t) > 0), f"time not monotonic: {t}")
        self.assertAlmostEqual(t[1], 1.0)
        self.assertAlmostEqual(t[2], 1 + 1 / 3, places=5)
        self.assertAlmostEqual(t[4], 2.0)

    def test_recording_across_midnight_does_not_go_backwards(self):
        _, samples, _, _ = self._load([
            row("23:59:58"), row("23:59:59"), row("00:00:00"), row("00:00:01")])
        t = samples["t"].to_numpy()
        self.assertTrue(np.all(np.diff(t) > 0), f"time wrapped: {t}")
        self.assertAlmostEqual(t[-1], 3.0)


class TestDecimation(unittest.TestCase):
    def test_extremes_survive(self):
        n = 40000
        y = np.sin(np.linspace(0, 80, n))
        y[12345] = 999.0               # a one-sample spike, the thing that matters
        y[33333] = -999.0
        df = pd.DataFrame({"y": y})
        idx = envelope(df, ["y"], 2000)["y"]
        self.assertLessEqual(len(idx), 2100)
        self.assertEqual(y[idx].max(), 999.0)
        self.assertEqual(y[idx].min(), -999.0)

    def test_small_series_returned_whole(self):
        df = pd.DataFrame({"y": np.arange(50.0)})
        self.assertEqual(len(envelope(df, ["y"], 2000)["y"]), 50)

    def test_endpoints_are_kept(self):
        df = pd.DataFrame({"y": np.random.default_rng(0).normal(size=20000)})
        idx = envelope(df, ["y"], 500)["y"]
        self.assertEqual(idx[0], 0)
        self.assertEqual(idx[-1], 19999)

    def test_nan_only_channel_does_not_crash(self):
        df = pd.DataFrame({"y": np.full(20000, np.nan)})
        idx = envelope(df, ["y"], 500)["y"]
        self.assertEqual(list(idx), [0, 19999])


class TestStatistics(unittest.TestCase):
    def test_describe_matches_known_values(self):
        v = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        d = describe(v, np.ones(5), None)
        self.assertEqual(d["n"], 5)
        self.assertEqual((d["min"], d["max"], d["median"], d["mean"]), (1.0, 5.0, 3.0, 3.0))
        self.assertAlmostEqual(d["std"], float(np.std(v, ddof=1)))
        self.assertEqual((d["q1"], d["q3"]), (2.0, 4.0))
        self.assertEqual(d["range"], 4.0)
        self.assertEqual((d["first"], d["last"]), (1.0, 5.0))

    def test_missing_samples_are_excluded_not_zeroed(self):
        d = describe(np.array([10.0, np.nan, 20.0]), np.ones(3), None)
        self.assertEqual(d["n"], 2)
        self.assertEqual(d["missing"], 1)
        self.assertEqual(d["mean"], 15.0)

    def test_all_missing_channel(self):
        d = describe(np.full(5, np.nan), np.ones(5), None)
        self.assertEqual((d["n"], d["missing"]), (0, 5))
        self.assertNotIn("mean", d)

    def test_seconds_outside_limits_are_measured_not_counted(self):
        """A one-sample touch of a red line is not four minutes on it."""
        v = np.array([300.0, 470.0, 470.0, 300.0])
        dt = np.array([0.3, 0.3, 0.3, 0.3])
        d = describe(v, dt, {"amber": 420, "red": 460})
        self.assertAlmostEqual(d["secs_red"], 0.6)
        self.assertAlmostEqual(d["secs_amber"], 0.6)
        self.assertEqual(d["threshold_red"], 460.0)

    def test_low_side_limits_use_the_other_direction(self):
        d = describe(np.array([42.0, 8.0, 42.0]), np.ones(3), {"lo_red": 10})
        self.assertAlmostEqual(d["secs_lo_red"], 1.0)

    def test_regime_mask_gates_on_rpm(self):
        rpm = np.array([0.0, 700.0, 1500.0, 2400.0])
        self.assertEqual(list(regime_mask(rpm, "all")), [True, True, True, True])
        self.assertEqual(list(regime_mask(rpm, "running")), [False, True, True, True])
        self.assertEqual(list(regime_mask(rpm, "cruise")), [False, False, True, True])
        self.assertEqual(list(regime_mask(rpm, "power")), [False, False, False, True])

    def test_regime_mask_treats_missing_rpm_as_stopped(self):
        self.assertEqual(list(regime_mask(np.array([np.nan, 2400.0]), "running")), [False, True])

    def test_pearson_on_a_straight_line(self):
        x = np.arange(100.0)
        self.assertAlmostEqual(pearson(x, 3 * x + 7), 1.0)
        self.assertAlmostEqual(pearson(x, -2 * x), -1.0)

    def test_pearson_is_undefined_for_a_constant_channel(self):
        self.assertIsNone(pearson(np.arange(10.0), np.full(10, 5.0)))
        self.assertIsNone(pearson(np.array([1.0]), np.array([1.0])))

    def test_spearman_catches_a_monotonic_curve_that_pearson_misses(self):
        x = np.arange(1.0, 50.0)
        y = x ** 3
        self.assertAlmostEqual(spearman(x, y), 1.0)
        self.assertLess(pearson(x, y), 0.95)

    def test_uncorrelated_channels_score_near_zero(self):
        rng = np.random.default_rng(7)
        a, b = rng.normal(size=5000), rng.normal(size=5000)
        self.assertLess(abs(pearson(a, b)), 0.05)


class TestFindings(unittest.TestCase):
    def _frame(self, n=4000, **channels):
        df = pd.DataFrame({"t": np.arange(n) * 0.3, "seq": np.arange(n)})
        for p in PARAMS:
            if p["kind"] in ("num", "hm", "tank"):
                df[p["key"]] = np.nan
        df["rpm"] = 2400.0
        for k, v in channels.items():
            df[k] = v
        return df

    def _events(self, df):
        empty = pd.DataFrame(columns=["flight_number", "param", "code",
                                      "t_start", "t_end", "n_samples"])
        _, ev = analysis.analyse_flight(500, df, empty)
        return ev

    def test_cht_over_redline_is_a_warning(self):
        cht = np.full(4000, 300.0)
        cht[1000:1200] = 470.0
        ev = self._events(self._frame(cht_h=cht))
        hits = [e for e in ev if e["param"] == "cht_h" and e["severity"] == "warning"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["value"], 470.0)

    def test_low_oil_pressure_at_idle_is_not_a_finding(self):
        """25 psi at 700 RPM is normal; the same reading in cruise is not."""
        idle = self._frame(rpm=700.0, oil_press=25.0)
        self.assertEqual([e for e in self._events(idle) if e["param"] == "oil_press"], [])

        cruise = self._frame(rpm=2400.0, oil_press=25.0)
        self.assertTrue([e for e in self._events(cruise) if e["param"] == "oil_press"])

    def test_low_volts_before_the_alternator_comes_online_is_not_a_finding(self):
        taxi = self._frame(rpm=900.0, volts=12.2)
        self.assertEqual([e for e in self._events(taxi) if e["param"] == "volts"], [])

    def test_alternator_offline_in_flight_is_a_warning(self):
        ev = self._events(self._frame(rpm=2400.0, volts=12.3))
        self.assertTrue(any(e["kind"] == "alternator_offline" and e["severity"] == "warning"
                            for e in ev))

    def test_momentary_blip_is_ignored(self):
        cht = np.full(4000, 300.0)
        cht[1000:1003] = 470.0                       # under a second
        self.assertEqual([e for e in self._events(self._frame(cht_h=cht))
                          if e["param"] == "cht_h"], [])

    def test_red_and_amber_on_one_excursion_report_once(self):
        """460 F also crosses the 420 F caution band; that is one event."""
        cht = np.full(4000, 300.0)
        cht[1000:1400] = 470.0
        hits = [e for e in self._events(self._frame(cht_h=cht))
                if e["param"] == "cht_h" and e["kind"].startswith("above_")]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "warning")
        self.assertEqual(hits[0]["kind"], "above_red")

    def test_rapid_cooldown_is_flagged_separately(self):
        cht = np.full(4000, 450.0)
        cht[2000:] = 280.0                           # 170 F step down
        hits = [e for e in self._events(self._frame(cht_h=cht))
                if e["kind"] == "shock_cooling"]
        self.assertEqual(len(hits), 1)

    def test_stuck_probe_is_detected(self):
        df = self._frame()
        rng = np.random.default_rng(1)
        for i in range(1, 7):
            df[f"cht{i}"] = 300 + rng.normal(0, 40, len(df))
        df["cht4"] = 301.0                           # never moves
        ev = self._events(df)
        stuck = [e for e in ev if e["kind"] == "stuck_probe"]
        self.assertEqual([e["param"] for e in stuck], ["cht4"])

    def test_logging_gap_is_reported(self):
        df = self._frame(n=2000)
        df.loc[1000:, "t"] = df.loc[1000:, "t"] + 60      # a minute with no samples
        self.assertTrue(any(e["kind"] == "logging_gap" for e in self._events(df)))

    def test_clean_flight_produces_nothing(self):
        df = self._frame(rpm=2400.0, cht_h=350.0, oil_press=42.0, volts=14.3,
                         oil_temp=180.0, turbo_inlet_t=1450.0)
        self.assertEqual(self._events(df), [])

    def test_summary_reports_peaks_only_while_running(self):
        df = self._frame(n=2000)
        df["cht_h"] = 350.0
        df.loc[:99, "rpm"] = 0.0
        df.loc[:99, "cht_h"] = 900.0                 # heat-soak after shutdown
        summary, _ = analysis.analyse_flight(500, df, pd.DataFrame(
            columns=["flight_number", "param", "code", "t_start", "t_end", "n_samples"]))
        self.assertEqual(summary["max_cht_h"], 350.0)
        self.assertAlmostEqual(summary["engine_run_s"], (2000 - 100) * 0.3, places=1)


class TestChannelStatistics(unittest.TestCase):
    """The per-recording statistics the fleet views aggregate."""

    def _frame(self, n=3000, **channels):
        df = pd.DataFrame({"t": np.arange(n) * 0.3, "seq": np.arange(n)})
        for p in PARAMS:
            if p["kind"] in ("num", "hm", "tank"):
                df[p["key"]] = np.nan
        df["rpm"] = 2400.0
        for k, v in channels.items():
            df[k] = v
        return df

    def _row(self, rows, param, regime):
        return next(r for r in rows if r["param"] == param and r["regime"] == regime)

    def test_one_row_per_regime_the_engine_reached(self):
        rows = channel_stats(500, self._frame(rpm=800.0, cht_h=300.0))
        regimes = {r["regime"] for r in rows if r["param"] == "cht_h"}
        self.assertEqual(regimes, {"all", "running"})   # never above 1200 RPM

    def test_statistics_match_numpy(self):
        rng = np.random.default_rng(3)
        v = rng.normal(350, 20, 3000)
        r = self._row(channel_stats(500, self._frame(cht_h=v)), "cht_h", "power")
        self.assertEqual(r["n"], 3000)
        self.assertAlmostEqual(r["min"], v.min())
        self.assertAlmostEqual(r["max"], v.max())
        self.assertAlmostEqual(r["median"], float(np.median(v)))
        self.assertAlmostEqual(r["sum"], float(v.sum()), places=6)
        self.assertAlmostEqual(r["p05"], float(np.quantile(v, 0.05)))

    def test_regime_narrows_the_window(self):
        rpm = np.concatenate([np.full(1500, 800.0), np.full(1500, 2400.0)])
        rows = channel_stats(500, self._frame(rpm=rpm, oil_press=np.concatenate(
            [np.full(1500, 20.0), np.full(1500, 45.0)])))
        self.assertEqual(self._row(rows, "oil_press", "all")["n"], 3000)
        self.assertEqual(self._row(rows, "oil_press", "power")["n"], 1500)
        self.assertEqual(self._row(rows, "oil_press", "power")["min"], 45.0)

    def test_seconds_outside_limits_are_recorded(self):
        cht = np.full(3000, 300.0)
        cht[:1000] = 470.0
        r = self._row(channel_stats(500, self._frame(cht_h=cht)), "cht_h", "power")
        # 1000 samples span 999 intervals: the first sample has no gap before it.
        self.assertAlmostEqual(r["secs_red"], 999 * 0.3, places=6)
        self.assertIsNone(r["secs_lo_red"])          # CHT has no lower bound

    def test_channel_with_no_readings_is_skipped(self):
        rows = channel_stats(500, self._frame(cht_h=300.0))
        self.assertFalse(any(r["param"] == "fuel_pressure" for r in rows))


class TestFleetPooling(unittest.TestCase):
    """Pooling per-recording rows must match computing from raw samples."""

    def _rows(self, series):
        """One channel_stats-shaped row per synthetic recording."""
        out = []
        for i, v in enumerate(series):
            out.append(dict(flight_number=500 + i, n=len(v), sum=float(v.sum()),
                            sumsq=float((v ** 2).sum()), min=float(v.min()),
                            max=float(v.max()), median=float(np.median(v)),
                            p95=float(np.quantile(v, 0.95)), secs=float(len(v) * 0.3),
                            secs_red=0.0, secs_amber=None,
                            secs_lo_red=None, secs_lo_amber=None))
        return pd.DataFrame(out)

    def test_pooled_mean_and_sd_are_exact(self):
        rng = np.random.default_rng(11)
        series = [rng.normal(350, 20, n) for n in (5000, 1200, 30000)]
        d = pool(self._rows(series))
        allv = np.concatenate(series)
        self.assertEqual(d["n"], allv.size)
        self.assertAlmostEqual(d["mean"], float(allv.mean()), places=9)
        self.assertAlmostEqual(d["std"], float(allv.std(ddof=1)), places=6)
        self.assertAlmostEqual(d["min"], float(allv.min()))
        self.assertAlmostEqual(d["max"], float(allv.max()))

    def test_long_recordings_do_not_dominate_the_per_flight_figures(self):
        """The reason percentiles are reported across recordings: one very long
        recording would otherwise carry the pooled median on its own."""
        short = [np.full(100, 300.0) for _ in range(9)]
        long_hot = [np.full(100000, 400.0)]
        d = pool(self._rows(short + long_hot))
        self.assertAlmostEqual(d["flight_median"]["median"], 300.0)
        self.assertGreater(d["mean"], 395.0)      # pooled mean is dragged to the long one

    def test_per_flight_spread_is_reported(self):
        series = [np.full(1000, v) for v in (300.0, 320.0, 340.0, 360.0, 380.0)]
        d = pool(self._rows(series))
        self.assertEqual(d["flight_median"]["min"], 300.0)
        self.assertEqual(d["flight_median"]["max"], 380.0)
        self.assertEqual(d["flight_median"]["median"], 340.0)
        self.assertEqual(d["n_flights"], 5)

    def test_time_outside_limits_sums_across_recordings(self):
        rows = self._rows([np.full(100, 470.0) for _ in range(3)])
        rows["secs_red"] = [10.0, 0.0, 5.0]
        d = pool(rows)
        self.assertEqual(d["secs_red"], 15.0)
        self.assertEqual(d["flights_red"], 2)

    def test_empty_input(self):
        self.assertEqual(pool(pd.DataFrame({"n": [], "sum": [], "sumsq": [], "min": [],
                                            "max": [], "median": [], "p95": [],
                                            "secs": [], "flight_number": []}))["n"], 0)


class TestFleetFindings(unittest.TestCase):
    def _flights(self, numbers, hobbs=None, starts=None):
        n = len(numbers)
        return pd.DataFrame({
            "flight_number": numbers,
            "hobbs_start": hobbs if hobbs is not None else np.arange(n, dtype=float),
            "tach_start": np.arange(n, dtype=float) + 1000,
            "local_start": starts or pd.date_range("2024-01-01", periods=n, freq="7D")
                                       .strftime("%Y-%m-%d %H:%M:%S").tolist(),
        })

    def _summary(self, numbers, run_s=3600.0):
        return pd.DataFrame({"flight_number": numbers,
                             "engine_run_s": [run_s] * len(numbers)})

    def test_gap_in_flight_numbers_is_reported(self):
        f = self._flights([500, 501, 504, 505])
        out = analysis.analyse_fleet(f, self._summary(f.flight_number))
        missing = [e for e in out if e["kind"] == "missing_flight"]
        self.assertEqual([e["ref"] for e in missing], ["502-503"])

    def test_contiguous_numbers_report_nothing_missing(self):
        f = self._flights([500, 501, 502])
        out = analysis.analyse_fleet(f, self._summary(f.flight_number))
        self.assertEqual([e for e in out if e["kind"] == "missing_flight"], [])

    def test_hobbs_going_backwards_is_a_warning(self):
        f = self._flights([500, 501, 502], hobbs=[100.0, 99.0, 101.0])
        out = analysis.analyse_fleet(f, self._summary(f.flight_number))
        regress = [e for e in out if e["kind"] == "hobbs_start_regression"]
        self.assertEqual(len(regress), 1)
        self.assertEqual(regress[0]["severity"], "warning")

    def test_hobbs_step_larger_than_wall_clock_is_impossible(self):
        f = self._flights([500, 501], hobbs=[100.0, 140.0],
                          starts=["2024-01-01 09:00:00", "2024-01-01 12:00:00"])
        out = analysis.analyse_fleet(f, self._summary(f.flight_number))
        self.assertTrue(any(e["kind"] == "hobbs_start_impossible_step" for e in out))

    def test_engine_time_not_covered_by_the_recording(self):
        f = self._flights([500, 501], hobbs=[100.0, 103.0])
        out = analysis.analyse_fleet(f, self._summary(f.flight_number, run_s=3600.0))
        self.assertTrue(any(e["kind"] == "unlogged_engine_time" for e in out))


class TestEndToEnd(unittest.TestCase):
    def test_build_produces_a_queryable_database(self):
        with tempfile.TemporaryDirectory() as d:
            csvs = os.path.join(d, "csv")
            os.makedirs(csvs)
            for i, fn in enumerate((500, 501, 503)):
                write_csv(os.path.join(csvs, f"Flt0{fn}_2024050{i+1}F.csv"),
                          [row("09:00:00", rpm=2400, cht_h=350, oil_press=42, volts=14.3),
                           row("09:00:01", rpm=2400, cht_h=470, oil_press=42, volts=14.3),
                           row("09:00:02", rpm=2400, cht_h=470, oil_press=42, volts=14.3),
                           row("09:00:06", rpm=2400, cht_h=470, oil_press=42, volts=14.3)],
                          flight=fn, local=f"2024/05/0{i+1} 09:00:00")
            db = os.path.join(d, "t.db")
            self.assertEqual(etl.build(csvs, db), 3)
            analysis.build(db)

            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute("SELECT count(*) FROM flights").fetchone()[0], 3)
            self.assertEqual(conn.execute("SELECT count(*) FROM flight_summary").fetchone()[0], 3)
            self.assertTrue(conn.execute(
                "SELECT count(*) FROM flight_events WHERE param='cht_h'").fetchone()[0])
            self.assertEqual(conn.execute(
                "SELECT ref FROM fleet_events WHERE kind='missing_flight'").fetchone()[0], "502")
            self.assertTrue(conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='index' "
                "AND name='ix_samples_flight'").fetchone()[0])
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
