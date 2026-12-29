"""Run with: python -m unittest discover tests"""

import unittest

from test_trip_costs import site

CSRF = {"X-CSRF-Token": "token"}
REVIEW = {"name": "Jane Doe", "email": "Jane@Example.com", "country": "Kenya", "trip": "Maasai Mara", "rating": "4",
          "body": "A lovely trip.\n\n\n\nThe guide was excellent.", "publish_consent": "yes"}


class Reviews(unittest.TestCase):
    def setUp(self):
        self.visitor = site.app.test_client()
        self.staff = site.app.test_client()
        with self.staff.session_transaction() as session:
            session.update(admin_user="staff@example.com", csrf_token="token")
        with site.connect_db() as connection:
            connection.execute("DELETE FROM reviews")

    def submit(self, **changes):
        return self.visitor.post("/api/reviews", json={**REVIEW, **changes})

    def queue(self, status="Pending"):
        return self.staff.get(f"/api/admin/reviews?status={status}").json

    def set_status(self, review_id, status):
        return self.staff.patch(f"/api/admin/reviews/{review_id}", json={"status": status}, headers=CSRF)

    def test_review_is_private_until_published(self):
        self.assertEqual(self.submit().status_code, 201)
        self.assertEqual(self.visitor.get("/api/reviews").json["total"], 0)
        self.assertEqual(self.staff.get("/api/admin/summary").json["reviews_pending"], 1)
        review = self.queue()["reviews"][0]
        self.assertEqual((review["email"], review["status"]), ("jane@example.com", "Pending"))
        self.set_status(review["id"], "Published")
        response = self.visitor.get("/api/reviews")
        self.assertEqual((response.json["total"], response.json["average"]), (1, 4.0))
        self.assertEqual(response.json["reviews"][0]["body"], "A lovely trip.\n\nThe guide was excellent.")
        self.assertNotIn("example.com", response.get_data(as_text=True))
        self.set_status(review["id"], "Hidden")
        self.assertEqual(self.visitor.get("/api/reviews").json["reviews"], [])

    def test_invalid_reviews_and_spam_are_not_saved(self):
        for changes in ({"name": ""}, {"email": "x"}, {"rating": "6"}, {"rating": None}, {"body": "Short"},
                        {"body": "x" * 1501}, {"publish_consent": ""}):
            with self.subTest(changes):
                self.assertEqual(self.submit(**changes).status_code, 400)
        self.assertEqual(self.submit(website="spam").status_code, 201)
        self.assertEqual(self.visitor.post("/api/reviews", json=["x"]).status_code, 400)
        self.assertEqual(self.queue()["counts"]["Pending"], 0)

    def test_average_and_pages(self):
        for rating in "5554444":
            self.submit(rating=rating)
        for review in self.queue()["reviews"]:
            self.set_status(review["id"], "Published")
        first = self.visitor.get("/api/reviews").json
        self.assertEqual((first["total"], first["average"], len(first["reviews"])), (7, 4.4, 6))
        self.assertEqual(len(self.visitor.get("/api/reviews?page=2").json["reviews"]), 1)

    def test_matching_enquiry_and_delete(self):
        with site.connect_db() as connection:
            connection.execute("INSERT INTO inquiries (created_at, name, email, phone, destination) VALUES ('2026-12-01T00:00:00+00:00', 'Jane', 'jane@example.com', '1', 'Mara')")
        self.submit()
        review = self.queue()["reviews"][0]
        self.assertTrue(review["inquiry_id"])
        self.assertEqual(self.staff.delete(f"/api/admin/reviews/{review['id']}", headers=CSRF).status_code, 200)
        self.assertEqual(self.staff.delete(f"/api/admin/reviews/{review['id']}", headers=CSRF).status_code, 404)

    def test_only_staff_can_manage_reviews(self):
        self.submit()
        review_id = self.queue()["reviews"][0]["id"]
        self.assertEqual(self.visitor.get("/api/admin/reviews").status_code, 401)
        self.assertEqual(self.visitor.patch(f"/api/admin/reviews/{review_id}", json={"status": "Published"}).status_code, 401)
        self.assertEqual(self.visitor.delete(f"/api/admin/reviews/{review_id}").status_code, 401)
        self.assertEqual(self.staff.delete(f"/api/admin/reviews/{review_id}").status_code, 403)
        self.assertEqual(self.set_status(review_id, "Nope").status_code, 400)


if __name__ == "__main__":
    unittest.main()
