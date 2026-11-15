"""Zero-commission daily pass: the fee schedule, the e-rickshaw booking fee, and fees set on accept."""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "data_pipeline"))

import testenv  # noqa: F401  (must precede the backend imports)
from fastapi.testclient import TestClient

import appdb
import business
from main import app

A = business.DEFAULT_ASSUMPTIONS
JAMMU = {"lat": 32.7266, "lon": 74.8570, "name": "Jammu City"}
GANDHI_NAGAR = {"lat": 32.7100, "lon": 74.8600, "name": "Gandhi Nagar"}
PHOTO = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP8="
_next = [9830000000]


class ScheduleTests(unittest.TestCase):
    def test_the_agreed_fees(self):
        self.assertEqual(A["model"], "subscription")
        self.assertEqual(A["daily_pass"], {"bike": 75.0, "erickshaw": 35.0, "auto": 85.0, "cab": 200.0, "shared": 200.0})
        self.assertEqual(A["free_rides"], 10)
        self.assertEqual(A["per_ride_fee"], {"bike": 7.0, "erickshaw": 2.0, "auto": 10.0, "cab": 20.0, "shared": 15.0})
        self.assertEqual(A["booking_fee"], {"bike": 5.0, "erickshaw": 7.0, "auto": 5.0, "cab": 10.0, "shared": 5.0})
        self.assertEqual(A["payout_fee"], 3.0)
        # Left as they were.
        self.assertEqual((A["payment_pct"], A["insurance_per_ride"], A["ops_per_ride"], A["pickup_km"]), (2.0, 2.0, 3.0, 1.5))
        # GST: the old single field becomes the comparison's, and Raahi's and the fare's are new.
        self.assertEqual((A["raahi_gst_pct"], A["fare_gst_pct"], A["fare_gst_to_rider"], A["gstin"], A["commission_gst_pct"]),
                         (18.0, 5.0, True, "", 5.0))
        self.assertEqual(business.merge({"gst_pct": 12})["commission_gst_pct"], 12)

    def test_pass_with_the_first_ride_then_the_fee_after_ten(self):
        fees = [business.driver_fee(n, "auto", A) for n in range(1, 13)]
        self.assertEqual(fees, [85.0] + [0.0] * 9 + [10.0, 10.0])
        self.assertEqual(business.driver_fee(1, "cab", A), 200.0)
        commission = {**A, "model": "commission"}
        self.assertEqual(business.driver_fee(1, "cab", commission), 0.0)
        self.assertEqual(business.booking_fee("erickshaw", commission), 0.0)

    def test_every_rupee_is_accounted_for_under_the_pass(self):
        e = business.ride_economics(105, 5, "auto", 100, A, driver_fee=80, booking=5)  # the books must balance
        self.assertEqual(e["commission"], 0.0)
        self.assertEqual(e["fare"], 110.9)                         # ₹100 + ₹5 + ₹5.90 GST
        self.assertAlmostEqual(e["gst"] + e["revenue"] + e["driver_payout"], e["fare"], places=2)
        self.assertAlmostEqual(e["driver_payout"], 100 - 80)       # the whole trip fare, less the fee; never GST
        self.assertAlmostEqual(e["revenue"], 5 + 67.80, places=2)  # the whole booking fee + the ₹80 fee less its GST
        rickshaw = business.ride_economics(45, 3, "erickshaw", 40, A, booking=5)
        self.assertAlmostEqual(rickshaw["booking_fee"], 5)          # GST-exclusive: all of it is Raahi's
        self.assertAlmostEqual(rickshaw["driver_payout"], 40)
        self.assertAlmostEqual(rickshaw["gst"] + rickshaw["revenue"] + rickshaw["driver_payout"], rickshaw["fare"], places=2)

    def test_model_must_be_known(self):
        with self.assertRaises(ValueError):
            business.validate({"model": "barter"})
        with self.assertRaises(ValueError):
            business.validate({"daily_pass": {"cab": 5000}})


class PassApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()
        admin = cls.client.post("/api/login", json={"phone": "9000000001", "password": "admin-test-password", "role": "admin"})
        cls.admin = {"Authorization": "Bearer " + admin.json()["token"]}

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def tearDown(self):
        appdb.set_setting("business_model", A)

    def account(self, role, vehicle=None):
        _next[0] += 1
        phone = str(_next[0])
        with mock.patch("mailer.send_quietly"):
            self.client.post("/api/register", json={"phone": phone, "name": f"Pass {role}", "password": "password123",
                                                    "role": role, "vehicle": vehicle, "email": "p@example.com"})
        token = self.client.post("/api/login", json={"phone": phone, "password": "password123", "role": role}).json()["token"]
        return {"Authorization": "Bearer " + token}, phone

    def driver(self, vehicle="cab"):
        headers, phone = self.account("driver", vehicle)
        with mock.patch("mailer.send_quietly"):
            self.client.post("/api/kyc", headers=headers, json={"document": "aadhaar", "id_image": PHOTO, "selfie": PHOTO,
                                                                 "licence_image": PHOTO, "rc_image": PHOTO,
                                                                 "plate": f"JK02PS{_next[0] % 10000:04d}", "consent": True})
        check = next(v for v in self.client.get("/api/admin/verifications", headers=self.admin).json()["pending"] if v["phone"] == phone)
        with mock.patch("mailer.send_quietly"), mock.patch("sms.send"):
            self.client.post(f"/api/admin/verifications/{check['id']}", headers=self.admin, json={"approve": True, "gender": "male"})
        self.client.post("/api/driver/state", headers=headers, json={"online": True, "lat": JAMMU["lat"], "lon": JAMMU["lon"]})
        self.addCleanup(lambda: self.client.post("/api/driver/state", headers=headers, json={"online": False}))
        return headers

    def take_ride(self, rider, driver, vehicle="cab"):
        ride = self.client.post("/api/rides", headers=rider, json={"pickup": JAMMU, "dropoff": GANDHI_NAGAR, "vehicle": vehicle}).json()
        for _ in range(40):
            accepted = self.client.post(f"/api/rides/{ride['id']}/accept", headers=driver)
            if accepted.status_code == 200:
                break
            time.sleep(0.2)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        for step in ("arrived", "in_progress", "completed"):
            self.client.post(f"/api/rides/{ride['id']}/advance/{step}", headers=driver)
        with appdb.connect() as conn:
            return dict(conn.execute("SELECT * FROM rides WHERE id = ?", (ride["id"],)).fetchone())

    def test_quote_shows_fare_plus_booking_fee(self):
        rider, _ = self.account("rider")
        quote = self.client.post("/api/quote", headers=rider, json={"pickup": JAMMU, "dropoff": GANDHI_NAGAR}).json()
        self.assertTrue(quote["zero_commission"])
        for option in quote["options"]:
            bill = option["bill"]
            self.assertEqual(option["booking_fee"], A["booking_fee"][option["vehicle"]])
            self.assertEqual(bill["driver_fare"], option["driver_fare"])                        # on top, never inside
            self.assertEqual(option["fare"], bill["total"])
            self.assertEqual(round(bill["driver_fare"] * 100) + round(bill["booking_fee"] * 100) + round(bill["gst"] * 100),
                             round(bill["total"] * 100))
        self.client.put("/api/admin/business", headers=self.admin, json={"model": "commission"})
        plain = self.client.post("/api/quote", headers=rider, json={"pickup": JAMMU, "dropoff": GANDHI_NAGAR}).json()
        self.assertFalse(plain["zero_commission"])
        self.assertTrue(all(o["booking_fee"] == 0 and o["fare"] == o["driver_fare"] and o["bill"]["gst"] == 0 for o in plain["options"]))

    def test_first_ride_carries_the_pass_and_the_eleventh_ten_rupees(self):
        rider, _ = self.account("rider")
        driver = self.driver("cab")
        before = self.client.get("/api/driver/pass", headers=driver).json()
        self.assertEqual((before["rides_today"], before["next_ride_fee"], before["daily_pass"]), (0, 200.0, 200.0))
        first = self.take_ride(rider, driver)
        self.assertEqual(first["driver_fee"], 200.0)
        # Nine more rides earlier today, copied from the first, then the eleventh for real.
        with appdb.connect() as conn:
            columns = [c for c in dict(conn.execute("SELECT * FROM rides WHERE id = ?", (first["id"],)).fetchone()) if c != "id"]
            for _ in range(9):
                conn.execute(f"INSERT INTO rides ({', '.join(columns)}) SELECT {', '.join(columns)} FROM rides WHERE id = ?", (first["id"],))
        status = self.client.get("/api/driver/pass", headers=driver).json()
        self.assertEqual((status["rides_today"], status["next_ride_fee"]), (10, 20.0))
        eleventh = self.take_ride(rider, driver)
        self.assertEqual(eleventh["driver_fee"], 20.0)
        report = self.client.get("/api/admin/business", headers=self.admin).json()
        row = next(r for r in report["rides"] if r["id"] == eleventh["id"])
        self.assertEqual(row["economics"]["driver_fee"], 20.0)
        self.assertEqual(row["economics"]["commission"], 0.0)

    def test_admin_sees_a_drivers_day(self):
        day = self.client.get("/api/admin/business", headers=self.admin).json()["sample_day"]
        for vehicle in ("erickshaw", "bike", "auto", "cab", "shared"):    # drivers gain on every vehicle
            self.assertEqual(day[vehicle]["rides"], 10)
            self.assertGreater(day[vehicle]["driver_saves"], 0, vehicle)
            self.assertGreater(day[vehicle]["raahi_profit"], 0, vehicle)     # and Raahi too, payout fees included
        self.assertEqual(day["cab"]["driver_fees"], 200.0)

    def test_pass_card_is_for_drivers_only(self):
        rider, _ = self.account("rider")
        self.assertEqual(self.client.get("/api/driver/pass", headers=rider).status_code, 403)


if __name__ == "__main__":
    unittest.main()
