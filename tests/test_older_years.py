"""The shop keeps one Tally company per year (older_years.py): while an older one is selected no stock may reach the
website, its history is sent as "older", and anything unclear leaves the stock flowing as before."""
import json
import os
import shutil
import tempfile
import time
import unittest
from datetime import date, datetime, timezone

import older_years
import sales_sync
import tally_sales

HOME = {"name": "SUPER SEATINGS 25-26", "books_from": date(2025, 4, 1), "last_entry": date(2026, 11, 9)}
LAST_YEAR = {"name": "SUPER SEATINGS 24-25", "books_from": date(2024, 4, 1), "last_entry": date(2026, 3, 31)}


def dates_xml(selected, companies):
    body = "".join(
        f'<COMPANY NAME="{c["name"]}"><BOOKSFROM>{c["books_from"]:%Y%m%d}</BOOKSFROM><ENDINGAT>{c["last_entry"]:%Y%m%d}</ENDINGAT>'
        f"<SALESSYNCCURRENT>{selected}</SALESSYNCCURRENT></COMPANY>" for c in companies)
    return f"<ENVELOPE><BODY><DATA><COLLECTION>{body}</COLLECTION></DATA></BODY></ENVELOPE>"


class FromTally(unittest.TestCase):
    def test_the_selected_company_is_picked_out_of_the_loaded_ones(self):
        got = tally_sales.parse_company_dates(dates_xml(LAST_YEAR["name"], [HOME, LAST_YEAR]))
        self.assertEqual(got, LAST_YEAR)

    def test_no_selected_company_or_no_dates_is_not_a_guess(self):
        self.assertIsNone(tally_sales.parse_company_dates(dates_xml("SOMETHING ELSE", [HOME])))
        self.assertIsNone(tally_sales.parse_company_dates("<ENVELOPE/>"))
        text = dates_xml(HOME["name"], [HOME]).replace("<ENDINGAT>20261109</ENDINGAT>", "")
        self.assertIsNone(tally_sales.parse_company_dates(text)["last_entry"])

    def test_no_request_names_a_company(self):
        for request in (tally_sales.build_company_dates_request(), tally_sales.build_company_request(),
                        tally_sales.build_voucher_request(2026, 1), tally_sales.build_voucher_request(2026, 1, "purchases")):
            self.assertNotIn("SVCURRENTCOMPANY", request.upper())     # naming a company that is not loaded crashes TallyPrime

    def test_nowhere_in_the_programme_is_a_company_named_to_tally(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("tally_sales.py", "older_years.py", "feeder.py", "sales_sync.py", "app.py"):
            with open(os.path.join(root, name), encoding="utf-8") as handle:
                self.assertNotIn("SVCURRENTCOMPANY", handle.read(), name)


class Which(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="company_watch_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.path = os.path.join(self.folder, "company_home.json")
        self.selected = HOME
        outer = self

        class Reader:
            def company_dates(self):
                if isinstance(outer.selected, Exception):
                    raise outer.selected
                return outer.selected
        self.watch = older_years.CompanyWatch(reader=Reader(), path=self.path)

    def kind(self, company):
        self.selected = company
        return self.watch.check()[0]

    def test_last_year_is_older_and_going_back_is_home_again(self):
        self.assertEqual([self.kind(HOME), self.kind(LAST_YEAR), self.kind(LAST_YEAR), self.kind(HOME)], ["home", "older", "older", "home"])

    def test_a_new_years_company_becomes_the_current_one(self):
        self.kind(HOME)
        new_year = {"name": "SUPER SEATINGS 27-28", "books_from": date(2027, 4, 1), "last_entry": date(2027, 4, 1)}
        self.assertEqual(self.kind(new_year), "home")
        old_one = dict(HOME, last_entry=date(2027, 3, 31))                     # just closed: books earlier and ends earlier
        self.assertEqual(self.kind(old_one), "older")

    def test_if_the_old_year_was_seen_first_the_current_one_takes_over(self):
        self.assertEqual([self.kind(LAST_YEAR), self.kind(HOME), self.kind(LAST_YEAR)], ["home", "home", "older"])

    def test_another_company_with_recent_entries_is_treated_as_before(self):
        self.kind(HOME)
        self.assertEqual(self.kind({"name": "OTHER FIRM", "books_from": date(2025, 4, 1), "last_entry": date(2026, 11, 8)}), "home")

    def test_any_doubt_is_home(self):
        self.kind(HOME)
        for odd in (None, tally_sales.TallyUnreachable("closed"), ValueError("odd"), dict(LAST_YEAR, last_entry=None), dict(LAST_YEAR, name="")):
            self.assertEqual(self.kind(odd), "home", odd)
        with open(self.path, "w") as handle:
            handle.write("not json")
        self.assertEqual(self.kind(LAST_YEAR), "home")

    def test_only_a_hash_of_the_name_is_kept_beside_the_name_without_years(self):
        self.kind(HOME)
        with open(self.path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("SUPER SEATINGS", text)
        self.assertEqual(json.loads(text)["base"], "superseatings")

    def test_the_shops_name_with_other_years_is_the_same_shop(self):
        for name in ("SUPER SEATINGS 24-25", "Super Seatings (from 1-Apr-24)", "SUPER SEATINGS 2023-2024", "SUPER SEATINGS FY 22-23"):
            self.assertEqual(older_years.base_name(name), "superseatings", name)
        self.assertNotEqual(older_years.base_name("SUPER SEATINGS BRANCH 24-25"), "superseatings")


class Clock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        self.t += 0.01
        return self.t

    def utc_now(self):
        return datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


class Sending(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="older_year_")
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.info = {"name": "SUPER SEATINGS 24-25", "books_from": date(2026, 1, 1), "last_entry": date(2026, 4, 15)}
        self.selected = self.info["name"]
        self.reads, self.sent, self.answers = [], [], []
        outer = self

        class Reader:
            def __init__(self, stream):
                self.stream = stream

            def fetch_month(self, year, month):
                outer.reads.append((self.stream, year, month))
                if (self.stream, month) == ("sales", 2):
                    return [], {}
                kind = "sale" if self.stream == "sales" else "purchase"
                return [{"voucher_key": "a" * 16, "day": date(year, month, d), "kind": kind, "item": "X", "qty": 1} for d in (3, 20)], {}

            def company_name(self):
                return outer.selected

        def pusher(stream):
            def push(payload):
                outer.sent.append((stream, payload))
                return outer.answers.pop(0) if outer.answers else (200, "{}")
            return push
        self.readers = {s: Reader(s) for s in older_years.STREAMS}
        self.pushers = {s: pusher(s) for s in older_years.STREAMS}

    def make(self, first_current_day="2026-04-10"):
        return older_years.OlderYearSync(self.info, folder=self.folder, readers=self.readers, pushers=self.pushers,
                                         first_current_day=first_current_day, clock=Clock())

    def run_all(self, sync, steps=20):
        return [sync.step() for _ in range(steps)]

    def test_sales_then_purchases_newest_first_marked_older_and_kept_before_the_current_data(self):
        sync = self.make()
        self.run_all(sync)
        self.assertEqual(self.reads, [("sales", 2026, 4), ("sales", 2026, 3), ("sales", 2026, 2), ("sales", 2026, 1),
                                      ("purchases", 2026, 4), ("purchases", 2026, 3), ("purchases", 2026, 2), ("purchases", 2026, 1)])
        april = self.sent[0][1]
        self.assertEqual((april["older"], april["from"], april["to"], [l["d"] for l in april["lines"]]),
                         (True, "2026-04-01", "2026-04-09", ["2026-04-03"]))             # the 20th belongs to the current company
        self.assertEqual(april["company"], tally_sales.company_hash(self.info["name"]))
        self.assertNotEqual(april["lines"][0]["v"], "a" * 16)                              # two years cannot collide
        self.assertNotIn(("sales", "2026-02-01"), [(s, p["from"]) for s, p in self.sent])   # an empty month is never sent
        self.assertTrue(all(p["older"] and p["lines"] for _s, p in self.sent))
        self.assertEqual(sync.waiting(), [])
        self.assertEqual(self.make().waiting(), [])                                       # remembered after a restart

    def test_nothing_is_sent_if_another_company_was_selected_during_the_read(self):
        self.selected = "SUPER SEATINGS 25-26"
        self.assertIsNone(self.make().step())
        self.assertEqual(self.sent, [])

    def test_failures_keep_the_month_and_back_off(self):
        sync = self.make()
        self.answers = [(503, "busy")]
        self.assertIsNone(sync.step())
        self.assertEqual([sync.step(), sync.step()], [None, None])                         # waiting two cycles
        self.assertEqual(sync.step(), ("sales", "2026-04"))
        self.assertEqual(self.reads.count(("sales", 2026, 4)), 2)

    def test_an_overlap_refusal_leaves_that_month_out_and_other_refusals_pause(self):
        sync = self.make(first_current_day=None)
        self.answers = [(409, '{"error": "an older year may only add days before the current company\'s sales begin"}')]
        self.assertEqual(sync.step(), ("sales", "2026-04"))
        self.assertEqual(sync.step(), ("sales", "2026-03"))
        os.remove(sync.path)                                    # a fresh start for the second case
        other = self.make(first_current_day=None)
        self.answers = [(409, '{"error": "company mismatch"}')]
        self.assertIsNone(other.step())
        self.assertIsNone(other.step())

    def test_a_website_without_the_page_yet_waits_and_loses_nothing(self):
        sync = self.make()
        self.answers = [(404, "")]
        self.assertIsNone(sync.step())
        self.assertIsNone(sync.step())
        self.assertEqual(sync.waiting()[0], ("sales", "2026-04"))


class TheLocalCheckTool(unittest.TestCase):
    ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def test_it_only_talks_to_this_laptop_and_never_reads_the_env_file(self):
        import importlib.util
        path = os.path.join(self.ROOT, "tools", "dev", "feeder_local_check.py")
        spec = importlib.util.spec_from_file_location("feeder_local_check", path)
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        lines = []
        self.assertEqual(tool.main(["--tally-url", "http://tally.example.com:9000"], out=lines.append), 2)
        self.assertIn("only talks to the Tally on this laptop", lines[0])
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("SVCURRENTCOMPANY", text)
        self.assertNotIn("open(os.path.join(ROOT, \".env\")", text)
        self.assertIn("CLOUD_SYNC_URL={base}", text)                         # the feeder's only address is the throw-away site

    def test_the_launcher_is_plain_ascii_and_checks_what_it_needs(self):
        with open(os.path.join(self.ROOT, "tools", "dev", "FEEDER_LOCAL_CHECK.bat"), "rb") as handle:
            raw = handle.read()
        raw.decode("ascii")
        self.assertIn(b"tools\\dev\\feeder_local_check.py", raw)
        self.assertIn(b".venv\\Scripts\\python.exe", raw)


class TheFeederItself(unittest.TestCase):
    """The real feeder against a pretend Tally: with an older year selected, not one stock push leaves the PC."""

    def test_no_stock_is_sent_while_an_older_year_is_selected_and_it_resumes_after(self):
        from tests.test_feeder_refresh import Rig
        selected = {"company": HOME}

        class OlderRig(Rig):
            def reply(self, request):
                if "Sales Sync Company Dates" in request:
                    return dates_xml(selected["company"]["name"], [HOME, LAST_YEAR])
                return super().reply(request)

        rig = OlderRig(SALES_SYNC="off")
        self.addCleanup(rig.stop)
        rig.start()
        self.assertTrue(rig.wait(lambda: len(rig.pushes) >= 2), "the current company's stock flows")
        selected["company"] = LAST_YEAR
        time.sleep(5)                                       # a cycle already under way may finish
        held = len(rig.pushes)
        time.sleep(9)                                       # four more 2-second cycles
        self.assertEqual(len(rig.pushes), held, "an older year's stock must never reach the website")
        selected["company"] = HOME
        self.assertTrue(rig.wait(lambda: len(rig.pushes) >= held + 2), "the stock flows again")


if __name__ == "__main__":
    unittest.main()
