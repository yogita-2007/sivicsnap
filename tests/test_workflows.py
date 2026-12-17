import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

import main


class CivicSnapWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        main.DATABASE = root / "civicsnap-test.db"
        main.UPLOADS = root / "uploads"
        main.REPORT_UPLOADS = main.UPLOADS / "reports"
        main.REPAIR_UPLOADS = main.UPLOADS / "repairs"
        main.login_attempts.clear()
        self.client = TestClient(main.app)
        self.client.__enter__()
        self.client.get("/")
        self.csrf = self.client.cookies.get(main.CSRF_COOKIE)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def form(self, data=None):
        return {"csrf_token": self.csrf, **(data or {})}

    def login(self, username, password):
        return self.client.post(
            "/login",
            data=self.form({"username": username, "password": password}),
            follow_redirects=False,
        )

    def test_seed_and_authenticated_views(self):
        home = self.client.get("/")
        public_map = self.client.get("/map")
        self.assertIn('id="language-select"', home.text)
        self.assertIn('data-i18n="report_instruction"', self.client.get("/report").text)
        self.assertIn('data-i18n="filter_problem"', public_map.text)
        self.assertIn('data-i18n="problem_3"', public_map.text)
        with main.db_connection() as connection:
            reports = connection.execute(
                "SELECT problem_type, status, office_id, latitude, longitude FROM reports ORDER BY id"
            ).fetchall()
            users = connection.execute("SELECT username, password_hash FROM users").fetchall()
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0]["problem_type"], "Broken road")
        self.assertIsNotNone(reports[0]["office_id"])
        self.assertIsNone(reports[1]["office_id"])
        self.assertTrue(all(report["status"] == "Sent" for report in reports))
        self.assertTrue(all("pbkdf2_sha256$" in user["password_hash"] for user in users))
        self.assertTrue((main.UPLOADS / "seed-road.png").exists())
        self.assertTrue((main.UPLOADS / "seed-garbage.png").exists())
        with Image.open(main.UPLOADS / "seed-road.png") as image:
            image.verify()
        main.init_db()
        with main.db_connection() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0], 2)
        self.assertEqual(self.login("roads.ward12@example.com", "office123").status_code, 303)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/admin").status_code, 403)

    def test_citizen_report_duplicate_status_and_followup(self):
        response = self.client.get(
            "/api/duplicates",
            params={"lat": 18.5284, "lon": 73.8637, "problem_type": "Broken road"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["duplicates"][0]["id"], 1)

        self.login("roads.ward12@example.com", "office123")
        self.client.get("/report")
        image = ("road.png", main.SEED_PNG, "image/png")
        report_data = self.form(
            {
                "problem_type": "Broken road",
                "note": "Pothole near crossing",
                "latitude": "18.55",
                "longitude": "73.89",
                "accuracy_meters": "8",
                "address_text": "Demo Road, Pune",
                "confirmed_distinct": "true",
            }
        )
        created = self.client.post(
            "/report",
            data=report_data,
            files={"photo": image},
            follow_redirects=False,
        )
        self.assertEqual(created.status_code, 303)
        report_id = int(created.headers["location"].split("/")[-1])

        for status in ("Received", "Work started"):
            result = self.client.post(
                f"/dashboard/reports/{report_id}/status",
                data=self.form({"next_status": status}),
                follow_redirects=False,
            )
            self.assertEqual(result.status_code, 303)
        fixed = self.client.post(
            f"/dashboard/reports/{report_id}/status",
            data=self.form({"next_status": "Fixed"}),
            files={"repair_photo": image},
            follow_redirects=False,
        )
        self.assertEqual(fixed.status_code, 303)
        backwards = self.client.post(
            f"/dashboard/reports/{report_id}/status",
            data=self.form({"next_status": "Received"}),
            follow_redirects=False,
        )
        self.assertEqual(backwards.status_code, 400)
        details = self.client.get(f"/reports/{report_id}")
        self.assertIn("Repair photo", details.text)
        self.assertIn("Status history", details.text)

        feedback = self.client.post(
            f"/reports/{report_id}/feedback",
            data=self.form({"response": "still_exists", "feedback": "Still a pothole"}),
            follow_redirects=False,
        )
        self.assertEqual(feedback.status_code, 303)
        with main.db_connection() as connection:
            verification_id = connection.execute(
                "SELECT id FROM repair_verifications WHERE report_id = ?", (report_id,)
            ).fetchone()[0]

        self.client.post("/logout", data=self.form(), follow_redirects=False)
        self.login("admin", "admin123")
        admin_view = self.client.get("/admin")
        self.assertEqual(admin_view.status_code, 200)
        self.assertIn("problem-chart", admin_view.text)
        reviewed = self.client.post(
            f"/admin/verifications/{verification_id}",
            data=self.form({"decision": "approve_reopen", "remarks": "Inspect again"}),
            follow_redirects=False,
        )
        self.assertEqual(reviewed.status_code, 303)
        self.client.post("/logout", data=self.form(), follow_redirects=False)
        self.login("roads.ward12@example.com", "office123")
        dashboard = self.client.get("/dashboard?view=priority")
        self.assertIn("Citizen follow-up approved", dashboard.text)
        with main.db_connection() as connection:
            history = connection.execute(
                "SELECT COUNT(*) FROM complaint_history WHERE report_id = ?", (report_id,)
            ).fetchone()[0]
            row = connection.execute(
                "SELECT status, followup_open FROM reports WHERE id = ?", (report_id,)
            ).fetchone()
        self.assertEqual(history, 5)
        self.assertEqual(row["status"], "Fixed")
        self.assertEqual(row["followup_open"], 1)

    def test_out_of_area_report_goes_to_nearest_approved_matching_office(self):
        created_at = "2026-12-16T00:00:00+00:00"
        with main.db_connection() as connection:
            far_cursor = connection.execute(
                """
                INSERT INTO offices
                    (name, city, department, email, phone, officer_name, office_id_proof,
                     status, north, south, east, west, created_at)
                VALUES (?, 'Pune', 'Roads', ?, '123', 'Officer', 'Test', 'Approved',
                        19.21, 19.19, 74.21, 74.19, ?)
                """,
                ("Far Roads office", "roads.far@example.com", created_at),
            )
            near_cursor = connection.execute(
                """
                INSERT INTO offices
                    (name, city, department, email, phone, officer_name, office_id_proof,
                     status, north, south, east, west, created_at)
                VALUES (?, 'Pune', 'Roads', ?, '123', 'Officer', 'Test', 'Approved',
                        19.02, 19.00, 74.02, 74.00, ?)
                """,
                ("Nearby Roads office", "roads.nearby@example.com", created_at),
            )
            other_department_cursor = connection.execute(
                """
                INSERT INTO offices
                    (name, city, department, email, phone, officer_name, office_id_proof,
                     status, north, south, east, west, created_at)
                VALUES (?, 'Pune', 'Garden', ?, '123', 'Officer', 'Test', 'Approved',
                        19.001, 18.999, 74.001, 73.999, ?)
                """,
                ("Nearby Garden office", "garden.nearby@example.com", created_at),
            )
            far_office_id, nearby_office_id, other_department_id = (
                far_cursor.lastrowid,
                near_cursor.lastrowid,
                other_department_cursor.lastrowid,
            )
            for username, office_id in (
                ("roads.far@example.com", far_office_id),
                ("roads.nearby@example.com", nearby_office_id),
                ("garden.nearby@example.com", other_department_id),
            ):
                connection.execute(
                    """
                    INSERT INTO users (username, password_hash, role, office_id, created_at)
                    VALUES (?, ?, 'office', ?, ?)
                    """,
                    (username, main.hash_password("testpass123"), office_id, created_at),
                )

        self.login("roads.ward12@example.com", "office123")
        image = ("road.png", main.SEED_PNG, "image/png")
        payload = self.form(
            {
                "problem_type": "Broken road",
                "note": "Road surface is broken outside Ward 12",
                "latitude": "19.0",
                "longitude": "74.0",
                "address_text": "Road outside service box",
                "confirmed_distinct": "true",
            }
        )
        response = self.client.post(
            "/report",
            data=payload,
            files={"photo": image},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        report_id = int(response.headers["location"].split("/")[-1])
        with main.db_connection() as connection:
            report = connection.execute(
                "SELECT department, office_id FROM reports WHERE id = ?", (report_id,)
            ).fetchone()
            office_id = connection.execute(
                "SELECT id FROM offices WHERE email = 'roads.nearby@example.com'"
            ).fetchone()[0]
            notification_count = connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE report_id = ?", (report_id,)
            ).fetchone()[0]
        self.assertEqual(report["department"], "Roads")
        self.assertEqual(report["office_id"], office_id)
        self.assertEqual(notification_count, 1)
        self.client.post("/logout", data=self.form(), follow_redirects=False)
        self.login("roads.nearby@example.com", "testpass123")
        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("Road outside service box", dashboard.text)
        self.client.post("/logout", data=self.form(), follow_redirects=False)
        self.login("garden.nearby@example.com", "testpass123")
        self.assertNotIn("Road outside service box", self.client.get("/dashboard").text)

    def test_signup_pending_office_approval_and_reports(self):
        signup = self.form(
            {
                "name": "Water Office",
                "city": "Pune",
                "department": "Water",
                "email": "water@example.com",
                "phone": "12345",
                "officer_name": "Officer",
                "password": "waterpass123",
                "office_id_proof": "ID-123",
                "north": "18.6",
                "south": "18.4",
                "east": "73.9",
                "west": "73.8",
            }
        )
        self.assertEqual(self.client.post("/signup", data=signup, follow_redirects=False).status_code, 303)
        self.assertIn("not approved yet", self.login("water@example.com", "waterpass123").text)
        self.login("admin", "admin123")
        with main.db_connection() as connection:
            office_id = connection.execute(
                "SELECT id FROM offices WHERE email = 'water@example.com'"
            ).fetchone()[0]
        self.assertEqual(
            self.client.post(
                f"/admin/offices/{office_id}/approve",
                data=self.form(),
                follow_redirects=False,
            ).status_code,
            303,
        )
        self.login("water@example.com", "waterpass123")
        payload = self.form(
            {
                "problem_type": "Water leak",
                "note": "A pipe is leaking",
                "latitude": "18.52",
                "longitude": "73.85",
                "address_text": "Water Way",
            }
        )
        response = self.client.post(
            "/report",
            data=payload,
            files={"photo": ("water.png", main.SEED_PNG, "image/png")},
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        with main.db_connection() as connection:
            report_id = int(response.headers["location"].split("/")[-1])
            self.assertEqual(
                connection.execute(
                    "SELECT office_id FROM reports WHERE id = ?", (report_id,)
                ).fetchone()[0],
                office_id,
            )

    def test_csrf_image_validation_and_one_vote(self):
        denied = self.client.post("/login", data={"username": "admin", "password": "admin123"})
        self.assertEqual(denied.status_code, 403)
        self.login("roads.ward12@example.com", "office123")
        bad_image = self.client.post(
            "/report",
            data=self.form(
                {
                    "problem_type": "Broken road",
                    "latitude": "18.5",
                    "longitude": "73.85",
                    "address_text": "Pune",
                }
            ),
            files={"photo": ("fake.png", b"not an image", "image/png")},
            follow_redirects=False,
        )
        self.assertEqual(bad_image.status_code, 400)
        oversize = self.client.post(
            "/report",
            data=self.form(
                {
                    "problem_type": "Fallen tree",
                    "latitude": "18.5",
                    "longitude": "73.85",
                    "address_text": "Pune",
                }
            ),
            files={"photo": ("large.png", main.SEED_PNG + b"x" * (5 * 1024 * 1024), "image/png")},
            follow_redirects=False,
        )
        self.assertEqual(oversize.status_code, 413)
        self.client.post(
            "/reports/1/upvote",
            data=self.form({"return_to": "/map"}),
            follow_redirects=False,
        )
        self.client.post(
            "/reports/1/upvote",
            data=self.form({"return_to": "/map"}),
            follow_redirects=False,
        )
        with main.db_connection() as connection:
            self.assertEqual(
                connection.execute("SELECT upvote_count FROM reports WHERE id = 1").fetchone()[0],
                1,
            )

    def test_admin_resets_office_password_and_officer_must_change_it(self):
        self.login("admin", "admin123")
        response = self.client.post(
            "/admin/offices/1/reset-password",
            data=self.form({"temporary_password": "temporary-office-123"}),
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/admin?password_reset=1")
        admin_page = self.client.get("/admin")
        self.assertIn("Office accounts and password reset", admin_page.text)
        self.assertIn("Reset password", admin_page.text)
        with main.db_connection() as connection:
            account = connection.execute(
                "SELECT password_hash, must_change_password FROM users WHERE username = ?",
                ("roads.ward12@example.com",),
            ).fetchone()
            notification_count = connection.execute(
                "SELECT COUNT(*) FROM notifications WHERE user_id = 2 AND message LIKE 'Your password was reset%'"
            ).fetchone()[0]
        self.assertNotEqual(account["password_hash"], "temporary-office-123")
        self.assertTrue(main.verify_password("temporary-office-123", account["password_hash"]))
        self.assertEqual(account["must_change_password"], 1)
        self.assertEqual(notification_count, 1)

        self.client.post("/logout", data=self.form(), follow_redirects=False)
        login = self.login("roads.ward12@example.com", "temporary-office-123")
        self.assertEqual(login.status_code, 303)
        self.assertEqual(login.headers["location"], "/change-password")
        change_page = self.client.get("/change-password")
        self.assertEqual(change_page.status_code, 200)
        self.assertIn("Choose a new password", change_page.text)
        self.assertEqual(self.client.get("/dashboard").status_code, 403)

        mismatch = self.client.post(
            "/change-password",
            data=self.form(
                {
                    "current_password": "temporary-office-123",
                    "new_password": "new-office-password",
                    "confirm_password": "different-password",
                }
            ),
            follow_redirects=False,
        )
        self.assertEqual(mismatch.status_code, 400)
        changed = self.client.post(
            "/change-password",
            data=self.form(
                {
                    "current_password": "temporary-office-123",
                    "new_password": "new-office-password",
                    "confirm_password": "new-office-password",
                }
            ),
            follow_redirects=False,
        )
        self.assertEqual(changed.status_code, 303)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        with main.db_connection() as connection:
            account = connection.execute(
                "SELECT password_hash, must_change_password FROM users WHERE username = ?",
                ("roads.ward12@example.com",),
            ).fetchone()
        self.assertTrue(main.verify_password("new-office-password", account["password_hash"]))
        self.assertEqual(account["must_change_password"], 0)
        self.client.post("/logout", data=self.form(), follow_redirects=False)
        old_password_login = self.login("roads.ward12@example.com", "temporary-office-123")
        self.assertEqual(old_password_login.status_code, 200)
        new_password_login = self.login("roads.ward12@example.com", "new-office-password")
        self.assertEqual(new_password_login.status_code, 303)
        self.assertEqual(new_password_login.headers["location"], "/dashboard")


if __name__ == "__main__":
    unittest.main()
