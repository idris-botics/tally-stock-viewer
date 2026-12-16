"""Stock Management, Part B: the admin-only pages (Needs restocking, Order list, Ordered, Slow stock, Asked for).

History and interest rows are written directly into the capture tables, so every number in a test is known."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from tests import support
from tests.support import INTAKE_HEADERS

BASE = "/admin/stock_mgmt"
NOW = datetime(2026, 3, 20, 6, 30, tzinfo=timezone.utc)      # 12:00 IST on 2026-03-20


def catalogue_payload(cars, items_per_car=3):
    """cars: list of car names. Each car has `items_per_car` items called '<CAR> ITEM <n>'; every item is in stock."""
    hierarchy, stock = [], []
    for car in cars:
        hierarchy.append({"item_name": car, "qty": items_per_car})
        for n in range(1, items_per_car + 1):
            hierarchy.append({"item_name": f"{car} ITEM {n:03d}", "qty": 1})
            stock.append({"item_name": f"{car} ITEM {n:03d}", "qty": 1})
        hierarchy.append({"item_name": "", "qty": ""})
    return {"car_master": list(cars), "main_hierarchy": hierarchy, "item_stock": stock}


def day(offset):
    """IST day string `offset` days before 2026-03-20."""
    return (datetime(2026, 3, 20) - timedelta(days=offset)).strftime("%Y-%m-%d")


class StockMgmtBase(unittest.TestCase):
    cars = ["CARA", "CARB", "CARC"]
    items_per_car = 3

    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()
        cls.pushed = False

    def setUp(self):
        self.anon = support.client_for("anonymous")
        self.dealer = support.client_for("dealer")
        self.admin = support.client_for("admin_locked")
        self.app_module._stock_mgmt_cache_clear()
        r = self.anon.post("/admin/intake/sync_data", json=catalogue_payload(self.cars, self.items_per_car), headers=INTAKE_HEADERS)
        self.assertEqual(r.status_code, 200)
        with self.db.get_connection() as conn:
            for table in ("stock_state", "stock_events", "capture_meta", "car_interest_daily", "search_miss_daily",
                          "restock_draft", "restock_orders", "stock_mgmt_settings"):
                conn.execute(f"DELETE FROM {table}")
            conn.execute("DELETE FROM user_activity WHERE action = 'view_car'")
        patcher = mock.patch.object(self.app_module, "_stock_now_utc", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        support.restore_state(self.snapshot)

    # ---- helpers
    def sql(self, statement, args=()):
        with self.db.get_connection() as conn:
            conn.execute(statement, args)

    def rows(self, statement, args=()):
        with self.db.get_connection() as conn:
            return [tuple(r) for r in conn.execute(statement, args).fetchall()]

    def tracking_since(self, days_ago):
        started = NOW - timedelta(days=days_ago)
        self.sql("INSERT OR REPLACE INTO capture_meta (key, value) VALUES ('stock_tracking_started_at_utc', ?)",
                 (started.strftime("%Y-%m-%dT%H:%M:%S"),))

    def interest_since(self, days_ago):
        started = NOW - timedelta(days=days_ago)
        self.sql("INSERT OR REPLACE INTO capture_meta (key, value) VALUES ('interest_tracking_started_at_utc', ?)",
                 (started.strftime("%Y-%m-%dT%H:%M:%S"),))

    def in_stock(self, **items):
        for name, qty in items.items():
            name = name.replace("_", " ")
            self.sql("INSERT OR REPLACE INTO stock_state (item_key, item_name, qty, updated_at_utc) VALUES (?, ?, ?, 'x')",
                     (name.upper(), name, qty))

    def event(self, name, before, after, days_ago=1):
        self.sql("INSERT INTO stock_events (day_ist, item_key, item_name, qty_before, qty_after, at_utc) VALUES (?, ?, ?, ?, ?, 'x')",
                 (day(days_ago), name.upper(), name, before, after))

    def opens(self, car, role, user_id, opens, days_ago=1):
        self.sql("INSERT OR REPLACE INTO car_interest_daily VALUES (?, ?, ?, ?, ?)", (day(days_ago), car, role, user_id, opens))

    def views(self, car, role="dealer", count=1, days_ago=1):
        """Car opens as the Usage Charts already record them (user_activity, action 'view_car')."""
        user = self.rows("SELECT id FROM users WHERE username = ?", ("star" if role == "dealer" else "admin",))[0][0]
        at = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S")
        with self.db.get_connection() as conn:
            conn.executemany("INSERT INTO user_activity (user_id, at_utc, action, detail) VALUES (?, ?, 'view_car', ?)", [(user, at, car)] * count)

    def get(self, tab, client=None, **params):
        response = (client or self.admin).get(BASE + "/data", query_string=dict(tab=tab, **params))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def post(self, path, body, client=None):
        return (client or self.admin).post(BASE + path, json=body)

    def names(self, rows, key="item_name"):
        return [r[key] for r in rows]


class Settings(StockMgmtBase):
    def test_body_must_be_json(self):
        self.assertEqual(self.admin.post(BASE + "/settings", data="low_days=3").status_code, 400)


class VelocityAndNeeds(StockMgmtBase):
    def test_search_text_too_long_is_refused(self):
        response = self.admin.get(BASE + "/data", query_string={"tab": "needs", "section": "sold", "q": "x" * 81})
        self.assertEqual(response.status_code, 400)


class OrderList(StockMgmtBase):
    def add(self, name, qty, note=None):
        body = {"action": "add", "item_name": name, "qty": qty}
        if note is not None:
            body["note"] = note
        return self.post("/draft", body)

    def draft(self):
        return self.get("order")

    def test_add_edit_remove(self):
        self.assertEqual(self.add("CARA ITEM 001", 5, "red").status_code, 200)
        data = self.draft()
        self.assertEqual(data["total_items"], 1)
        line = data["groups"][0]["items"][0]
        self.assertEqual((line["item_name"], line["qty"], line["note"]), ("CARA ITEM 001", 5, "red"))
        self.assertEqual(self.post("/draft", {"action": "update", "item_key": "CARA ITEM 001", "qty": 9, "note": "blue"}).status_code, 200)
        line = self.draft()["groups"][0]["items"][0]
        self.assertEqual((line["qty"], line["note"]), (9, "blue"))
        self.assertEqual(self.post("/draft", {"action": "remove", "item_key": "CARA ITEM 001"}).status_code, 200)
        self.assertEqual(self.draft()["total_items"], 0)

    def test_adding_the_same_item_twice_keeps_one_line(self):
        self.add("CARA ITEM 001", 5)
        self.add("cara  item 001", 7)
        data = self.draft()
        self.assertEqual(data["total_items"], 1)
        self.assertEqual(data["groups"][0]["items"][0]["qty"], 7)

    def test_unknown_items_and_bad_input_are_refused(self):
        self.assertEqual(self.add("NO SUCH ITEM", 5).status_code, 400)
        for qty in (0, -1, 100001, "x", 1.5, True, None):
            self.assertEqual(self.add("CARA ITEM 001", qty).status_code, 400, qty)
        self.assertEqual(self.add("CARA ITEM 001", 5, "n" * 201).status_code, 400)
        self.assertEqual(self.add("CARA ITEM 001", 100000, "n" * 200).status_code, 200)
        self.assertEqual(self.post("/draft", {"action": "bogus"}).status_code, 400)
        self.assertEqual(self.post("/draft", {"action": "update", "item_key": "NOT THERE", "qty": 2}).status_code, 404)

    def test_grouping_by_category_with_other_for_items_not_in_the_catalogue(self):
        self.db.upsert_design_category("CARA ITEM 001", self.db.get_all_categories()[0]["name"], 1)
        self.in_stock(**{"STOCK_ONLY_THING": 1})                    # known from stock history, not in the hierarchy
        self.add("CARA ITEM 001", 5)
        self.add("CARB ITEM 002", 3)
        self.add("STOCK ONLY THING", 2)
        groups = {g["name"]: self.names(g["items"]) for g in self.draft()["groups"]}
        self.assertEqual(groups[self.db.get_all_categories()[0]["name"]], ["CARA ITEM 001"])
        self.assertEqual(groups["No category yet"], ["CARB ITEM 002"])
        self.assertEqual(groups["Other"], ["STOCK ONLY THING"])
        self.assertEqual([g["name"] for g in self.draft()["groups"]][-1], "Other")   # Other always last

    def test_copy_text_is_exact(self):
        category = self.db.get_all_categories()[0]["name"]
        self.db.upsert_design_category("CARA ITEM 001", category, 1)
        self.add("CARA ITEM 001", 5, "dark")
        self.add("CARB ITEM 002", 3)
        self.add("CARB ITEM 001", 12)
        expected = (f"Order list - 20 Mar 2026\n\n{category}\nCARA ITEM 001 - 5 (dark)\n\n"
                    "No category yet\nCARB ITEM 001 - 12\nCARB ITEM 002 - 3")
        self.assertEqual(self.draft()["text"], expected)

    def test_mark_all_as_ordered_moves_rows_in_one_step(self):
        self.add("CARA ITEM 001", 5)
        self.add("CARB ITEM 002", 3)
        response = self.post("/orders", {"action": "place", "all": True, "expected_date": "2026-04-01"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.draft()["total_items"], 0)
        orders = self.rows("SELECT item_key, qty_ordered, status, expected_date FROM restock_orders ORDER BY item_key")
        self.assertEqual(orders, [("CARA ITEM 001", 5, "ordered", "2026-04-01"), ("CARB ITEM 002", 3, "ordered", "2026-04-01")])

    def test_mark_ticked_as_ordered_leaves_the_rest(self):
        self.add("CARA ITEM 001", 5)
        self.add("CARB ITEM 002", 3)
        self.assertEqual(self.post("/orders", {"action": "place", "item_keys": ["CARA ITEM 001"]}).status_code, 200)
        self.assertEqual(self.names(self.draft()["groups"][0]["items"]), ["CARB ITEM 002"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_orders"), [(1,)])

    def test_ordering_an_item_that_already_has_an_open_order_asks_first(self):
        self.add("CARA ITEM 001", 5)
        self.post("/orders", {"action": "place", "all": True})
        self.add("CARA ITEM 001", 2)
        response = self.post("/orders", {"action": "place", "all": True})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.get_json()["needs_confirm"])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_orders"), [(1,)])      # nothing changed
        self.assertEqual(self.draft()["total_items"], 1)
        self.assertTrue(self.draft()["groups"][0]["items"][0]["has_open_order"])
        self.assertEqual(self.post("/orders", {"action": "place", "all": True, "confirm_duplicates": True}).status_code, 200)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_orders"), [(2,)])

    def test_nothing_to_order_and_bad_dates(self):
        self.assertEqual(self.post("/orders", {"action": "place", "all": True}).status_code, 400)
        self.add("CARA ITEM 001", 5)
        for bad in ("2026-13-01", "01-04-2026", "2019-12-31", "soon", 5):
            self.assertEqual(self.post("/orders", {"action": "place", "all": True, "expected_date": bad}).status_code, 400, bad)
        self.assertEqual(self.draft()["total_items"], 1)

    def test_items_already_on_the_order_list_are_flagged_on_needs_restocking(self):
        self.sql("INSERT INTO sales_lines VALUES ('aaaaaaaa', '2026-03-10', 'sale', 'CARA ITEM 001', 'CARA ITEM 001', 2)")
        self.app_module._stock_mgmt_cache_clear()
        self.add("CARA ITEM 001", 5)
        rows = {r["item_key"]: r for r in self.get("needs", section="sold")["rows"]}
        self.assertTrue(rows["CARA ITEM 001"]["on_order_list"])


class OrderedTracker(StockMgmtBase):
    def make_order(self, name, qty, ordered="2026-03-10T05:00:00", expected=None):
        self.sql("INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, expected_date) VALUES (?, ?, ?, ?, ?)",
                 (name.upper(), name, qty, ordered, expected))
        return self.rows("SELECT MAX(id) FROM restock_orders")[0][0]

    def status(self, order_id):
        return self.rows("SELECT status, qty_received FROM restock_orders WHERE id = ?", (order_id,))[0]

    def test_a_restock_marks_the_oldest_open_order_received(self):
        first = self.make_order("CARA ITEM 001", 10, "2026-03-01T05:00:00")
        second = self.make_order("CARA ITEM 001", 10, "2026-03-05T05:00:00")
        self.app_module._capture_stock_changes([{"item_name": "CARA ITEM 001", "qty": 2}])        # baseline
        self.app_module._capture_stock_changes([{"item_name": "CARA ITEM 001", "qty": 7}])        # +5: less than ordered, still received
        self.assertEqual(self.status(first), ("received", 5))
        self.assertEqual(self.status(second), ("ordered", None))

    def test_a_decrease_does_not_receive_anything(self):
        order = self.make_order("CARA ITEM 001", 10)
        self.app_module._capture_stock_changes([{"item_name": "CARA ITEM 001", "qty": 9}])
        self.app_module._capture_stock_changes([{"item_name": "CARA ITEM 001", "qty": 4}])
        self.assertEqual(self.status(order), ("ordered", None))

    def test_an_item_coming_back_from_zero_counts_as_received(self):
        order = self.make_order("CARA ITEM 001", 10)
        self.app_module._capture_stock_changes([{"item_name": "OTHER", "qty": 1}])
        self.app_module._capture_stock_changes([{"item_name": "OTHER", "qty": 1}, {"item_name": "CARA ITEM 001", "qty": 12}])
        self.assertEqual(self.status(order), ("received", 12))

    def test_through_the_intake_route(self):
        order = self.make_order("CARA ITEM 001", 10)
        self.app_module._capture_stock_changes([{"item_name": "CARA ITEM 001", "qty": 1}, {"item_name": "CARB ITEM 001", "qty": 1}])
        payload = catalogue_payload(self.cars, self.items_per_car)
        payload["item_stock"][0]["qty"] = 6                          # CARA ITEM 001: 1 -> 6
        self.assertEqual(self.anon.post("/admin/intake/sync_data", json=payload, headers=INTAKE_HEADERS).status_code, 200)
        self.assertEqual(self.status(order), ("received", 5))

    def test_open_list_age_overdue_and_recent_received(self):
        overdue = self.make_order("CARA ITEM 001", 10, "2026-03-10T05:00:00", "2026-03-15")
        fine = self.make_order("CARA ITEM 002", 4, "2026-03-18T05:00:00", "2026-04-01")
        self.make_order("CARA ITEM 003", 4, "2026-03-19T05:00:00")
        done = self.make_order("CARB ITEM 001", 6, "2026-03-01T05:00:00")
        self.sql("UPDATE restock_orders SET status='received', received_at_utc='2026-03-18T05:00:00', qty_received=6 WHERE id=?", (done,))
        old = self.make_order("CARB ITEM 002", 6, "2026-01-01T05:00:00")
        self.sql("UPDATE restock_orders SET status='received', received_at_utc='2026-01-05T05:00:00', qty_received=6 WHERE id=?", (old,))
        data = self.get("ordered")
        rows = data["open"]
        self.assertEqual([r["ordered_on"] for r in rows], ["2026-03-19", "2026-03-18", "2026-03-10"])   # newest day first
        self.assertEqual(rows[-1]["id"], overdue)
        self.assertTrue(rows[-1]["overdue"])
        self.assertEqual(rows[-1]["age_days"], 10)
        self.assertFalse(next(r for r in rows if r["id"] == fine)["overdue"])
        self.assertEqual([r["item_name"] for r in data["recent"]], ["CARB ITEM 001"])     # 30 days only
        self.assertEqual(data["recent"][0]["ordered_on"], "2026-03-01")                  # each received order says when it was ordered
        self.assertEqual(data["recent"][0]["received_on"], "2026-03-18")

    def test_inside_one_day_the_late_orders_come_first_then_by_name(self):
        fine = self.make_order("CARA ITEM 001", 4, "2026-03-18T05:00:00", "2026-04-01")
        late = self.make_order("CARB ITEM 001", 4, "2026-03-18T06:00:00", "2026-03-15")
        plain = self.make_order("CARA ITEM 002", 4, "2026-03-18T04:00:00")
        self.assertEqual([r["id"] for r in self.get("ordered")["open"]], [late, fine, plain])

    def differing_order(self, qty_ordered=10, qty_received=6, received="2026-03-18T05:00:00", ordered="2026-03-10T05:00:00"):
        order = self.make_order("CARA ITEM 001", qty_ordered, ordered)
        self.sql("UPDATE restock_orders SET status='received', received_at_utc=?, qty_received=? WHERE id=?", (received, qty_received, order))
        return order

    def test_a_different_delivery_stays_flagged_until_it_is_checked_and_old_ones_stay_listed(self):
        recent = self.differing_order()
        old = self.differing_order(8, 3, "2026-01-05T05:00:00", "2026-01-01T05:00:00")
        full = self.differing_order(5, 5)
        data = self.get("ordered")
        by_id = {r["id"]: r for r in data["recent"]}
        self.assertEqual(sorted(by_id), sorted([recent, old, full]))                  # the old one is still listed because it is short
        self.assertEqual((by_id[recent]["differs"], by_id[recent]["checked"]), (True, False))
        self.assertEqual((by_id[full]["differs"], by_id[full]["checked"]), (False, False))
        self.assertEqual(data["unchecked"], 2)
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": old}).status_code, 200)       # "it is fine"
        data = self.get("ordered")
        self.assertEqual(data["unchecked"], 1)
        self.assertEqual(sorted(r["id"] for r in data["recent"]), sorted([recent, full]))   # checked and over 30 days old: no longer listed
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": recent}).status_code, 200)
        data = self.get("ordered")
        self.assertEqual(data["unchecked"], 0)
        self.assertEqual([r["id"] for r in data["recent"] if r["checked"]], [recent])      # still listed with its mark for 30 days

    def test_a_checked_order_that_is_old_drops_off_the_list_but_a_flagged_one_does_not(self):
        old = self.differing_order(8, 3, "2026-01-05T05:00:00", "2026-01-01T05:00:00")
        self.assertEqual([r["id"] for r in self.get("ordered")["recent"]], [old])
        self.post("/orders", {"action": "diff_ok", "id": old})
        self.assertEqual(self.get("ordered")["recent"], [])

    def test_a_checked_order_can_be_flagged_again_and_undo_takes_back_the_last_check(self):
        order = self.differing_order()
        self.post("/orders", {"action": "diff_ok", "id": order})
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": order, "fine": False}).status_code, 200)
        self.assertEqual(self.get("ordered")["unchecked"], 1)
        self.post("/orders", {"action": "diff_ok", "id": order})
        self.assertEqual(self.get("ordered")["unchecked"], 0)
        self.assertEqual(self.post("/orders", {"action": "undo"}).status_code, 200)
        self.assertEqual(self.get("ordered")["unchecked"], 1)

    def test_more_than_ordered_is_flagged_and_checked_like_a_short_one(self):
        extra = self.differing_order(5, 8)
        data = self.get("ordered")
        self.assertEqual((data["recent"][0]["differs"], data["unchecked"]), (True, 1))
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": extra}).status_code, 200)
        data = self.get("ordered")
        self.assertEqual((data["recent"][0]["checked"], data["unchecked"]), (True, 0))
        self.assertEqual(self.post("/orders", {"action": "reopen", "id": extra}).status_code, 200)       # "not arrived" works for it too

    def test_only_a_received_order_that_differs_can_be_checked(self):
        full = self.differing_order(5, 5)
        open_order = self.make_order("CARA ITEM 002", 5)
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": full}).status_code, 409)
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": open_order}).status_code, 409)
        self.assertEqual(self.post("/orders", {"action": "diff_ok", "id": 99999}).status_code, 404)
        self.assertEqual(self.post("/orders", {"action": "diff_ok"}).status_code, 400)

    def test_putting_a_checked_order_back_clears_the_check_and_undo_restores_it(self):
        order = self.differing_order()
        self.post("/orders", {"action": "diff_ok", "id": order})
        self.assertEqual(self.post("/orders", {"action": "reopen", "id": order}).status_code, 200)
        self.assertEqual(self.rows("SELECT status, diff_ok_at_utc FROM restock_orders WHERE id=?", (order,)), [("ordered", None)])
        self.post("/orders", {"action": "undo"})
        self.assertEqual(self.get("ordered")["unchecked"], 0)
        self.assertEqual(self.get("ordered")["recent"][0]["checked"], True)

    def test_mark_received_cancel_edit_date(self):
        a, b, c = (self.make_order(f"CARA ITEM 00{i}", 5, expected="2026-03-25") for i in (1, 2, 3))
        self.assertEqual(self.post("/orders", {"action": "receive", "id": a}).status_code, 200)
        self.assertEqual(self.status(a), ("received", 5))
        self.assertEqual(self.post("/orders", {"action": "receive", "id": b, "qty_received": 3}).status_code, 200)
        self.assertEqual(self.status(b), ("received", 3))
        self.assertEqual(self.post("/orders", {"action": "cancel", "id": c}).status_code, 200)
        self.assertEqual(self.status(c)[0], "cancelled")
        d = self.make_order("CARB ITEM 001", 5, expected="2026-03-25")
        self.assertEqual(self.post("/orders", {"action": "expected", "id": d, "expected_date": "2026-04-30"}).status_code, 200)
        self.assertEqual(self.rows("SELECT expected_date FROM restock_orders WHERE id=?", (d,)), [("2026-04-30",)])
        self.assertEqual(self.post("/orders", {"action": "receive", "id": a}).status_code, 409)       # already received
        self.assertEqual(self.post("/orders", {"action": "receive", "id": 99999}).status_code, 404)

    def test_undo_the_last_action(self):
        order = self.make_order("CARA ITEM 001", 5)
        self.post("/orders", {"action": "receive", "id": order})
        self.assertEqual(self.post("/orders", {"action": "undo"}).status_code, 200)
        self.assertEqual(self.status(order), ("ordered", None))
        self.assertEqual(self.post("/orders", {"action": "undo"}).status_code, 409)       # only the last action
        self.post("/orders", {"action": "cancel", "id": order})
        self.post("/orders", {"action": "undo"})
        self.assertEqual(self.status(order)[0], "ordered")

    def test_undo_of_an_order_placement_restores_the_order_list(self):
        self.post("/draft", {"action": "add", "item_name": "CARA ITEM 001", "qty": 5, "note": "dark"})
        self.post("/orders", {"action": "place", "all": True})
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_orders"), [(1,)])
        self.assertEqual(self.post("/orders", {"action": "undo"}).status_code, 200)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_orders"), [(0,)])
        self.assertEqual(self.rows("SELECT item_key, qty, note FROM restock_draft"), [("CARA ITEM 001", 5, "dark")])

    def test_the_ordered_quantity_cannot_be_edited(self):
        order = self.make_order("CARA ITEM 001", 10)
        self.assertEqual(self.post("/orders", {"action": "quantity", "id": order, "qty": 25}).status_code, 400)
        self.assertEqual(self.rows("SELECT qty_ordered FROM restock_orders WHERE id = ?", (order,)), [(10,)])

    def test_bad_input(self):
        for body in ({"action": "receive"}, {"action": "receive", "id": "x"}, {"action": "receive", "id": 1, "qty_received": -1},
                     {"action": "expected", "id": 1, "expected_date": "nope"}, {"action": "bogus"}):
            self.assertEqual(self.post("/orders", body).status_code, 400, body)


class SlowStock(StockMgmtBase):
    def test_short_history_shows_a_message_not_a_list(self):
        self.tracking_since(20)
        self.in_stock(IDLE=5)
        data = self.get("slow", days=60)
        self.assertTrue(data["insufficient_history"])
        self.assertNotIn("rows", data)
        self.assertEqual(data["message"], "Tracking only since 2026-02-28 (20 days). This list will appear after 2026-04-29.")

    def test_threshold_logic(self):
        self.tracking_since(100)
        self.in_stock(IDLE=5, SELLING=5, JUST_SOLD=5, NEW_ARRIVAL=5, RESTOCKED_IDLE=9)
        self.event("SELLING", 6, 5, 10)               # decreased 10 days ago: not slow
        self.event("JUST SOLD", 6, 5, 59)             # 59 days ago: not slow at 60
        self.event("NEW ARRIVAL", 0, 5, 80)           # came into stock 80 days ago, never sold: slow (80 days)
        self.event("RESTOCKED IDLE", 3, 9, 5)         # a restock is not a decrease: still sitting
        self.event("RESTOCKED IDLE", 4, 3, 75)        # last decrease 75 days ago
        rows = self.get("slow", days=60)["rows"]
        by_name = {r["item_name"]: r for r in rows}
        self.assertEqual(sorted(by_name), ["IDLE", "NEW ARRIVAL", "RESTOCKED IDLE"])
        self.assertEqual(by_name["IDLE"]["days_sitting"], 100)       # nothing since tracking began
        self.assertIsNone(by_name["IDLE"]["last_decrease"])
        self.assertEqual(by_name["NEW ARRIVAL"]["days_sitting"], 80)
        self.assertEqual(by_name["RESTOCKED IDLE"]["days_sitting"], 75)
        self.assertEqual(by_name["RESTOCKED IDLE"]["last_decrease"], day(75))
        self.assertEqual(self.names(rows)[0], "IDLE")                # longest sitting first

    def test_90_day_selector_and_out_of_stock_items_are_never_listed(self):
        self.tracking_since(100)
        self.in_stock(IDLE=5, OLDER=5)
        self.event("OLDER", 6, 5, 95)
        self.event("GONE", 6, 0, 95)                                 # sold out: not in stock now
        self.assertEqual(sorted(self.names(self.get("slow", days=90)["rows"])), ["IDLE", "OLDER"])
        self.event("IDLE", 7, 5, 70)
        self.app_module._stock_mgmt_cache_clear()
        self.assertEqual(self.names(self.get("slow", days=90)["rows"]), ["OLDER"])

    def test_only_60_or_90_days_are_accepted(self):
        self.assertEqual(self.admin.get(BASE + "/data", query_string={"tab": "slow", "days": 30}).status_code, 400)


class ExcelExport(StockMgmtBase):
    XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def workbook(self, what, client=None):
        import io
        import openpyxl
        response = (client or self.admin).get(BASE + "/export", query_string={"what": what})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, self.XLSX)
        return response, openpyxl.load_workbook(io.BytesIO(response.get_data()))

    def test_the_order_list_downloads_as_excel_with_the_quantities_and_notes(self):
        category = self.db.get_all_categories()[0]["name"]
        self.db.upsert_design_category("CARA ITEM 001", category, 1)
        self.post("/draft", {"action": "add", "item_name": "CARA ITEM 001", "qty": 5, "note": "dark"})
        self.post("/draft", {"action": "add", "item_name": "CARB ITEM 002", "qty": 3})
        self.post("/draft", {"action": "update", "item_key": "CARB ITEM 002", "qty": 8})          # the file shows the changed quantity
        response, book = self.workbook("order")
        self.assertIn("order-list-2026-03-20.xlsx", response.headers["Content-Disposition"])
        sheet = book["Order list"]
        self.assertEqual(sheet["A1"].value, "Order list - 20 Mar 2026")
        self.assertEqual([c.value for c in sheet[3]], ["Category", "Item", "Quantity", "Note"])
        self.assertEqual([[c.value for c in row] for row in sheet.iter_rows(min_row=4, max_row=5)],
                         [[category, "CARA ITEM 001", 5, "dark"], ["No category yet", "CARB ITEM 002", 8, None]])       # an empty note is an empty cell
        self.assertIsInstance(sheet["C4"].value, int)
        self.assertEqual(sheet["B7"].value, "2 items")

    def test_an_empty_order_list_still_downloads(self):
        _response, book = self.workbook("order")
        self.assertEqual(book["Order list"]["B5"].value, "0 items")

    def test_an_item_name_starting_with_an_equals_sign_is_text_never_a_formula(self):
        self.sql("INSERT INTO stock_state (item_key, item_name, qty, updated_at_utc) VALUES ('=1+1', '=1+1', 1, 'x')")
        self.assertEqual(self.post("/draft", {"action": "add", "item_name": "=1+1", "qty": 2}).status_code, 200)
        _response, book = self.workbook("order")
        cell = book["Order list"]["B4"]
        self.assertEqual((cell.value, cell.data_type), ("=1+1", "s"))

    def test_open_and_received_orders_download_as_excel(self):
        overdue = OrderedTracker.make_order(self, "CARA ITEM 001", 10, "2026-03-10T05:00:00", "2026-03-15")
        OrderedTracker.make_order(self, "CARA ITEM 002", 4, "2026-03-18T05:00:00", "2026-04-02")
        done = OrderedTracker.make_order(self, "CARB ITEM 001", 6, "2026-03-01T05:00:00")
        self.sql("UPDATE restock_orders SET status='received', received_at_utc='2026-03-18T05:00:00', qty_received=5 WHERE id=?", (done,))
        self.sql("UPDATE restock_orders SET qty_ordered = 12 WHERE id = ?", (overdue,))
        response, book = self.workbook("ordered")
        self.assertIn("orders-2026-03-20.xlsx", response.headers["Content-Disposition"])
        self.assertEqual(book.sheetnames, ["Open orders", "Received (30 days)"])
        rows = [[c.value for c in row] for row in book["Open orders"].iter_rows(min_row=4, max_row=5)]
        self.assertEqual(rows[0][:6], ["CARA ITEM 002", 4, "2026-03-18", "2026-04-02", 2, None])         # newest order day first
        self.assertEqual(rows[1][:6], ["CARA ITEM 001", 12, "2026-03-10", "2026-03-15", 10, "Yes"])
        self.assertEqual([c.value for c in book["Received (30 days)"][2]], ["CARB ITEM 001", 6, 5, "2026-03-18", "2026-03-01", "Short"])

    def test_the_received_sheet_marks_short_and_more(self):
        for name, ordered, got in (("CARA ITEM 001", 10, 6), ("CARA ITEM 002", 5, 8), ("CARA ITEM 003", 4, 4)):
            self.sql("INSERT INTO restock_orders (item_key, item_name, qty_ordered, ordered_at_utc, status, received_at_utc, qty_received) "
                     "VALUES (?, ?, ?, '2026-03-10T05:00:00', 'received', '2026-03-18T05:00:00', ?)", (name, name, ordered, got))
        _response, book = self.workbook("ordered")
        notes = sorted(row[5].value or "" for row in book["Received (30 days)"].iter_rows(min_row=2))
        self.assertEqual(notes, ["", "More", "Short"])

    def test_unknown_export_is_refused_and_dealers_are_denied(self):
        self.assertEqual(self.admin.get(BASE + "/export", query_string={"what": "everything"}).status_code, 400)
        self.assertEqual(self.dealer.get(BASE + "/export").status_code, 403)
        self.assertIn(self.anon.get(BASE + "/export").status_code, (401, 403))


class AdminOnly(StockMgmtBase):
    def new_routes(self):
        found = []
        for rule in self.app_module.app.url_map.iter_rules():
            if rule.rule.startswith(BASE):
                for method in sorted(rule.methods - {"HEAD", "OPTIONS"}):
                    found.append((method, rule.rule))
        return found

    def test_every_new_route_is_closed_to_dealers_and_logged_out_visitors(self):
        routes = self.new_routes()
        self.assertGreaterEqual(len(routes), 5)
        self.assertIn(("GET", BASE), routes)
        for client, allowed in ((self.dealer, (403,)), (self.anon, (401, 403))):   # logged-out visitors are stopped even earlier, with 401
            for method, path in routes:
                response = client.open(path, method=method, json={"action": "add", "item_name": "CARA ITEM 001", "qty": 1} if method == "POST" else None,
                                       query_string={"tab": "needs"} if method == "GET" else None)
                self.assertIn(response.status_code, allowed, f"{method} {path}")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM restock_draft"), [(0,)])       # and nothing was written

    def test_admin_can_open_everything(self):
        for method, path in self.new_routes():
            if method == "GET":
                response = self.admin.get(path, query_string={"tab": "needs", "section": "sold"})
                self.assertEqual(response.status_code, 200, path)

    def test_the_page_is_a_page(self):
        response = self.admin.get(BASE)
        self.assertEqual(response.status_code, 200)
        text = response.get_data(as_text=True)
        for tab in ("Needs restocking", "Order list", "Ordered", "Slow stock"):
            self.assertIn(tab, text)
        self.assertNotIn("Asked for", text)                          # the owner dropped that tab from the page
        self.assertNotIn("setInterval", text)                        # no new polling timers

    def test_data_route_rejects_unknown_tabs(self):
        self.assertEqual(self.admin.get(BASE + "/data", query_string={"tab": "nope"}).status_code, 400)

    def test_more_menu_entry_is_for_admins_only(self):
        admin_page = self.admin.get("/").get_data(as_text=True)
        dealer_page = self.dealer.get("/").get_data(as_text=True)
        self.assertIn("Stock Management", admin_page)
        self.assertIn(BASE, admin_page)
        self.assertNotIn("Stock Management", dealer_page)
        self.assertNotIn(BASE, dealer_page)

    def test_intake_still_answers_200(self):
        response = self.anon.post("/admin/intake/sync_data", json=catalogue_payload(self.cars, self.items_per_car), headers=INTAKE_HEADERS)
        self.assertEqual(response.status_code, 200)


class Performance(StockMgmtBase):
    def test_each_tab_is_fast_with_production_sized_history(self):
        import time
        self.tracking_since(60)
        with self.db.get_connection() as conn:
            conn.executemany("INSERT INTO stock_state VALUES (?, ?, ?, 'x')", [(f"ITEM {i}", f"ITEM {i}", 5) for i in range(2800)])
            conn.executemany("INSERT INTO stock_events (day_ist, item_key, item_name, qty_before, qty_after, at_utc) VALUES (?, ?, ?, ?, ?, 'x')",
                             [(day(i % 30), f"ITEM {i % 2800}", f"ITEM {i % 2800}", 6, 5) for i in range(30000)])
            conn.executemany("INSERT OR IGNORE INTO car_interest_daily VALUES (?, ?, 'dealer', ?, 2)",
                             [(day(i % 30), f"CAR {i % 700}", i % 40) for i in range(20000)])
        timings = []
        for label, params in (("needs/sold", {"tab": "needs", "section": "sold"}), ("needs/last", {"tab": "needs", "section": "last"}), ("needs/thin", {"tab": "needs", "section": "thin"}),
                              ("order", {"tab": "order"}), ("ordered", {"tab": "ordered"}), ("slow", {"tab": "slow", "days": 60})):
            self.app_module._stock_mgmt_cache_clear()
            start = time.perf_counter()
            response = self.admin.get(BASE + "/data", query_string=params)
            elapsed = time.perf_counter() - start
            self.assertEqual(response.status_code, 200, label)
            timings.append(f"{label} {elapsed * 1000:.0f} ms")
            self.assertLess(elapsed, 2.0, label)
        print("\n  stock management timings: " + ", ".join(timings))


if __name__ == "__main__":
    unittest.main()
