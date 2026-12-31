"""One out, one in: what went out and is neither back nor on order is "To replace"; it leaves by itself and returns with the next sale."""
import unittest

import stock_policy
from tests.test_stock_judgement import JudgementBase
from tests.test_stock_needs_v2 import BASE, day


class ReplaceBase(JudgementBase):
    def setUp(self):
        super().setUp()
        filler = self.item("CARC", 9)                    # purchase records over the whole window, all of it replaced
        self.sale(filler, 1, 120); self.buy(filler, 9, 119); self.buy(filler, 1, 0)

    def order(self, n, qty, ago, status="ordered", got=None):
        self.sql("INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, status, received_at_utc, qty_received) VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (self.a(n).upper(), self.a(n), qty, day(ago) + "T06:30:00", status, day(ago - 1) + "T06:30:00" if got is not None else None, got))
        self.app_module._stock_mgmt_cache_clear()

    def left(self):
        return {r["item_name"]: r["to_replace"] for r in self.get("sold")["rows"]}


class OneOutOneIn(ReplaceBase):
    def test_everything_sold_is_listed_whatever_is_left_and_leaves_when_it_is_back(self):
        self.in_stock(self.a(1), 6)
        self.sale(self.a(1), 3, 20); self.sale(self.a(1), 1, 10)
        data = self.get("sold")
        row = data["rows"][0]
        self.assertEqual((data["one_for_one"], data["pieces"], row["to_replace"], row["suggested_qty"], row["in_stock"]), (True, 4, 4, 4, 6))
        self.assertEqual(row["qty_why"], "4 to replace.")
        self.buy(self.a(1), 3, 5)
        self.assertEqual(self.get("sold")["rows"][0]["qty_why"], "1 to replace.")
        self.buy(self.a(1), 1, 4)
        self.assertEqual(self.left(), {})
        self.sale(self.a(1), 1, 2)
        self.assertEqual(self.left(), {self.a(1): 1})

    def test_buying_extra_does_not_hide_a_later_sale_and_a_customer_return_counts(self):
        self.sale(self.a(1), 1, 30); self.buy(self.a(1), 10, 25); self.sale(self.a(1), 2, 10)
        self.sale(self.a(2), 2, 10); self.sale(self.a(2), 1, 8, kind="return")
        self.sale(self.a(3), 1, 10); self.sale(self.a(3), 1, 8, kind="return")
        self.assertEqual(self.left(), {self.a(1): 2, self.a(2): 1})

    def test_an_order_answers_what_went_out_and_only_a_later_sale_brings_it_back(self):
        self.sale(self.a(1), 3, 20)
        self.order(1, 2, 10)                                                  # fewer on purpose: not asked about again
        data = self.get("sold")
        self.assertEqual((data["rows"], data["ordered_hidden"]), ([], 1))
        self.sale(self.a(1), 1, 5)
        data = self.get("sold")
        row = data["rows"][0]
        self.assertEqual((row["to_replace"], row["sold_after_order"], row["qty_why"], data["ordered_hidden"]),
                         (1, True, "1 more sold since you ordered.", 0))
        self.buy(self.a(1), 2, 3)                                             # the order's own goods: the later sale is still open
        self.assertEqual(self.left(), {self.a(1): 1})
        self.buy(self.a(1), 1, 2)
        self.assertEqual(self.left(), {})

    def test_a_sale_on_the_day_of_the_order_is_not_lost(self):
        self.sale(self.a(1), 2, 20); self.sale(self.a(1), 1, 10)
        self.order(1, 2, 10)
        self.assertEqual(self.left(), {self.a(1): 1})
        self.sale(self.a(2), 2, 20); self.sale(self.a(2), 1, 10)
        self.order(2, 3, 10)
        self.assertNotIn(self.a(2), self.left())

    def test_a_short_delivery_leaves_the_rest_and_a_cancelled_order_all_of_it(self):
        self.sale(self.a(1), 5, 20); self.order(1, 5, 10, "received", 2); self.buy(self.a(1), 2, 9)
        self.sale(self.a(2), 2, 20); self.order(2, 2, 10, "cancelled")
        self.assertEqual(self.left(), {self.a(1): 3, self.a(2): 2})

    def test_an_order_from_before_the_period_still_waits_for_its_goods(self):
        self.order(1, 2, 100); self.sale(self.a(1), 1, 10); self.buy(self.a(1), 2, 5)
        self.assertEqual(self.left(), {self.a(1): 1})

    def test_without_complete_purchase_records_the_old_rule_stays(self):
        self.sql("DELETE FROM purchase_lines")
        self.in_stock(self.a(1), 5); self.sale(self.a(1), 3, 10); self.sale(self.a(2), 3, 10)
        data = self.get("sold")
        self.assertEqual((data["one_for_one"], data["pieces"], self.names(data)), (False, None, [self.a(2)]))

    def test_not_now_takes_it_off(self):
        self.sale(self.a(1), 1, 10)
        self.post(action="aside", item_name=self.a(1), reason="later")
        self.assertEqual(self.left(), {})


class BothRulesTogether(ReplaceBase):
    def test_the_usual_quantity_is_added_only_for_a_design_to_order_now(self):
        self.a_year_of_records()
        for ago in range(4, 340, 14):
            self.sale(self.a(1), 1, ago)
        for ago in range(3, 340, 40):
            self.buy(self.a(1), 4, ago)                                       # steady, just replaced, none left
        self.sale(self.a(1), 1, 1)
        self.sale(self.a(2), 1, 10); self.buy(self.a(2), 6, 200)              # sold once: only what went out
        rows = {r["item_name"]: r for r in self.get("sold")["rows"]}
        self.assertEqual((rows[self.a(1)]["verdict"], rows[self.a(1)]["to_replace"], rows[self.a(1)]["suggested_qty"]), ("now", 1, 4))
        self.assertTrue(rows[self.a(1)]["qty_why"].endswith("1 to replace; you usually buy 4."))
        self.assertEqual((rows[self.a(2)]["verdict"], rows[self.a(2)]["suggested_qty"]), ("wait", 1))
        self.assertEqual(self.names(self.get("sold")), [self.a(1), self.a(2)])                      # the likeliest first
        self.in_stock(self.a(1), 5)
        self.assertEqual({r["item_name"]: r["suggested_qty"] for r in self.get("sold")["rows"]}[self.a(1)], 1)       # plenty left: one for one

    def test_a_design_that_only_customers_asked_for_does_not_claim_to_be_replaced(self):
        self.sale(self.a(1), 1, 200)
        self.post(action="asked", item_name=self.a(1))
        row = self.get("first")["rows"][0]
        self.assertEqual((row["item_name"], row["to_replace"], row["suggested_qty"], row["qty_why"]), (self.a(1), 0, 1, "1 is a careful start."))

    def test_the_words(self):
        why = stock_policy.replace_why
        self.assertEqual(why(93, 24), "93 to replace; 24 is a start, change it if you want more.")
        self.assertEqual(why(0, 1), "Already replaced; 1 extra, as it keeps selling.")
        self.assertEqual(why(0, 3), "Already replaced; you usually buy 3.")


class TheOrderList(ReplaceBase):
    def order_tab(self):
        return self.admin.get(BASE + "/data", query_string={"tab": "order"}).get_json()

    def test_goods_that_came_after_listing_can_be_taken_off_and_put_back(self):
        self.sale(self.a(1), 1, 10)
        self.post(action="add", item_name=self.a(1), qty=2)
        self.sql("INSERT INTO stock_events (day_ist, item_key, item_name, qty_before, qty_after, at_utc) VALUES (?, ?, ?, 0, 2, '2020-01-01T00:00:00')",
                 (day(0), self.a(1).upper(), self.a(1)))
        def item():
            self.app_module._stock_mgmt_cache_clear()                         # a stock push does this
            return self.order_tab()["groups"][0]["items"][0]
        self.assertEqual(item()["came_in"], 0)                                # it came before it was listed
        self.sql("UPDATE stock_events SET at_utc = '2099-01-01T00:00:00'")
        self.assertEqual(item()["came_in"], 2)
        act = lambda **body: self.admin.post(BASE + "/orders", json=body)
        self.assertEqual(act(action="unlist", item_keys=[self.a(1)]).status_code, 200)
        self.assertEqual(self.order_tab()["total_items"], 0)
        self.assertEqual(act(action="undo").status_code, 200)
        self.assertEqual(self.order_tab()["total_items"], 1)

    def test_listing_a_design_again_after_ordering_it_is_not_questioned(self):
        self.sale(self.a(1), 1, 10)
        self.order(1, 1, 5)
        self.sale(self.a(1), 1, 2)
        self.post(action="add", item_name=self.a(1), qty=1)
        asked = lambda: self.admin.get(BASE + "/data", query_string={"tab": "ordered"}).get_json()["also_on_list"]
        self.assertEqual(asked(), [])
        self.order(1, 1, 0)                                                   # a newer order: asked
        self.assertEqual(len(asked()), 1)


if __name__ == "__main__":
    unittest.main()
