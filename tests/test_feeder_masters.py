"""Commit A: an EMPTY (or collapsed) answer from Tally must never reach the website, and the feeder must recover by itself.

Two layers:
  * the pure rules (feeder_schedule.py) with a fake clock: nothing sleeps, nothing is started;
  * the real feeder.py against a fake Tally and a fake intake (Rig of test_feeder_refresh.py), for the wiring.
The 26 Dec 2026 incident this is about: Tally answered the car list and the stock-item master with EMPTY lists while it was still
opening the company, the feeder accepted the empty car list, and every push after that was refused by the website for ~8 hours.
"""
import json
import os
import time
import unittest

import feeder_schedule as fs
from tests.test_feeder_refresh import Rig


class Clock:
    """A clock that only moves when the test says so (seconds)."""
    def __init__(self):
        self.now = 10_000.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

    def minutes(self, count):
        self.now += count * 60


class MasterSanity(unittest.TestCase):
    def test_an_empty_list_is_never_sane_when_there_is_a_last_good_one(self):
        self.assertFalse(fs.master_is_sane(0, 700))

    def test_forty_percent_is_rejected_eighty_percent_accepted(self):
        self.assertFalse(fs.master_is_sane(40, 100), "40% of the last good list must be rejected")
        self.assertTrue(fs.master_is_sane(80, 100), "80% of the last good list must be accepted")

    def test_exactly_half_is_accepted_one_below_is_not(self):
        self.assertTrue(fs.master_is_sane(50, 100))
        self.assertFalse(fs.master_is_sane(49, 100))

    def test_a_longer_list_is_fine(self):
        self.assertTrue(fs.master_is_sane(900, 700))

    def test_first_install_has_no_last_good_list_so_nothing_is_rejected(self):
        self.assertTrue(fs.master_is_sane(0, 0))
        self.assertTrue(fs.master_is_sane(5, 0))


class EarlyRetry(unittest.TestCase):
    def test_gaps_are_5_10_20_40_60_and_stay_at_60(self):
        clock = Clock()
        early = fs.EarlyRetry(clock=clock)
        gaps = []
        for _ in range(7):
            gaps.append(early.lists_bad())
            self.assertFalse(early.due(), "not due straight after it was scheduled")
            clock.minutes(gaps[-1] - 0.01)
            self.assertFalse(early.due(), "not due a moment before the gap is over")
            clock.minutes(0.01)
            self.assertTrue(early.due(), "due once the gap is over")
        self.assertEqual(gaps, [5, 10, 20, 40, 60, 60, 60])

    def test_a_good_refresh_ends_the_retries_and_the_next_bad_one_starts_at_5_again(self):
        clock = Clock()
        early = fs.EarlyRetry(clock=clock)
        early.lists_bad(); clock.minutes(5); early.lists_bad(); clock.minutes(10)
        early.lists_good()
        self.assertFalse(early.pending)
        clock.minutes(500)
        self.assertFalse(early.due())
        self.assertEqual(early.lists_bad(), 5)

    def test_the_gaps_can_be_shortened_for_a_test_run(self):
        self.assertEqual(fs.parse_minutes("0.05, 0.1"), (0.05, 0.1))
        self.assertEqual(fs.parse_minutes("junk"), fs.EARLY_RETRY_MINUTES)
        self.assertEqual(fs.parse_minutes(""), fs.EARLY_RETRY_MINUTES)
        self.assertEqual(fs.parse_minutes("5,-1"), fs.EARLY_RETRY_MINUTES)


class WaitForTally(unittest.TestCase):
    def run_wait(self, answers, total=300, step=15):
        clock, calls = Clock(), []
        def probe():
            calls.append(clock.now)
            value = answers(len(calls))
            if isinstance(value, Exception):
                raise value
            return value
        ready, waited = fs.wait_until_ready(probe, total, step, clock=clock, sleep=clock.sleep)
        return ready, waited, calls

    def test_ready_at_once_does_not_wait(self):
        ready, waited, calls = self.run_wait(lambda n: True)
        self.assertEqual((ready, waited, len(calls)), (True, 0, 1))

    def test_waits_while_tally_has_no_company_and_no_items_then_goes_on(self):
        ready, waited, calls = self.run_wait(lambda n: n >= 4)       # fourth look is the first good one: 3 waits of 15 s
        self.assertTrue(ready)
        self.assertEqual(waited, 45)
        self.assertEqual(len(calls), 4)

    def test_gives_up_after_five_minutes_and_says_so(self):
        ready, waited, calls = self.run_wait(lambda n: False)
        self.assertFalse(ready)
        self.assertEqual(waited, 300)
        self.assertEqual(len(calls), 21, "a look every 15 s from 0 to 300 s")

    def test_an_error_from_the_probe_counts_as_not_ready(self):
        ready, waited, _ = self.run_wait(lambda n: RuntimeError("Tally is not reachable") if n < 3 else True)
        self.assertEqual((ready, waited), (True, 30))

    def test_a_zero_wait_does_not_even_look(self):
        ready, waited, calls = self.run_wait(lambda n: False, total=0)
        self.assertEqual((ready, waited, len(calls)), (True, 0, 0))


class RefusedPush(unittest.TestCase):
    def test_only_a_refusal_about_the_lists_asks_for_a_reload(self):
        self.assertEqual(fs.refusal_reason(422, {"error": "car_master is empty or not a list", "refused": True}), "car_master is empty or not a list")
        self.assertIsNotNone(fs.refusal_reason(422, {"error": "main_hierarchy row 3: qty must be a whole number", "refused": True}))
        self.assertIsNotNone(fs.refusal_reason(422, {"error": "main_hierarchy is empty or not a list", "refused": True}))
        self.assertIsNone(fs.refusal_reason(422, {"error": "item_stock row 4: qty must be a whole number", "refused": True}))
        self.assertIsNone(fs.refusal_reason(422, {"error": "car_master is empty or not a list"}), "only an answer that says refused")
        self.assertIsNone(fs.refusal_reason(500, {"error": "car_master", "refused": True}), "only HTTP 422")
        self.assertIsNone(fs.refusal_reason(200, {"ok": True}))
        self.assertIsNone(fs.refusal_reason(422, None))

    def test_reloads_are_throttled_5_10_20_40_60_and_a_good_push_resets(self):
        clock = Clock()
        watch = fs.RefusedPushWatch(clock=clock)
        gaps = []
        for _ in range(6):
            self.assertTrue(watch.allowed())
            gaps.append(watch.reload_started())
            self.assertFalse(watch.allowed(), "no second reload straight after the first")
            clock.minutes(gaps[-1] - 0.01)
            self.assertFalse(watch.allowed())
            clock.minutes(0.01)
        self.assertEqual(gaps, [5, 10, 20, 40, 60, 60])
        watch.accepted()
        self.assertTrue(watch.allowed())
        self.assertEqual(watch.reload_started(), 5)


class RefreshPlanRules(unittest.TestCase):
    def plan(self, clock):
        return fs.RefreshPlan(full_interval_seconds=6 * 3600, clock=clock)

    def test_startup_first_then_nothing_until_the_timer(self):
        clock = Clock(); plan = self.plan(clock)
        self.assertEqual(plan.reason(False), "startup")
        plan.refreshed(sane=True)
        self.assertIsNone(plan.reason(False))
        clock.minutes(359)
        self.assertIsNone(plan.reason(False))
        clock.minutes(1)
        self.assertEqual(plan.reason(False), "timer")

    def test_a_failed_startup_is_asked_again(self):
        clock = Clock(); plan = self.plan(clock)
        self.assertEqual(plan.reason(False), "startup")
        self.assertEqual(plan.reason(False), "startup", "nothing was refreshed, so startup is still due")

    def test_bad_lists_schedule_retries_at_5_10_20_40_60_then_the_normal_rhythm_returns(self):
        clock = Clock(); plan = self.plan(clock)
        plan.reason(False); plan.refreshed(sane=False)
        seen = []
        for gap in (5, 10, 20, 40, 60):
            clock.minutes(gap - 0.5)
            self.assertIsNone(plan.reason(False), "not yet, %s min gap" % gap)
            clock.minutes(0.5)
            seen.append(plan.reason(False))
            plan.refreshed(sane=False if gap != 60 else True)
        self.assertEqual(seen, ["early retry"] * 5)
        clock.minutes(30)
        self.assertIsNone(plan.reason(False), "after a good refresh there are no more early retries")

    def test_a_new_item_refresh_does_not_restart_the_timer_but_still_reports_bad_lists(self):
        clock = Clock(); plan = self.plan(clock)
        plan.reason(False); plan.refreshed(sane=True)
        clock.minutes(300)
        plan.refreshed(sane=False, resets_timer=False)
        clock.minutes(5)
        self.assertEqual(plan.reason(False), "early retry")
        plan.refreshed(sane=True)                            # the early retry is a full refresh: it restarts the 6-hour rhythm
        clock.minutes(359)
        self.assertIsNone(plan.reason(False))
        clock.minutes(1)
        self.assertEqual(plan.reason(False), "timer")

    def test_manual_flag_beats_the_timer_and_a_refused_push_beats_an_early_retry(self):
        clock = Clock(); plan = self.plan(clock)
        plan.reason(False); plan.refreshed(sane=False)
        self.assertEqual(plan.reason(True), "manual")
        self.assertEqual(plan.push_result(422, {"error": "car_master is empty or not a list", "refused": True}), "car_master is empty or not a list")
        self.assertEqual(plan.reason(False), "refused push")
        plan.refreshed(sane=True)
        self.assertIsNone(plan.reason(False))

    def test_a_second_refusal_inside_the_gap_does_not_ask_again(self):
        clock = Clock(); plan = self.plan(clock)
        plan.reason(False); plan.refreshed(sane=True)
        body = {"error": "car_master is empty or not a list", "refused": True}
        self.assertIsNotNone(plan.push_result(422, body))
        plan.refreshed(sane=True)
        clock.minutes(3)
        self.assertIsNone(plan.push_result(422, body), "same refusal again 3 minutes later: throttled")
        self.assertIsNone(plan.reason(False))
        clock.minutes(2.5)
        self.assertIsNotNone(plan.push_result(422, body), "allowed again after the 5 minute gap")
        self.assertEqual(plan.reason(False), "refused push")

    def test_an_accepted_push_resets_the_refusal_back_off(self):
        clock = Clock(); plan = self.plan(clock)
        plan.reason(False); plan.refreshed(sane=True)
        body = {"error": "main_hierarchy is empty or not a list", "refused": True}
        plan.push_result(422, body); plan.refreshed(sane=True)
        clock.minutes(5)
        plan.push_result(422, body); plan.refreshed(sane=True)          # second gap is 10 minutes
        plan.push_result(200, {"ok": True})
        clock.minutes(0.5)
        self.assertIsNotNone(plan.push_result(422, body), "after an accepted push the gap is 5 minutes again")


# ------------------------------------------------------------------------------------------ the real feeder, fake Tally
def many_cars(rig, count):
    rig.cars = [f"CAR{i:02d}" for i in range(count)]
    rig.items = {car: [(f"{car} 7D MAT BLACK", 3)] for car in rig.cars}


def tally_still_opening(rig):
    """Tally answers the car list and the item master with EMPTY lists, while the stock export already works (the 26 Dec incident)."""
    rig.orphans = [item for items in rig.items.values() for item in items]
    rig.cars = []
    rig.items = {}


class FeederKeepsTheLastGoodLists(unittest.TestCase):
    def rig(self, cars=10, **env):
        r = Rig(**env)
        many_cars(r, cars)
        self.addCleanup(r.stop)
        return r

    def saved_cars(self, r):
        return json.load(open(os.path.join(r.dir, "data", "car_master.json"), encoding="utf-8"))

    def pushed_cars(self, r):
        return r.pushes[-1][1]["car_master"]

    def test_an_empty_car_list_at_a_later_refresh_keeps_the_old_file_and_the_push_keeps_its_cars(self):
        r = self.rig(FEEDER_EARLY_RETRY_MINUTES="30").start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        self.assertEqual(len(self.saved_cars(r)), 10)
        tally_still_opening(r)
        open(r.flag, "w").write("x")
        self.assertTrue(r.wait(lambda: r.log().count("keeping the last good car list") >= 1, 40))
        self.assertTrue(r.wait(lambda: not os.path.exists(r.flag), 30))
        self.assertEqual(len(self.saved_cars(r)), 10, "the saved car master must not be emptied")
        before = len(r.pushes)
        self.assertTrue(r.wait(lambda: len(r.pushes) > before, 20))
        self.assertEqual(len(self.pushed_cars(r)), 10, "the push must still carry the last good car list")
        self.assertIn("Tally returned 0 cars (last good: 10); keeping the last good car list", r.log())
        self.assertIsNone(r.proc.poll())

    def test_forty_percent_is_rejected_by_the_feeder_eighty_percent_is_taken(self):
        r = self.rig(FEEDER_EARLY_RETRY_MINUTES="30").start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        many_cars(r, 4)                                    # 40% of 10
        open(r.flag, "w").write("x")
        self.assertTrue(r.wait(lambda: "Tally returned 4 cars (last good: 10)" in r.log(), 40))
        self.assertTrue(r.wait(lambda: not os.path.exists(r.flag), 30))
        self.assertEqual(len(self.saved_cars(r)), 10)
        many_cars(r, 8)                                    # 80% of 10
        open(r.flag, "w").write("x")
        self.assertTrue(r.wait(lambda: len(self.saved_cars(r)) == 8, 40), "an 80% list is a normal change and must be accepted")
        self.assertEqual(r.log().count("keeping the last good car list"), 1)

    def test_bad_lists_make_the_feeder_try_again_early_and_then_stop_when_they_are_good(self):
        r = self.rig(FEEDER_EARLY_RETRY_MINUTES="0.1,0.1,0.1").start()          # 6 s gaps
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        full = (list(r.cars), dict(r.items))
        tally_still_opening(r)
        open(r.flag, "w").write("x")
        self.assertTrue(r.wait(lambda: r.reasons().count("early retry") >= 2, 60), "bad lists must be retried early")
        r.cars, r.items = full; r.orphans = []             # Tally has finished opening the company
        good = lambda: [l for l in r.log().splitlines() if "completed: reason=early retry" in l and "not sane" not in l]
        self.assertTrue(r.wait(lambda: len(good()) >= 1, 40), "the retry after Tally is ready must come back sane")
        done = r.reasons().count("early retry")
        time.sleep(15)                                       # more than two of the 6 s gaps
        self.assertEqual(r.reasons().count("early retry"), done, "once the lists are good the early retries stop")

    def test_first_install_without_a_last_good_file_works_as_before(self):
        r = self.rig(cars=3).start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        self.assertEqual(len(self.pushed_cars(r)), 3)
        self.assertNotIn("keeping the last good car list", r.log())
        self.assertEqual(r.reasons(), ["startup"])

    def test_an_empty_car_master_is_never_pushed(self):
        r = self.rig(cars=3).start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        open(os.path.join(r.dir, "data", "car_master.json"), "w").write("[]")      # the file went wrong behind the feeder's back
        count = len(r.pushes)
        self.assertTrue(r.wait(lambda: "Not pushing: the car list is empty" in r.log(), 20))
        time.sleep(7)
        self.assertEqual(len(r.pushes), count, "nothing may be sent while the car list is empty")
        self.assertEqual(r.log().count("Not pushing: the car list is empty"), 1, "logged once an hour, not every cycle")

    def test_a_refused_push_about_the_lists_triggers_one_reload_and_not_a_loop(self):
        r = self.rig(cars=3, FEEDER_EARLY_RETRY_MINUTES="5").start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        r.intake_status = 422
        r.intake_body = b'{"error": "car_master is empty or not a list", "refused": true}'
        self.assertTrue(r.wait(lambda: "refused push" in r.reasons(), 30), "a refusal about the car list must reload from Tally")
        self.assertIn("Website refused the push (car_master is empty or not a list); reloading the lists from Tally", r.log())
        time.sleep(8)                                       # four more cycles, all refused
        self.assertEqual(r.reasons().count("refused push"), 1, "throttled by the back-off, never a tight loop")
        r.intake_status = 200; r.intake_body = b'{"ok": true}'

    def test_a_refusal_about_something_else_does_not_reload(self):
        r = self.rig(cars=3).start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 2))
        r.intake_status = 422
        r.intake_body = b'{"error": "item_stock row 2: qty must be a whole number", "refused": true}'
        time.sleep(8)
        self.assertEqual(r.reasons(), ["startup"])
        r.intake_status = 200; r.intake_body = b'{"ok": true}'


class FeederWaitsForTallyAtStartup(unittest.TestCase):
    def rig(self, **env):
        r = Rig(FEEDER_TALLY_WAIT_SECONDS="12", FEEDER_TALLY_WAIT_STEP_SECONDS="1", **env)
        r.answer_company = True
        self.addCleanup(r.stop)
        return r

    def test_it_waits_while_tally_has_no_company_and_then_refreshes(self):
        r = self.rig()
        r.no_company = True
        r.start()
        time.sleep(5)
        self.assertEqual(r.pushes, [], "no refresh and no push while Tally has no company")
        self.assertEqual(r.reasons(), [])
        r.no_company = False
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 1, 30))
        self.assertEqual(r.reasons(), ["startup"])
        self.assertRegex(r.log(), r"Tally ready after \d+ s")

    def test_it_waits_while_tally_has_a_company_but_no_stock_items(self):
        r = self.rig()
        r.no_ready_items = True
        r.start()
        time.sleep(4)
        self.assertEqual(r.reasons(), [])
        r.no_ready_items = False
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 1, 30))
        self.assertEqual(r.reasons(), ["startup"])

    def test_it_gives_up_after_the_limit_and_refreshes_anyway(self):
        r = self.rig()
        r.no_company = True
        r.start()
        self.assertTrue(r.wait(lambda: "reason=startup" in r.log(), 40), "after the limit the startup refresh runs anyway")
        self.assertRegex(r.log(), r"Tally was not ready after \d+ s; running the startup refresh anyway")

    def test_a_ready_tally_is_not_waited_for(self):
        r = self.rig().start()
        self.assertTrue(r.wait(lambda: len(r.pushes) >= 1, 30))
        self.assertRegex(r.log(), r"Tally ready after [0-3] s")


if __name__ == "__main__":
    unittest.main()
