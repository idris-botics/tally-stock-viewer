"""Which role gets which answer from every GET route. A new route fails here until it is given a row, so
nobody can add a page or data route without deciding who may see it (F023)."""
import re
import unittest

from tests import support

# rule: (anonymous, dealer, admin)   -- admin = accounts unlocked and a paired device
MATRIX = {
    "/": (401, 200, 200),
    "/admin/accounts": (401, 403, 200),
    "/admin/banner": (401, 403, 200),
    "/admin/categories/<string:name>/usage": (401, 403, 200),
    "/admin/categories/regen_status": (401, 403, 200),
    "/admin/get_all_customers": (401, 403, 200),
    "/admin/popup": (401, 403, 200),
    "/admin/stock_mgmt": (401, 403, 200),
    "/admin/stock_mgmt/data": (401, 403, 400),                # 400: no view asked for
    "/admin/stock_mgmt/export": (401, 403, 200),
    "/admin/stock_mgmt/learning_report": (401, 403, 200),
    "/admin/stock_mgmt/sales_status": (401, 403, 200),
    "/admin/system": (401, 403, 200),
    "/admin/system/authorize-device": (401, 403, 403),        # 403: no pairing token in the request
    "/admin/system/autostart_status": (401, 403, 200),
    "/admin/system/categories": (401, 403, 200),
    "/admin/system/cloud_backup/auth_status": (401, 403, 200),
    "/admin/system/cloud_backup/status": (401, 403, 200),
    "/admin/system/disk_usage": (401, 403, 200),
    "/admin/system/download_backup": (401, 403, 200),
    "/admin/system/env_summary": (401, 403, 200),
    "/admin/system/feeder_status": (401, 403, 200),
    "/admin/system/find_duplicate_images": (401, 403, 200),
    "/admin/system/logs": (401, 403, 200),
    "/admin/system/resource_usage": (401, 403, 200),
    "/admin/system/share_cache_files": (401, 403, 200),
    "/admin/system/status": (401, 403, 200),
    "/admin/system/tally_perf_test": (401, 403, 500),         # 500: Tally is blocked in tests
    "/admin/system/tally_status": (401, 403, 200),
    "/admin/system/uptime": (401, 403, 200),
    "/admin/user_activity/<int:user_id>": (401, 403, 200),
    "/admin/user_activity_stats": (401, 403, 200),
    "/api/banner": (401, 200, 200),
    "/api/categories": (401, 200, 200),
    "/api/customer_reports": (401, 403, 200),
    "/api/get_all_items_for_car": (401, 403, 200),
    "/api/get_stock_items_for_car": (401, 403, 200),          # training
    "/api/list_product_categories": (401, 403, 200),
    "/api/needs_category_queue": (401, 403, 200),
    "/api/needs_image_matching_queue": (401, 403, 200),
    "/api/popup": (401, 200, 200),
    "/api/resolve_car_from_folder": (401, 403, 200),          # training
    "/api/search_all_stock_items": (401, 403, 200),
    "/api/search_car_folders": (401, 403, 200),               # training
    "/api/search_cars": (401, 200, 200),
    "/bulk_match": (401, 403, 200),
    "/cars": (401, 200, 200),
    "/change_password": (401, 200, 200),
    "/designs": (401, 200, 200),
    "/full_refresh_status": (200, 200, 200),
    "/get_current_mapping_image": (401, 403, 200),            # training
    "/get_image/<int:image_id>": (401, 200, 200),
    "/get_share_image/<int:image_id>": (401, 200, 200),
    "/get_share_image_badged/<int:image_id>": (401, 200, 200),
    "/get_stock_image": (401, 200, 200),
    "/get_unmapped_images": (401, 403, 200),                  # training
    "/health": (200, 200, 200),
    "/last_update": (401, 200, 200),
    "/login": (200, 302, 302),
    "/logout": (302, 302, 302),
    "/mapping_stats": (401, 403, 200),                        # training
    "/popup_image/<int:version>": (401, 404, 404),            # 404: the fixture popup has no picture
    "/refresh_status": (401, 200, 200),
    "/robots.txt": (200, 200, 200),
    "/static/<path:filename>": (200, 200, 200),
    "/suggest_match/<int:image_id>": (401, 403, 410),         # training; 410: the feature is switched off
    "/train": (401, 403, 200),                                # training
    "/train_images": (401, 403, 200),                         # training
}

TRAINING_JSON_ROUTES = (
    "/api/get_stock_items_for_car", "/api/resolve_car_from_folder", "/api/search_car_folders",
    "/get_current_mapping_image", "/get_unmapped_images", "/mapping_stats", "/suggest_match/<int:image_id>",
    "/train_images",
)

QUERY = {
    "/designs": {"car": "ALTO"}, "/api/search_cars": {"q": "a"}, "/api/get_all_items_for_car": {"car": "ALTO"},
    "/api/get_stock_items_for_car": {"car": "ALTO"}, "/get_stock_image": {"stock_item": "ALTO 7D MAT BLACK"},
    "/train": {"car": "ALTO"}, "/get_current_mapping_image": {"stock_item": "ALTO 7D MAT BLACK"},
    "/api/search_all_stock_items": {"q": "alto"}, "/admin/user_activity_stats": {"days": "7"},
    "/api/resolve_car_from_folder": {"folder": "ALTO"},
}


class RoleMatrix(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app_module, cls.db = support.bootstrap()
        cls.snapshot = support.snapshot_state()

    def setUp(self):
        support.restore_state(support.pristine_snapshot())    # what bootstrap() made, whatever ran before
        self.forget_sessions()
        self.values = {
            "image_id": self.db.get_all_images()[0]["id"],
            "user_id": support._state["users"]["dealer"]["id"],
            "name": self.db.get_all_categories()[0]["name"].replace(" ", "%20"),
            "version": 1,
            "filename": "shared.css",
        }

    def tearDown(self):
        support.restore_state(self.snapshot)
        self.forget_sessions()

    def forget_sessions(self):
        self.app_module._session_state_cache_clear()

    def get(self, role, rule):
        """(status, mimetype, body) of one GET by a fresh client of that role."""
        url = re.sub(r"<(?:[a-z_]+:)?(\w+)>", lambda match: str(self.values[match.group(1)]), rule)
        response = support.client_for(role).get(url, query_string=QUERY.get(rule, {}))
        try:
            return response.status_code, response.mimetype, response.get_data()
        finally:
            response.close()                                  # send_file keeps the file open until then

    def get_rules(self):
        return sorted({rule.rule for rule in self.app_module.app.url_map.iter_rules() if "GET" in rule.methods})

    def test_dealer_matrix(self):
        rules = self.get_rules()
        self.assertEqual(sorted(set(rules) - set(MATRIX)), [], "new GET route(s): add a row saying who may see them")
        self.assertEqual(sorted(set(MATRIX) - set(rules)), [], "row(s) for routes that no longer exist")
        wrong = []
        with support.blocked_side_effects():
            for rule in rules:
                for role, expected in zip(("anonymous", "dealer", "admin_unlocked"), MATRIX[rule]):
                    status = self.get(role, rule)[0]
                    if status != expected:
                        wrong.append(f"{role} GET {rule}: expected {expected}, got {status}")
        self.assertEqual(wrong, [], "\n" + "\n".join(wrong))

    def reference_refusal(self):
        """What _admin_denied() answers on a route that already used it."""
        status, mimetype, body = self.get("dealer", "/api/needs_category_queue")
        self.assertEqual((status, mimetype, body.strip()), (403, "application/json", b'{"error":"admin access required"}'))
        return status, mimetype, body

    def test_guarded_routes_answer_the_admin_denied_json(self):
        with support.blocked_side_effects():
            refusal = self.reference_refusal()
            for rule in TRAINING_JSON_ROUTES:
                with self.subTest(rule=rule):
                    self.assertEqual(self.get("dealer", rule), refusal)
                    # the guard is about the role only: an admin whose accounts panel is locked still gets in
                    self.assertEqual(self.get("admin_locked", rule)[0], MATRIX[rule][2])

    def test_train_page_for_a_dealer(self):
        """The app has no HTML 403 page, so the page answers with the same JSON as the data routes."""
        with support.blocked_side_effects():
            refusal = self.reference_refusal()
            self.assertEqual(self.get("dealer", "/train"), refusal)
            status, mimetype, _body = self.get("admin_locked", "/train")
            self.assertEqual((status, mimetype), (200, "text/html"))


if __name__ == "__main__":
    unittest.main()
