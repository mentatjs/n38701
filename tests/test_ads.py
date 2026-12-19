"""AD tracker tests.  No network and no real tracker database.

    uv run python -m unittest tests.test_ads
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import ads, ads_faa, logbook_pages                      # noqa: E402

TODAY = date(2026, 12, 19)


def rec(d, tach=None, part_hours=None, terminates=0, id=1):
    return dict(id=id, date=d, tach=tach, part_hours=part_hours, terminates=terminates)


def due(task, records, applies="applies", tach=1672.8, **kw):
    return ads.evaluate(task, applies, records, today=TODAY, tach=tach,
                        total=kw.pop("total", 7817.5), alert_hours=25, alert_days=60, **kw)


class TestDueDates(unittest.TestCase):
    both = dict(key="main", type="recurring", hours=100, months=12)

    def test_whichever_comes_first(self):
        self.assertEqual(due(self.both, [rec("2026-11-01", 1500)])["status"], "overdue")
        self.assertEqual(due(self.both, [rec("2025-11-01", 1670)])["status"], "overdue")
        r = due(self.both, [rec("2026-11-01", 1670)])
        self.assertEqual((r["status"], r["due_tach"], r["due_date"]), ("ok", 1770, "2027-11-01"))

    def test_alert_thresholds(self):
        self.assertEqual(due(self.both, [rec("2026-11-01", 1597)])["status"], "due_soon")
        self.assertEqual(due(self.both, [rec("2026-01-15", 1670)])["status"], "due_soon")

    def test_due_today_is_not_overdue_and_yesterday_is(self):
        t = dict(key="main", type="recurring", months=12)
        self.assertEqual(due(t, [rec("2025-12-19")])["status"], "due_soon")
        self.assertEqual(due(t, [rec("2025-12-18")])["status"], "overdue")

    def test_missing_information_never_looks_compliant(self):
        good = {"ok", "complied", "event", "terminated"}
        for task in ({"key": "a", "type": "one_time"}, self.both, {"key": "a", "type": "event"},
                     {"key": "a", "type": "spar"}):
            for applies in ("applies", "check"):
                self.assertNotIn(due(task, [], applies)["status"], good)
        self.assertEqual(due(self.both, [rec("2026-11-01")])["status"], "no_record")
        self.assertEqual(due(self.both, [rec("2026-11-01", 1670)], tach=None)["status"], "no_record")

    def test_part_hours_shorten_a_life_limit(self):
        t = dict(key="replace", type="recurring", hours=500)
        self.assertEqual(due(t, [rec("2026-01-01", 1600, part_hours=200)])["due_tach"], 1900)

    def test_latest_record_counts_whatever_the_entry_order(self):
        r = due(self.both, [rec("2026-11-01", 1670, id=1), rec("2020-01-01", 1000, id=2)])
        self.assertEqual(r["status"], "ok")

    def test_terminating_action_and_not_applicable(self):
        self.assertEqual(due(self.both, [rec("2001-01-01", terminates=1)])["status"], "terminated")
        self.assertEqual(due(self.both, [], "not_applicable")["status"], "not_applicable")

    def test_month_arithmetic_clamps(self):
        self.assertEqual(ads.add_months(date(2024, 2, 29), 12), date(2025, 2, 28))
        self.assertEqual(ads.add_months(date(2025, 12, 31), 2), date(2026, 2, 28))

    def test_spar_formula_matches_the_examples_in_the_ad(self):
        self.assertLess(ads.factored_spar_hours(12100, 0), 5000)
        self.assertAlmostEqual(ads.factored_spar_hours(10600, 55), 5800)
        spar = dict(key="e", type="spar")
        self.assertEqual(due(spar, [], spar_n=0)["status"], "ok")
        self.assertEqual(due(spar, [], spar_n=60)["status"], "overdue")


def hit(n, uid="u1", make="Piper Aircraft Inc., Continental Motors, Hartzell Propeller, Inc."):
    return dict(ad_number=n, doc_id="id-" + n, doc_unique_id=uid, heading="H " + n, subject="S",
                effective_date="2020-01-01", faa_status="Current", make=make, models="",
                product_type="", superseded_by="", faa_url="https://drs.faa.gov/x")


class FakeFAA:
    def __init__(self, **by_model):
        self.by_model, self.body, self.downloads = by_model, b"<html>one</html>", 0

    def search(self, model=None, ad_number=None):
        r = self.by_model.get(model or ad_number, [])
        if isinstance(r, Exception):
            raise r
        return r

    def download(self, doc_id):
        self.downloads += 1
        return "html", self.body


class Tracker(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.analysis = os.path.join(self.tmp.name, "analysis.db")
        conn = sqlite3.connect(self.analysis)
        conn.execute("""CREATE TABLE flights (flight_number INTEGER, local_start TEXT,
                        tach_start REAL, hobbs_start REAL, duration_s REAL)""")
        conn.executemany("INSERT INTO flights VALUES (?,?,?,?,?)", [
            (1, "2026-03-01 10:00:00", 1600, 100, 3600), (2, "2026-03-10 10:00:00", 1633.7, 145, 3600),
            (3, "2026-10-19 13:00:00", 1675, 200, 7200)])
        conn.commit()
        conn.close()
        env = mock.patch.dict(os.environ, N38701_ADS_DB=os.path.join(self.tmp.name, "ads.db"),
                              N38701_ADS_DOCS=os.path.join(self.tmp.name, "docs"),
                              N38701_DB=self.analysis)
        env.start()
        self.addCleanup(env.stop)
        self.models = {"PA-28R-201T": [hit("2013-02-13"), hit("2099-01-01")],
                       "TSIO-360-FB": [hit("2023-09-09")], "PHC-C3Y": [hit("2007-26-09")]}

    def item(self, n):
        return next(i for i in ads.snapshot(self.analysis, TODAY)["items"] if i["ad_number"] == n)

    def log(self, n="2013-02-13", **kw):
        return ads.add_compliance(self.analysis, ad_number=n, task="main",
                                  date_=kw.pop("date_", date(2026, 3, 11)), **kw)


class TestSync(Tracker):
    def test_records_survive_a_resync_and_documents_are_not_refetched(self):
        faa = FakeFAA(**self.models)
        self.assertEqual(len(ads.sync(faa)["new"]), 4)
        self.log(method="SB 1245A", logbook_ref="p. 12")
        ads.sync(faa)
        self.assertEqual(faa.downloads, 4)
        self.assertEqual(self.item("2013-02-13")["tasks"][0]["last"]["logbook_ref"], "p. 12")

    def test_failed_or_empty_search_warns_and_drops_nothing(self):
        ads.sync(FakeFAA(**self.models))
        for bad in (ads_faa.FAAError("down"), []):
            r = ads.sync(FakeFAA(**{**self.models, "PA-28R-201T": bad}))
            self.assertEqual(r["dropped"], [])
            self.assertEqual(len(r["warnings"]), 1)
            self.assertFalse(self.item("2013-02-13")["superseded"])

    def test_dropped_ad_stays_visible_only_if_it_has_records(self):
        self.models["PA-28R-201T"].append(hit("2010-15-10"))
        ads.sync(FakeFAA(**self.models))
        self.log()
        r = ads.sync(FakeFAA(**{**self.models, "PA-28R-201T": [hit("2099-01-01")]}))
        self.assertEqual(r["dropped"], ["2010-15-10", "2013-02-13"])
        self.assertTrue(self.item("2013-02-13")["superseded"])
        self.assertNotIn("2010-15-10", [i["ad_number"] for i in ads.snapshot(self.analysis)["items"]])

    def test_new_and_changed_ads_are_flagged_unread(self):
        ads.sync(FakeFAA(**self.models))
        self.assertEqual(self.item("2099-01-01")["status"], "unread")
        self.log(n="2099-01-01")
        self.assertEqual(self.item("2099-01-01")["status"], "unread")
        # The fake document does not match the one that was read.
        self.assertIn("changed", self.item("2013-02-13")["tasks"][0]["message"])

    def test_make_mismatch_is_reported(self):
        self.models["PHC-C3Y"] = [hit("2007-26-09", make="Somebody Else")]
        self.assertIn("propeller", ads.sync(FakeFAA(**self.models))["warnings"][0])

    def test_client_reads_every_page_and_refuses_a_partial_list(self):
        def raw(i):
            return dict(id=str(i), docUniqueId=str(i), subText=[], description=[],
                        headerLink=dict(metadataValue=f"AD {i}"))

        def serve(total):
            def _open(_self, request):
                if isinstance(request, str):
                    return b""
                page = json.loads(request.data)["page"]
                batch = [raw(i) for i in range(30)][page * 25:(page + 1) * 25]
                return json.dumps(dict(documentListTotalCount=total, documentList=batch)).encode()
            return mock.patch.object(ads_faa.Client, "_open", _open)
        with serve(30):
            self.assertEqual(len(ads_faa.Client().search(model="X")), 30)
        with serve(31), self.assertRaises(ads_faa.FAAError):
            ads_faa.Client().search(model="X")


class TestHoursAndRecords(Tracker):
    def setUp(self):
        super().setUp()
        ads.sync(FakeFAA(**self.models))

    def last(self):
        return self.item("2013-02-13")["tasks"][0]["last"]

    def test_tach_is_filled_from_the_recorder(self):
        self.log(date_=date(2026, 3, 5))
        self.assertEqual((self.last()["tach"], self.last()["tach_source"]), (1633.7, "recorder"))

    def test_airframe_total_converts_to_tach_even_before_this_tach(self):
        self.log(date_=date(2013, 5, 1), airframe_total=6000)
        self.assertAlmostEqual(self.last()["tach"], -144.7)

    def test_old_entry_without_hours_is_left_unknown(self):
        self.log(date_=date(2013, 5, 1))
        self.assertIsNone(self.last()["tach"])

    def test_manual_tach_yields_to_a_newer_recording(self):
        recorded = ads.recorded_tach(self.analysis)
        self.assertTrue(recorded["estimated"])
        self.assertGreater(recorded["tach"], 1675)
        self.assertEqual(ads.current_tach(dict(tach="1690", tach_date="2026-12-01"), recorded)["tach"], 1690)
        self.assertEqual(ads.current_tach(dict(tach="1500", tach_date="2026-01-01"), recorded), dict(recorded, source="recorder"))

    def test_component_hours_follow_the_tach(self):
        c = {c["kind"]: c for c in ads.snapshot(self.analysis)["components"]}
        tach = ads.recorded_tach(self.analysis)["tach"]
        self.assertAlmostEqual(c["airframe"]["hours"], 7778.4 + tach - 1633.7, places=1)

    def test_backup_restores_into_an_empty_tracker(self):
        self.log(method="SB 1245A")
        saved = ads.backup_path()
        with self.assertRaises(SystemExit):
            ads.restore(saved)
        with mock.patch.dict(os.environ, N38701_ADS_DB=os.path.join(self.tmp.name, "new.db")):
            ads.restore(saved)
            with ads.connect() as conn:
                self.assertEqual(conn.execute("SELECT method FROM compliance").fetchone()[0], "SB 1245A")

    def test_rejects_future_dates_and_unknown_tasks(self):
        with self.assertRaises(ValueError):
            self.log(date_=date(2999, 1, 1))
        with self.assertRaises(ValueError):
            ads.add_compliance(self.analysis, ad_number="2013-02-13", task="nope", date_=TODAY)


class TestLogbookPages(unittest.TestCase):
    def test_only_new_pages_come_back_and_done_records_what_was_rendered(self):
        with tempfile.TemporaryDirectory() as logs:
            scans = {"a.pdf": {1: "h1", 2: "h2"}}

            def hashes(pdf):
                return scans[os.path.basename(pdf)]
            open(os.path.join(logs, "a.pdf"), "w").close()
            with mock.patch.object(logbook_pages, "LOGS", logs), \
                    mock.patch.object(logbook_pages, "page_hashes", hashes), \
                    mock.patch.object(logbook_pages, "render"):
                self.assertEqual(len(logbook_pages.prepare()), 2)
                scans["a.pdf"][3] = "h3"           # arrives after rendering
                self.assertEqual(logbook_pages.mark_done(), 2)
                self.assertEqual(list(logbook_pages.prepare().values()), ["a, page 3"])


class TestReviews(unittest.TestCase):
    def test_every_reading_is_complete(self):
        for n, r in ads.load_reviews().items():
            with self.subTest(n):
                self.assertIn(r["section"], ads.KINDS)
                self.assertIn(r["applicability"], ads.APPLICABILITY)
                self.assertTrue(r["summary"] and r["reason"] and r["quote"])
                self.assertRegex(r["sha256"], r"^[0-9a-f]{64}$")
                self.assertEqual(len({t["key"] for t in r["tasks"]}), len(r["tasks"]))
                for t in r["tasks"]:
                    self.assertIn(t["type"], ("one_time", "recurring", "event", "spar"))
                    if t["type"] == "recurring":
                        self.assertTrue(t.get("hours") or t.get("months"))


if __name__ == "__main__":
    unittest.main()
