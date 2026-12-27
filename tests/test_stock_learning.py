"""The stock page's learning log: what the page advised, what the admin did with it, and the report that joins them with
what happened afterwards. It must never get in the way of the page."""
import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest import mock

import stock_learning
from tests.test_stock_needs_v2 import BASE, NOW, V2Base

TABLES = ("stock_advice_log", "stock_action_log")


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


class LearningBase(V2Base):
    def setUp(self):
        super().setUp()
        with self.db.get_connection() as conn:
            for table in TABLES + ("purchase_lines",):
                conn.execute(f"DELETE FROM {table}")
        stock_learning.reset_for_tests()

    def repeat(self, name, units, days_ago):
        """`units` sold on two different days, the later one `days_ago`: steady selling."""
        self.sale(name, units - 1, days_ago)
        self.sale(name, 1, days_ago + 1)

    def rows(self, statement, args=()):
        with self.db.get_connection() as conn:
            return [tuple(row) for row in conn.execute(statement, args).fetchall()]

    def actions(self, action=None):
        sql = "SELECT action, item_key, qty, detail FROM stock_action_log" + (" WHERE action = ?" if action else "") + " ORDER BY id"
        return [(a, k, q, json.loads(d) if d else None) for a, k, q, d in self.rows(sql, (action,) if action else ())]

    def open_needs(self, **params):
        return self.get("first", **params)

    def draft(self, **body):
        response = self.admin.post(BASE + "/draft", json=body)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()


class Advice(LearningBase):
    def test_opening_the_needs_tab_notes_what_the_lists_advise(self):
        a1 = self.item("CARA", 1)
        self.repeat(a1, 4, 10)                                                    # none left, sold 4 on two days: Order first and Sold out
        self.open_needs()
        rows = {(r[0], r[1]): r for r in self.rows(
            "SELECT item_key, list, in_stock_first, sold_first, suggested_first, ended_utc, first_seen_utc FROM stock_advice_log")}
        self.assertIn((a1.upper(), "first"), rows)
        self.assertIn((a1.upper(), "sold"), rows)
        key, lst, in_stock, sold, suggested, ended, first_seen = rows[(a1.upper(), "first")]
        self.assertEqual((in_stock, sold, ended), (0, 4, None))
        self.assertGreaterEqual(suggested, 1)
        self.assertEqual(first_seen, stamp(NOW))

    def test_it_is_noted_at_most_every_twenty_minutes(self):
        self.repeat(self.item("CARA", 1), 4, 10)
        self.open_needs()
        self.repeat(self.item("CARA", 2), 4, 10)
        self.open_needs()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM stock_advice_log WHERE item_key = ?", (self.item("CARA", 2).upper(),)), [(0,)])
        stock_learning.reset_for_tests()                                          # as if 20 minutes had gone by
        self.open_needs()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM stock_advice_log WHERE item_key = ?", (self.item("CARA", 2).upper(),)), [(2,)])

    def test_an_episode_continues_while_listed_and_ends_when_it_leaves(self):
        a1, a2 = self.item("CARA", 1), self.item("CARA", 2)
        self.repeat(a1, 4, 10)
        self.repeat(a2, 4, 10)
        self.open_needs()
        self.in_stock(a1, 5)                                                      # restocked: leaves every list
        stock_learning.reset_for_tests()
        later = NOW + timedelta(hours=5)
        with mock.patch.object(self.app_module, "_stock_now_utc", return_value=later):
            self.open_needs()
        one = self.rows("SELECT list, first_seen_utc, last_seen_utc, ended_utc FROM stock_advice_log WHERE item_key = ? ORDER BY list", (a1.upper(),))
        self.assertTrue(one and all(r[3] == stamp(later) for r in one), one)
        two = self.rows("SELECT first_seen_utc, last_seen_utc, ended_utc FROM stock_advice_log WHERE item_key = ? AND list = 'first'", (a2.upper(),))
        self.assertEqual(two, [(stamp(NOW), stamp(later), None)])                  # one episode, not two

    def test_an_empty_answer_does_not_end_the_open_episodes(self):
        a1 = self.item("CARA", 1)
        self.repeat(a1, 4, 10)
        self.open_needs()
        with self.db.get_connection() as conn:
            result = stock_learning.note_advice(conn, [], NOW + timedelta(hours=1))
        self.assertEqual(result["ended"], 0)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM stock_advice_log WHERE ended_utc IS NOT NULL"), [(0,)])

    def test_old_rows_are_pruned(self):
        old = stamp(NOW - timedelta(days=stock_learning.RETENTION_DAYS + 5))
        with self.db.get_connection() as conn:
            conn.execute("INSERT INTO stock_advice_log (item_key, list, first_seen_utc, last_seen_utc) VALUES ('X', 'first', ?, ?)", (old, old))
            conn.execute("INSERT INTO stock_action_log (at_utc, action) VALUES (?, 'view')", (old,))
        self.repeat(self.item("CARA", 1), 4, 10)
        self.open_needs()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM stock_advice_log WHERE item_key = 'X'"), [(0,)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM stock_action_log WHERE at_utc = ?", (old,)), [(0,)])


class Actions(LearningBase):
    def setUp(self):
        super().setUp()
        self.a1, self.a2 = self.item("CARA", 1), self.item("CARA", 2)
        self.repeat(self.a1, 4, 10)
        self.open_needs()                                                         # the page now advises a1 (Order first)
        self.suggested = self.get("first")["rows"][0]["suggested_qty"]

    def test_adding_an_advised_design_records_the_suggestion_next_to_the_choice(self):
        self.draft(action="add", item_name=self.a1, qty=self.suggested + 2)
        (action, key, qty, detail), = self.actions("add")
        self.assertEqual((key, qty), (self.a1.upper(), self.suggested + 2))
        self.assertEqual(detail["list"], "first")
        self.assertEqual((detail["suggested"], detail["in_stock"], detail["sold"]), (self.suggested, 0, 4))

    def test_adding_a_design_the_page_did_not_advise_says_so(self):
        self.draft(action="add", item_name=self.a2, qty=3)
        (action, key, qty, detail), = self.actions("add")
        self.assertEqual((key, qty, detail), (self.a2.upper(), 3, {"list": None}))

    def test_change_of_quantity_and_removal_are_recorded(self):
        self.draft(action="add", item_name=self.a1, qty=2)
        self.draft(action="update", item_key=self.a1, qty=5)
        self.draft(action="update", item_key=self.a1, note="for Sunday")          # a note is not a quantity change
        self.draft(action="remove", item_key=self.a1)
        self.assertEqual([(a, q, d) for a, k, q, d in self.actions() if a in ("update_qty", "remove")],
                         [("update_qty", 5, {"was": 2}), ("remove", 5, None)])

    def test_add_many_records_only_the_designs_that_were_new(self):
        self.draft(action="add", item_name=self.a1, qty=2)
        self.draft(action="add_many", items=[{"item_name": self.a1, "qty": 9}, {"item_name": self.a2, "qty": 4}])
        many = self.actions("add_many")
        self.assertEqual([(k, q) for a, k, q, d in many], [(self.a2.upper(), 4)])

    def test_placing_receiving_and_undoing_orders_are_recorded(self):
        self.draft(action="add", item_name=self.a1, qty=2)
        placed = self.admin.post(BASE + "/orders", json={"action": "place", "all": True, "expected_date": "2026-03-30"})
        self.assertEqual(placed.status_code, 200, placed.get_data(as_text=True))
        order_id = self.rows("SELECT id FROM restock_orders")[0][0]
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "receive", "id": order_id, "qty_received": 1}).status_code, 200)
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "undo"}).status_code, 200)
        self.assertEqual([(a, d) for a, k, q, d in self.actions() if a.startswith("order_")],
                         [("order_place", {"ordered": 1, "all": True}), ("order_receive", {"id": order_id}), ("order_undo", {"undone": "receive"})])

    def test_settings_and_exports_are_recorded(self):
        self.setting(min_sold=3)
        self.assertEqual(self.admin.get(BASE + "/export", query_string={"what": "order"}).status_code, 200)
        self.assertEqual([(a, d) for a, k, q, d in self.actions() if a in ("settings", "export")], [("settings", {"min_sold": 3}), ("export", {"what": "order"})])

    def test_views_and_searches_are_collapsed(self):
        self.get("sold")
        self.get("sold")                                                          # the same view again: not a second row
        self.get("last")
        views = [d for a, k, q, d in self.actions("view")]
        self.assertEqual([v["section"] for v in views if v["tab"] == "needs"], ["first", "sold", "last"])      # each view once
        for text in ("c", "ca", "cara", "cara item 00"):                          # type-ahead
            self.get("sold", q=text)
        searches = self.actions("search")
        self.assertEqual(len(searches), 1)
        self.assertEqual(searches[0][3], {"tab": "needs", "q": "cara item 00"})

    def test_the_log_never_breaks_the_page(self):
        with mock.patch.object(stock_learning, "log_action", side_effect=RuntimeError("disk full")), \
             mock.patch.object(stock_learning, "note_advice", side_effect=RuntimeError("disk full")):
            self.draft(action="add", item_name=self.a1, qty=2)
            self.draft(action="update", item_key=self.a1, qty=3)
            self.draft(action="remove", item_key=self.a1)
            stock_learning.reset_for_tests()
            self.assertEqual(self.get("first", q="cara")["tab"], "needs")
            self.assertEqual(self.admin.get(BASE + "/export", query_string={"what": "order"}).status_code, 200)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_draft"), [(0,)])


class Report(LearningBase):
    def episode(self, name, lst, days_ago, in_stock=0, sold=4, suggested=2):
        at = stamp(NOW - timedelta(days=days_ago))
        with self.db.get_connection() as conn:
            conn.execute("INSERT INTO stock_advice_log (item_key, item_name, list, first_seen_utc, last_seen_utc, in_stock_first, in_stock_last, "
                         "sold_first, sold_last, suggested_first, suggested_last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                         (name.upper(), name, lst, at, at, in_stock, in_stock, sold, sold, suggested, suggested))

    def act(self, name, days_ago, qty, detail=None, action="add"):
        with self.db.get_connection() as conn:
            conn.execute("INSERT INTO stock_action_log (at_utc, action, item_key, qty, detail) VALUES (?, ?, ?, ?, ?)",
                         (stamp(NOW - timedelta(days=days_ago)), action, name.upper(), qty, json.dumps(detail) if detail else None))

    def order(self, name, days_ago, qty, received_days_ago=None, qty_received=None, expected=None):
        with self.db.get_connection() as conn:
            conn.execute("INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, received_at_utc, qty_received) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (name.upper(), name, qty, stamp(NOW - timedelta(days=days_ago)), expected, "received" if received_days_ago is not None else "ordered",
                          stamp(NOW - timedelta(days=received_days_ago)) if received_days_ago is not None else None, qty_received))

    def report(self):
        with self.db.get_connection() as conn:
            return stock_learning.build_report(conn, NOW)

    def test_an_empty_log_says_so(self):
        text = stock_learning.format_report(self.report())
        self.assertIn("has not noted any advice yet", text)

    def test_follow_through_ignored_sales_and_unadvised_orders(self):
        names = [self.item("CARA", n) for n in range(1, 6)]
        self.episode(names[0], "first", 20, sold=9)                               # advised, put on the list after 2 days: handled
        self.act(names[0], 18, 3, {"list": "first", "suggested": 3})
        self.episode(names[1], "first", 20, sold=3)                               # advised, nothing done, and it sold meanwhile
        self.sale(names[1], 2, 15)
        self.episode(names[2], "first", 1)                                        # too new to judge
        self.order(names[3], 5, 4)                                                # ordered with no advice at all
        self.act(names[4], 19, 6, {"list": "first", "suggested": 3})              # a quantity twice the suggestion (not advised in the table: still counted)
        report = self.report()
        first = report["follow_through"]["first"]
        self.assertEqual((first["judged"], first["handled"], first["ignored"]), (2, 1, 1))
        self.assertAlmostEqual(first["median_days_to_handle"], 2.0, places=1)
        self.assertEqual((first["ignored_with_sales"], first["units_sold_while_ignored"]), (1, 2))
        self.assertEqual((first["median_sold_handled"], first["median_sold_ignored"]), (9, 3))
        self.assertEqual(report["ordered_without_advice"]["unadvised"], 1)
        self.assertEqual(report["ordered_without_advice"]["top"], [(names[3], 4)])
        self.assertEqual(report["quantities"]["judged"], 2)
        self.assertEqual((report["quantities"]["same"], report["quantities"]["more"]), (1, 1))

    def test_deliveries_and_lead_times(self):
        a, b, c = (self.item("CARA", n) for n in (1, 2, 3))
        self.episode(a, "first", 40)
        self.order(a, 20, 4, received_days_ago=10, qty_received=4, expected="2026-03-08")      # 10 days; arrived 2 days after the expected date (10 Mar)
        self.order(b, 20, 4, received_days_ago=12, qty_received=3, expected="2026-03-12")      # short; 8 days; on time (8 Mar vs 12 Mar)
        self.order(c, 20, 4, received_days_ago=10, qty_received=6)
        d = self.report()["deliveries"]
        self.assertEqual((d["received"], d["same"], d["short"], d["more"]), (3, 1, 1, 1))
        self.assertEqual(d["median_lead_days"], 10.0)
        self.assertEqual((d["with_expected"], d["on_time"]), (2, 1))

    def test_the_text_report_reads_in_plain_words(self):
        a = self.item("CARA", 1)
        self.episode(a, "first", 20, sold=9)
        self.act(a, 19, 3, {"list": "first", "suggested": 3})
        self.act(a, 19, 3, action="view")
        text = stock_learning.format_report(self.report())
        for phrase in ("WAS THE ADVICE USED?", "Order first", "1 handled (100%)", "ORDERED WITHOUT THE PAGE ADVISING IT", "QUANTITY", "DELIVERIES", "same 100%"):
            self.assertIn(phrase, text)

    def test_the_report_page_is_admin_only_plain_text(self):
        self.episode(self.item("CARA", 1), "first", 20)
        response = self.admin.get(BASE + "/learning_report")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.mimetype == "text/plain")
        self.assertIn("STOCK PAGE LEARNING REPORT", response.get_data(as_text=True))
        self.assertEqual(self.dealer.get(BASE + "/learning_report").status_code, 403)
        self.assertEqual(self.anon.get(BASE + "/learning_report").status_code, 401)

    def test_the_command_line_report_reads_a_database_file_without_changing_it(self):
        import database
        from tools import stock_learning_report
        handle, path = tempfile.mkstemp(suffix=".db")
        os.close(handle)
        try:
            conn = sqlite3.connect(path)
            for ensure in (database._ensure_stock_learning_schema, database._ensure_stock_mgmt_schema, database._ensure_sales_schema):
                ensure(conn)
            conn.commit()
            conn.close()
            before = os.path.getsize(path), os.path.getmtime(path)
            out = io.StringIO()
            with redirect_stdout(out):
                code = stock_learning_report.main(["x", path])
            self.assertEqual(code, 0)
            self.assertIn("has not noted any advice yet", out.getvalue())
            self.assertEqual((os.path.getsize(path), os.path.getmtime(path)), before)
            with redirect_stdout(io.StringIO()) as out2:
                self.assertEqual(stock_learning_report.main(["x", path + ".missing"]), 2)
            self.assertIn("No such file", out2.getvalue())
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
