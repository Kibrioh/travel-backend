"""Run with: python -m unittest discover tests"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

os.environ["INFINITY_DATABASE"] = str(Path(tempfile.mkdtemp()) / "test.sqlite3")
for name in ("DATABASE_URL", "DATABASE_URL_POOLED", "database_url", "database_url_pooled"):
    os.environ[name] = ""  # an empty value also stops .env from supplying the real database
os.environ.update(
    APP_ENV="test", OPENAI_API_KEY="test-key", RATELIMIT_STORAGE_URI="memory://", CHAT_MODEL="",
    INFINITY_ADMIN_USERNAME="staff@example.com", INFINITY_ADMIN_EMAIL="staff@example.com",
    INFINITY_ADMIN_INITIAL_PASSWORD="only-for-tests-1",
)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as site  # noqa: E402
import assistant  # noqa: E402

site.limiter.enabled = False
TRIP = {"stops": [{"destination": "maasai-mara", "nights": 3}], "adults": 2, "children": 0, "month": 3,
        "comfort": "midrange", "transport": "road", "experiences": []}


class TripCosts(unittest.TestCase):
    def setUp(self):
        self.client = site.app.test_client()
        with site.connect_db() as connection:
            connection.execute("DELETE FROM prices")

    def estimate(self, **changes):
        return self.client.post("/api/estimate", json={**TRIP, **changes})

    def sign_in(self):
        with self.client.session_transaction() as session:
            session["admin_user"] = "staff@example.com"
            session["csrf_token"] = "token"

    def save(self, prices, token="token"):
        return self.client.patch("/api/admin/prices", json={"prices": prices}, headers={"X-CSRF-Token": token})

    def test_road_trip_low_season(self):
        # Stay 300*3*2, fees 100*3*2, vehicle 250*4.
        body = self.estimate().json
        self.assertEqual([line["amount"] for line in body["lines"]], [1800, 600, 1000])
        self.assertEqual((body["total"], body["per_person"]), (3400, 1700))

    def test_high_season_and_unknown_month(self):
        # Stay 1800*1.2, fees 200*3*2, vehicle 1000.
        self.assertEqual(self.estimate(month=8).json["total"], 4360)
        self.assertEqual(self.estimate(month=0).json["total"], 4360)
        self.assertEqual(self.estimate(month=11).json["total"], 1800 + 1200 + 1000)

    def test_air_trip_with_coast_children_and_extras(self):
        body = self.estimate(
            stops=[{"destination": "maasai-mara", "nights": 2}, {"destination": "diani-beach", "nights": 4}],
            children=1, transport="air", experiences=["balloon-safari", "marine-trip"],
        ).json
        # stays 300*2*2.5 + 150*4*2.5, fees 2*(200+50), flights 3*3*230, drives 2*3*90, extras 3*550 + 3*100
        self.assertEqual(body["total"], 1500 + 1500 + 500 + 2070 + 540 + 1650 + 300)

    def test_vehicles_solo_and_coast_transfers(self):
        self.assertIn(2000, [line["amount"] for line in self.estimate(adults=7).json["lines"]])
        self.assertEqual(self.estimate(adults=1).json["lines"][0]["amount"], 1260)
        body = self.estimate(stops=[{"destination": "tsavo", "nights": 2}, {"destination": "diani-beach", "nights": 3}]).json
        self.assertIn(("Coast road transfers", 700), [(line["label"], line["amount"]) for line in body["lines"]])

    def test_rejects_bad_trips(self):
        for changes in ({"adults": 0}, {"adults": "2"}, {"adults": True}, {"stops": []}, {"stops": [None]}, {"comfort": []},
                        {"stops": [{"destination": "paris", "nights": 2}]}, {"experiences": ["marine-trip"]}, {"experiences": [[]]}, {"month": 13}):
            self.assertEqual(self.estimate(**changes).status_code, 400, changes)
        self.assertEqual(self.client.post("/api/estimate", data="x").status_code, 400)

    def test_prices_are_private_and_protected(self):
        self.assertNotIn("300", self.client.get("/api/trip-options").text)
        self.assertEqual(self.client.get("/api/admin/prices").status_code, 401)
        self.assertEqual(self.save({"vehicle.day": 1}).status_code, 401)
        self.sign_in()
        self.assertEqual(self.save({"vehicle.day": 1}, token="wrong").status_code, 403)

    def test_staff_price_changes_apply(self):
        self.sign_in()
        self.assertEqual(self.save({"vehicle.day": 300, "percent.margin": 10}).status_code, 200)
        body = self.estimate().json
        self.assertEqual([line["amount"] for line in body["lines"]], [1980, 660, 1320])
        self.assertNotIn("margin", str(body))
        self.assertEqual(self.save({"vehicle.day": 260}).status_code, 200)
        saved = {item["key"]: item for item in self.client.get("/api/admin/prices").json["prices"]}
        self.assertEqual((saved["vehicle.day"]["amount"], saved["vehicle.day"]["default"]), (260, 250))
        for bad in ({"nope": 1}, {"vehicle.day": -1}, {"vehicle.day": "9"}, {"vehicle.day": None}, {"percent.child": 101}, {}):
            self.assertEqual(self.save(bad).status_code, 400, bad)


def reply(*output, status="completed"):
    return NS(status=status, output=list(output))


def call(trip):
    return NS(type="function_call", call_id="c1", name="estimate_trip", arguments=trip if isinstance(trip, str) else json.dumps(trip))


def say(text, kind="output_text"):
    return NS(type="message", content=[NS(type=kind, text=text)])


class Chat(unittest.TestCase):
    def setUp(self):
        self.client = site.app.test_client()

    def ask(self, replies, messages=None):
        create = mock.Mock(side_effect=replies)
        fake = NS(responses=NS(create=create))
        with mock.patch.object(assistant, "get_client", return_value=fake):
            response = self.client.post("/api/chat", json={"messages": messages or [{"role": "user", "content": "How much?"}]})
        return response, create

    def test_uses_the_calculator(self):
        thinking = NS(type="reasoning")
        response, create = self.ask([reply(thinking, call(TRIP)), reply(say("About $3,400."))])
        self.assertEqual(response.json["reply"], "About $3,400.")
        self.assertEqual(response.json["estimates"][0]["total"], 3400)
        sent = create.call_args.kwargs["input"]
        self.assertIn(thinking, sent)
        self.assertEqual((sent[-1]["call_id"], json.loads(sent[-1]["output"])["total"]), ("c1", 3400))

    def test_bad_tool_input_goes_back_as_an_error(self):
        for bad in ({**TRIP, "adults": 99}, "{broken"):
            response, create = self.ask([reply(call(bad)), reply(say("Up to 20."))])
            self.assertIn("error", json.loads(create.call_args.kwargs["input"][-1]["output"]))
            self.assertEqual(response.json["estimates"], [])

    def test_refusal_loops_and_bad_history(self):
        self.assertIn("can't help", self.ask([reply(say("no", "refusal"))])[0].json["reply"])
        self.assertEqual(self.ask([reply(call(TRIP), status="incomplete")])[0].status_code, 502)
        response, create = self.ask([reply(call(TRIP))] * 9)
        self.assertEqual((response.status_code, create.call_count), (502, assistant.MAX_ROUNDS))
        for bad in ([{"role": "system", "content": "x"}], [{"role": "user", "content": " "}], [{"role": "assistant", "content": "x"}],
                    [{"role": "user", "content": "x" * 1001}], "hello"):
            self.assertEqual(self.ask([], bad)[0].status_code, 400, bad)

    def test_unavailable_without_a_key(self):
        with mock.patch.dict(os.environ, OPENAI_API_KEY=""):
            self.assertEqual(self.ask([])[0].status_code, 503)
            self.assertFalse(self.client.get("/api/trip-options").json["chat_available"])


if __name__ == "__main__":
    unittest.main()
