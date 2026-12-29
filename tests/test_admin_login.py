"""Run with: python -m unittest discover tests"""

import unittest
from unittest import mock

from test_trip_costs import site

RIGHT = {"username": "staff@example.com", "password": "only-for-tests-1"}
WRONG = {**RIGHT, "password": "wrong"}


class AdminLogin(unittest.TestCase):
    def setUp(self):
        site.limiter.enabled = True
        site.limiter.reset()
        self.addCleanup(setattr, site.limiter, "enabled", False)
        self.client = site.app.test_client()

    def login(self, body, address="10.0.0.1"):
        return self.client.post("/api/admin/login", json=body, headers={"X-Forwarded-For": address})

    def test_code_required_unless_setting_is_false(self):
        for value in ("", "true", "no"):
            with self.subTest(value), mock.patch.dict("os.environ", ADMIN_LOGIN_CODE_REQUIRED=value), \
                    mock.patch.object(site, "send_admin_email_code", return_value=True) as send:
                self.assertEqual(self.login(RIGHT).status_code, 202)
                send.assert_called_once()
                self.assertEqual(self.client.get("/api/admin/inquiries").status_code, 401)

    def test_password_only(self):
        with mock.patch.dict("os.environ", ADMIN_LOGIN_CODE_REQUIRED="false"), \
                mock.patch.object(site, "send_admin_email_code") as send:
            self.assertFalse(self.client.get("/api/admin/session").json["login_code_required"])
            self.assertEqual(self.login(WRONG).status_code, 401)
            self.assertEqual(self.client.get("/api/admin/inquiries").status_code, 401)
            response = self.login(RIGHT)
        self.assertTrue(response.json["authenticated"] and response.json["csrf_token"])
        send.assert_not_called()
        self.assertEqual(self.client.get("/api/admin/inquiries").status_code, 200)

    def test_wrong_passwords_pause_sign_in_across_addresses(self):
        with mock.patch.dict("os.environ", ADMIN_LOGIN_CODE_REQUIRED="false"):
            for number in range(12):  # Other usernames and correct sign-ins do not count.
                self.login({**WRONG, "username": "other@example.com"}, f"10.1.0.{number}")
                self.assertEqual(self.login(RIGHT, f"10.2.0.{number}").status_code, 200)
            for number in range(10):
                self.assertEqual(self.login(WRONG, f"10.3.0.{number}").status_code, 401)
            self.assertEqual(self.login(RIGHT, "10.4.0.1").status_code, 429)


if __name__ == "__main__":
    unittest.main()
