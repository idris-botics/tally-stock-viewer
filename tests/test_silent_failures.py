"""Four `except Exception` blocks used to hide a failure completely. Each must now write one warning, keep
its old fallback, and never put a stock item name or a search text into the log (F032)."""
import logging
import os
import unittest
from unittest import mock

from tests import support

FAKE_ITEM = "ZZFAKEITEM 9931 PURPLE MAT"
FAKE_SEARCH = "ZZSECRETSEARCH5527"


class SilentFailures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()

    def setUp(self):
        support.restore_state(self.snapshot)              # removes any file a test broke or created
        self.app_module._session_state_cache_clear()
        self.disabled_before = logging.root.manager.disable
        logging.disable(logging.NOTSET)                   # the test helper switches all logging off

    def tearDown(self):
        logging.disable(self.disabled_before)
        support.restore_state(self.snapshot)

    def break_file(self, path, text):
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def run_and_capture(self, action):
        """(result of action(), every log record written while it ran)."""
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger("tests").debug("start")     # so "nothing was logged" fails on the count below
            result = action()
        return result, logs.records

    def assert_one_warning(self, records, *must_mention):
        """Exactly one warning, with its traceback, naming what failed; nothing private anywhere in the log."""
        warnings = [r for r in records if r.levelno >= logging.WARNING
                    and not r.getMessage().startswith("access:")]       # the slow-request line, on a busy machine
        self.assertEqual(len(warnings), 1, [r.getMessage() for r in warnings])
        record = warnings[0]
        self.assertEqual(record.levelno, logging.WARNING)
        self.assertIsNotNone(record.exc_info, "the traceback must be logged")
        message = record.getMessage().replace("\\", "/")
        for text in must_mention:
            self.assertIn(text, message)
        self.assertNotIn(support.ROOT.replace("\\", "/"), message, "paths are relative to the project folder")
        written = "\n".join(logging.Formatter().format(r) for r in records).upper()
        for private in (FAKE_ITEM, FAKE_SEARCH):
            self.assertNotIn(private.upper(), written)

    def test_unreadable_main_file_during_a_stock_export(self):
        """_load_main_name_set: the fallback is "no name filter", so every parsed row is still saved."""
        main_file = os.path.join(support.data_dir(), "main.xlsx")
        self.break_file(main_file, f"not a spreadsheet {FAKE_ITEM}")
        tally_answer = (f'<ENVELOPE><COLLECTION><STOCKITEM NAME="{FAKE_ITEM}">'
                        '<CLOSINGBALANCE>4 Nos</CLOSINGBALANCE></STOCKITEM></COLLECTION></ENVELOPE>')
        saved = []
        with mock.patch.object(self.app_module, "get_main_file_path", return_value=main_file), \
             mock.patch.object(self.app_module, "_post_tally_with_retry", return_value=tally_answer), \
             mock.patch.object(self.app_module, "_save_item_stock_data", saved.append), \
             mock.patch.object(self.app_module, "last_item_export_unmatched", frozenset()):
            result, records = self.run_and_capture(self.app_module.fetch_item_stock_flat)
        self.assertEqual(result["rows"], 1)
        self.assertEqual(saved, [[{"item_name": FAKE_ITEM, "qty": 4}]])
        self.assert_one_warning(records, "data/main.xlsx")

    def test_unreadable_stock_json(self):
        """_load_stock_qty_map_cached, JSON branch: falls through to the Excel export; there is none here."""
        self.break_file(self.app_module.ITEM_STOCK_CACHE_JSON, '[{"item_name": "%s", "qty": 1}, ' % FAKE_ITEM)
        self.assertIsNone(self.app_module.get_latest_stock_file_path())
        result, records = self.run_and_capture(lambda: self.app_module._find_children_by_qty("ALTO"))
        self.assertEqual(result, (True, []))
        self.assert_one_warning(records, "data/item stock list.auto.json")

    def test_unreadable_stock_excel(self):
        """_load_stock_qty_map_cached, Excel branch: the fallback is an empty quantity map."""
        os.remove(self.app_module.ITEM_STOCK_CACHE_JSON)
        excel = self.app_module.ITEM_STOCK_FILE_AUTO
        self.break_file(excel, f"not a spreadsheet {FAKE_ITEM}")
        result, records = self.run_and_capture(lambda: self.app_module._find_children_by_qty("ALTO"))
        self.assertEqual(result, (True, []))
        self.assert_one_warning(records, "data/" + os.path.basename(excel))

    def test_car_data_load_failure_before_a_car_search(self):
        """api/search.py search_cars: the search still answers from the cars already in memory."""
        import api.search
        dealer = support.client_for("dealer")
        for query in ("al", FAKE_SEARCH):
            with self.subTest(query=query):
                expected = dealer.get("/api/search_cars", query_string={"q": query})
                with mock.patch.dict(api.search._dependencies,
                                     {"ensure_data_loaded": mock.Mock(side_effect=RuntimeError("car data unreadable"))}):
                    response, records = self.run_and_capture(
                        lambda: dealer.get("/api/search_cars", query_string={"q": query}))
                self.assertEqual((response.status_code, response.get_data()), (200, expected.get_data()))
                self.assert_one_warning(records, "car search")


if __name__ == "__main__":
    unittest.main()
