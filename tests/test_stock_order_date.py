"""Stock Management: the day an order was placed, what the purchase records show since that day, the "keep it on the order
list?" question, and ordered designs leaving Needs restocking."""
import unittest

from tests import test_stock_import
from tests.test_stock_needs_v2 import BASE, V2Base, day


class OrderDates(V2Base):
    a, preview, save, line, ordered_tab = (getattr(test_stock_import.Importing, name) for name in ("a", "preview", "save", "line", "ordered_tab"))

    def bought(self, n, qty, ago):
        self.sql("INSERT INTO purchase_lines VALUES (?, ?, 'purchase', ?, ?, ?)",
                 (f"p{n:03x}{ago:04x}", day(ago), self.a(n).upper(), self.a(n), qty))

    def act(self, **body):
        return self.admin.post(BASE + "/orders", json=body)

    def rows(self):
        with self.db.get_connection() as conn:
            return [tuple(r) for r in conn.execute("SELECT item_key, qty_ordered, status, qty_received FROM restock_orders ORDER BY id")]

    def listed(self, n, qty=3, added="2026-03-01T05:00:00"):
        self.sql("INSERT INTO restock_draft (item_key, item_name, qty, note, added_at_utc) VALUES (?, ?, ?, NULL, ?)", (self.a(n), self.a(n), qty, added))

    def draft_keys(self):
        with self.db.get_connection() as conn:
            return [r[0] for r in conn.execute("SELECT item_key FROM restock_draft ORDER BY item_key")]

    def test_a_date_given_for_the_file_replaces_its_dates_and_is_checked_against_purchases(self):
        import base64
        self.bought(1, 2, 10)
        content = base64.b64encode(test_stock_import.workbook([["Item", "Quantity"], [self.a(1), 2]])).decode()
        post = lambda **extra: self.admin.post(BASE + "/import", json=dict({"action": "preview", "file": content}, **extra))
        self.assertEqual(post().get_json()["lines"][0]["arrived_qty"], 0)                      # read as ordered today
        line = post(ordered_on=day(15)).get_json()["lines"][0]
        self.assertEqual((line["ordered_on"], line["arrived_qty"], line["arrived_on"]), (day(15), 2, day(10)))
        for bad in ("2027-01-01", "yesterday", "2019-05-05"):
            self.assertEqual(post(ordered_on=bad).status_code, 400, bad)

    def test_an_unusual_quantity_and_an_old_date_are_pointed_out(self):
        self.bought(1, 2, 200)
        warnings = self.preview([["Item", "Quantity", "Ordered on"], [self.a(1), 40, "01/10/2025"]]).get_json()["lines"][0]["warnings"]
        self.assertIn("usually bought", warnings[0])
        self.assertIn("days old", warnings[1])

    def test_importing_records_what_already_came_and_undo_removes_it(self):
        self.bought(1, 5, 4)
        self.bought(2, 1, 4)
        lines = [dict(self.line(self.a(1), 5, day(9)), record_arrived=True), dict(self.line(self.a(2), 3, day(9)), record_arrived=True),
                 self.line(self.a(3), 1, day(9))]
        answer = self.save(lines).get_json()
        self.assertEqual((answer["imported"], answer["received"]), (3, 2))
        self.assertEqual(self.rows(), [(self.a(1), 5, "received", 5), (self.a(2), 2, "ordered", None), (self.a(3), 1, "ordered", None),
                                       (self.a(2), 1, "received", 1)])
        again = self.preview([["Item", "Quantity", "Ordered on"], [self.a(1), 5, day(9)]]).get_json()["lines"][0]
        self.assertTrue(again["already_received"])
        self.assertEqual(self.act(action="undo").status_code, 200)
        self.assertEqual(self.rows(), [])

    def test_the_order_date_can_be_changed_and_undone(self):
        self.bought(1, 2, 6)
        self.save([self.line(self.a(1), 2), self.line(self.a(2), 1)])                          # imported today, placed earlier
        self.assertEqual([o["bought_qty"] for o in self.ordered_tab()["open"]], [0, 0])
        self.assertEqual(self.act(action="ordered_on", **{"from": day(0)}, ordered_on=day(8)).get_json()["changed"], 2)
        tab = self.ordered_tab()
        self.assertEqual([(o["ordered_on"], o["bought_qty"]) for o in tab["open"]], [(day(8), 2), (day(8), 0)])
        first = tab["open"][0]["id"]
        self.assertEqual(self.act(action="ordered_on", id=first, ordered_on=day(3)).get_json()["changed"], 1)
        self.assertEqual({o["id"]: o["bought_qty"] for o in self.ordered_tab()["open"]}[first], 0)     # bought before this date
        self.assertEqual(self.act(action="undo").status_code, 200)
        self.assertEqual({o["id"]: o["ordered_on"] for o in self.ordered_tab()["open"]}[first], day(8))
        for bad in (None, "2027-01-01", "soon"):
            self.assertEqual(self.act(action="ordered_on", id=first, ordered_on=bad).status_code, 400, bad)
        self.assertEqual(self.act(action="ordered_on", id=999, ordered_on=day(1)).status_code, 404)

    def test_part_and_whole_arrivals_are_recorded_once_each_and_undone(self):
        self.save([self.line(self.a(1), 3, day(9)), self.line(self.a(1), 3, day(8))])
        self.bought(1, 4, 2)
        older, newer = self.ordered_tab()["open"][::-1]
        self.assertEqual((older["bought_qty"], newer["bought_qty"]), (3, 1))                  # four pieces, oldest filled first
        self.assertEqual(self.act(action="purchased", id=newer["id"]).get_json()["received"], 1)
        self.assertEqual(self.rows(), [(self.a(1), 3, "ordered", None), (self.a(1), 2, "ordered", None), (self.a(1), 1, "received", 1)])
        self.assertEqual(self.act(action="undo").status_code, 200)
        self.assertEqual(self.rows(), [(self.a(1), 3, "ordered", None), (self.a(1), 3, "ordered", None)])
        self.assertEqual(self.act(action="purchased", id=older["id"]).get_json()["received"], 3)
        self.assertEqual({o["id"]: o["bought_qty"] for o in self.ordered_tab()["open"]}, {newer["id"]: 1})
        self.assertEqual(self.act(action="undo").status_code, 200)
        self.assertEqual([r[2] for r in self.rows()], ["ordered", "ordered"])

    def test_nothing_bought_cannot_be_recorded(self):
        self.save([self.line(self.a(1), 2)])
        order_id = self.ordered_tab()["open"][0]["id"]
        self.assertEqual(self.act(action="purchased", id=order_id).status_code, 409)

    def test_an_ordered_design_still_on_the_order_list_is_asked_about_until_answered(self):
        self.listed(1)
        self.listed(2)
        self.listed(3)
        self.save([self.line(self.a(1), 2), self.line(self.a(2), 1)])
        asked = self.ordered_tab()["also_on_list"]
        self.assertEqual([(r["item_name"], r["list_qty"], r["ordered_qty"]) for r in asked], [(self.a(1), 3, 2), (self.a(2), 3, 1)])
        self.assertEqual(self.act(action="keep_listed", item_keys=[self.a(1)]).get_json()["kept"], 1)
        self.assertEqual([r["item_name"] for r in self.ordered_tab()["also_on_list"]], [self.a(2)])
        self.assertEqual(self.act(action="unlist", item_keys=[self.a(2)]).get_json()["removed"], 1)
        self.assertEqual(self.draft_keys(), [self.a(1), self.a(3)])
        self.assertEqual(self.act(action="undo").status_code, 200)
        self.assertEqual(self.draft_keys(), [self.a(1), self.a(2), self.a(3)])
        self.save([self.line(self.a(1), 4)])                                                  # ordered again: asked again
        self.assertIn(self.a(1), [r["item_name"] for r in self.ordered_tab()["also_on_list"]])
        self.assertEqual(self.act(action="unlist", item_keys=[self.a(3)]).status_code, 409)   # not ordered: never removed this way

    def needs(self, section="sold", **extra):
        self.app_module._stock_mgmt_cache_clear()
        return self.admin.get(BASE + "/data", query_string=dict({"tab": "needs", "section": section}, **extra)).get_json()

    def test_the_quantity_is_what_went_out_and_did_not_come_back(self):
        for n, sales in ((1, [(ago, 1) for ago in range(5, 65, 5)]), (2, [(ago, 1) for ago in (5, 20, 40, 60, 80)]), (3, [(5, 30), (9, 1), (12, 1)])):
            for ago, qty in sales:                                    # 12 sold one by one; 5 sold; one big bill and two single sales
                self.sale(self.a(n), qty, ago)
            for ago in (90, 60, 30):
                self.bought(n, 1, ago)                                # the one 90 days ago lies outside the period
        self.bought(9, 1, 1)                                          # the records cover the whole period
        self.sale(self.a(9), 1, 100)
        got = {r["item_name"]: r["suggested_qty"] for r in self.needs()["rows"]}
        self.assertEqual(got, {self.a(1): 10, self.a(2): 3, self.a(3): 24})

    def test_a_search_says_when_the_design_is_ordered(self):
        self.sale(self.a(1), 2, 10)
        self.sale(self.a(2), 2, 10)
        self.save([self.line(self.a(1), 2)])
        self.assertEqual((self.needs(q=self.a(1))["ordered_hidden"], self.needs(q=self.a(2))["ordered_hidden"]), (1, 0))

    def test_late_purchase_records_are_pointed_out(self):
        self.assertIsNone(self.needs()["purchases_behind"])            # no records at all is said elsewhere
        self.bought(1, 1, 7)
        self.assertEqual(self.needs()["purchases_behind"], day(7))
        self.bought(1, 1, 2)
        self.assertIsNone(self.needs()["purchases_behind"])

    def test_a_received_order_without_a_bill_since_the_order_is_pointed_out(self):
        self.save([self.line(self.a(1), 1, day(6)), self.line(self.a(2), 1, day(6))])
        self.bought(1, 1, 9)                                           # an earlier delivery, entered late
        self.bought(2, 1, 5)
        self.sql("UPDATE restock_orders SET status = 'received', qty_received = 1, received_at_utc = ?", (day(4) + "T06:30:00",))
        flags = lambda: {o["item_name"]: o["no_bill"] for o in self.ordered_tab()["recent"]}
        self.assertEqual(flags(), {self.a(1): False, self.a(2): False})                       # the records do not reach that day yet
        self.bought(3, 1, 1)
        self.assertEqual(flags(), {self.a(1): True, self.a(2): False})

    def test_an_ordered_design_leaves_needs_restocking(self):
        self.sale(self.a(1), 2, 10)
        self.sale(self.a(2), 2, 10)
        sold = lambda: self.admin.get(BASE + "/data", query_string={"tab": "needs", "section": "sold"}).get_json()
        self.assertEqual(len(sold()["rows"]), 2)
        self.save([self.line(self.a(1), 2)])
        answer = sold()
        self.assertEqual(([r["item_name"] for r in answer["rows"]], answer["totals"]["sold"], answer["ordered_hidden"]), ([self.a(2)], 1, 1))


if __name__ == "__main__":
    unittest.main()
