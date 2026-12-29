"""Run with: python -m unittest discover tests"""

import io
import json
import unittest
import urllib.error
from unittest import mock

from test_trip_costs import site

ENQUIRY = {"name": "Jane\nDoe", "email": "jane@example.com", "phone": "+254700000000", "destination": "Maasai Mara",
           "travel_date": "", "travellers": "2", "contact_consent": "yes", "notes": "Private note"}
WHATSAPP = {"WHATSAPP_ACCESS_TOKEN": "secret-token", "WHATSAPP_PHONE_NUMBER_ID": "111", "WHATSAPP_NOTIFY_TO": "+254 711 111 111"}
SAVED = {**ENQUIRY, "id": 7}


class Enquiries(unittest.TestCase):
    def test_enquiry_reaches_dashboard_and_starts_notification(self):
        client = site.app.test_client()
        with mock.patch.object(site.threading, "Thread") as thread:
            response = client.post("/api/inquiries", json=ENQUIRY)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(thread.call_args.kwargs["target"], site.notify_new_inquiry)
        thread.return_value.start.assert_called_once()
        with client.session_transaction() as session:
            session["admin_user"] = "staff@example.com"
        self.assertIn("jane@example.com", client.get("/api/admin/inquiries").get_data(as_text=True))

    def test_whatsapp_message(self):
        with mock.patch.dict("os.environ", WHATSAPP), mock.patch.object(site.urllib.request, "urlopen") as urlopen:
            self.assertTrue(site.send_whatsapp_alert(SAVED))
        sent = urlopen.call_args.args[0]
        body = json.loads(sent.data)
        self.assertEqual(sent.full_url, "https://graph.facebook.com/v26.0/111/messages")
        self.assertEqual(body["to"], "254711111111")
        values = [item["text"] for item in body["template"]["components"][0]["parameters"]]
        self.assertEqual(values, ["7", "Jane Doe", "Maasai Mara", "Flexible", "2"])
        for private in ("jane@example.com", "+254700000000", "Private note"):
            self.assertNotIn(private, sent.data.decode())

    def test_whatsapp_off_without_settings(self):
        with mock.patch.dict("os.environ", {key: "" for key in WHATSAPP}), mock.patch.object(site.urllib.request, "urlopen") as urlopen:
            self.assertFalse(site.send_whatsapp_alert(SAVED))
        urlopen.assert_not_called()

    def test_failure_is_logged_without_secrets_and_email_still_runs(self):
        error = urllib.error.HTTPError("url", 401, "x", {}, io.BytesIO(b'{"error":{"code":190,"message":"secret-token"}}'))
        with mock.patch.dict("os.environ", WHATSAPP), mock.patch.object(site.urllib.request, "urlopen", side_effect=error), \
                mock.patch.object(site, "send_inquiry_notifications", __name__="email") as email, self.assertLogs("infinity", "WARNING") as logs:
            site.notify_new_inquiry(SAVED)
        email.assert_called_once()
        self.assertIn("HTTP 401, Meta code 190", logs.output[0])
        self.assertNotIn("secret-token", logs.output[0])


if __name__ == "__main__":
    unittest.main()
