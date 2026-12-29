"""Run with: python -m unittest discover tests"""

import unittest
from datetime import datetime, timedelta, timezone

from test_trip_costs import site

CSRF = {"X-CSRF-Token": "token"}


class AdminDashboard(unittest.TestCase):
    def setUp(self):
        self.client = site.app.test_client()
        with self.client.session_transaction() as session:
            session.update(admin_user="staff@example.com", csrf_token="token")
        with site.connect_db() as connection:
            connection.execute("DELETE FROM inquiry_activity")
            connection.execute("DELETE FROM inquiries")
        self.jane = self.add("Jane 100% Doe", "Maasai Mara")
        self.omar = self.add("Omar", "Diani", days_ago=8)

    def add(self, name, destination, days_ago=0):
        created = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        with site.connect_db() as connection:
            connection.execute(
                "INSERT INTO inquiries (created_at, name, email, phone, destination) VALUES (?, ?, ?, ?, ?)",
                (created, name, f"{name[:4].lower()}@example.com", "+254 700", destination),
            )
            return connection.execute("SELECT MAX(id) AS id FROM inquiries").fetchone()["id"]

    def patch(self, inquiry_id, **changes):
        return self.client.patch(f"/api/admin/inquiries/{inquiry_id}", json=changes, headers=CSRF)

    def activity(self, inquiry_id, kind, body):
        return self.client.post(f"/api/admin/inquiries/{inquiry_id}/activity", json={"kind": kind, "body": body}, headers=CSRF)

    def names(self, query):
        return [item["name"] for item in self.client.get(f"/api/admin/inquiries?{query}").json["inquiries"]]

    def test_reply_is_logged_and_moves_new_to_contacted(self):
        body = self.activity(self.jane, "whatsapp", "Hello Jane\n\nThank you").json
        self.assertEqual(body["inquiry"]["status"], "Contacted")
        self.assertTrue(body["inquiry"]["last_contacted_at"])
        self.assertEqual([item["kind"] for item in body["activity"]], ["update", "whatsapp"])
        self.assertEqual(body["activity"][1]["body"], "Hello Jane\n\nThank you")
        self.patch(self.jane, status="Confirmed")
        self.assertEqual(self.activity(self.jane, "call", "Spoke").json["inquiry"]["status"], "Confirmed")

    def test_note_does_not_count_as_contact(self):
        inquiry = self.activity(self.jane, "note", "Prefers mornings").json["inquiry"]
        self.assertEqual((inquiry["status"], inquiry["last_contacted_at"]), ("New", None))
        self.assertEqual(self.activity(self.jane, "note", " ").status_code, 400)
        self.assertEqual(self.activity(self.jane, "fax", "x").status_code, 400)
        self.assertEqual(self.activity(99999, "note", "x").status_code, 404)

    def test_update_changes_only_sent_fields_and_logs_real_changes(self):
        self.patch(self.jane, assigned_to="Abel")
        body = self.patch(self.jane, status="Confirmed", assigned_to="Abel").json
        self.assertEqual((body["inquiry"]["assigned_to"], len(body["activity"])), ("Abel", 2))
        self.assertEqual(self.patch(self.jane, status="Nope").status_code, 400)
        self.assertEqual(self.patch(self.jane, follow_up_on="soon").status_code, 400)
        self.assertEqual(self.patch(self.jane).status_code, 400)

    def test_search(self):
        self.assertEqual(self.names("q=DIANI"), ["Omar"])
        self.assertEqual(self.names("q=100%25"), ["Jane 100% Doe"])
        self.assertEqual(self.names("q=_"), [])
        self.assertEqual(self.names(f"q=%23{self.omar}"), ["Omar"])
        self.assertEqual(self.names("q=omar&status=Closed"), [])

    def test_summary_and_due_follow_ups(self):
        today = site.today_in_kenya()
        self.patch(self.omar, status="Contacted", follow_up_on=today.isoformat())
        self.patch(self.jane, follow_up_on=(today + timedelta(days=1)).isoformat())
        body = self.client.get("/api/admin/summary").json
        self.assertEqual((body["total"], body["waiting"], body["due"]), (2, 1, 1))
        self.assertEqual([item["name"] for item in body["attention"]], ["Jane 100% Doe", "Omar"])
        self.assertEqual(len(body["per_week"]), 8)
        self.assertEqual((body["per_week"][-1]["total"], sum(week["total"] for week in body["per_week"])), (1, 2))
        self.assertEqual(self.names("due=yes"), ["Omar"])
        self.patch(self.omar, status="Closed")
        self.assertEqual(self.names("due=yes"), [])

    def test_sign_in_and_csrf_are_required(self):
        visitor = site.app.test_client()
        for path in ("/api/admin/summary", f"/api/admin/inquiries/{self.jane}"):
            self.assertEqual(visitor.get(path).status_code, 401)
        self.assertEqual(visitor.post(f"/api/admin/inquiries/{self.jane}/activity", json={}).status_code, 401)
        self.assertEqual(self.client.post(f"/api/admin/inquiries/{self.jane}/activity", json={"kind": "note", "body": "x"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
