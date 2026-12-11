"""Stock Management: the "Order first" list, the "sold again" figures learned from the sales history, suggested orders
that allow for what is in stock, and the order and filter of Slow stock."""
import unittest

from tests.test_stock_needs_v2 import BASE, V2Base, day


class OrderFirst(V2Base):
    def a(self, n, car="CARA"):
        return self.item(car, n)

    def repeat(self, name, units, days_ago):
        """`units` sold on two different days, the later one `days_ago`."""
        self.sale(name, units - 1, days_ago)
        self.sale(name, 1, days_ago + 1)

    def buy(self, name, qty, days_ago):
        self.counter += 1
        self.sql("INSERT INTO purchase_lines VALUES (?, ?, 'purchase', ?, ?, ?)", (f"p{self.counter:07x}", day(days_ago), name.upper(), name, qty))

    def test_it_needs_repeated_sales_and_one_piece_or_none(self):
        self.repeat(self.a(1), 3, 10)                                            # none left, sold 3: listed
        self.repeat(self.a(2), 3, 10); self.in_stock(self.a(2), 1)               # one left: listed
        self.repeat(self.a(3), 9, 10); self.in_stock(self.a(3), 2)               # two left: not urgent
        self.repeat(self.a(4), 2, 10)                                            # only sold 2
        self.repeat(self.a(5), 9, 120)                                           # sold, but not in the last 90 days
        self.repeat(self.a(6), 5, 10); self.sale(self.a(6), 3, 5, kind="return") # net 2
        data = self.get("first")
        self.assertEqual(self.names(data), [self.a(1), self.a(2)])
        self.assertEqual([(r["in_stock"], r["sold"], r["window_days"]) for r in data["rows"]], [(0, 3, 90), (1, 3, 90)])
        self.assertEqual(data["totals"]["first"], 2)

    def test_best_sellers_first_across_cars_and_ordered_ones_keep_their_place(self):
        self.repeat(self.a(1), 12, 10)
        self.repeat(self.a(2), 4, 10)
        self.repeat(self.a(1, "CARB"), 8, 10)
        self.repeat(self.a(2, "CARB"), 4, 2); self.in_stock(self.a(2, "CARB"), 1)  # same sales as CARA 2, but one is left
        self.assertEqual(self.names(self.get("first")), [self.a(1), self.a(1, "CARB"), self.a(2, "CARB"), self.a(2)])    # equal sales: the recent one first
        self.sql("INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc) VALUES (?, ?, 2, '2026-03-19T05:00:00')",
                 (self.a(1).upper(), self.a(1)))
        self.app_module._stock_mgmt_cache_clear()
        rows = self.get("first")["rows"]
        self.assertEqual([r["item_name"] for r in rows], [self.a(1), self.a(1, "CARB"), self.a(2, "CARB"), self.a(2)])     # the page greys it in place
        self.assertIsNotNone(rows[0]["open_order"])
        self.assertEqual([r["car"] for r in rows], ["CARA", "CARB", "CARB", "CARA"])

    def test_each_design_says_what_kind_of_product_it_is(self):
        kind = self.app_module._stock_kind
        cases = {("SWIFT 2018 ZXI 2713 (2553) BLACK", "SWIFT (08)(OLD)"): "Seat covers",
                 ("BALENO 22 BLACK-BLACK 7D MAT", "BALENO"): "Mats", ("CAR FLOORING -AMEO 6602(BLACK)", "AMEO FOOT MAT"): "Mats",
                 ("CURTAINS - SONET", "CURTAINS"): "Curtains", ("G-FOX SIZE-3", "BODYCOVER REFLECTION"): "Body covers",
                 ("RADAM LEATHER WRAP - CIAZ (BLACK)", "RADAM LEATHER WRAP"): "Steering covers",
                 ("JOPASU CAR DUSTER", "JOPASU"): "Accessories", ("DUSTER (WA) 2713(2553) BLACK", "DUSTER (WA)"): "Seat covers"}
        for (name, car), expected in cases.items():
            self.assertEqual(kind(name, car), expected, name)
        self.repeat(self.a(1), 5, 10)
        self.assertEqual(self.get("first")["rows"][0]["kind"], "Seat covers")

    def test_inside_a_group_recent_sales_count_more_than_old_ones(self):
        self.repeat(self.a(1), 5, 80)                                            # five units, all more than 80 days ago
        self.repeat(self.a(2), 5, 3)                                             # five units, this week
        self.repeat(self.a(3), 12, 85)                                           # a bigger seller, long ago: still in the bigger group
        self.assertEqual(self.names(self.get("first")), [self.a(3), self.a(2), self.a(1)])

    def test_designs_the_shop_reorders_often_come_first_when_sales_are_equal(self):
        for n in (1, 2):
            self.repeat(self.a(n), 5, 10)
        self.sale("FIRST", 1, 199); self.buy("FIRST", 1, 199)
        for days_ago in (150, 120, 90, 60, 30, 20):                              # bought on six different days
            self.buy(self.a(2), 6, days_ago)
        self.buy(self.a(1), 6, 40)                                               # bought once
        self.app_module._stock_mgmt_cache_clear()
        self.assertEqual(self.names(self.get("first")), [self.a(2), self.a(1)])

    def test_the_group_order_is_never_broken_by_the_score(self):
        self.repeat(self.a(1), 10, 70)                                           # 10 units, but long ago
        self.repeat(self.a(2), 9, 1)                                             # 9 units, yesterday
        rows = self.get("first")["rows"]
        self.assertEqual([r["item_name"] for r in rows], [self.a(1), self.a(2)])  # the page groups by units, so the 10+ group stays first

    def test_one_big_bill_is_not_steady_selling(self):
        self.sale(self.a(1), 40, 10)                                             # all on one day
        self.in_stock(self.a(2), 1); self.sale(self.a(2), 40, 10); self.sale(self.a(2), 40, 10)      # two bills, same day
        self.repeat(self.a(3), 3, 10)
        self.assertEqual(self.names(self.get("first")), [self.a(3)])
        sold = {r["item_name"]: r for r in self.get("sold")["rows"]}
        self.assertEqual((sold[self.a(1)]["repeat_90"], sold[self.a(1)]["again_percent"]), (False, None))
        self.assertEqual(self.names(self.get("last")), [self.a(2)])              # still on the other lists

    def test_the_minimum_is_a_setting_and_search_filters_it(self):
        self.repeat(self.a(1), 3, 10); self.repeat(self.a(1, "CARB"), 6, 10)
        self.assertEqual(self.names(self.get("first", q="cara")), [self.a(1)])
        self.setting(first_min_sold=5)
        self.assertEqual(self.names(self.get("first")), [self.a(1, "CARB")])
        for bad in (1, 51, "3"):
            self.assertEqual(self.admin.post(BASE + "/settings", json={"first_min_sold": bad}).status_code, 400, bad)

    def test_dealers_cannot_read_it(self):
        self.assertNotEqual(self.dealer.get(BASE + "/data", query_string={"tab": "needs", "section": "first"}).status_code, 200)


class SuggestedOrderAllowsForStock(V2Base):
    def row(self, name):
        return [r for r in self.get("first")["rows"] if r["item_name"] == name][0]

    def test_an_order_never_takes_a_design_above_the_most_the_shop_keeps(self):
        name = self.item("CARA", 1)
        self.sale(name, 11, 10); self.sale(name, 1, 11); self.in_stock(name, 1)
        self.assertEqual(self.row(name)["suggested_qty"], 2)                     # keeps 3, has 1
        self.setting(keep_max=5)
        self.assertEqual(self.row(name)["suggested_qty"], 3)                     # about a month of sales is 4, has 1
        self.setting(keep_max=1)
        self.assertEqual(self.row(name)["suggested_qty"], 1)                     # never suggests ordering nothing

    def test_the_usual_level_from_the_last_restock_counts_what_is_there(self):
        name = self.item("CARA", 1)
        self.sale(name, 11, 10); self.sale(name, 1, 11); self.in_stock(name, 1)
        self.event(name, 0, 2, 30)                                               # was last restocked to 2
        self.assertEqual(self.row(name)["suggested_qty"], 1)


class SoldAgain(V2Base):
    """30 designs that sell 4 every 30 days, and 30 that sold a single piece once, over 200 days."""
    cars = ["CARA"]
    items_per_car = 60

    def fill(self, regular=30, once=30, oldest=180):
        rows, number = [], 0
        for n in range(1, regular + 1):
            for ago in range(0, oldest + 1, 30):
                number += 1
                rows.append((f"{number:08x}", day(ago), "sale", self.item("CARA", n).upper(), self.item("CARA", n), 4))
        for n in range(31, 31 + once):
            number += 1
            rows.append((f"{number:08x}", day(120), "sale", self.item("CARA", n).upper(), self.item("CARA", n), 1))
        rows.append(("ffffffff", day(199), "sale", "OLDEST", "OLDEST", 1))       # how far back the history reaches
        with self.db.get_connection() as conn:
            conn.executemany("INSERT INTO sales_lines VALUES (?, ?, ?, ?, ?, ?)", rows)
        self.app_module._stock_mgmt_cache_clear()

    def groups(self, data):
        return {g["label"]: g["percent"] for g in data["sell_again"]["groups"]}

    def test_it_learns_how_often_each_kind_of_design_sold_again(self):
        self.fill()
        data = self.get("first")
        self.assertEqual(data["sell_again"]["dates"], 12)
        self.assertEqual((data["sell_again"]["past_days"], data["sell_again"]["days"]), (90, 30))
        got = self.groups(data)
        self.assertEqual((got["1"], got["10 or more"]), (0, 100))
        self.assertEqual((got["2"], got["3 or 4"], got["5 to 9"]), (None, None, None))      # too few cases to say
        self.assertEqual({r["again_percent"] for r in data["rows"]}, {100})

    def test_a_short_history_says_nothing(self):
        self.sale(self.item("CARA", 1), 5, 10); self.sale(self.item("CARA", 1), 5, 80)
        data = self.get("first")
        self.assertIsNone(data["sell_again"])
        self.assertIsNone(data["rows"][0]["again_percent"])

    def test_a_group_with_too_few_cases_gives_no_figure(self):
        self.fill(regular=30, once=3)                                            # 3 designs on 11 dates: 33 cases
        data = self.get("first")
        self.assertIsNone(self.groups(data)["1"])
        self.assertEqual(self.groups(data)["10 or more"], 100)

    def test_the_figures_follow_the_sales_when_they_change(self):
        self.fill()
        self.assertEqual(self.groups(self.get("first"))["1"], 0)
        # every one-off design sells again a fortnight after each past date that had counted it
        with self.db.get_connection() as conn:
            conn.executemany("INSERT INTO sales_lines VALUES (?, ?, 'sale', ?, ?, 1)",
                             [(f"{9000 + n * 100 + ago:08x}", day(ago), self.item("CARA", n).upper(), self.item("CARA", n))
                              for n in range(31, 61) for ago in (90, 62, 34, 6)])
        self.app_module._stock_mgmt_cache_clear()
        got = self.groups(self.get("first"))
        self.assertTrue(got["1"] is None or got["1"] > 50, got)

    def test_a_share_never_falls_as_sales_rise(self):
        never_falling = self.app_module._stock_never_falling
        self.assertEqual([round(x, 3) for x in never_falling([(0.5, 100), (0.3, 100), (0.9, 50)])], [0.4, 0.4, 0.9])
        self.assertEqual([round(x, 3) for x in never_falling([(0.2, 10), (0.6, 30), (0.1, 10), (0.5, 50)])], [0.2, 0.475, 0.475, 0.5])
        self.assertEqual([self.app_module._stock_again_group(u) for u in (1, 2, 3, 4, 5, 9, 10, 400)], [0, 1, 2, 2, 3, 3, 4, 4])


class SoldAgainWhenInStock(SoldAgain):
    """With purchases the stock on a past date can be rebuilt, and only dates with the design in stock are counted."""

    def buy(self, name, qty, days_ago):
        self.counter += 1
        self.sql("INSERT INTO purchase_lines VALUES (?, ?, 'purchase', ?, ?, ?)", (f"p{self.counter:07x}", day(days_ago), name.upper(), name, qty))

    def setUp(self):
        super().setUp()
        self.sql("DELETE FROM purchase_lines")

    def shop(self, bought_from=199):
        """The regulars are bought as they sell and 5 are on the shelf today. Each one-off design was bought the day its
        single piece sold (so it never had anything to sell afterwards)."""
        self.fill()
        for n in range(1, 31):
            self.in_stock(self.item("CARA", n), 5)
            for ago in range(0, 181, 30):
                self.buy(self.item("CARA", n), 4, ago)
            self.buy(self.item("CARA", n), 5, 190)
        for n in range(31, 61):
            self.buy(self.item("CARA", n), 1, 121)
        self.buy("FIRST PURCHASE", 1, bought_from)
        self.app_module._stock_mgmt_cache_clear()

    def test_only_dates_with_stock_count(self):
        self.shop()
        got = self.get("first")["sell_again"]
        self.assertTrue(got["in_stock_only"])
        figures = {g["label"]: (g["percent"], g["seen"]) for g in got["groups"]}
        self.assertEqual(figures["10 or more"][0], 100)
        self.assertEqual(figures["1"], (None, 0))          # after their one sale the one-offs never had stock: nothing to learn

    def test_purchases_that_start_too_late_are_not_used(self):
        self.fill()
        self.buy(self.item("CARA", 1), 4, 5)
        self.app_module._stock_mgmt_cache_clear()
        got = self.get("first")["sell_again"]
        self.assertFalse(got["in_stock_only"])
        self.assertEqual({g["label"]: g["percent"] for g in got["groups"]}["1"], 0)

    def test_purchases_that_do_not_add_up_are_not_used(self):
        self.fill()                                          # far more sold than ever bought or left on the shelf
        self.buy(self.item("CARA", 1), 1, 199)
        self.buy(self.item("CARA", 1), 1, 2)
        for n in range(1, 31):                               # bought only today: rebuilt stock goes below zero everywhere
            self.buy(self.item("CARA", n), 500, 0)
        self.app_module._stock_mgmt_cache_clear()
        self.assertFalse(self.get("first")["sell_again"]["in_stock_only"])

    # the parent's own cases are run once, by the parent
    test_it_learns_how_often_each_kind_of_design_sold_again = test_a_short_history_says_nothing = None
    test_a_group_with_too_few_cases_gives_no_figure = test_the_figures_follow_the_sales_when_they_change = None
    test_a_share_never_falls_as_sales_rise = None


class OutSinceFromTheRecords(V2Base):
    def buy(self, name, qty, days_ago):
        self.counter += 1
        self.sql("INSERT INTO purchase_lines VALUES (?, ?, 'purchase', ?, ?, ?)", (f"p{self.counter:07x}", day(days_ago), name.upper(), name, qty))

    def since(self, name, section="sold"):
        return {r["item_name"]: r["sold_out_since"] for r in self.get(section)["rows"]}[name]

    def test_the_day_it_ran_out_is_worked_out_from_sales_and_purchases(self):
        a, b, c = (self.item("CARA", n) for n in (1, 2, 3))
        self.sale("FIRST", 1, 199); self.buy("FIRST", 1, 199)                         # the purchases reach back as far as the sales
        self.buy(a, 5, 60); self.sale(a, 2, 40); self.sale(a, 3, 12); self.sale(a, 1, 3, kind="return")   # 5 - 2 - 3 = 0: ran out on day 12 (the return line is removed again below)
        self.buy(b, 2, 100); self.sale(b, 2, 30); self.buy(b, 1, 20); self.sale(b, 1, 6)    # ran out on day 30, again on day 6
        self.buy(c, 1, 50); self.sale(c, 1, 8)
        self.sql("DELETE FROM sales_lines WHERE kind = 'return'")
        self.app_module._stock_mgmt_cache_clear()
        self.assertEqual((self.since(a), self.since(b), self.since(c)), (day(12), day(6), day(8)))

    def test_what_the_site_saw_itself_wins_and_without_purchases_nothing_is_guessed(self):
        a = self.item("CARA", 1)
        self.sale(a, 2, 10)
        self.assertIsNone(self.since(a))                                               # no purchases at all
        self.sale("FIRST", 1, 199); self.buy("FIRST", 1, 199); self.buy(a, 2, 30)
        self.app_module._stock_mgmt_cache_clear()
        self.assertEqual(self.since(a), day(10))
        self.event(a, 1, 0, 9)
        self.assertEqual(self.since(a), day(9))

    def test_a_design_that_was_never_in_stock_in_the_records_has_no_day(self):
        a = self.item("CARA", 1)
        self.sale(a, 2, 10); self.sale("FIRST", 1, 199); self.buy("FIRST", 1, 199)
        self.app_module._stock_mgmt_cache_clear()
        self.assertIsNone(self.since(a))


class SuggestedFromPurchases(V2Base):
    def buy(self, name, qty, days_ago, kind="purchase"):
        self.counter += 1
        self.sql("INSERT INTO purchase_lines VALUES (?, ?, ?, ?, ?, ?)", (f"p{self.counter:07x}", day(days_ago), kind, name.upper(), name, qty))
        self.app_module._stock_mgmt_cache_clear()

    def row(self, name):
        return [r for r in self.get("sold")["rows"] if r["item_name"] == name][0]

    def test_what_the_shop_usually_buys_of_that_design_wins(self):
        name = self.item("CARA", 1)
        self.sale(name, 12, 10)
        self.assertEqual(self.row(name)["suggested_qty"], 3)                              # no purchases yet: a month of sales, at most 3
        for ago, qty in ((200, 1), (150, 6), (100, 8), (40, 6)):
            self.buy(name, qty, ago)
        row = self.row(name)
        self.assertEqual((row["suggested_qty"], row["usual_buy"], row["last_bought"], row["bought_qty"]), (6, 6, day(40), 6))     # the last three: 6, 8, 6
        self.buy(name, 4, 30, kind="purchase_return")
        self.assertEqual(self.row(name)["usual_buy"], 6)                                  # a day with only a return is not a purchase

    def test_two_purchases_take_the_higher_middle_and_it_is_never_absurd(self):
        a, b = self.item("CARA", 1), self.item("CARA", 2)
        for name in (a, b):
            self.sale(name, 5, 10)
        self.buy(a, 2, 100); self.buy(a, 5, 50)
        self.buy(b, 500, 50)
        self.assertEqual(self.row(a)["suggested_qty"], 4)                                 # between 2 and 5, rounded up
        self.assertEqual(self.row(b)["suggested_qty"], 24)

    def test_the_stock_on_the_shelf_is_not_taken_off_a_usual_purchase(self):
        name = self.item("CARA", 1)
        self.sale(name, 9, 10); self.sale(name, 1, 11); self.in_stock(name, 1); self.buy(name, 2, 60)
        self.assertEqual(self.get("first")["rows"][0]["suggested_qty"], 2)


class PuttingAReceivedOrderRight(V2Base):
    def setUp(self):
        super().setUp()
        self.name = self.item("CARA", 1)
        self.sql("INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, received_at_utc, qty_received, note) "
                 "VALUES (?, ?, 5, '2026-03-01T05:00:00', '2026-03-25', 'received', '2026-03-19T05:00:00', 2, 'red')", (self.name.upper(), self.name))
        self.order_id = self.db_one("SELECT MAX(id) FROM restock_orders")

    def act(self, action, client=None):
        return (client or self.admin).post(BASE + "/orders", json={"action": action, "id": self.order_id})

    def orders(self):
        with self.db.get_connection() as conn:
            return [tuple(r) for r in conn.execute("SELECT qty_ordered, status, qty_received, expected_date, note, ordered_at_utc FROM restock_orders ORDER BY id")]

    def test_keep_waiting_for_the_rest_splits_the_order_and_undo_joins_it_again(self):
        response = self.act("rest")
        self.assertEqual((response.status_code, response.get_json()["waiting_for"]), (200, 3))
        self.assertEqual(self.orders(), [(2, "received", 2, "2026-03-25", "red", "2026-03-01T05:00:00"),
                                         (3, "ordered", None, "2026-03-25", "red", "2026-03-01T05:00:00")])
        self.assertEqual(self.act("rest").status_code, 409)                     # nothing is missing from the first part now
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "undo"}).status_code, 200)
        self.assertEqual(self.orders(), [(5, "received", 2, "2026-03-25", "red", "2026-03-01T05:00:00")])

    def test_not_arrived_opens_the_whole_order_and_undo_marks_it_received_again(self):
        self.assertEqual(self.act("reopen").get_json()["waiting_for"], 5)
        self.assertEqual(self.orders()[0][:3], (5, "ordered", None))
        self.assertEqual(self.act("reopen").status_code, 409)
        self.admin.post(BASE + "/orders", json={"action": "undo"})
        self.assertEqual(self.orders()[0][:3], (5, "received", 2))

    def test_bad_requests_and_other_people(self):
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "rest"}).status_code, 400)
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "reopen", "id": 999999}).status_code, 404)
        for client in (self.anon, self.dealer):
            self.assertNotEqual(self.act("reopen", client).status_code, 200)
        self.assertEqual(self.orders()[0][1], "received")


class TheOrderListShowsWhatIsThere(V2Base):
    def test_each_line_has_the_stock_now_and_the_sales_of_90_days(self):
        name = self.item("CARA", 1)
        self.sale(name, 4, 10); self.sale(name, 9, 120); self.in_stock(name, 2)
        self.admin.post(BASE + "/draft", json={"action": "add", "item_name": name, "qty": 1})
        data = self.admin.get(BASE + "/data", query_string={"tab": "order"}).get_json()
        item = data["groups"][0]["items"][0]
        self.assertEqual((item["in_stock"], item["sold_90"]), (2, 4))

    def test_without_sales_it_does_not_claim_nothing_sold(self):
        self.admin.post(BASE + "/draft", json={"action": "add", "item_name": self.item("CARA", 2), "qty": 1})
        item = self.admin.get(BASE + "/data", query_string={"tab": "order"}).get_json()["groups"][0]["items"][0]
        self.assertIsNone(item["sold_90"])


class LastYear(V2Base):
    def figures(self):
        return {r["item_name"]: r["last_year"] for r in self.get("sold")["rows"]}

    def test_it_is_what_sold_in_the_30_days_from_a_year_ago_once_the_history_reaches_that_far(self):
        a = lambda n: self.item("CARA", n)
        for n in (1, 2, 3):
            self.sale(a(n), 1, 20)                                   # sold lately, so each is on Sold out
        self.sale(a(1), 4, 365); self.sale(a(1), 2, 336)             # both ends of the window
        self.sale(a(2), 5, 335); self.sale(a(2), 5, 366)             # just outside it
        self.sale(a(3), 3, 350); self.sale(a(3), 3, 349, kind="return")
        self.sale("OLDEST", 1, 400)
        self.assertEqual(self.figures(), {a(1): 6, a(2): None, a(3): None})

    def test_a_shorter_history_gives_no_figure(self):
        name = self.item("CARA", 1)
        self.sale(name, 1, 20); self.sale(name, 4, 350)              # the history does not reach a full year back
        self.assertEqual(self.figures(), {name: None})


class AddingAGroup(V2Base):
    def add(self, items, client=None):
        return (client or self.admin).post(BASE + "/draft", json={"action": "add_many", "items": items})

    def draft(self):
        with self.db.get_connection() as conn:
            return [tuple(r) for r in conn.execute("SELECT item_key, qty, note FROM restock_draft ORDER BY item_key")]

    def test_it_adds_what_is_missing_and_keeps_what_the_admin_already_chose(self):
        a = lambda n: self.item("CARA", n)
        self.assertEqual(self.admin.post(BASE + "/draft", json={"action": "add", "item_name": a(1), "qty": 9, "note": "mine"}).status_code, 200)
        response = self.add([{"item_name": a(1), "qty": 2}, {"item_name": a(2).lower(), "qty": 3}])
        self.assertEqual((response.status_code, response.get_json()), (200, {"ok": True, "added": 1, "already": 1}))
        self.assertEqual(self.draft(), [(a(1), 9, "mine"), (a(2), 3, None)])

    def test_one_bad_item_adds_none(self):
        good = {"item_name": self.item("CARA", 1), "qty": 1}
        for items in ([], [good, {"item_name": "", "qty": 1}], [good, {"item_name": self.item("CARA", 2), "qty": 0}],
                      [good, {"item_name": "NOT A DESIGN", "qty": 1}], [good, "x"], [good] * 2001, None):
            self.assertEqual(self.add(items).status_code, 400, str(items)[:80])
        self.assertEqual(self.draft(), [])

    def test_only_an_admin(self):
        for client in (self.anon, self.dealer):
            self.assertNotEqual(self.add([{"item_name": self.item("CARA", 1), "qty": 1}], client).status_code, 200)
        self.assertEqual(self.draft(), [])


class KeptForPreviousYears(V2Base):
    def test_sales_two_and_three_years_old_are_not_pruned(self):
        self.assertGreaterEqual(self.app_module.SALES_RETENTION_DAYS, 1100)


class ThinCarsByWhatTheyMiss(V2Base):
    def test_with_no_dealer_opens_the_car_missing_the_better_sellers_comes_first(self):
        for car, in_stock, units in (("CARA", 3, 5), ("CARB", 1, 1)):            # CARB has the lower share, CARA misses more sales
            for n in range(1, in_stock + 1):
                self.in_stock(self.item(car, n), 1)
            for n in range(in_stock + 1, 9):
                self.sale(self.item(car, n), units, 20)
        rows = self.get("thin")["rows"]
        self.assertEqual([(r["car_name"], r["missing_sold_90"]) for r in rows], [("CARA", 25), ("CARB", 7)])


class SlowStockOrderAndFilter(V2Base):
    def setUp(self):
        super().setUp()
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM stock_state")
            conn.execute("DELETE FROM stock_events")
        a = lambda n: self.item("CARA", n)
        self.sale(a(9), 1, 200)                                 # how far back the history reaches
        self.sale(a(1), 1, 150); self.in_stock(a(1), 1)         # waiting 150 days
        self.sale(a(2), 1, 70); self.in_stock(a(2), 9)          # waiting 70 days, most pieces
        self.in_stock(a(3), 4)                                  # never sold: waiting since the history began
        self.sale(a(4), 1, 5); self.in_stock(a(4), 50)          # sold lately: not slow

    def slow(self, **params):
        response = self.admin.get(BASE + "/data", query_string=dict(tab="slow", **params))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def test_longest_waiting_stays_the_default_and_pieces_is_a_choice(self):
        a = lambda n: self.item("CARA", n)
        self.assertEqual([r["item_name"] for r in self.slow()["rows"]], [a(3), a(1), a(2)])
        self.assertEqual([r["item_name"] for r in self.slow(sort="pieces")["rows"]], [a(2), a(3), a(1)])

    def test_the_totals_cover_the_whole_list_and_single_pieces_can_be_left_out(self):
        data = self.slow()
        self.assertEqual({k: v for k, v in data["summary"].items() if k != "ages"}, {"designs": 3, "pieces": 14, "never_sold": 1})
        self.assertEqual([(a["label"], a["designs"], a["pieces"]) for a in data["summary"]["ages"]],
                         [("2 to 3 months", 1, 9), ("3 to 6 months", 1, 1), ("over 6 months", 1, 4)])
        self.assertEqual(data["sales_since"], day(200))
        two = self.slow(min_qty=2)
        self.assertEqual((two["summary"]["designs"], two["summary"]["pieces"], two["total"]), (2, 13, 2))

    def test_half_a_year_can_be_asked_for(self):
        self.assertEqual([r["item_name"] for r in self.slow(days=180)["rows"]], [self.item("CARA", 3)])

    def test_odd_values_are_refused(self):
        for params in ({"sort": "name"}, {"min_qty": 0}, {"min_qty": 3}):
            self.assertEqual(self.admin.get(BASE + "/data", query_string=dict(tab="slow", **params)).status_code, 400, params)


if __name__ == "__main__":
    unittest.main()
