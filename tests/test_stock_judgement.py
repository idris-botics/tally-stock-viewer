"""Stock Management's judgement: order now / worth ordering / can wait and the reasons given, "Not now", what customers asked for,
and what the learning report makes of them."""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from unittest import mock

import stock_learning
import stock_policy
from tests.test_stock_needs_v2 import BASE, NOW, V2Base, day


class Formula(unittest.TestCase):
    def test_more_of_each_fact_never_lowers_the_chance(self):
        base = stock_policy.chance(2, 5, 3)
        for better in ((3, 5, 3), (2, 6, 3), (2, 5, 4)):
            self.assertGreaterEqual(stock_policy.chance(*better), base)
        self.assertLess(stock_policy.chance(0, 0, 0), stock_policy.WORTH_IT)
        self.assertEqual([stock_policy.verdict(v) for v in (0.7, 0.69, 0.5, 0.49)], ["now", "worth", "worth", "wait"])

    def test_odd_numbers_do_not_break_it(self):
        for odd in ((-5, -1, -1), (1e9, 10 ** 6, 10 ** 6)):
            self.assertTrue(0 <= stock_policy.chance(*odd) <= 1)

    def test_one_big_day_counts_as_a_few_pieces(self):
        self.assertEqual(stock_policy.recent_weight(50, 0), stock_policy.DAY_CAP)
        self.assertAlmostEqual(stock_policy.recent_weight(2, 30), 1.0)

    def test_the_reasons_read_like_sentences(self):
        self.assertEqual(stock_policy.why(14, 6), "Sold on 14 different days in a year, bought 6 times.")
        self.assertEqual(stock_policy.why(1, 0, asked=2), "Customers asked twice lately. Sold on one day in a year.")
        self.assertEqual(stock_policy.why(3, 1, last_sold="3 Nov 2025", days_since=60), "Sold on 3 different days in a year, bought once, but none since 3 Nov 2025.")
        for kind in stock_policy.QTY_WHY:
            self.assertTrue(stock_policy.qty_why(kind, 3).startswith("3 "))


class JudgementBase(V2Base):
    def setUp(self):
        super().setUp()
        with self.db.get_connection() as conn:
            for table in ("purchase_lines", "stock_aside", "stock_advice_log", "stock_action_log"):
                conn.execute(f"DELETE FROM {table}")
        stock_learning.reset_for_tests()

    def a(self, n):
        return self.item("CARA", n)

    def buy(self, name, qty, ago):
        self.counter += 1
        self.sql("INSERT INTO purchase_lines VALUES (?, ?, 'purchase', ?, ?, ?)", (f"b{self.counter:07x}", day(ago), name.upper(), name, qty))
        self.app_module._stock_mgmt_cache_clear()

    def a_year_of_records(self):
        """Long and fresh enough for the chance, made with a design no test looks at."""
        for ago in (360, 200, 3):
            self.sale(self.item("CARC", 9), 1, ago)
            self.buy(self.item("CARC", 9), 5, ago)
        self.in_stock(self.item("CARC", 9), 12)

    def steady(self, n):
        for ago in range(4, 340, 14):
            self.sale(self.a(n), 1, ago)
        for ago in range(10, 340, 40):
            self.buy(self.a(n), 2, ago)

    def post(self, status=200, **body):
        response = self.admin.post(BASE + "/draft", json=body)
        self.assertEqual(response.status_code, status, response.get_data(as_text=True))
        return response.get_json()

    def first(self, **params):
        return {r["item_name"]: r for r in self.get("first", **params)["rows"]}


class Verdicts(JudgementBase):
    def test_with_a_short_history_nothing_is_judged_and_the_plain_rule_stays(self):
        self.sale(self.a(1), 3, 10)
        self.sale(self.a(1), 1, 20)
        data = self.get("first")
        self.assertEqual((data["judged"], data["verdicts"]), (False, None))
        self.assertEqual([(r["chance"], r["verdict"], r["why"]) for r in data["rows"]], [(None, None, "")])

    def test_purchases_that_stopped_long_ago_are_not_judged_on(self):
        self.sale(self.a(1), 1, 360)
        self.buy(self.a(1), 1, 360)
        self.buy(self.a(1), 1, 60)
        self.assertFalse(self.get("first")["judged"])

    def test_the_likeliest_come_first_with_a_reason_and_a_count(self):
        self.a_year_of_records()
        self.steady(1)
        self.sale(self.a(2), 2, 70)                          # three pieces long ago, never bought
        self.sale(self.a(2), 1, 80)
        data = self.get("first")
        self.assertEqual(self.names(data), [self.a(1), self.a(2)])
        one, two = data["rows"]
        self.assertEqual((one["verdict"], two["verdict"]), ("now", "wait"))
        self.assertGreater(one["chance"], two["chance"])
        self.assertIn("different days in a year, bought", one["why"])
        self.assertEqual((one["qty_why"], one["suggested_qty"]), ("3 to replace.", 3))
        self.assertEqual(data["verdicts"], {"now": 1, "worth": 0, "wait": 1})
        self.post(action="add", item_name=self.a(1), qty=2)
        self.assertEqual(self.get("first")["verdicts"], {"now": 0, "worth": 0, "wait": 1})             # decided: not counted any more

    def test_an_all_year_seller_is_listed_below_the_setting_but_one_big_bill_is_not(self):
        self.a_year_of_records()
        for ago in range(20, 340, 20):
            self.sale(self.a(1), 1, ago)
            self.buy(self.a(1), 1, ago)
        self.setting(first_min_sold=10)
        self.sale(self.a(2), 60, 2)
        rows = self.first()
        self.assertIn(self.a(1), rows)
        self.assertLess(rows[self.a(1)]["sold"], 10)
        self.assertNotIn(self.a(2), rows)

    def test_a_design_with_enough_in_stock_is_not_listed(self):
        self.a_year_of_records()
        self.steady(1)
        self.in_stock(self.a(1), 2)
        self.assertEqual(self.first(), {})


class NotNow(JudgementBase):
    def setUp(self):
        super().setUp()
        for n in (1, 2):
            self.sale(self.a(n), 3, 10)
            self.sale(self.a(n), 1, 20)

    def test_it_leaves_every_list_and_comes_back_by_itself(self):
        answer = self.post(action="aside", item_name=self.a(1), reason="enough")
        self.assertEqual(answer["until"], day(-14))
        for section in ("first", "sold"):
            self.assertEqual(self.names(self.get(section)), [self.a(2)], section)
        self.assertEqual([(r["item_name"], r["reason"], r["until"]) for r in self.get("first")["aside"]], [(self.a(1), "enough", day(-14))])
        with mock.patch.object(self.app_module, "_stock_now_utc", return_value=NOW + timedelta(days=14)):
            self.app_module._stock_mgmt_cache_clear()
            self.assertEqual(sorted(self.names(self.get("sold"))), [self.a(1), self.a(2)])

    def test_put_back(self):
        self.post(action="aside", item_name=self.a(1), reason="stop")
        self.post(action="aside_undo", item_key=self.a(1))
        self.assertEqual((len(self.first()), self.get("first")["aside"]), (2, []))
        self.post(404, action="aside_undo", item_key=self.a(1))

    def test_bad_answers_are_refused(self):
        for reason in (None, "because", 3, ["enough"]):
            self.post(400, action="aside", item_name=self.a(1), reason=reason)
        self.post(400, action="aside", item_name="NO SUCH DESIGN", reason="enough")
        self.post(400, action="aside", reason="enough")
        self.assertIn(self.dealer.post(BASE + "/draft", json={"action": "aside", "item_name": self.a(1), "reason": "stop"}).status_code, (302, 401, 403))
        self.assertEqual(len(self.first()), 2)


class Asked(JudgementBase):
    def test_a_design_customers_ask_for_is_listed_even_if_it_never_sold(self):
        self.assertEqual(self.first(), {})
        self.assertTrue(self.post(action="asked", item_name=self.a(3))["known"])
        self.post(action="asked", item_name=self.a(3))
        row = self.first()[self.a(3)]
        self.assertEqual((row["asked"], row["sold"], row["why"]), (2, 0, "Customers asked twice lately."))
        self.in_stock(self.a(3), 1)
        self.assertEqual(self.first(), {})                                                             # it is there now
        self.post(action="asked_undo", item_name=self.a(3))
        self.post(action="asked_undo", item_name=self.a(3))
        self.post(404, action="asked_undo", item_name=self.a(3))

    def test_it_raises_the_chance(self):
        self.a_year_of_records()
        self.steady(1)
        self.sale(self.a(2), 2, 70)
        self.sale(self.a(2), 1, 80)
        before = self.first()[self.a(2)]["chance"]
        self.post(action="asked", item_name=self.a(2))
        self.assertGreater(self.first()[self.a(2)]["chance"], before)

    def test_a_name_the_site_does_not_know_is_kept_for_the_report_only(self):
        self.assertFalse(self.post(action="asked", item_name="  new   thar roxx mat ")["known"])
        self.assertEqual(self.first(), {})
        self.post(400, action="asked", item_name="x" * 81)
        self.post(400, action="asked", item_name="  ")
        with self.db.get_connection() as conn:
            text = stock_learning.format_report(dict(stock_learning.build_report(conn, NOW), advice={"episodes": 1, "first": "x", "last": "x", "by_list": {}}))
        self.assertIn("1x new thar roxx mat   (not a design the site knows)", text)


class AddAll(JudgementBase):
    def test_a_group_can_be_added_at_once_and_taken_back(self):
        self.post(action="add", item_name=self.a(1), qty=7)
        self.assertEqual(self.post(action="add_many", items=[{"item_name": self.a(n), "qty": n} for n in (1, 2, 3)])["added"], 2)
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "undo"}).status_code, 200)
        with self.db.get_connection() as conn:
            self.assertEqual([tuple(r) for r in conn.execute("SELECT item_key, qty FROM restock_draft")], [(self.a(1), 7)])     # what was there before stays


class Report(JudgementBase):
    def report(self, now):
        with self.db.get_connection() as conn:
            return stock_learning.build_report(conn, now)

    def test_the_chances_are_checked_against_what_happened(self):
        self.a_year_of_records()
        self.steady(1)
        self.steady(2)
        self.get("first")
        with self.db.get_connection() as conn:
            noted = conn.execute("SELECT chance_first, policy FROM stock_advice_log WHERE list = 'first'").fetchall()
        self.assertEqual(len(noted), 2)
        self.assertTrue(all(c >= 70 and p == stock_policy.VERSION for c, p in noted))
        self.buy(self.a(1), 2, -3)                            # one is restocked and sells, the other never comes
        self.sale(self.a(1), 1, -5)
        self.assertEqual(self.report(NOW)["chances"]["now"]["judged"], 0)                              # too early
        now = self.report(NOW + timedelta(days=31))["chances"]["now"]
        self.assertEqual((now["judged"], now["bought"], now["on_shelf"], now["sold"]), (2, 1, 1, 1))

    def test_set_aside_and_late_bills(self):
        self.sale(self.a(1), 3, 10)
        self.post(action="aside", item_name=self.a(1), reason="later")
        self.sale(self.a(1), 1, -4)
        rows = [("a" * 8, day(1), "purchase", "X", "X", 1), ("b" * 8, day(5), "purchase", "X", "X", 1), ("c" * 8, day(9), "purchase", "X", "X", 1),
                ("d" * 8, day(300), "purchase", "X", "X", 1)]
        with self.db.get_connection() as conn:
            conn.execute("INSERT INTO purchase_lines VALUES (?, ?, ?, ?, ?, ?)", rows[0])
            late = self.app_module._stock_new_bills(conn, rows, day(400), day(0))
            self.assertEqual(late, {"bills": 2, "days_late": 9, "most": 9})                            # one known already, one old history
            self.assertIsNone(self.app_module._stock_new_bills(conn, rows[:1], day(400), day(0)))
            stock_learning.log_action(conn, "bills", qty=2, detail=late, now=NOW)
        report = self.report(NOW + timedelta(days=40))
        self.assertEqual(report["set_aside"], {"later": {"count": 1, "sold_after": 1}})
        self.assertEqual(report["late_bills"], {"bills": 2, "median_days": 9, "most": 9})


class TrainingTool(unittest.TestCase):
    def test_it_learns_that_steady_sellers_sell_again(self):
        """On made-up books (half the designs sell every week, half once in months) the tool runs and learns weights that rank them."""
        from datetime import date
        from tools import stock_policy_train
        path = os.path.join(tempfile.mkdtemp(prefix="policy_"), "copy.db")
        conn = sqlite3.connect(path)
        for table in ("sales_lines", "purchase_lines"):
            conn.execute(f"CREATE TABLE {table} (voucher_key TEXT, day TEXT, kind TEXT, item_key TEXT, item_name TEXT, qty INTEGER)")
        conn.execute("CREATE TABLE stock_state (item_key TEXT, item_name TEXT, qty INTEGER, updated_at_utc TEXT)")
        start = date(2025, 4, 1)
        for n in range(30):
            gap = 9 if n % 2 else 110
            conn.execute("INSERT INTO stock_state VALUES (?, ?, 9, 'x')", (f"D{n}", f"D{n}"))
            for ago in range(n % 9, 600, gap):
                conn.execute("INSERT INTO sales_lines VALUES ('v', ?, 'sale', ?, ?, 1)", ((start + timedelta(days=ago)).isoformat(), f"D{n}", f"D{n}"))
            for ago in range(0, 600, gap * 3):
                conn.execute("INSERT INTO purchase_lines VALUES ('v', ?, 'purchase', ?, ?, 3)", ((start + timedelta(days=ago)).isoformat(), f"D{n}", f"D{n}"))
        conn.commit()
        conn.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(stock_policy_train.main(path), 0)
        self.assertIn("WEIGHTS FROM EVERYTHING", out.getvalue())
        self.assertIn("BY VERDICT", out.getvalue())


if __name__ == "__main__":
    unittest.main()
