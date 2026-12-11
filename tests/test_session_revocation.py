"""Pausing, deleting or resetting a dealer ends that dealer's logged-in sessions (F001)."""
import hashlib
import sqlite3
import threading
import time
import unittest
from datetime import date, timedelta
from unittest import mock

from tests import support
from tests.support import PAYLOAD, INTAKE_HEADERS

NEW_COLUMN = "session_epoch"


class SessionRevocation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()

    def setUp(self):
        support.restore_state(self.snapshot)
        self.forget()
        self.admin = support.client_for("admin_unlocked")

    def tearDown(self):
        support.restore_state(self.snapshot)
        self.forget()

    def forget(self):
        """In-memory state that restore_state() does not know about."""
        self.app_module.LOGIN_ATTEMPTS.clear()
        clear = getattr(self.app_module, "_session_state_cache_clear", None)
        if clear:
            clear()

    # ---- helpers
    def anonymous(self):
        return self.app_module.app.test_client()

    def login(self, username, code):
        self.app_module.LOGIN_ATTEMPTS.clear()       # many logins in one test must not trip the login limit
        client = self.anonymous()
        response = client.post("/login", data={"username": username, "access_code": code})
        self.assertEqual(response.status_code, 302, f"login of {username} failed")
        return client

    def user_id(self, username):
        with self.db.get_connection() as conn:
            return conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()[0]

    def create_dealer(self, username="newdealer", code="code-1"):
        response = self.admin.post("/admin/create_user", json={"username": username, "access_code": code})
        self.assertEqual(response.status_code, 200)
        return response.get_json()["user"]["id"]

    def admin_post(self, url, json=None):
        response = self.admin.post(url, json=json)
        self.assertEqual(response.status_code, 200, f"admin POST {url} answered {response.status_code}")
        return response

    def toggle(self, user_id):
        return self.admin_post(f"/admin/toggle_user_status/{user_id}").get_json()["is_active"]

    def set_all(self, is_active):
        self.admin_post("/admin/set_all_customer_status", json={"is_active": is_active})

    def reset_code(self, user_id, code):
        self.admin_post(f"/admin/reset_customer_access_code/{user_id}", json={"access_code": code})

    def cars(self, client):
        return client.get("/cars").status_code

    def legacy_client(self, username="star"):
        """A dealer cookie issued before this change: no "epoch" key."""
        client = self.anonymous()
        with client.session_transaction() as sess:
            sess["user_id"] = self.user_id(username)
            sess["username"] = username
            sess["role"] = "customer"
            sess["remember"] = True
        return client

    def session_of(self, client):
        with client.session_transaction() as sess:
            return dict(sess)

    def counted_lookups(self):
        calls = []
        real = getattr(self.db, "get_session_state", None)

        def counting(user_id):
            calls.append(user_id)
            return real(user_id)
        return mock.patch.object(self.db, "get_session_state", counting, create=True), calls

    # ---- 1
    def test_paused_dealer_loses_access(self):
        star = self.user_id("star")
        dealer = self.login("star", "111")
        idle_phone = self.login("star", "111")            # sends nothing while the account is paused
        self.assertEqual(self.cars(dealer), 200)
        self.assertEqual(self.cars(idle_phone), 200)
        self.assertFalse(self.toggle(star))
        self.assertEqual(self.cars(dealer), 401)
        self.assertTrue(self.toggle(star))
        self.assertEqual(self.cars(idle_phone), 401, "a pause must end old sessions for good, not just while paused")
        self.assertEqual(self.cars(self.login("star", "111")), 200)

    # ---- 2
    def test_deleted_dealer_loses_access(self):
        user_id = self.create_dealer()
        dealer = self.login("newdealer", "code-1")
        self.assertEqual(self.cars(dealer), 200)
        self.admin_post(f"/admin/delete_user/{user_id}")
        self.assertEqual(self.cars(dealer), 401)

    # ---- 3
    def test_code_reset_ends_old_session(self):
        user_id = self.create_dealer()
        old = self.login("newdealer", "code-1")
        self.assertEqual(self.cars(old), 200)
        self.reset_code(user_id, "code-2")
        self.assertEqual(self.cars(old), 401)
        self.assertEqual(self.cars(self.login("newdealer", "code-2")), 200)

    # ---- 4
    def test_self_password_change_keeps_this_session_only(self):
        self.create_dealer()
        mine = self.login("newdealer", "code-1")
        other = self.login("newdealer", "code-1")
        self.assertEqual((self.cars(mine), self.cars(other)), (200, 200))
        response = mine.post("/change_password", data={"current_password": "code-1", "new_password": "code-9",
                                                       "confirm_password": "code-9"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.cars(mine), 200)
        self.assertEqual(self.cars(other), 401)
        self.forget()                                     # and still so once the cached state has gone
        self.assertEqual(self.cars(mine), 200)

    # ---- 5
    def test_legacy_cookie_without_epoch_still_works(self):
        dealer = self.legacy_client()
        self.assertNotIn("epoch", self.session_of(dealer))
        self.assertEqual(self.cars(dealer), 200)
        self.assertFalse(self.toggle(self.user_id("star")))
        self.assertEqual(self.cars(dealer), 401)

    # ---- a cookie without "epoch" counts as epoch 0, so a later reset or pause ends it too
    def test_legacy_cookie_is_refused_after_a_code_reset(self):
        user_id = self.create_dealer()
        old = self.legacy_client("newdealer")
        self.assertEqual(self.cars(old), 200)
        self.reset_code(user_id, "code-2")
        self.assertNotIn("epoch", self.session_of(old), "control: still the old kind of cookie")
        self.assertEqual(self.cars(old), 401)

    def test_legacy_cookie_is_refused_after_pause_then_resume(self):
        star = self.user_id("star")
        old = self.legacy_client()                        # sends nothing while the account is paused
        self.assertEqual(self.cars(old), 200)
        self.assertFalse(self.toggle(star))
        self.assertTrue(self.toggle(star))
        self.assertNotIn("epoch", self.session_of(old), "control: still the old kind of cookie")
        self.assertEqual(self.cars(old), 401)

    def test_legacy_cookie_on_an_unchanged_account_still_works(self):
        old = self.legacy_client()
        other = self.create_dealer()
        self.reset_code(other, "code-2")                  # changes to another account must not matter
        self.assertFalse(self.toggle(other))
        self.assertTrue(self.toggle(other))
        self.assertEqual(self.cars(old), 200)
        self.forget()                                     # and again on a fresh lookup
        self.assertEqual(self.cars(old), 200)
        self.assertEqual(self.session_of(old).get("role"), "customer")

    # ---- 6
    def test_admin_session_unaffected(self):
        real_admin = self.login("admin", "idris123")
        other = self.create_dealer()
        patcher, calls = self.counted_lookups()
        with patcher:
            for change in (lambda: self.toggle(self.user_id("star")), lambda: self.set_all(False),
                           lambda: self.reset_code(other, "code-2")):
                change()
                self.assertEqual(self.cars(real_admin), 200)
                self.assertEqual(self.cars(self.admin), 200)
                self.assertEqual(real_admin.get("/last_update").status_code, 200)
                self.assertEqual(self.admin.get("/admin/get_all_customers").status_code, 200)
            self.assertEqual(calls, [], "an admin request must not look up dealer state")
            self.set_all(True)
            self.assertEqual(self.cars(self.login("star", "111")), 200)
            self.assertEqual(len(calls), 1, "control: a dealer request does look the state up")
        self.assertNotIn("epoch", self.session_of(real_admin))

    # ---- 7
    def test_bulk_pause_ends_all_dealer_sessions(self):
        star, jeewajee = self.login("star", "111"), self.login("jeewajee", "222")
        idle_phone = self.login("jeewajee", "222")        # sends nothing while the accounts are paused
        self.assertEqual((self.cars(star), self.cars(jeewajee)), (200, 200))
        self.set_all(False)
        self.assertEqual((self.cars(star), self.cars(jeewajee)), (401, 401))
        self.set_all(True)
        self.assertEqual(self.cars(idle_phone), 401)
        self.assertEqual(self.cars(self.login("jeewajee", "222")), 200)

    # ---- 8
    def test_state_is_looked_up_at_most_once_per_30_seconds(self):
        dealer = self.login("star", "111")
        patcher, calls = self.counted_lookups()
        with patcher:
            for _ in range(10):
                self.assertEqual(self.cars(dealer), 200)
            self.assertEqual(len(calls), 1)
            later = time.monotonic() + 31
            with mock.patch.object(self.app_module.time, "monotonic", return_value=later):
                self.assertEqual(self.cars(dealer), 200)
            self.assertEqual(len(calls), 2, "the cached state must expire after 30 seconds")
            self.toggle(self.user_id("star"))
            self.assertEqual(self.cars(dealer), 401, "the pause must be seen by the very next request")

    # ---- 9
    def test_public_and_token_routes_do_not_look_up_state(self):
        dealer = self.login("star", "111")
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        sales = {"company": hashlib.sha256(b"Super Seatings").hexdigest(), "from": yesterday, "to": yesterday,
                 "lines": [{"v": "aaaaaaaa", "d": yesterday, "k": "sale", "i": "ALTO 7D MAT BLACK", "q": 1}]}
        patcher, calls = self.counted_lookups()
        with patcher:
            for url in ("/static/shared.css", "/static/data_sync.js", "/login", "/robots.txt", "/health"):
                with self.subTest(url=url):
                    response = dealer.get(url)
                    self.assertIn(response.status_code, (200, 302, 304))
                    response.close()
            self.assertEqual(dealer.post("/admin/intake/sync_data", json=PAYLOAD, headers=INTAKE_HEADERS).status_code, 200)
            self.assertEqual(dealer.post("/admin/intake/sales", json=sales, headers=INTAKE_HEADERS).status_code, 200)
            self.assertEqual(calls, [])
            self.assertEqual(self.cars(dealer), 200)
            self.assertEqual(len(calls), 1, "control: a non-public dealer request does look the state up")

    def test_token_routes_work_even_with_a_paused_dealers_cookie(self):
        dealer = self.login("star", "111")
        self.toggle(self.user_id("star"))
        self.assertEqual(dealer.post("/admin/intake/sync_data", json=PAYLOAD, headers=INTAKE_HEADERS).status_code, 200)
        self.assertEqual(self.session_of(dealer).get("role"), "customer", "a token route must not touch the session")

    # ---- 10
    def test_epoch_is_never_in_a_response(self):
        bodies = {}
        anonymous = self.anonymous()
        response = anonymous.post("/login", data={"username": "star", "access_code": "111"})
        bodies["dealer login"] = response.get_data()
        dealer = anonymous
        self.assertIn("epoch", self.session_of(dealer), "a dealer login must remember the epoch")
        admin_login = self.anonymous()
        bodies["admin login"] = admin_login.post("/login", data={"username": "admin", "access_code": "idris123"}).get_data()
        for who, client in (("dealer", dealer), ("admin", self.admin)):
            for url in ("/cars", "/designs?car=ALTO", "/admin/get_all_customers", "/last_update", "/", "/change_password"):
                bodies[f"{who} {url}"] = client.get(url).get_data()
            bodies[f"{who} GET /login"] = client.get("/login").get_data()
        self.assertIn(b"star", bodies["admin /admin/get_all_customers"], "control: this body really lists the dealers")
        bodies["create"] = self.admin.post("/admin/create_user", json={"username": "newdealer", "access_code": "code-1"}).get_data()
        mine = self.login("newdealer", "code-1")
        bodies["change password"] = mine.post("/change_password", data={
            "current_password": "code-1", "new_password": "code-9", "confirm_password": "code-9"}).get_data()
        bodies["reset"] = self.admin_post(f"/admin/reset_customer_access_code/{self.user_id('newdealer')}",
                                          json={"access_code": "code-2"}).get_data()
        bodies["pause"] = self.admin_post(f"/admin/toggle_user_status/{self.user_id('star')}").get_data()
        bodies["revoked"] = dealer.get("/cars").get_data()
        bodies["paused login"] = self.anonymous().post("/login", data={"username": "star", "access_code": "111"}).get_data()
        bodies["bulk"] = self.admin_post("/admin/set_all_customer_status", json={"is_active": False}).get_data()
        for name, body in bodies.items():
            with self.subTest(response=name):
                self.assertNotIn(b"epoch", body.lower())

    # ---- 11
    def test_revoked_session_is_cleared_not_logged_in(self):
        requests = (("GET", "/cars"), ("GET", "/designs?car=ALTO"), ("GET", "/"), ("GET", "/api/search_cars?q=a"),
                    ("GET", "/last_update"), ("POST", "/api/activity"))
        clients = [self.login("star", "111") for _ in requests]
        self.toggle(self.user_id("star"))
        for (method, url), client in zip(requests, clients):
            with self.subTest(request=f"{method} {url}"):
                revoked = client.open(url, method=method)
                logged_out = self.anonymous().open(url, method=method)
                self.assertEqual(logged_out.status_code, 401)
                self.assertEqual((revoked.status_code, revoked.mimetype, revoked.get_data()),
                                 (logged_out.status_code, logged_out.mimetype, logged_out.get_data()))
                session = self.session_of(client)
                for key in ("user_id", "username", "role", "epoch"):
                    self.assertNotIn(key, session)
                self.assertEqual(client.get("/login").status_code, 200, "the login form, not a redirect to the app")

    # ---- a change that lands while a lookup is running
    def test_pause_during_a_lookup_is_not_hidden_by_the_cache(self):
        dealer = self.login("star", "111")
        star = self.user_id("star")
        real = getattr(self.db, "get_session_state", None)
        has_read, may_finish = threading.Event(), threading.Event()
        slowed = []

        def slow_lookup(user_id):
            state = real(user_id)                 # read before the pause ...
            if not slowed:
                slowed.append(True)
                has_read.set()
                may_finish.wait(10)               # ... which lands before the result is stored
            return state
        with mock.patch.object(self.db, "get_session_state", slow_lookup, create=True):
            in_flight = threading.Thread(target=lambda: dealer.get("/cars"))
            in_flight.start()
            self.assertTrue(has_read.wait(5), "the dealer request never looked the state up")
            pause = threading.Thread(target=lambda: self.toggle(star))
            pause.start()
            pause.join(1)                         # it may have to wait for the lookup; either way is fine
            may_finish.set()
            in_flight.join(10)
            pause.join(10)
            self.assertEqual(self.cars(dealer), 401)

    # ---- existing databases
    def test_existing_database_gets_the_column_with_zero(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL UNIQUE, "
                         "access_code TEXT NOT NULL, role TEXT NOT NULL, last_login TEXT)")
            conn.execute("INSERT INTO users (username, access_code, role) VALUES ('old', 'x', 'customer')")
            self.db._ensure_users_schema(conn)
            self.db._ensure_users_schema(conn)    # runs at every start
            row = conn.execute("SELECT * FROM users").fetchone()
            self.assertIn(NEW_COLUMN, row.keys())
            self.assertEqual(row[NEW_COLUMN], 0)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
