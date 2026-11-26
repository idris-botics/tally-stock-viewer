"""/designs parses the stock file once per version of that file, and never serves an older version (F008)."""
import copy
import json
import os
import unittest
from unittest import mock

from tests import support
from tests.support import PAYLOAD, INTAKE_HEADERS

ITEM = "ALTO 7D MAT BLACK"
EMPTY_CACHE = {"fingerprint": None, "qty_map": {}}


def payload_with_qty(qty):
    """The fixture push with one quantity changed (ALTO 7D MAT BLACK, 3 in the fixture)."""
    payload = copy.deepcopy(PAYLOAD)
    payload["item_stock"][0]["qty"] = qty
    return payload


def five_car_payload():
    """Five cars with different numbers of designs, a sold-out design, and names with irregular spacing and case."""
    cars = ["ALTO", "SWIFT", "BALENO", "WAGON R", "CRETA"]
    hierarchy, stock = [], []
    for number, car in enumerate(cars, start=1):
        names = [f"{car} 7D MAT BLACK", f"{car}  9D   MAT RED", f"{car.lower()} 5d mat grey"][: 1 + number % 3]
        hierarchy.append({"item_name": car, "qty": number * len(names)})
        hierarchy += [{"item_name": name, "qty": number} for name in names]
        hierarchy += [{"item_name": f"{car} SOLD OUT", "qty": 0}, {"item_name": "", "qty": ""}]
        stock += [{"item_name": name, "qty": number} for name in names]
    return {"car_master": cars, "main_hierarchy": hierarchy, "item_stock": stock}


class StockCache(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()

    def setUp(self):
        support.restore_state(self.snapshot)      # every test starts from the fixture push, with empty caches
        self.anon = support.client_for("anonymous")
        self.dealer = support.client_for("dealer")

    def tearDown(self):
        support.restore_state(self.snapshot)

    def push(self, payload):
        return self.anon.post("/admin/intake/sync_data", json=payload, headers=INTAKE_HEADERS)

    def designs(self, car="ALTO"):
        response = self.dealer.get("/designs", query_string={"car": car})
        self.assertEqual(response.status_code, 200)
        return response

    def shown_qty(self, car="ALTO", item=ITEM):
        quantities = {row["design"]: row["qty"] for row in self.designs(car).get_json()}
        return quantities.get(item)

    def is_stock_file(self, handle):
        name = getattr(handle, "name", None)
        return isinstance(name, str) and os.path.abspath(name) == os.path.abspath(self.app_module.ITEM_STOCK_CACHE_JSON)

    def counted_stock_parses(self):
        """(patcher, calls): every json.load of the stock JSON file adds one entry to `calls`."""
        real_load = self.app_module.json.load
        calls = []

        def counting_load(handle, *args, **kwargs):
            if self.is_stock_file(handle):
                calls.append(1)
            return real_load(handle, *args, **kwargs)
        return mock.patch.object(self.app_module.json, "load", counting_load), calls

    def test_stock_json_parsed_once_per_version(self):
        patcher, calls = self.counted_stock_parses()
        with patcher:
            for _ in range(5):
                self.assertEqual(self.shown_qty(), 3)
            self.assertLessEqual(len(calls), 1, "the stock file was parsed more than once for one version of it")

            self.assertEqual(self.push(payload_with_qty(41)).status_code, 200)
            after_push = len(calls)               # the push itself reads the old file once, for the plausibility check
            self.assertEqual(self.shown_qty(), 41)
            self.assertEqual(len(calls), after_push + 1, "a new stock file must be parsed exactly once")
            self.assertEqual(self.shown_qty(), 41)
            self.assertEqual(len(calls), after_push + 1)

    def test_cache_is_not_stale_after_a_rolled_back_push(self):
        self.assertEqual(self.shown_qty(), 3)     # warms the cache

        # 1. the replace of the stock file fails
        real_commit = self.app_module._commit_json
        stock_path = os.path.abspath(self.app_module.ITEM_STOCK_CACHE_JSON)

        def failing_commit(temp_path, path, *args, **kwargs):
            if os.path.abspath(path) == stock_path:
                raise OSError("disk full")
            return real_commit(temp_path, path, *args, **kwargs)
        with mock.patch.object(self.app_module, "_commit_json", failing_commit):
            self.assertEqual(self.push(payload_with_qty(99)).status_code, 500)
        self.assertEqual(self.shown_qty(), 3)

        # 2. all three files are replaced, a request reads the new stock file, and only then the push fails
        real_load_data = self.app_module.load_data
        seen_during_push = []

        def read_then_fail(*args, **kwargs):
            if not seen_during_push:
                _found, children = self.app_module._find_children_by_qty("ALTO")
                seen_during_push.append({row["design"]: row["qty"] for row in children}.get(ITEM))
                raise RuntimeError("reload failed")
            return real_load_data(*args, **kwargs)
        with mock.patch.object(self.app_module, "load_data", read_then_fail):
            self.assertEqual(self.push(payload_with_qty(99)).status_code, 500)
        self.assertEqual(seen_during_push, [99], "the test must have read the half-applied file")
        self.assertEqual(self.shown_qty(), 3)

    def test_two_pushes_with_same_size_are_both_seen(self):
        stock_path = self.app_module.ITEM_STOCK_CACHE_JSON
        self.assertEqual(self.push(payload_with_qty(5)).status_code, 200)
        first_size = os.path.getsize(stock_path)
        self.assertEqual(self.shown_qty(), 5)
        self.assertEqual(self.push(payload_with_qty(6)).status_code, 200)
        self.assertEqual(os.path.getsize(stock_path), first_size)
        self.assertEqual(self.shown_qty(), 6)

        # the worst case, made certain: both versions have exactly the same fingerprint
        real_fingerprint = self.app_module._file_fingerprint

        def frozen_fingerprint(path):
            if path and os.path.abspath(path) == os.path.abspath(stock_path):
                return (os.path.abspath(path), 1, 1)
            return real_fingerprint(path)
        with mock.patch.object(self.app_module, "_file_fingerprint", frozen_fingerprint):
            self.assertEqual(self.push(payload_with_qty(7)).status_code, 200)
            self.assertEqual(self.shown_qty(), 7)
            self.assertEqual(self.push(payload_with_qty(8)).status_code, 200)
            self.assertEqual(self.shown_qty(), 8)

    def test_responses_are_identical_with_and_without_cache(self):
        payload = five_car_payload()
        self.assertEqual(self.push(payload).status_code, 200)
        cars = payload["car_master"]
        first = {car: self.designs(car).get_data() for car in cars}
        for car in cars:
            with self.subTest(car=car):
                self.assertTrue(json.loads(first[car]), "an empty list would prove nothing")
                self.assertEqual(self.designs(car).get_data(), first[car])      # cache hit
                self.app_module.STOCK_QTY_CACHE = dict(EMPTY_CACHE, qty_map={})
                self.assertEqual(self.designs(car).get_data(), first[car])      # cache cleared

    def test_training_read_during_a_push_cannot_leave_designs_stale(self):
        """_load_training_stock_qty_map() shares STOCK_QTY_CACHE and takes the fingerprint AFTER parsing. If a
        push lands in between, it stores the old quantities under the new file's fingerprint. /designs must not
        trust that entry."""
        real_load = self.app_module.json.load
        pushed = []

        def push_right_after_the_parse(handle, *args, **kwargs):
            payload = real_load(handle, *args, **kwargs)
            if not pushed and self.is_stock_file(handle):
                pushed.append(True)
                handle.close()                      # Windows cannot replace a file that is still open
                self.assertEqual(self.push(payload_with_qty(7)).status_code, 200)
            return payload
        with mock.patch.object(self.app_module.json, "load", push_right_after_the_parse):
            self.app_module._load_training_stock_qty_map()
        self.assertEqual(pushed, [True])
        self.assertEqual(self.shown_qty(), 7)


if __name__ == "__main__":
    unittest.main()
