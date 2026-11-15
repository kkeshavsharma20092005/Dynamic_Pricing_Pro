"""Gateway-only payments, the booking fee split, instant payouts, admin guards and the day view."""
import asyncio
import json
import os
import secrets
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
import payouts
from main import app

A = business.DEFAULT_ASSUMPTIONS
JAMMU = {"lat": 32.7266, "lon": 74.8570, "name": "Jammu City"}
GANDHI_NAGAR = {"lat": 32.7100, "lon": 74.8600, "name": "Gandhi Nagar"}
PHOTO = "data:image/jpeg;base64,/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAP8="
_next = [9840000000]


class PayoutMathsTests(unittest.TestCase):
    def test_deduction_never_exceeds_the_fare_and_the_rest_waits(self):
        self.assertEqual(business.payout_for(60, 75), {"fare": 60, "deduction": 60, "amount": 0, "still_owed": 15})
        self.assertEqual(business.payout_for(60, 15), {"fare": 60, "deduction": 15, "amount": 45, "still_owed": 0})
        self.assertEqual(business.payout_for(100, 0)["amount"], 100)

    def test_the_twelve_ride_auto_day(self):
        owed, sent = 0.0, []
        for n in range(1, 13):
            owed += business.driver_fee(n, "auto", A)
            p = business.payout_for(100, owed)
            owed = p["still_owed"]
            sent.append(p["amount"])
        self.assertEqual(sent, [15] + [100] * 9 + [90, 90])
        self.assertEqual(sum(sent), 1095)

    def test_payout_fee_is_a_cost_of_every_ride(self):
        e = business.ride_economics(105, 5, "auto", 100, A, driver_fee=0, booking=5)
        self.assertAlmostEqual(e["platform_costs"], 110.9 * 0.02 + 2 + 3 + 3, places=2)      # payment fee on all the rider pays
        cheaper = business.ride_economics(105, 5, "auto", 100, {**A, "payout_fee": 0}, booking=5)
        self.assertAlmostEqual(e["profit"], cheaper["profit"] - 3)


class GuardAndDashboardTests(unittest.TestCase):
    def test_no_warnings_on_the_agreed_prices(self):
        self.assertEqual(business.warnings(A), [])

    def test_warns_when_the_pass_or_fee_beats_a_commission_app(self):
        dear = business.warnings({**A, "daily_pass": {"auto": 500}, "per_ride_fee": {"cab": 90}})
        self.assertTrue(any(w.startswith("Auto") and "daily pass" in w for w in dear))
        self.assertTrue(any(w.startswith("Cab") and "fee after" in w for w in dear))
        self.assertEqual(business.warnings({**A, "model": "commission", "daily_pass": {"auto": 500}}), [])

    def test_day_numbers_come_from_the_settings(self):
        auto = business.driver_day("auto", A)
        self.assertEqual((auto["rides"], auto["trip_fare"], auto["driver_fees"], auto["bill"]["total"]), (10, 100, 85, 110.9))
        self.assertAlmostEqual(auto["raahi_revenue"], 50 + 72.03, places=2)              # booking fees + pass less GST
        self.assertAlmostEqual(auto["gst_payable"], 10 * 5.9 + 12.97, places=2)
        self.assertAlmostEqual(auto["raahi_costs"], 10 * (2 + 3 + 3 + 0.02 * 110.9), places=1)
        self.assertAlmostEqual(auto["raahi_profit_before_payouts"], 122.03 - 10 * (5 + 0.02 * 110.9), places=1)
        self.assertAlmostEqual(auto["raahi_profit"], auto["raahi_profit_before_payouts"] - 30, places=2)
        self.assertAlmostEqual(auto["driver_saves"], 10 * 100 / 1.05 * 0.12 - 85, places=2)
        # Change a setting and the day follows it.
        self.assertAlmostEqual(business.driver_day("auto", {**A, "daily_pass": {"auto": 59}})["raahi_profit"],
                               auto["raahi_profit"] - 22.03, places=1)
        expected = {"bike": 49.8, "erickshaw": 39.6, "auto": 49.8, "cab": 162.5, "shared": 111.6}   # net of GST, before payouts
        for vehicle, profit in expected.items():
            self.assertAlmostEqual(business.driver_day(vehicle, A)["raahi_profit_before_payouts"], profit, delta=0.1)


class GstTests(unittest.TestCase):
    def test_rider_bill_with_and_without_fare_gst(self):
        on = business.rider_bill(100, 5, A)
        self.assertEqual((on["driver_fare"], on["booking_fee"], on["fare_gst"], on["booking_gst"], on["gst"], on["total"]),
                         (100, 5, 5, 0.9, 5.9, 110.9))
        off = business.rider_bill(100, 5, {**A, "fare_gst_to_rider": False})
        self.assertEqual((off["fare_gst"], off["booking_gst"], off["gst"], off["total"]), (0, 0.9, 0.9, 105.9))

    def test_lines_always_add_up_to_the_paise(self):
        for fare in (37, 61, 99.99, 113, 263, 1427):
            for booking in (0, 3, 5, 10):
                b = business.rider_bill(fare, booking, A)
                lines = [b["driver_fare"], b["booking_fee"], b["fare_gst"], b["booking_gst"]]
                self.assertEqual(sum(round(x * 100) for x in lines), round(b["total"] * 100))
                self.assertEqual(round(b["gst"] * 100), round(b["fare_gst"] * 100) + round(b["booking_gst"] * 100))

    def test_pass_and_fee_are_gst_inclusive(self):
        self.assertEqual(business.fee_gst(85, A), {"amount": 85, "taxable": 72.03, "gst": 12.97})
        self.assertEqual(business.fee_gst(10, A), {"amount": 10, "taxable": 8.47, "gst": 1.53})
        e = business.ride_economics(105, 5, "auto", 100, A, driver_fee=85, booking=5)
        self.assertAlmostEqual(e["driver_payout"], 15)            # exactly ₹85 off; GST is never taken from the driver
        self.assertAlmostEqual(e["fee_gst"], 12.97)

    def test_gstin_is_checked(self):
        self.assertEqual(business.validate({"gstin": "01abcde1234f1z5"})["gstin"], "01ABCDE1234F1Z5")
        with self.assertRaises(ValueError):
            business.validate({"gstin": "not-a-gstin"})
        with self.assertRaises(ValueError):
            business.validate({"fare_gst_to_rider": "yes"})


class PayoutApiTests(unittest.TestCase):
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
            self.client.post("/api/register", json={"phone": phone, "name": f"Payout {role}", "password": "password123",
                                                    "role": role, "vehicle": vehicle, "email": "p@example.com"})
        token = self.client.post("/api/login", json={"phone": phone, "password": "password123", "role": role}).json()["token"]
        return {"Authorization": "Bearer " + token}, phone

    def driver(self, vehicle="auto", upi="arjun.singh@okaxis"):
        headers, phone = self.account("driver", vehicle)
        body = {"document": "aadhaar", "id_image": PHOTO, "selfie": PHOTO, "licence_image": PHOTO, "rc_image": PHOTO,
                "plate": f"JK02PO{_next[0] % 10000:04d}", "consent": True}
        if upi:
            body["upi"] = upi
        with mock.patch("mailer.send_quietly"):
            self.assertEqual(self.client.post("/api/kyc", headers=headers, json=body).status_code, 200)
        check = next(v for v in self.client.get("/api/admin/verifications", headers=self.admin).json()["pending"] if v["phone"] == phone)
        with mock.patch("mailer.send_quietly"), mock.patch("sms.send"):
            self.client.post(f"/api/admin/verifications/{check['id']}", headers=self.admin, json={"approve": True, "gender": "male"})
        self.client.post("/api/driver/state", headers=headers, json={"online": True, "lat": JAMMU["lat"], "lon": JAMMU["lon"]})
        self.addCleanup(lambda: self.client.post("/api/driver/state", headers=headers, json={"online": False}))
        return headers

    def driver_id(self, headers):
        return self.client.get("/api/me", headers=headers).json()["id"]

    def finished_ride(self, rider, driver, vehicle="auto"):
        ride = self.client.post("/api/rides", headers=rider, json={"pickup": JAMMU, "dropoff": GANDHI_NAGAR, "vehicle": vehicle}).json()
        for _ in range(40):
            if self.client.post(f"/api/rides/{ride['id']}/accept", headers=driver).status_code == 200:
                break
            time.sleep(0.2)
        for step in ("arrived", "in_progress", "completed"):
            self.client.post(f"/api/rides/{ride['id']}/advance/{step}", headers=driver)
        return ride["id"]

    def set_trip(self, ride_id, fare, booking):
        """Pin a ride to an exact fare, as in the spec's examples."""
        with appdb.connect() as conn:
            quote = json.loads(conn.execute("SELECT quote FROM rides WHERE id = ?", (ride_id,)).fetchone()["quote"])
            bill = business.rider_bill(fare, booking, A)
            quote.update(booking_fee=booking, driver_fare=fare, bill=bill)
            conn.execute("UPDATE rides SET fare = ?, quote = ? WHERE id = ?", (bill["total"], json.dumps(quote), ride_id))

    def clone(self, ride_id, driver_fee, kind=None):
        """Another finished, unpaid ride of the same driver, the same day."""
        kind = kind or ("ride_fee" if driver_fee else None)
        with appdb.connect() as conn:
            cols = [c for c in dict(conn.execute("SELECT * FROM rides WHERE id = ?", (ride_id,)).fetchone())
                    if c not in ("id", "pay_token", "driver_fee", "fee_kind", "paid_at", "payment_method")]
            new_id = conn.execute(f"INSERT INTO rides ({', '.join(cols)}, pay_token, driver_fee, fee_kind) SELECT {', '.join(cols)}, ?, ?, ? "
                                  "FROM rides WHERE id = ?", (secrets.token_urlsafe(16), driver_fee, kind, ride_id)).lastrowid
        return new_id

    def pay(self, ride_id):
        with appdb.connect() as conn:
            token = conn.execute("SELECT pay_token FROM rides WHERE id = ?", (ride_id,)).fetchone()["pay_token"]
        paid = self.client.post(f"/api/pay/{token}")
        self.assertEqual(paid.status_code, 200, paid.text)
        with appdb.connect() as conn:
            return dict(conn.execute("SELECT * FROM payouts WHERE ride_id = ?", (ride_id,)).fetchone())

    def test_twelve_rides_pay_out_1095_and_the_booking_fee_stays_with_raahi(self):
        rider, _ = self.account("rider")
        driver = self.driver("auto")
        first = self.finished_ride(rider, driver)
        self.set_trip(first, 100, 5)
        sent = [self.pay(first)]          # each ride is paid as it ends, before the next one
        for n in range(2, 13):
            sent.append(self.pay(self.clone(first, business.driver_fee(n, "auto", A))))
        self.assertEqual([p["amount"] for p in sent], [15] + [100] * 9 + [90, 90])
        self.assertEqual(sum(p["amount"] for p in sent), 1095)
        self.assertTrue(all(p["fare"] == 100 for p in sent))            # booking fee and GST never reach the payout
        self.assertEqual((sent[0]["pass_part"], sent[0]["pass_gst"]), (85, 12.97))
        self.assertEqual((sent[10]["fee_part"], sent[10]["fee_gst"]), (10, 1.53))
        self.assertTrue(all(p["status"] == "processed" for p in sent))
        today = self.client.get("/api/driver/payouts", headers=driver).json()
        self.assertEqual((today["rides"], today["sent"], today["deductions"], today["still_owed"]), (12, 1095, 105, 0))
        self.assertEqual(today["account"]["masked"], "ar" + "•" * 9 + "@okaxis")
        # Paying again changes nothing.
        self.assertEqual(self.pay(first)["amount"], 15)

    def test_a_fare_below_the_pass_carries_the_rest_to_the_next_payout(self):
        rider, _ = self.account("rider")
        driver = self.driver("bike")
        first = self.finished_ride(rider, driver, "bike")
        self.set_trip(first, 60, 3)
        p1 = self.pay(first)
        p2 = self.pay(self.clone(first, 0.0))
        self.assertEqual((p1["deduction"], p1["amount"], p1["still_owed"]), (60, 0, 15))
        self.assertEqual((p2["deduction"], p2["amount"], p2["still_owed"]), (15, 45, 0))
        self.assertEqual((p2["pass_part"], p2["fee_part"]), (15, 0))

    def test_what_the_day_could_not_cover_is_dropped(self):
        rider, _ = self.account("rider")
        driver = self.driver("bike")
        first = self.finished_ride(rider, driver, "bike")
        self.set_trip(first, 60, 3)
        self.assertEqual(self.pay(first)["still_owed"], 15)
        # The day ends: move that ride and its payout to yesterday.
        with appdb.connect() as conn:
            conn.execute("UPDATE rides SET created_at = created_at - 86400 WHERE id = ?", (first,))
            conn.execute("UPDATE payouts SET created_at = created_at - 86400 WHERE ride_id = ?", (first,))
        self.assertEqual(payouts.still_owed(self.driver_id(driver)), 0)
        with appdb.connect() as conn:
            conn.execute("UPDATE rides SET created_at = created_at + 86400 WHERE id = ?", (first,))   # template for today's ride
        later = self.clone(first, 0.0)
        with appdb.connect() as conn:
            conn.execute("UPDATE rides SET created_at = created_at - 86400 WHERE id = ?", (first,))
        p = self.pay(later)
        self.assertEqual((p["deduction"], p["amount"]), (0, 60))       # nothing carried over, never negative

    def test_gst_report_adds_up(self):
        from datetime import datetime, timedelta, timezone
        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).strftime("%Y-%m-%d")
        before = self.client.get(f"/api/admin/gst?start={today}&end={today}", headers=self.admin).json()["totals"]
        rider, _ = self.account("rider")
        driver = self.driver("auto")
        first = self.finished_ride(rider, driver)
        self.set_trip(first, 100, 5)
        self.pay(first)                                                 # ₹5 + ₹0.90 from the rider, ₹12.97 inside the pass
        for n in range(2, 12):
            self.pay(self.clone(first, business.driver_fee(n, "auto", A)))   # the 11th carries a ₹10 fee: ₹1.53 GST
        after = self.client.get(f"/api/admin/gst?start={today}&end={today}", headers=self.admin).json()["totals"]
        delta = {k: round(after[k] - before[k], 2) for k in after}
        self.assertEqual(delta, {"fare_gst": 55.0, "booking_gst": 9.9, "pass_gst": 12.97, "fee_gst": 1.53, "total": 79.4})
        self.assertEqual(self.client.get("/api/admin/gst?start=2026-11-20&end=2026-11-01", headers=self.admin).status_code, 422)

    def test_payouts_wait_for_payout_details_then_go(self):
        rider, _ = self.account("rider")
        driver = self.driver("auto", upi=None)
        ride = self.finished_ride(rider, driver)
        self.set_trip(ride, 100, 5)
        first = self.pay(ride)                                             # ₹100 fare less the ₹85 pass
        self.assertEqual((first["status"], first["amount"]), ("held", 15))
        clone = self.clone(ride, 0.0)
        held = self.pay(clone)
        self.assertEqual((held["status"], held["amount"]), ("held", 100))
        bad = self.client.put("/api/driver/payout-account", headers=driver, json={"upi": "not a upi"})
        self.assertEqual(bad.status_code, 422)
        saved = self.client.put("/api/driver/payout-account", headers=driver, json={"account_number": "123456789012", "ifsc": "sbin0001234"})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["account"]["masked"], "A/c ••••9012 · SBIN0001234")
        with appdb.connect() as conn:
            row = conn.execute("SELECT * FROM payouts WHERE ride_id = ?", (clone,)).fetchone()
            secret = conn.execute("SELECT secret FROM payout_accounts WHERE driver_id = ?", (self.driver_id(driver),)).fetchone()["secret"]
        self.assertEqual(row["status"], "processed")
        self.assertNotIn("123456789012", secret)                            # stored encrypted
        self.assertEqual(payouts.account_of(self.driver_id(driver))["number"], "123456789012")

    def test_the_rider_sees_the_split_and_there_is_no_cash_or_dues(self):
        rider, _ = self.account("rider")
        driver = self.driver("auto")
        ride = self.finished_ride(rider, driver)
        self.set_trip(ride, 100, 5)
        view = self.client.get("/api/rides", headers=rider).json()[0]
        b = view["breakdown"]
        self.assertEqual((b["driver_fare"], b["booking_fee"], b["gst"], b["total"]), (100, 5, 5.9, 110.9))
        with appdb.connect() as conn:
            token = conn.execute("SELECT pay_token FROM rides WHERE id = ?", (ride,)).fetchone()["pay_token"]
        page = self.client.get(f"/pay/{token}").text
        for line in ("Fare (goes to your driver)", "Booking fee (Raahi)", "&#8377;5.90", "5% on fare &#8377;5.00",
                     "18% on booking fee &#8377;0.90", "&#8377;110.90", "Zero commission"):
            self.assertIn(line, page)
        self.assertIn(self.client.post(f"/api/rides/{ride}/cash", headers=driver).status_code, (404, 405))
        self.assertIn(self.client.post("/api/driver/pass/pay", headers=driver).status_code, (404, 405))
        self.assertIn(self.client.get("/passpay/anything").status_code, (404, 405))

    def test_admin_gets_the_payout_fee_field_and_warnings(self):
        report = self.client.get("/api/admin/business", headers=self.admin).json()
        self.assertEqual(report["assumptions"]["payout_fee"], 3.0)
        self.assertEqual(report["warnings"], [])
        self.assertEqual(report["sample_day"]["auto"], business.driver_day("auto", A))
        saved = self.client.put("/api/admin/business", headers=self.admin, json={"payout_fee": 4, "daily_pass": {"auto": 500}})
        self.assertEqual(saved.status_code, 200)                           # a warning, not a block
        self.assertTrue(any(w.startswith("Auto") for w in saved.json()["warnings"]))
        self.assertEqual(self.client.put("/api/admin/business", headers=self.admin, json={"payout_fee": 99}).status_code, 422)

    def test_driver_onboarding_checks_the_payout_details(self):
        headers, _ = self.account("driver", "auto")
        body = {"document": "aadhaar", "id_image": PHOTO, "selfie": PHOTO, "licence_image": PHOTO, "rc_image": PHOTO,
                "plate": f"JK02PQ{_next[0] % 10000:04d}", "consent": True, "account_number": "12", "ifsc": "SBIN0001234"}
        with mock.patch("mailer.send_quietly"):
            self.assertEqual(self.client.post("/api/kyc", headers=headers, json=body).status_code, 422)


if __name__ == "__main__":
    unittest.main()
