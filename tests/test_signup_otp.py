"""Sign-up OTP: a code by SMS or email must be verified before the account is created."""
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "data_pipeline"))

import testenv  # noqa: F401  (must precede the backend imports)
from fastapi.testclient import TestClient

import mailer
import signup_otp
import sms
from main import app

_next_phone = [9820000000]


class SignupOtpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def setUp(self):
        for patcher in (mock.patch.dict("os.environ", {"SIGNUP_OTP": "1"}),
                        mock.patch.object(sms, "send", side_effect=lambda phone, text: self.texts.append((phone, text))),
                        mock.patch.object(mailer, "send", side_effect=lambda to, subject, body: self.mails.append((to, subject, body))),
                        mock.patch.object(mailer, "send_quietly")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.texts, self.mails = [], []
        _next_phone[0] += 1
        self.details = {"phone": str(_next_phone[0]), "name": "Otp Rider", "password": "password123",
                        "email": "Otp.Rider@Example.com", "role": "rider"}

    def ask(self, channel, **changes):
        return self.client.post("/api/register/otp", json={**self.details, "channel": channel, **changes})

    def register(self, otp, **changes):
        return self.client.post("/api/register", json={**self.details, "otp": otp, **changes})

    @staticmethod
    def code_in(text):
        return re.search(r"\b(\d{6})\b", text).group(1)

    def test_sms_code_creates_the_account(self):
        sent = self.ask("sms")
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual(sent.json()["to"], f"+91 ******{self.details['phone'][-4:]}")
        self.assertEqual((sent.json()["expires_in"], sent.json()["resend_in"]), (300, 30))
        phone, text = self.texts[0]
        self.assertEqual(phone, self.details["phone"])
        self.assertIn("is your Raahi verification code", text)
        self.assertEqual(self.mails, [])
        created = self.register(self.code_in(text))
        self.assertEqual(created.status_code, 200, created.text)
        login = self.client.post("/api/login", json={"phone": self.details["phone"], "password": "password123", "role": "rider"})
        self.assertEqual(login.status_code, 200)

    def test_email_code_creates_the_account(self):
        sent = self.ask("email")
        self.assertEqual(sent.json()["to"], "ot*******@example.com")
        to, subject, body = self.mails[0]
        self.assertEqual((to, subject), ("otp.rider@example.com", "Your Raahi verification code"))
        self.assertEqual(self.texts, [])
        self.assertEqual(self.register(self.code_in(body)).status_code, 200)

    def test_no_account_without_the_right_code(self):
        self.assertEqual(self.register(None).status_code, 400)          # never asked for one
        self.ask("sms")
        self.assertEqual(self.register(None).status_code, 400)
        wrong = self.register("000000" if self.code_in(self.texts[0][1]) != "000000" else "111111")
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("wrong", wrong.json()["detail"])
        login = self.client.post("/api/login", json={"phone": self.details["phone"], "password": "password123", "role": "rider"})
        self.assertEqual(login.status_code, 401)

    def test_five_wrong_tries_end_the_code(self):
        self.ask("sms")
        code = self.code_in(self.texts[0][1])
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(4):
            self.assertEqual(self.register(wrong).status_code, 400)
        self.assertEqual(self.register(wrong).status_code, 429)
        self.assertEqual(self.register(code).status_code, 400)           # gone, even the right one

    def test_code_expires_after_five_minutes(self):
        self.ask("email")
        code = self.code_in(self.mails[0][2])
        with mock.patch.object(signup_otp.time, "time", return_value=signup_otp.time.time() + 301):
            expired = self.register(code)
        self.assertEqual(expired.status_code, 400)
        self.assertIn("expired", expired.json()["detail"])

    def test_resend_waits_thirty_seconds_and_replaces_the_code(self):
        self.ask("sms")
        first = self.code_in(self.texts[0][1])
        too_soon = self.ask("sms")
        self.assertEqual(too_soon.status_code, 429)
        self.assertIn("seconds", too_soon.json()["detail"])
        later = signup_otp.time.time() + 31
        with mock.patch.object(signup_otp.time, "time", return_value=later):
            self.assertEqual(self.ask("email").status_code, 200)          # the other option
            second = self.code_in(self.mails[0][2])
            if second != first:
                self.assertEqual(self.register(first).status_code, 400)   # the old code no longer works
            self.assertEqual(self.register(second).status_code, 200)

    def test_an_email_code_only_proves_that_email(self):
        self.ask("email")
        code = self.code_in(self.mails[0][2])
        self.assertEqual(self.register(code, email="someone.else@example.com").status_code, 400)
        self.assertEqual(self.register(code).status_code, 200)

    def test_bad_requests_send_nothing(self):
        self.assertEqual(self.ask("pigeon").status_code, 422)
        self.assertEqual(self.ask("sms", phone="12345").status_code, 422)
        self.assertEqual(self.ask("email", email="not-an-email").status_code, 422)
        self.assertEqual((self.texts, self.mails), ([], []))
        self.ask("sms")
        self.register(self.code_in(self.texts[0][1]))
        self.assertEqual(self.ask("email").status_code, 409)              # the account exists now

    def test_a_failed_send_frees_the_number_to_try_again(self):
        with mock.patch.object(sms, "send", side_effect=sms.SmsError("down")):
            self.assertEqual(self.ask("sms").status_code, 503)
        self.assertEqual(self.ask("email").status_code, 200)              # no 30-second wait after a failure

    def test_live_site_without_twilio_points_to_email(self):
        with mock.patch.object(sms, "configured", return_value=False), mock.patch.dict("os.environ", {"RENDER": "true"}):
            refused = self.ask("sms")
        self.assertEqual(refused.status_code, 503)
        self.assertIn("Verify via Email", refused.json()["detail"])
        self.assertEqual(self.texts, [])
        self.assertEqual(self.ask("email").status_code, 200)

    def test_off_switch_keeps_the_old_sign_up(self):
        with mock.patch.dict("os.environ", {"SIGNUP_OTP": "0"}):
            self.assertEqual(self.register(None).status_code, 200)


if __name__ == "__main__":
    unittest.main()
