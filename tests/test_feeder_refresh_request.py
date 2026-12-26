"""Commit E: the System page asks the shop's feeder to reload from Tally, and shows what happened.

Why: on 26 Dec the "refresh" on the System page only re-read the feeder's heartbeat (nothing was asked of anybody), and the site cannot reach Tally
itself (it runs on Render with DISABLE_TALLY_SCHEDULING=1), so the stuck stock stayed stuck until someone restarted the feeder.
Now: the button records a request on the site (capture_meta); the feeder learns about it in the answer to its next stock push ("refresh_requested": id),
runs a full refresh (reason "requested from website") and reports the result in a header of its next push (X-Feeder-Refresh).
Website side: fake clock, in-process. Shop side: the pure rules, then the real feeder.py against a fake Tally and a fake intake.
"""
import json
import os
import time
import unittest
from datetime import datetime, timezone
from unittest import mock

import feeder_schedule as fs
from tests import support
from tests.support import PAYLOAD, INTAKE_HEADERS
from tests.test_feeder_masters import many_cars, tally_still_opening
from tests.test_feeder_refresh import Rig

REQUEST = "/admin/system/request_feeder_refresh"
PUSH = "/admin/intake/sync_data"
HEADER = "X-Feeder-Refresh"
WED = (2026, 3, 18)                   # a Wednesday; 06:00 UTC is 11:30 IST


def utc(hour, minute, day=WED):
    return datetime(*day, hour, minute, tzinfo=timezone.utc)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()

    def setUp(self):
        self.anon = support.client_for("anonymous")
        self.dealer = support.client_for("dealer")
        self.admin = support.client_for("admin_locked")        # an admin whose browser is not paired with the System panel
        self.system = support.client_for("admin_unlocked")     # an admin on the paired browser
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM capture_meta WHERE key = 'feeder_refresh'")

    def tearDown(self):
        support.restore_state(self.snapshot)

    def at(self, moment):
        return mock.patch.object(self.app_module, "_stock_now_utc", return_value=moment)

    def meta(self):
        with self.db.get_connection() as conn:
            row = conn.execute("SELECT value FROM capture_meta WHERE key = 'feeder_refresh'").fetchone()
        return json.loads(row[0]) if row else None

    def press(self, moment, client=None):
        with self.at(moment):
            return (client or self.system).post(REQUEST)

    def push(self, moment, report=None, payload=PAYLOAD, headers=INTAKE_HEADERS):
        headers = dict(headers)
        if report is not None:
            headers[HEADER] = report if isinstance(report, str) else json.dumps(report)
        with self.at(moment):
            return self.anon.post(PUSH, json=payload, headers=headers)

    def status(self, moment):
        with self.at(moment):
            return self.system.get("/admin/system/feeder_status").get_json()["refresh"]


class TheButton(Base):
    def test_an_admin_on_the_paired_browser_records_a_request(self):
        response = self.press(utc(6, 0))
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"]); self.assertTrue(data["queued"])
        self.assertEqual(data["refresh"]["state"], "requested")
        record = self.meta()
        self.assertEqual((record["id"], record["state"], record["requested_utc"]), (1, "requested", "2026-03-18T06:00:00"))
        self.assertTrue(record["by"], "who pressed it is recorded")

    def test_a_second_press_while_one_is_pending_does_not_queue_another(self):
        self.press(utc(6, 0))
        again = self.press(utc(6, 2)).get_json()
        self.assertTrue(again["ok"]); self.assertFalse(again["queued"])
        self.assertEqual(self.meta()["id"], 1)
        self.assertEqual(self.meta()["requested_utc"], "2026-03-18T06:00:00", "the first request is kept as it was")
        self.push(utc(6, 3))                                             # picked up, still not finished
        self.assertFalse(self.press(utc(6, 4)).get_json()["queued"])

    def test_after_the_result_arrived_a_new_press_is_a_new_request(self):
        self.press(utc(6, 0)); self.push(utc(6, 1)); self.push(utc(6, 5), {"id": 1, "state": "done", "cars": 3, "items": 9})
        second = self.press(utc(6, 10)).get_json()
        self.assertTrue(second["queued"])
        self.assertEqual(self.meta()["id"], 2)
        self.assertEqual(self.meta()["state"], "requested")

    def test_a_request_nobody_answered_for_12_hours_no_longer_blocks_a_new_one(self):
        self.press(utc(6, 0))
        self.assertFalse(self.press(utc(17, 59)).get_json()["queued"], "11 hours 59 minutes: still waiting")
        later = self.press(utc(18, 1)).get_json()
        self.assertTrue(later["queued"])
        self.assertEqual(self.meta()["id"], 2)
        self.assertEqual(self.status(utc(18, 2))["state"], "requested")

    def test_only_an_admin_on_the_paired_browser_can_press_it(self):
        for client, expected in ((self.dealer, (302, 401, 403)), (self.anon, (302, 401, 403)), (self.admin, (403,))):
            response = self.press(utc(6, 0), client)
            self.assertIn(response.status_code, expected)
        self.assertIsNone(self.meta(), "nothing recorded")

    def test_it_is_a_post_only(self):
        self.assertEqual(self.system.get(REQUEST).status_code, 405)


class TheAnswerToThePush(Base):
    def test_the_field_comes_once_and_marks_the_request_picked_up(self):
        self.press(utc(6, 0))
        first = self.push(utc(6, 3))
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.get_json()["refresh_requested"], 1)
        self.assertEqual((self.meta()["state"], self.meta()["picked_up_utc"]), ("picked_up", "2026-03-18T06:03:00"))
        second = self.push(utc(6, 6))
        self.assertNotIn("refresh_requested", second.get_json())

    def test_with_no_request_the_answer_is_exactly_what_it_was(self):
        self.assertEqual(set(self.push(utc(6, 3)).get_json()), {"ok", "car_count", "hierarchy_rows", "stock_rows"})

    def test_a_refused_push_carries_the_field_too(self):
        self.press(utc(6, 0))
        response = self.push(utc(6, 3), payload=dict(PAYLOAD, car_master=[]))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json(), {"error": "car_master is empty or not a list", "refused": True, "refresh_requested": 1})

    def test_a_wrong_token_neither_sees_nor_changes_the_request(self):
        self.press(utc(6, 0))
        response = self.push(utc(6, 3), report={"id": 1, "state": "done", "cars": 1, "items": 1}, headers={"X-Intake-Token": "nope"})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn("refresh_requested", response.get_json())
        self.assertEqual(self.meta()["state"], "requested")

    def test_a_push_the_shop_never_heard_back_about_is_offered_again_after_half_an_hour(self):
        self.press(utc(6, 0)); self.push(utc(6, 3))
        self.assertNotIn("refresh_requested", self.push(utc(6, 32)).get_json(), "29 minutes after the pickup: still waiting")
        self.assertEqual(self.push(utc(6, 34)).get_json()["refresh_requested"], 1, "31 minutes after: the answer was probably lost, offer it again")

    def test_an_old_feeder_that_knows_nothing_about_it_breaks_nothing(self):
        self.press(utc(6, 0))
        for minute in (3, 6, 9):
            self.assertEqual(self.push(utc(6, minute)).status_code, 200)            # it never sends the header and ignores the field
        self.assertIn("Requested at 2026-03-18 11:30", self.status(utc(6, 9))["text"])
        # the site cannot tell an old feeder from a slow refresh for a while; after half an hour the page says nothing came back
        self.assertIn("has not reported back", self.status(utc(6, 40))["text"])
        self.assertEqual(self.push(utc(6, 41)).status_code, 200)


class TheReport(Base):
    def requested_and_picked_up(self):
        self.press(utc(6, 0)); self.push(utc(6, 1))

    def test_done_is_stored_with_the_counts(self):
        self.requested_and_picked_up()
        self.push(utc(6, 5), {"id": 1, "state": "done", "cars": 712, "items": 15234})
        record = self.meta()
        self.assertEqual((record["state"], record["cars"], record["items"], record["finished_utc"]), ("done", 712, 15234, "2026-03-18T06:05:00"))

    def test_failed_is_stored_with_a_short_clean_reason(self):
        self.requested_and_picked_up()
        self.push(utc(6, 5), {"id": 1, "state": "failed", "reason": "Tally returned no cars; kept the last good list\x00\x07" + "x" * 300})
        record = self.meta()
        self.assertEqual(record["state"], "failed")
        self.assertTrue(record["reason"].startswith("Tally returned no cars; kept the last good list"))
        self.assertEqual(len(record["reason"]), 120)
        self.assertTrue(record["reason"].isprintable())

    def test_a_report_for_another_request_or_a_broken_one_changes_nothing(self):
        self.requested_and_picked_up()
        for report in ({"id": 9, "state": "done", "cars": 1, "items": 1}, {"id": 1, "state": "weird"}, {"id": "1", "state": "done", "cars": 1, "items": 1},
                       {"id": 1, "state": "done", "cars": -5, "items": 1}, {"id": 1, "state": "done", "cars": True, "items": 1},
                       "not json", "[1, 2]", json.dumps({"id": 1, "state": "failed", "reason": "x" * 5000})):
            self.push(utc(6, 5), report)
            self.assertEqual(self.meta()["state"], "picked_up", report if len(str(report)) < 100 else "a very long one")

    def test_a_report_is_taken_even_when_the_same_push_is_refused(self):
        self.requested_and_picked_up()
        response = self.push(utc(6, 5), {"id": 1, "state": "failed", "reason": "Tally returned no cars; kept the last good list"}, payload=dict(PAYLOAD, car_master=[]))
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.meta()["state"], "failed")

    def test_a_report_for_a_finished_request_is_not_taken_twice(self):
        self.requested_and_picked_up()
        self.push(utc(6, 5), {"id": 1, "state": "done", "cars": 5, "items": 6})
        self.push(utc(6, 9), {"id": 1, "state": "failed", "reason": "late"})
        self.assertEqual((self.meta()["state"], self.meta()["finished_utc"]), ("done", "2026-03-18T06:05:00"))


class TheWordsOnThePage(Base):
    def test_a_forgotten_request_is_said_to_be_forgotten(self):
        self.press(utc(6, 0))
        status = self.status(utc(18, 1))
        self.assertEqual((status["state"], status["can_request"]), ("expired", True))
        self.assertEqual(status["text"], "Requested at 2026-03-18 11:30. No answer came back; you can ask again.")

    def test_nothing_requested_yet(self):
        status = self.status(utc(6, 0))
        self.assertEqual((status["state"], status["text"], status["can_request"]), ("none", "", True))

    def test_requested_then_not_answered_after_10_minutes(self):
        self.press(utc(6, 0))
        waiting = self.status(utc(6, 10))
        self.assertEqual((waiting["state"], waiting["text"], waiting["can_request"]), ("requested", "Requested at 2026-03-18 11:30.", False))
        silent = self.status(utc(6, 11))
        self.assertEqual(silent["state"], "no_answer")
        self.assertEqual(silent["text"], "Requested at 2026-03-18 11:30. The shop PC has not answered (is it on and is the feeder running?)")
        self.assertFalse(silent["can_request"], "a second press still does not queue another")

    def test_picked_up(self):
        self.press(utc(6, 0)); self.push(utc(6, 3))
        status = self.status(utc(6, 4))
        self.assertEqual(status["state"], "picked_up")
        self.assertEqual(status["text"], "Requested at 2026-03-18 11:30. The shop picked it up at 2026-03-18 11:33.")
        self.assertIn("has not reported back", self.status(utc(6, 40))["text"])

    def test_done_and_failed(self):
        self.press(utc(6, 0)); self.push(utc(6, 3)); self.push(utc(6, 10), {"id": 1, "state": "done", "cars": 712, "items": 15234})
        done = self.status(utc(6, 11))
        self.assertEqual((done["state"], done["text"], done["can_request"]), ("done", "Done at 2026-03-18 11:40: 712 cars, 15,234 items", True))
        self.press(utc(7, 0)); self.push(utc(7, 3)); self.push(utc(7, 10), {"id": 2, "state": "failed", "reason": "Tally returned no cars; kept the last good list"})
        failed = self.status(utc(7, 11))
        self.assertEqual((failed["state"], failed["text"]), ("failed", "Failed at 2026-03-18 12:40: Tally returned no cars; kept the last good list"))

    def test_the_page_has_the_button_and_the_status_line_for_admins_only(self):
        page = self.system.get("/admin/system").get_data(as_text=True)
        for needle in ('id="feederRefreshBtn"', 'id="feederRefreshStatus"', "request_feeder_refresh", "data.refresh"):
            self.assertIn(needle, page)
        for client in (self.dealer, self.anon):
            self.assertNotIn("feederRefreshBtn", client.get("/").get_data(as_text=True))
            self.assertIn(client.get("/admin/system/feeder_status").status_code, (302, 401, 403))


# ------------------------------------------------------------------------------------------------ the shop's side
class WebsiteRequestRules(unittest.TestCase):
    def test_a_request_is_taken_once_and_one_at_a_time(self):
        web = fs.WebsiteRequest()
        self.assertTrue(web.offered(7))
        self.assertFalse(web.offered(7), "the same request again")
        self.assertFalse(web.offered(8), "a second one while the first is not finished is ignored")
        self.assertEqual(web.pending, 7)

    def test_garbage_is_not_a_request(self):
        web = fs.WebsiteRequest()
        for value in (None, 0, -3, "7", 7.5, True, [7], {"id": 7}, 10 ** 12):
            self.assertFalse(web.offered(value), value)
        self.assertIsNone(web.pending)

    def test_the_result_is_kept_until_a_push_is_accepted_and_the_same_id_does_not_run_again(self):
        web = fs.WebsiteRequest()
        web.offered(7)
        web.finished("done", cars=712, items=15234)
        self.assertIsNone(web.pending)
        self.assertEqual(json.loads(web.header()), {"id": 7, "state": "done", "cars": 712, "items": 15234})
        self.assertEqual(json.loads(web.header()), {"id": 7, "state": "done", "cars": 712, "items": 15234}, "sent again until delivered")
        self.assertFalse(web.offered(7), "the website offering the same id again (a lost answer) does not start another refresh")
        web.delivered()
        self.assertEqual(web.header(), "")
        self.assertTrue(web.offered(8), "a new request is taken")

    def test_a_failed_result_carries_a_short_reason(self):
        web = fs.WebsiteRequest()
        web.offered(3)
        web.finished("failed", reason="Tally returned no cars; kept the last good list " + "x" * 300)
        report = json.loads(web.header())
        self.assertEqual((report["id"], report["state"]), (3, "failed"))
        self.assertLessEqual(len(report["reason"]), 120)

    def test_the_plan_runs_a_requested_refresh_after_startup_and_the_manual_flag(self):
        class Clock:
            now = 100.0
            def __call__(self): return self.now
        plan = fs.RefreshPlan(full_interval_seconds=6 * 3600, clock=Clock())
        self.assertEqual(plan.reason(False), "startup")
        plan.refreshed(sane=True)
        self.assertIsNone(plan.reason(False))
        plan.website_asked()
        self.assertEqual(plan.reason(False), "requested from website")
        self.assertEqual(plan.reason(True), "manual", "the shop's own flag comes first")
        plan.refreshed(sane=True, reason="timer")
        self.assertEqual(plan.reason(False), "requested from website", "a refresh for another reason does not settle the request")
        plan.refreshed(sane=True, reason="requested from website")
        self.assertIsNone(plan.reason(False), "once it ran it is not due again")
        plan.website_asked()
        plan.website_failed()
        self.assertIsNone(plan.reason(False), "a failed one is not retried in a loop")


class FeederAnswersTheWebsite(unittest.TestCase):
    def rig(self, cars=4, **env):
        r = Rig(FEEDER_EARLY_RETRY_MINUTES="30", **env)
        many_cars(r, cars)
        self.addCleanup(r.stop)
        return r

    def reports(self, r):
        return [json.loads(h[HEADER]) for h in r.push_headers if HEADER in h]

    def test_a_request_is_picked_up_refreshed_and_the_result_reported_once(self):
        r = self.rig().start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        r.offers = [7]
        self.assertTrue(r.wait(lambda: "requested from website" in r.reasons(), 30))
        self.assertTrue(r.wait(lambda: self.reports(r), 30), "the result must be reported on a push")
        self.assertEqual(self.reports(r)[0], {"id": 7, "state": "done", "cars": 4, "items": 4})
        sent = len(self.reports(r))
        before = len(r.pushes)
        self.assertTrue(r.wait(lambda: len(r.pushes) >= before + 3, 20))
        self.assertEqual(len(self.reports(r)), sent, "once a push carrying it was accepted it is not sent again")
        self.assertEqual(r.reasons().count("requested from website"), 1)
        self.assertIn("Website asked for a refresh (request 7)", r.log())

    def test_the_same_request_offered_again_does_not_refresh_twice(self):
        r = self.rig().start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        r.offers = [7, 7, 7]
        self.assertTrue(r.wait(lambda: self.reports(r), 30))
        time.sleep(8)
        self.assertEqual(r.reasons().count("requested from website"), 1)

    def test_a_refresh_that_kept_the_old_lists_is_reported_as_failed_with_the_reason(self):
        r = self.rig(cars=10).start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        tally_still_opening(r)
        r.offers = [8]
        self.assertTrue(r.wait(lambda: self.reports(r), 40))
        report = self.reports(r)[0]
        self.assertEqual((report["id"], report["state"]), (8, "failed"))
        self.assertIn("Tally returned 0 cars (last good: 10)", report["reason"])

    def test_a_refresh_that_could_not_run_at_all_is_reported_as_failed_and_not_retried_in_a_loop(self):
        r = self.rig().start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        r.offers = [9]
        self.assertTrue(r.wait(lambda: "Website asked for a refresh (request 9)" in r.log(), 30))
        r.fail_all = True                                   # Tally goes down before the refresh starts (it starts one cycle later)
        self.assertTrue(r.wait(lambda: "Full refresh FAILED: reason=requested from website" in r.log(), 30))
        r.fail_all = False
        self.assertTrue(r.wait(lambda: self.reports(r), 30))
        self.assertEqual(self.reports(r)[0]["state"], "failed")
        time.sleep(6)
        self.assertEqual(r.reasons().count("requested from website"), 1, "it does not hammer a Tally that just failed")

    def test_an_answer_without_the_field_changes_nothing(self):
        r = self.rig().start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 3))
        self.assertEqual(r.reasons(), ["startup"])
        self.assertEqual(self.reports(r), [])


if __name__ == "__main__":
    unittest.main()
