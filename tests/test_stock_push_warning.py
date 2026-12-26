"""Commit C: the admin pages say so when the shop's STOCK pushes are refused, or stop arriving.

The site already refused a push with an empty car list (HTTP 422) and kept serving the last good data, but nobody could see it: on 26 Dec 2026
the shop's stock updates were refused for about 8 hours and no page said a word. Now the last refusal is remembered (in capture_meta, like the sales
intake does it, only after a valid token) and the System page and the top of Stock Management show a red line. Fake clock; dealers see nothing new.
"""
import json
import unittest
from datetime import datetime, timezone
from unittest import mock

from tests import support
from tests.support import PAYLOAD, INTAKE_HEADERS

URL = "/admin/intake/sync_data"
KEYS = ("stock_last_push_utc", "stock_last_accepted_utc", "stock_last_refused")
WED = (2026, 3, 18)                  # a Wednesday; IST is UTC + 5:30, so 06:00 UTC is 11:30 IST


def utc(day, hour, minute):
    return datetime(*day, hour, minute, tzinfo=timezone.utc)


def empty_cars():
    return dict(PAYLOAD, car_master=[])


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()

    def setUp(self):
        self.anon = support.client_for("anonymous")
        self.dealer = support.client_for("dealer")
        self.admin = support.client_for("admin_locked")
        self.system = support.client_for("admin_unlocked")
        self.forget()

    def tearDown(self):
        support.restore_state(self.snapshot)

    def forget(self):
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM capture_meta WHERE key IN (?, ?, ?)", KEYS)
        self.app_module.FEEDER_LAST_SEEN_AT = None

    def meta(self, key):
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT value FROM capture_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def at(self, moment):
        return mock.patch.object(self.app_module, "_stock_now_utc", return_value=moment)

    def push(self, payload, moment, headers=INTAKE_HEADERS):
        with self.at(moment):
            return self.anon.post(URL, json=payload, headers=headers)

    def lines(self, moment):
        with self.at(moment):
            return self.app_module._stock_push_warning_lines()


class RecordingTheRefusal(Base):
    def test_a_refused_push_is_remembered_with_the_time_the_status_and_a_short_reason(self):
        response = self.push(empty_cars(), utc(WED, 6, 5))
        self.assertEqual(response.status_code, 422)
        refused = json.loads(self.meta("stock_last_refused"))
        self.assertEqual(refused, {"utc": "2026-03-18T06:05:00", "since": "2026-03-18T06:05:00", "status": 422, "reason": "car_master is empty or not a list"})
        self.assertEqual(self.meta("stock_last_push_utc"), "2026-03-18T06:05:00")

    def test_the_answer_to_the_shop_is_exactly_what_it_was(self):
        response = self.push(empty_cars(), utc(WED, 6, 5))
        self.assertEqual(response.get_json(), {"error": "car_master is empty or not a list", "refused": True})

    def test_a_wrong_token_records_nothing(self):
        response = self.push(empty_cars(), utc(WED, 6, 5), headers={"X-Intake-Token": "nope"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual([self.meta(key) for key in KEYS], [None, None, None])

    def test_a_malformed_body_after_a_valid_token_is_a_refusal_too(self):
        with self.at(utc(WED, 6, 5)):
            response = self.anon.post(URL, json=dict(PAYLOAD, car_master="ALTO"), headers=INTAKE_HEADERS)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(self.meta("stock_last_refused"))["status"], 400)

    def test_since_stays_at_the_first_refusal_while_the_time_and_reason_follow_the_latest(self):
        self.push(empty_cars(), utc(WED, 6, 5))
        self.push(dict(PAYLOAD, main_hierarchy=[]), utc(WED, 6, 20))
        refused = json.loads(self.meta("stock_last_refused"))
        self.assertEqual((refused["since"], refused["utc"], refused["reason"]), ("2026-03-18T06:05:00", "2026-03-18T06:20:00", "main_hierarchy is empty or not a list"))

    def test_the_reason_is_cut_at_120_characters(self):
        with self.at(utc(WED, 6, 5)):
            self.app_module._stock_push_note("refused", 422, "x" * 300)
        self.assertEqual(len(json.loads(self.meta("stock_last_refused"))["reason"]), 120)

    def test_the_next_accepted_push_clears_the_refusal_and_remembers_when_it_came(self):
        self.push(empty_cars(), utc(WED, 6, 5))
        self.assertIsNotNone(self.meta("stock_last_refused"))
        response = self.push(PAYLOAD, utc(WED, 6, 8))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self.meta("stock_last_refused"))
        self.assertEqual(self.meta("stock_last_accepted_utc"), "2026-03-18T06:08:00")
        self.assertEqual(self.meta("stock_last_push_utc"), "2026-03-18T06:08:00")

    def test_a_failure_of_the_bookkeeping_never_changes_the_answer(self):
        with mock.patch.object(self.app_module, "_short_db_connection", side_effect=RuntimeError("database is locked")):
            self.assertEqual(self.push(empty_cars(), utc(WED, 6, 5)).status_code, 422)
            self.assertEqual(self.push(PAYLOAD, utc(WED, 6, 8)).status_code, 200)


class TheWarningLines(Base):
    def refused_since_accepted(self):
        self.push(PAYLOAD, utc(WED, 6, 0))                     # accepted 11:30 IST
        self.push(empty_cars(), utc(WED, 6, 5))                # refused  11:35 IST

    def test_no_line_when_nothing_is_wrong(self):
        self.push(PAYLOAD, utc(WED, 6, 0))
        self.assertEqual(self.lines(utc(WED, 6, 10)), [])

    def test_a_refusal_is_not_shown_until_nothing_has_been_accepted_for_more_than_15_minutes(self):
        self.refused_since_accepted()
        self.assertEqual(self.lines(utc(WED, 6, 15)), [], "exactly 15 minutes after the last accepted push: not yet")
        shown = self.lines(utc(WED, 6, 16))
        self.assertEqual(shown, ["The shop's stock updates are being refused since 2026-03-18 11:35: car_master is empty or not a list. "
                                 "The site is showing stock from 2026-03-18 11:30."])

    def test_the_line_goes_when_a_push_is_accepted_again(self):
        self.refused_since_accepted()
        self.push(PAYLOAD, utc(WED, 6, 30))
        self.assertEqual(self.lines(utc(WED, 6, 31)), [])

    def test_with_no_accepted_time_known_the_line_still_appears_and_says_so(self):
        self.push(empty_cars(), utc(WED, 6, 5))
        shown = self.lines(utc(WED, 6, 25))
        self.assertEqual(len(shown), 1)
        self.assertIn("refused since 2026-03-18 11:35: car_master is empty or not a list.", shown[0])
        self.assertIn("The site is showing the last stock it accepted earlier.", shown[0])

    def test_silence_in_shop_hours_for_more_than_30_minutes_is_shown(self):
        self.push(PAYLOAD, utc(WED, 6, 0))                     # 11:30 IST
        self.assertEqual(self.lines(utc(WED, 6, 30)), [], "exactly 30 minutes: not yet")
        self.assertEqual(self.lines(utc(WED, 6, 31)), ["No stock update has arrived from the shop for 31 minutes (the last one came at 2026-03-18 11:30). "
                                                        "Check that the shop PC and Tally are on."])

    def test_a_refused_push_still_counts_as_one_that_arrived(self):
        self.push(PAYLOAD, utc(WED, 6, 0))
        self.push(empty_cars(), utc(WED, 6, 40))               # 12:10 IST
        shown = self.lines(utc(WED, 6, 50))
        self.assertEqual([line for line in shown if line.startswith("No stock update")], [], "pushes are arriving, they are just refused")

    def test_no_silence_warning_outside_shop_hours(self):
        self.push(PAYLOAD, utc(WED, 3, 0))                     # 08:30 IST
        self.assertEqual(self.lines(utc(WED, 3, 59)), [], "09:29 IST: the shop is not open yet")
        self.push(PAYLOAD, utc(WED, 13, 0))                    # 18:30 IST
        self.assertEqual(self.lines(utc(WED, 14, 5)), [], "19:35 IST: closed (the shop closes at 19:30)")
        self.assertEqual(self.lines(utc(WED, 14, 0)), [], "19:30 IST: closing time itself")

    def test_the_morning_silence_counts_from_opening_not_from_last_evening(self):
        self.push(PAYLOAD, utc((2026, 3, 17), 13, 30))         # Tuesday 19:00 IST
        self.assertEqual(self.lines(utc(WED, 4, 50)), [], "10:20 IST: the shop opened 20 minutes ago")
        shown = self.lines(utc(WED, 5, 1))                     # 10:31 IST
        self.assertEqual(len(shown), 1)
        self.assertIn("for 31 minutes", shown[0])
        self.assertIn("the last one came at 2026-03-17 19:00", shown[0])

    def test_sunday_is_never_a_shop_day(self):
        sunday = (2026, 3, 22)
        self.push(PAYLOAD, utc((2026, 3, 21), 6, 0))
        self.assertEqual(self.lines(utc(sunday, 6, 0)), [])
        saturday = (2026, 3, 21)
        self.assertEqual(len(self.lines(utc(saturday, 7, 0))), 1, "Saturday is a shop day")

    def test_a_site_that_has_never_recorded_a_push_stays_quiet_about_silence(self):
        """The System page's "Feeder last seen" badge covers a feeder never seen; this line is for one that used to push and stopped."""
        self.assertEqual(self.lines(utc(WED, 4, 50)), [])
        self.assertEqual(self.lines(utc(WED, 7, 0)), [])


class OnThePages(Base):
    def setUp(self):
        super().setUp()
        self.push(PAYLOAD, utc(WED, 6, 0))
        self.push(empty_cars(), utc(WED, 6, 5))

    def test_the_system_page_status_carries_the_lines(self):
        with self.at(utc(WED, 6, 25)):
            data = self.system.get("/admin/system/feeder_status").get_json()
        self.assertEqual(len(data["stock_warnings"]), 1)
        self.assertIn("refused since 2026-03-18 11:35", data["stock_warnings"][0])

    def test_the_system_page_status_has_an_empty_list_when_all_is_well(self):
        self.push(PAYLOAD, utc(WED, 6, 8))
        with self.at(utc(WED, 6, 10)):
            data = self.system.get("/admin/system/feeder_status").get_json()
        self.assertEqual(data["stock_warnings"], [])

    def test_stock_management_data_carries_the_lines_only_while_there_are_some(self):
        with self.at(utc(WED, 6, 25)):
            data = self.admin.get("/admin/stock_mgmt/data?tab=order").get_json()
        self.assertEqual(len(data["push_warnings"]), 1)
        self.push(PAYLOAD, utc(WED, 6, 26))
        with self.at(utc(WED, 6, 27)):
            data = self.admin.get("/admin/stock_mgmt/data?tab=order").get_json()
        self.assertNotIn("push_warnings", data, "the payload is exactly as before when nothing is wrong")

    def test_the_warning_is_not_stuck_in_the_data_cache(self):
        with self.at(utc(WED, 6, 25)):
            self.assertEqual(len(self.admin.get("/admin/stock_mgmt/data?tab=order").get_json()["push_warnings"]), 1)
        self.push(PAYLOAD, utc(WED, 6, 26))
        with self.at(utc(WED, 6, 27)):
            self.assertNotIn("push_warnings", self.admin.get("/admin/stock_mgmt/data?tab=order").get_json())

    def test_both_pages_have_a_place_for_the_red_line_and_fill_it_from_those_answers(self):
        stock_page = self.admin.get("/admin/stock_mgmt").get_data(as_text=True)
        self.assertIn('id="stockPushAlert"', stock_page)
        self.assertIn("push_warnings", stock_page)
        system_page = self.system.get("/admin/system").get_data(as_text=True)
        self.assertIn('id="stockPushAlert"', system_page)
        self.assertIn("stock_warnings", system_page)

    def test_dealers_and_visitors_get_nothing(self):
        for path in ("/admin/system/feeder_status", "/admin/stock_mgmt/data?tab=order", "/admin/stock_mgmt"):
            self.assertIn(self.dealer.get(path).status_code, (302, 401, 403), path)
            self.assertIn(self.anon.get(path).status_code, (302, 401, 403), path)
        for path in ("/", "/designs?car=ALTO"):
            for client in (self.dealer, self.anon):
                with self.at(utc(WED, 6, 40)):
                    text = client.get(path).get_data(as_text=True)
                self.assertNotIn("refused since", text, path)
                self.assertNotIn("stockPushAlert", text, path)
                self.assertNotIn("No stock update has arrived", text, path)


if __name__ == "__main__":
    unittest.main()
