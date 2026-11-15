"""
One-time codes that confirm a new account's mobile number or email before it is created.

The rider or driver chooses where the code goes: by SMS to the mobile number (sms.py, Twilio)
or by email (mailer.py, Brevo). Codes last 5 minutes, a new one can be asked for after 30
seconds, and 5 wrong tries end a code. Pending codes live in memory only, hashed, keyed by
number and account type: nothing is added to the database, and a server restart simply means
asking for a new code.

SIGNUP_OTP=0 turns the check off (the test suite does this for tests that are not about OTPs).
"""
import hashlib
import hmac
import os
import secrets
import time

OTP_SECONDS = 5 * 60
RESEND_SECONDS = 30
MAX_ATTEMPTS = 5
_KEY = secrets.token_bytes(32)
_pending: dict[tuple[str, str], dict] = {}


class OtpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def required() -> bool:
    return os.environ.get("SIGNUP_OTP", "1") != "0"


def _digest(code: str) -> str:
    return hmac.new(_KEY, code.encode(), hashlib.sha256).hexdigest()


def mask(channel: str, to: str) -> str:
    """+91 ******3467 or ke*****@gmail.com: enough to recognise, not enough to read off a screen."""
    if channel == "sms":
        return f"+91 ******{to[-4:]}"
    name, _, domain = to.partition("@")
    return f"{name[:2]}{'*' * max(len(name) - 2, 3)}@{domain}"


def issue(phone: str, role: str, channel: str, to: str) -> str:
    """A new 6-digit code for this sign-up, or OtpError if one was sent less than 30 seconds ago."""
    now = time.time()
    previous = _pending.get((phone, role))
    if previous and now - previous["sent_at"] < RESEND_SECONDS:
        wait = int(RESEND_SECONDS - (now - previous["sent_at"])) + 1
        raise OtpError(429, f"Please wait {wait} seconds before asking for a new code.")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    _pending[(phone, role)] = {"digest": _digest(code), "channel": channel, "to": to, "sent_at": now,
                               "expires": now + OTP_SECONDS, "attempts": 0}
    return code


def forget(phone: str, role: str) -> None:
    _pending.pop((phone, role), None)


def verify(phone: str, role: str, code: str | None, email: str) -> None:
    """Raises OtpError unless this is the live code for this number, sent to these same details."""
    pending = _pending.get((phone, role))
    if not pending:
        raise OtpError(400, "Ask for a verification code first.")
    if time.time() > pending["expires"]:
        forget(phone, role)
        raise OtpError(400, "This code has expired. Ask for a new one.")
    # The code proves the email or number it was sent to; changing it afterwards needs a new code.
    if pending["channel"] == "email" and pending["to"] != email:
        raise OtpError(400, "The email changed after the code was sent. Ask for a new code.")
    pending["attempts"] += 1
    if not code or not hmac.compare_digest(pending["digest"], _digest(code.strip())):
        if pending["attempts"] >= MAX_ATTEMPTS:
            forget(phone, role)
            raise OtpError(429, "Too many wrong codes. Ask for a new one.")
        raise OtpError(400, "That code is wrong. Check it and try again.")
