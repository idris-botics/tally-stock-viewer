"""The two newer things the website takes from the shop: purchases, and sales and purchases of earlier years (each year
is its own Tally company). The sales rules themselves are in test_sales_intake.py."""
import json
import unittest
from unittest import mock

from tests.test_sales_intake import FORCE, H1, H2, INTAKE_HEADERS, NOW, SalesBase, body, line

PURCHASES = "/admin/intake/purchases"
BASE = "/admin/stock_mgmt"


def bought(v="cccccccc", d="2026-01-12", k="purchase", i="ALTO 7D MAT BLACK", q=2):
    return {"v": v, "d": d, "k": k, "i": i, "q": q}


class StreamBase(SalesBase):
    def setUp(self):
        super().setUp()
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM purchase_lines")
            conn.execute("DELETE FROM capture_meta WHERE key LIKE 'purchases_%' OR key = 'last_purchases_prune_day_ist'")

    def buy(self, payload, headers=INTAKE_HEADERS):
        return self.anon.post(PURCHASES, json=payload, headers=headers)

    def bought_rows(self):
        return self.rows("SELECT day, kind, item_key, qty FROM purchase_lines ORDER BY day, voucher_key")

    def days(self, table="sales_lines"):
        return [r[0] for r in self.rows(f"SELECT day FROM {table} ORDER BY day, voucher_key")]


class Purchases(StreamBase):
    def test_they_are_stored_apart_from_the_sales_and_replaced_by_range(self):
        self.assertEqual(self.push(body([line()])).status_code, 200)
        response = self.buy(body([bought(), bought(v="dddddddd", k="purchase_return", q=1)]))
        self.assertEqual((response.status_code, response.get_json()["inserted"]), (200, 2))
        self.assertEqual(self.bought_rows(), [("2026-01-12", "purchase", "ALTO 7D MAT BLACK", 2), ("2026-01-12", "purchase_return", "ALTO 7D MAT BLACK", 1)])
        self.assertEqual(len(self.rows()), 1)                                        # the sales are untouched
        self.assertEqual(self.buy(body([bought(q=5)])).get_json()["deleted"], 2)
        self.assertEqual(self.bought_rows(), [("2026-01-12", "purchase", "ALTO 7D MAT BLACK", 5)])
        self.assertEqual(self.meta("purchases_covered_from"), "2026-01-01")

    def test_the_same_checks_as_the_sales_apply(self):
        self.assertEqual(self.anon.post(PURCHASES, json=body([bought()])).status_code, 403)
        for bad_line in (bought(k="sale"), bought(k="return"), bought(q=0), bought(d="2026-02-01"), bought(i=""), bought(v="xyz")):
            self.assertEqual(self.buy(body([bad_line])).status_code, 422, bad_line)
        self.assertEqual(self.push(body([line(k="purchase")])).status_code, 422)       # and sales stay sales
        self.assertEqual(self.bought_rows(), [])
        self.assertIsNotNone(self.meta("purchases_last_refused"))

    def test_the_company_pin_is_shared_and_the_guard_protects_stored_purchases(self):
        self.push(body([line()]))
        self.assertEqual(self.buy(body([bought()], company=H2)).status_code, 409)
        many_bought = [bought(v=f"c{n:07x}") for n in range(60)]
        self.assertEqual(self.buy(body(many_bought)).status_code, 200)
        self.assertEqual(self.buy(body([])).status_code, 422)
        self.assertEqual(self.buy(body([]), headers=FORCE).status_code, 200)

    def test_a_purchase_push_alone_does_not_count_as_hearing_from_the_sales(self):
        self.buy(body([bought()]))
        self.assertIsNone(self.meta("sales_last_accepted"))
        self.assertIsNotNone(self.meta("purchases_last_accepted"))


class OlderYears(StreamBase):
    """H1 is the current company (its sales start 10 January 2026); H2 is the year before."""
    def current(self):
        self.assertEqual(self.push(body([line(v="aaaaaaaa", d="2026-01-10")])).status_code, 200)

    def older(self, lines, frm, to, **extra):
        return self.push(dict(body(lines, frm, to, company=H2), **dict({"older": True}, **extra)))

    def test_an_older_year_is_added_before_the_current_one_without_changing_the_pin(self):
        self.current()
        response = self.older([line(v="bbbbbbbb", d="2025-12-05")], "2025-12-01", "2025-12-31")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(self.days(), ["2025-12-05", "2026-01-10"])
        self.assertEqual((self.meta("sales_company_hash"), self.meta("sales_older_until")), (H1, "2025-12-31"))
        self.assertEqual(json.loads(self.meta("sales_last_accepted"))["from"], "2026-01-01")        # still about the current company
        self.assertEqual(self.meta("sales_covered_from"), "2025-12-01")
        self.assertEqual(self.older([line(v="eeeeeeee", d="2025-11-02")], "2025-11-01", "2025-11-30").status_code, 200)
        self.assertEqual(self.days(), ["2025-11-02", "2025-12-05", "2026-01-10"])
        self.assertEqual(self.meta("sales_older_until"), "2025-12-31")

    def test_it_may_never_touch_the_current_years_days(self):
        self.current()
        for frm, to in (("2026-01-01", "2026-01-31"), ("2025-12-15", "2026-01-10")):
            self.assertEqual(self.older([line(v="bbbbbbbb", d=frm)], frm, to).status_code, 409, (frm, to))
        self.assertEqual(self.older([line(v="bbbbbbbb", d="2025-12-20")], "2025-12-15", "2026-01-09").status_code, 200)
        self.assertEqual(self.days(), ["2025-12-20", "2026-01-10"])

    def test_the_odd_cases_are_refused(self):
        first = self.older([line(d="2025-12-05")], "2025-12-01", "2025-12-31")
        self.assertEqual(first.status_code, 409)                                             # nothing current yet
        self.current()
        self.assertEqual(self.push(dict(body([line(d="2025-12-05")], "2025-12-01", "2025-12-31"), older=True)).status_code, 409)
        self.assertEqual(self.older([], "2025-12-01", "2025-12-31").status_code, 422)        # an empty month would wipe things
        self.assertEqual(self.older([line(d="2025-12-05")], "2025-12-01", "2025-12-31", older="yes").status_code, 422)
        self.assertEqual(self.push(body([line(d="2025-12-05")], "2025-12-01", "2025-12-31", company=H2)).status_code, 409)
        self.assertEqual(self.days(), ["2026-01-10"])

    def test_the_current_companys_empty_months_never_wipe_an_older_year(self):
        self.current()
        lines = [line(v=f"b{n:07x}", d="2025-12-05") for n in range(80)]
        self.assertEqual(self.older(lines, "2025-12-01", "2025-12-31").status_code, 200)
        for frm, to in (("2025-12-01", "2025-12-31"), ("2025-11-01", "2025-11-30")):          # what its backfill sends
            response = self.push(body([], frm, to))
            self.assertEqual((response.status_code, response.get_json()["deleted"]), (200, 0), (frm, to))
        self.assertEqual(len(self.rows()), 81)
        response = self.push(body([], "2025-12-15", "2026-01-31"), headers=FORCE)             # a range over both: only current days go
        self.assertEqual(response.get_json()["deleted"], 1)
        self.assertEqual(len(self.rows()), 80)

    def test_if_the_current_company_really_has_lines_there_it_wins_from_that_day(self):
        self.current()
        self.older([line(v="bbbbbbbb", d="2025-12-05"), line(v="cccccccc", d="2025-12-28")], "2025-12-01", "2025-12-31")
        self.assertEqual(self.push(body([line(v="dddddddd", d="2025-12-20")], "2025-12-01", "2025-12-31")).status_code, 200)
        self.assertEqual(self.days(), ["2025-12-05", "2025-12-20", "2026-01-10"])
        self.assertEqual(self.meta("sales_older_until"), "2025-12-19")

    def test_each_stream_is_held_to_its_own_first_day(self):
        self.current()                                                                  # sales begin on 10 January
        self.assertEqual(self.buy(body([bought(d="2026-01-02")], "2026-01-01", "2026-01-31")).status_code, 200)   # purchases begin on the 2nd
        older_sales = self.older([line(v="bbbbbbbb", d="2026-01-05")], "2026-01-01", "2026-01-09")
        self.assertEqual(older_sales.status_code, 200, older_sales.get_data(as_text=True))       # fine: sales only begin on the 10th
        older_buys = self.buy(dict(body([bought(v="eeeeeeee", d="2026-01-01")], "2026-01-01", "2026-01-01", company=H2), older=True))
        self.assertEqual(older_buys.status_code, 200, older_buys.get_data(as_text=True))
        self.assertEqual(self.buy(dict(body([bought(v="ffffffff", d="2026-01-02")], "2026-01-01", "2026-01-02", company=H2), older=True)).status_code, 409)

    def test_older_purchases_too(self):
        self.current()
        self.buy(body([bought()]))
        response = self.buy(dict(body([bought(v="eeeeeeee", d="2025-12-02")], "2025-12-01", "2025-12-31", company=H2), older=True))
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(self.days("purchase_lines"), ["2025-12-02", "2026-01-12"])
        self.assertEqual(self.buy(body([], "2025-12-01", "2025-12-31")).get_json()["deleted"], 0)


class WhatThePageShows(StreamBase):
    def test_the_status_box_has_the_purchases_and_older_years(self):
        self.push(body([line()]))
        self.buy(body([bought()]))
        self.push(dict(body([line(v="bbbbbbbb", d="2025-12-05")], "2025-12-01", "2025-12-31", company=H2), older=True))
        data = self.admin.get(BASE + "/sales_status").get_json()
        self.assertEqual(data["purchases"], {"lines": 1, "first_day": "2026-01-12", "last_day": "2026-01-12"})
        self.assertEqual(data["older_until"], "2025-12-31")

    def test_a_design_bought_lately_is_not_called_slow(self):
        self.push(body([line(v="a0000001", d="2025-10-01", i="OLD ONE")], "2025-10-01", "2025-10-31"))
        with self.db.get_connection() as conn:
            conn.execute("DELETE FROM stock_state")
            conn.execute("DELETE FROM stock_events")
            conn.executemany("INSERT INTO stock_state VALUES (?, ?, 2, 'x')", [("NEW ARRIVAL", "New arrival"), ("DUSTY", "Dusty")])
        self.buy(body([bought(v="cccccccc", d="2026-03-10", i="New arrival", q=3)], "2026-03-01", "2026-03-31"))
        self.app_module._stock_mgmt_cache_clear()
        with mock.patch.object(self.app_module, "_stock_now_utc", return_value=NOW):
            rows = self.admin.get(BASE + "/data", query_string={"tab": "slow"}).get_json()["rows"]
        self.assertEqual([r["item_name"] for r in rows], ["Dusty"])
        self.assertEqual((rows[0]["last_bought"], rows[0]["bought_qty"]), (None, None))

    def test_months_sent_empty_are_not_learned_from(self):
        self.push(body([], "2025-01-01", "2025-01-31"))
        self.push(body([line(d="2026-01-10")]))
        with self.db.get_connection() as conn:
            self.assertIsNone(self.app_module._stock_sell_again(conn, "2025-01-01"))   # a day of real sales proves nothing


if __name__ == "__main__":
    unittest.main()
