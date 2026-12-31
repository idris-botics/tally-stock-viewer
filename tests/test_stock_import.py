"""Stock Management: importing orders made outside the website from an Excel file, and the sales-history download."""
import base64
import csv
import io
import unittest
import zipfile
from datetime import date, datetime

from tests.test_stock_needs_v2 import BASE, FORCE, V2Base, catalogue_payload, day

TODAY = date(2026, 3, 20)


def workbook(rows, title="Sheet1", more=()):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for row in rows:
        ws.append(row)
    for name, extra in more:
        sheet = wb.create_sheet(name)
        for row in extra:
            sheet.append(row)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


class ReadingTheFile(unittest.TestCase):
    def read(self, rows, **options):
        import order_import
        return order_import.read_orders(workbook(rows, **options), TODAY)

    def refused(self, data, *words):
        import order_import
        with self.assertRaises(order_import.ImportProblem) as caught:
            order_import.read_orders(data, TODAY)
        for word in words:
            self.assertIn(word, str(caught.exception))

    def test_the_headings_can_be_under_a_title_in_any_order_and_other_wordings(self):
        got = self.read([["My orders to the supplier"], [], ["Sl", "Qty.", "Particulars", "Remarks", "Order Date", "Delivery date"],
                         [1, 3, "  CARA   ITEM 001 ", "urgent", datetime(2026, 3, 1), "05/04/2026"]])
        line = got["lines"][0]
        self.assertEqual((line["name"], line["qty"], line["ordered_on"], line["expected_date"], line["note"], line["warnings"]),
                         ("CARA ITEM 001", 3, "2026-03-01", "2026-04-05", "urgent", []))
        self.assertEqual(got["columns"]["item"], "Particulars")

    def test_only_item_and_quantity_are_needed_and_the_date_is_then_today(self):
        line = self.read([["Item", "Quantity"], ["A", "2 pcs"], ["B", 4.0]])["lines"]
        self.assertEqual([(l["name"], l["qty"], l["ordered_on"], l["expected_date"]) for l in line],
                         [("A", 2, "2026-03-20", None), ("B", 4, "2026-03-20", None)])

    def test_dates_are_read_day_first(self):
        import order_import
        for text in ("03/04/2026", "3-4-2026", "03.04.26", "3-Apr-26", "03 April 2026", "2026-04-03"):
            self.assertEqual(order_import.parse_date(text), date(2026, 4, 3), text)
        for bad in ("04/13/2026", "next week", "", None, 45000, "01/01/1999"):
            self.assertIsNone(order_import.parse_date(bad), bad)

    def test_doubtful_cells_are_reported_and_never_guessed(self):
        got = self.read([["Item", "Quantity", "Ordered on", "Expected"], ["A", 0], ["B", "many"], ["C", 1.5], [None, 4], ["D", 2, "someday", "31/12/2026"],
                         ["E", 1, "25/03/2026"], ["Grand Total", 99], ["12 items", None], [None, None]])
        self.assertEqual([l["name"] for l in got["lines"]], ["D", "E"])
        self.assertEqual(got["skipped_count"], 4)
        self.assertEqual([s["row"] for s in got["skipped"]], [2, 3, 4, 5])
        self.assertIn("order date could not be read", got["lines"][0]["warnings"][0])
        self.assertEqual((got["lines"][1]["ordered_on"], len(got["lines"][1]["warnings"])), ("2026-03-20", 1))        # a future order date

    def test_the_same_item_on_the_same_dates_is_added_together(self):
        got = self.read([["Item", "Quantity", "Ordered on", "Note"], ["A", 1, "01/03/2026", "red"], ["a", 2, "01/03/2026", "red"], ["A", 5, "02/03/2026"]])
        self.assertEqual([(l["qty"], l["ordered_on"], l["note"]) for l in got["lines"]], [(3, "2026-03-01", "red"), (5, "2026-03-02", "")])
        self.assertIn("added together", got["lines"][0]["warnings"][0])

    def test_the_first_sheet_with_the_headings_is_used(self):
        got = self.read([["nothing here"]], title="Cover", more=[("Orders", [["Item", "Qty"], ["A", 1]])])
        self.assertEqual((got["sheet"], len(got["lines"])), ("Orders", 1))

    def test_the_shops_own_sheet_without_headings_is_read(self):
        found = self.read([[datetime(2026, 3, 7)], ["SWIFT 2018 ZXI 2713 (2553) BLACK", 1], ["WAGON R 2025 2PCS 2745 (2553) BEIGE", 2],
                           ["BRIO - 313(2234)  BLACK", "3 pcs"], [None, 6]])
        self.assertEqual([(l["name"], l["qty"], l["ordered_on"]) for l in found["lines"]],
                         [("SWIFT 2018 ZXI 2713 (2553) BLACK", 1, "2026-03-07"), ("WAGON R 2025 2PCS 2745 (2553) BEIGE", 2, "2026-03-07"),
                          ("BRIO - 313(2234) BLACK", 3, "2026-03-07")])
        self.assertEqual(found["skipped_count"], 0)                     # the total at the bottom is not an order
        undated = self.read([["A", 1], ["B", 2]])
        self.assertEqual([l["ordered_on"] for l in undated["lines"]], [TODAY.isoformat()] * 2)
        later = self.read([[datetime(2026, 3, 1)], ["A", 1], [datetime(2026, 3, 9)], ["B", 2], ["A", 1]])
        self.assertEqual([(l["name"], l["qty"], l["ordered_on"]) for l in later["lines"]],       # each date covers the rows under it
                         [("A", 1, "2026-03-01"), ("B", 2, "2026-03-09"), ("A", 1, "2026-03-09")])
        self.assertEqual(self.read([[datetime(2027, 1, 1)], ["A", 1]])["lines"][0]["ordered_on"], TODAY.isoformat())
        self.assertEqual(self.read([["A", 1, "x"]])["lines"][0]["note"], "x")             # other words on the row: its note
        self.assertEqual([l["name"] for l in self.read([["A", "B"], ["C", 1]])["lines"]], ["C"])     # words above the first order: a title

    def test_hand_made_sheets_written_differently_are_read(self):
        def lines(rows, **options):
            return [(l["name"], l["qty"], l["ordered_on"], l["note"]) for l in self.read(rows, **options)["lines"]]
        march = "2026-03-05"
        # a title, "Date:" before the date, a serial number column, "3 pcs", a totals row
        self.assertEqual(lines([["SUPER SEATINGS ORDER"], ["Date: 05-03-26"], [1, "MAT BLACK", 2], [2, "SEAT COVER (2553)", "3 pcs"],
                                [3, "DUSTER", 10], ["TOTAL", 15]]),
                         [("MAT BLACK", 2, march, ""), ("SEAT COVER (2553)", 3, march, ""), ("DUSTER", 10, march, "")])
        # how many written before the name, a total with no name
        self.assertEqual(lines([[datetime(2026, 3, 5)], [2, "MAT BLACK"], [5, "DUSTER"], [7]]), [("MAT BLACK", 2, march, ""), ("DUSTER", 5, march, "")])
        # a "Date" label beside the date cell, "2 nos", "x4"
        self.assertEqual(lines([["DATE", datetime(2026, 3, 5)], ["MAT BLACK", "2 nos"], ["DUSTER", "x4"]]), [("MAT BLACK", 2, march, ""), ("DUSTER", 4, march, "")])
        # a date on the order row itself, and a note
        self.assertEqual(lines([["MAT BLACK", 2, "urgent"], ["DUSTER", 4, datetime(2026, 3, 1)]]),
                         [("MAT BLACK", 2, TODAY.isoformat(), "urgent"), ("DUSTER", 4, "2026-03-01", "")])
        # a design without a number is shown as skipped, not guessed
        found = self.read([["MAT BLACK", 2], ["GLASS FILM"]])
        self.assertEqual((len(found["lines"]), found["skipped"][0]["why"]), (1, "no usable quantity for GLASS FILM"))
        # the orders on a later sheet
        self.assertEqual(lines([["just notes"]], more=[("orders", [["MAT BLACK", 2]])]), [("MAT BLACK", 2, TODAY.isoformat(), "")])
        self.refused(workbook([["hello"], ["world"]]), "No orders found", "how many")

    def test_unusable_files_say_what_to_do(self):
        import order_import
        self.assertEqual(self.read([["Name of thing", "How many"], ["A", 1]])["lines"][0]["name"], "A")     # unknown headings: a title
        self.refused(workbook([["Item", "Quantity"]]), "no orders")
        self.refused(b"Item,Quantity\nA,1\n", ".xlsx")
        self.refused(b"x" * (order_import.MAX_FILE_BYTES + 1), "too big")
        bomb = io.BytesIO()
        with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("xl/worksheets/sheet1.xml", b"0" * (order_import.MAX_UNPACKED_BYTES + 1))
        self.refused(bomb.getvalue(), "too big")
        broken = io.BytesIO()
        with zipfile.ZipFile(broken, "w") as archive:
            archive.writestr("hello.txt", "not a workbook")
        self.refused(broken.getvalue(), "could not be read")
        self.refused(workbook([["Item", "Quantity"]] + [[f"I{n}", 1] for n in range(order_import.MAX_ORDERS + 1)]), "order lines")


class Names(unittest.TestCase):
    def finder(self, *keys):
        import order_import
        return order_import.NameFinder({k: k.title() for k in keys})

    def test_only_spaces_and_punctuation_may_differ_for_a_link(self):
        finder = self.finder("BODY COVER - I-20(2020)", "SWIFT 2713(2557) BLACK", "SWIFT 2713(2553) BLACK")
        self.assertEqual(finder.find("BODY COVER - I-20(2020)"), ("BODY COVER - I-20(2020)", "exact"))
        self.assertEqual(finder.find("BODY COVER I20 (2020)"), ("BODY COVER - I-20(2020)", "close"))
        self.assertEqual(finder.find("SWIFT 2713(2556) BLACK"), (None, "none"))          # one colour code differs: never linked
        self.assertIn("SWIFT 2713(2557) BLACK", finder.suggest("SWIFT 2713(2556) BLACK"))  # but offered

    def test_two_designs_that_look_alike_are_not_guessed_between(self):
        self.assertEqual(self.finder("AB-1", "A B1").find("AB1"), (None, "none"))
        self.assertEqual(self.finder("AB-1").find("!!!"), (None, "none"))
        self.assertEqual(self.finder("AB-1").suggest(""), [])

    def test_black_and_black_black_are_different_designs(self):
        """The owner's rule: never linked to each other, and the one with the same colours is offered first."""
        single, double = "CARENS(2022) BLACK 7'D MAT", "CARENS (2022) BLACK+BLACK 7'D MAT"
        finder = self.finder(single, double)
        self.assertEqual(finder.find("CARENS 2022 BLACK 7D MAT"), (single, "close"))
        self.assertEqual(finder.find("CARENS 2022 BLACK BLACK 7D MAT"), (double, "close"))
        self.assertEqual(finder.find("CARENS (2022) BLACK 7D"), (None, "none"))
        self.assertEqual(finder.suggest("CARENS (2022) BLACK 7D"), [single, double])
        self.assertEqual(finder.suggest("CARENS (2022) BLACK+BLACK 7D"), [double, single])


class Importing(V2Base):
    def a(self, n):
        return self.item("CARA", n)

    def preview(self, rows, client=None):
        return (client or self.admin).post(BASE + "/import", json={"action": "preview", "file": base64.b64encode(workbook(rows)).decode()})

    def save(self, lines, client=None):
        return (client or self.admin).post(BASE + "/import", json={"action": "save", "lines": lines})

    def line(self, name, qty=2, ordered_on=None, expected=None, note=None):
        return {"item_name": name, "qty": qty, "ordered_on": ordered_on, "expected_date": expected, "note": note}

    def orders(self):
        with self.db.get_connection() as conn:
            return [tuple(r) for r in conn.execute("SELECT item_key, item_name, qty_ordered, ordered_at_utc, expected_date, status, note FROM restock_orders ORDER BY id")]

    def ordered_tab(self):
        self.app_module._stock_mgmt_cache_clear()
        return self.admin.get(BASE + "/data", query_string={"tab": "ordered"}).get_json()

    def test_the_preview_links_names_and_saves_nothing(self):
        response = self.preview([["Item", "Quantity"], [self.a(1).lower(), 2], ["CARA-ITEM-002", 1], ["CARA ITEM 001 NEW", 4]])
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        lines = response.get_json()["lines"]
        self.assertEqual([(l["match"], l["item_name"]) for l in lines],
                         [("exact", self.a(1)), ("close", self.a(2)), ("none", "CARA ITEM 001 NEW")])
        self.assertTrue(lines[2]["suggestions"])
        self.assertEqual(lines[0]["suggestions"], [])
        self.assertEqual(self.orders(), [])

    def test_an_open_order_for_the_same_design_is_pointed_out(self):
        self.save([self.line(self.a(1), 2, "2026-03-01")])
        lines = self.preview([["Item", "Quantity", "Ordered on"], [self.a(1), 2, "01/03/2026"], [self.a(2), 1, None]]).get_json()["lines"]
        self.assertEqual([(l["already_there"], len(l["open_orders"])) for l in lines], [(True, 1), (False, 0)])
        again = self.preview([["Item", "Quantity", "Ordered on"], [self.a(1), 5, "10/03/2026"]]).get_json()["lines"][0]
        self.assertEqual((again["already_there"], again["open_orders"]), (False, [{"qty": 2, "ordered_on": "2026-03-01"}]))

    def test_a_design_bought_since_the_order_date_is_flagged(self):
        for n, (qty, ago) in enumerate(((3, 5), (1, 5), (2, 40))):
            self.sql("INSERT INTO purchase_lines VALUES (?, ?, 'purchase', ?, ?, ?)", (f"p{n:07x}", day(ago), self.a(n + 1).upper(), self.a(n + 1), qty))
        got = self.preview([["Item", "Quantity", "Ordered on"], [self.a(1), 3, "01/03/2026"], [self.a(2), 4, "01/03/2026"], [self.a(3), 2, "01/03/2026"]]).get_json()["lines"]
        self.assertEqual([(l["arrived_qty"], l["arrived_on"]) for l in got], [(3, day(5)), (1, day(5)), (0, None)])    # the third was bought before the order

    def test_saving_creates_open_orders_with_their_own_dates(self):
        response = self.save([self.line(self.a(1).lower(), 2, "2026-03-01", "2026-03-10", "by phone"), self.line("Something   handmade", 1)])
        self.assertEqual((response.status_code, response.get_json()["imported"]), (200, 2))
        first, second = self.orders()
        self.assertEqual(first, (self.a(1), self.a(1), 2, "2026-03-01T06:30:00", "2026-03-10", "ordered", "by phone"))
        self.assertEqual(second, ("SOMETHING HANDMADE", "Something handmade", 1, "2026-03-20T06:30:00", None, "ordered", None))
        tab = self.ordered_tab()
        got = {o["item_name"]: o for o in tab["open"]}
        self.assertEqual((got[self.a(1)]["age_days"], got[self.a(1)]["overdue"], got[self.a(1)]["linked"]), (19, True, True))
        self.assertFalse(got["Something handmade"]["linked"])
        self.assertTrue(tab["can_undo"])

    def test_an_imported_order_is_marked_received_when_its_stock_goes_up(self):
        self.save([self.line(self.a(1), 2, "2026-03-01")])
        payload = catalogue_payload(self.cars, self.items_per_car)
        without = dict(payload, item_stock=[r for r in payload["item_stock"] if r["item_name"] != self.a(1)])
        for body in (without, without, payload):                      # a baseline without it, then it arrives
            self.assertEqual(self.anon.post("/admin/intake/sync_data", json=body, headers=FORCE).status_code, 200)
        self.assertEqual(self.orders()[0][5], "received")

    def test_undo_takes_the_whole_import_back_but_not_what_already_arrived(self):
        self.save([self.line(self.a(1)), self.line(self.a(2)), self.line(self.a(3))])
        self.sql("UPDATE restock_orders SET status = 'received' WHERE item_key = ?", (self.a(2),))
        self.sql("INSERT INTO restock_draft (item_key, item_name, qty, note, added_at_utc) VALUES (?, ?, 7, NULL, '2026-03-19T05:00:00')", (self.a(4), self.a(4)))
        self.assertEqual(self.admin.post(BASE + "/orders", json={"action": "undo"}).status_code, 200)
        self.assertEqual([(o[0], o[5]) for o in self.orders()], [(self.a(2), "received")])
        with self.db.get_connection() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT item_key FROM restock_draft")], [self.a(4)])     # the order list is not touched

    def test_one_bad_line_saves_none(self):
        good = self.line(self.a(1))
        for bad in (self.line(""), self.line("X" * 301), self.line(self.a(2), 0), self.line(self.a(2), "2"), self.line(self.a(2), 2, "2026-03-21"),
                    self.line(self.a(2), 2, "21/03/2026"), self.line(self.a(2), 2, None, "soon"), self.line(self.a(2), 2, None, None, "n" * 201)):
            response = self.save([good, bad])
            self.assertEqual(response.status_code, 400, bad)
        for body in ({"action": "save", "lines": []}, {"action": "save"}, {"action": "save", "lines": ["x"]}, {"action": "other"},
                     {"action": "preview"}, {"action": "preview", "file": "not base64 !"}):
            self.assertEqual(self.admin.post(BASE + "/import", json=body).status_code, 400, body)
        self.assertEqual(self.orders(), [])

    def test_only_an_admin_and_only_as_json(self):
        for client in (self.anon, self.dealer):
            self.assertNotEqual(self.save([self.line(self.a(1))], client).status_code, 200)
            self.assertNotEqual(self.preview([["Item", "Quantity"], ["A", 1]], client).status_code, 200)
        form = self.admin.post(BASE + "/import", data={"action": "save"})
        self.assertEqual(form.status_code, 400)
        huge = self.admin.post(BASE + "/import", json={"action": "preview", "file": "A" * 2600000})
        self.assertEqual(huge.status_code, 413)
        self.assertEqual(self.orders(), [])

    def export(self, what, client=None):
        return (client or self.admin).get(BASE + "/export", query_string={"what": what})

    def test_the_blank_sheet_can_be_filled_in_and_the_sites_own_downloads_read_back(self):
        import openpyxl
        blank = openpyxl.load_workbook(io.BytesIO(self.export("template").data))
        self.assertEqual([c.value for c in blank["Orders"][1]], ["Item", "Quantity", "Ordered on", "Expected", "Note"])
        blank["Orders"].append([self.a(1), 3, "01/03/2026", None, "x"])
        out = io.BytesIO()
        blank.save(out)
        got = self.admin.post(BASE + "/import", json={"action": "preview", "file": base64.b64encode(out.getvalue()).decode()}).get_json()
        self.assertEqual([(l["item_name"], l["qty"], l["match"]) for l in got["lines"]], [(self.a(1), 3, "exact")])

        self.sql("INSERT INTO restock_draft (item_key, item_name, qty, note, added_at_utc) VALUES (?, ?, 7, 'dark', '2026-03-19T05:00:00')", (self.a(4), self.a(4)))
        self.save([self.line(self.a(2), 5, "2026-03-02", "2026-04-01")])
        for what, expected in (("order", (self.a(4), 7, "2026-03-20", None, "dark")), ("ordered", (self.a(2), 5, "2026-03-02", "2026-04-01", ""))):
            data = self.export(what).data
            lines = self.admin.post(BASE + "/import", json={"action": "preview", "file": base64.b64encode(data).decode()}).get_json()["lines"]
            self.assertEqual([(l["item_name"], l["qty"], l["ordered_on"], l["expected_date"], l["note"]) for l in lines], [expected], what)


class SalesDownload(V2Base):
    def test_it_holds_the_sales_lines_and_nothing_else(self):
        self.sale(self.item("CARA", 1), 3, 10)
        self.sale("=HYPERLINK(1)", 1, 5, kind="return")
        response = self.admin.get(BASE + "/export", query_string={"what": "sales"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("sales-history-2026-03-20.csv", response.headers["Content-Disposition"])
        rows = list(csv.reader(io.StringIO(response.data.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["day", "kind", "item", "quantity", "bill"])
        self.assertEqual(rows[1][:4], [day(10), "sale", self.item("CARA", 1), "3"])
        self.assertEqual(rows[2][:4], [day(5), "return", "'=HYPERLINK(1)", "1"])          # never a formula in a spreadsheet
        self.assertEqual(len(rows), 3)
        self.assertNotIn("idris123", response.data.decode("utf-8-sig"))

    def test_only_an_admin_can_download_it(self):
        for client in (self.anon, self.dealer):
            self.assertNotEqual(client.get(BASE + "/export", query_string={"what": "sales"}).status_code, 200)


if __name__ == "__main__":
    unittest.main()
