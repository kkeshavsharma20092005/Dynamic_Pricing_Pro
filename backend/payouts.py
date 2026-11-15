"""
Instant payouts to drivers, and where they are sent.

Every ride is paid by the rider through Raahi's QR payment page (a demo: no money moves). The
moment a ride is paid, the driver is sent their trip fare, less what they owe Raahi under the daily pass:
the pass with the first ride of the day, nothing on rides 2-10, the per-ride fee after that.
If a fare is smaller than what is owed (a ₹60 bike fare against a ₹75 pass), the rest comes
off the next payout. There is no cash and no paying the driver directly, so there are no
"dues" to chase: everything owed is settled out of payouts.

Payout details (UPI ID or bank account) are stored encrypted and only ever shown masked.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import appdb
import business
from config import DATA_DIR
from rides import day_start, hub, require_driver

router = APIRouter(prefix="/api", tags=["payouts"])

UPI = re.compile(r"[a-zA-Z0-9.\-_]{2,256}@[a-zA-Z][a-zA-Z0-9]{1,63}")
ACCOUNT = re.compile(r"\d{9,18}")
IFSC = re.compile(r"[A-Z]{4}0[A-Z0-9]{6}")


# ---------------------------------------------------------------- encrypted payout details
def _key() -> bytes:
    """PAYOUT_SECRET in production. Locally, a key file kept next to the database."""
    secret = os.environ.get("PAYOUT_SECRET", "").strip()
    if not secret:
        path = Path(os.environ.get("APP_DB_PATH", str(DATA_DIR / "app.db"))).with_name("payout.key")
        if not path.exists():
            path.write_text(Fernet.generate_key().decode())
        secret = path.read_text().strip()
    return base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())


def _fernet() -> Fernet:
    return Fernet(_key())


def mask_upi(upi: str) -> str:
    name, handle = upi.split("@", 1)
    return f"{name[:2]}{'•' * max(len(name) - 2, 3)}@{handle}"


def mask_account(number: str, ifsc: str) -> str:
    return f"A/c ••••{number[-4:]} · {ifsc}"


def clean_account(upi: str | None, number: str | None, ifsc: str | None, name: str) -> dict:
    """A UPI ID, or a bank account number with IFSC. Raises 422 with a plain message."""
    upi = (upi or "").strip()
    number = re.sub(r"\s", "", number or "")
    ifsc = (ifsc or "").strip().upper()
    if upi:
        if not UPI.fullmatch(upi):
            raise HTTPException(422, "Enter a valid UPI ID, like name@okaxis.")
        return {"kind": "upi", "upi": upi.lower(), "name": name}
    if number or ifsc:
        if not ACCOUNT.fullmatch(number):
            raise HTTPException(422, "Enter your bank account number (9 to 18 digits).")
        if not IFSC.fullmatch(ifsc):
            raise HTTPException(422, "Enter the bank's IFSC code, like SBIN0001234.")
        return {"kind": "bank", "number": number, "ifsc": ifsc, "name": name}
    raise HTTPException(422, "Add a UPI ID or a bank account to receive your payouts.")


def save_account(driver_id: int, account: dict) -> dict:
    masked = mask_upi(account["upi"]) if account["kind"] == "upi" else mask_account(account["number"], account["ifsc"])
    secret = _fernet().encrypt(json.dumps(account).encode()).decode()
    with appdb.connect() as conn:
        updated = conn.execute("UPDATE payout_accounts SET kind = ?, secret = ?, masked = ?, updated_at = ? WHERE driver_id = ?",
                               (account["kind"], secret, masked, time.time(), driver_id)).rowcount
        if not updated:
            conn.execute("INSERT INTO payout_accounts (driver_id, kind, secret, masked, updated_at) VALUES (?, ?, ?, ?, ?)",
                         (driver_id, account["kind"], secret, masked, time.time()))
    return {"kind": account["kind"], "masked": masked}


def account_of(driver_id: int) -> dict | None:
    """The decrypted payout details, for sending money only. Never returned by the API."""
    with appdb.connect() as conn:
        row = conn.execute("SELECT secret FROM payout_accounts WHERE driver_id = ?", (driver_id,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(_fernet().decrypt(row["secret"].encode()))
    except InvalidToken:
        return None          # the key changed: the driver is asked to add their details again


def masked_account(driver_id: int) -> dict | None:
    with appdb.connect() as conn:
        row = conn.execute("SELECT kind, masked FROM payout_accounts WHERE driver_id = ?", (driver_id,)).fetchone()
    return {"kind": row["kind"], "masked": row["masked"]} if row else None


# ---------------------------------------------------------------- what is owed, what is sent
def owed_today(driver_id: int) -> dict:
    """
    Today's pass and per-ride fees from the driver's finished rides, less what today's payouts
    have already taken. Only today counts: if the day ends before the pass is fully taken, the
    rest is dropped. The driver never goes negative and nothing carries over.
    """
    since = day_start()
    with appdb.connect() as conn:
        charged = {row["kind"]: float(row["n"]) for row in conn.execute(
            "SELECT COALESCE(fee_kind, 'pass') AS kind, COALESCE(SUM(driver_fee), 0) AS n FROM rides "
            "WHERE driver_id = ? AND status = 'completed' AND created_at >= ? AND driver_fee > 0 "
            "AND (payment_method IS NULL OR payment_method = 'qr_demo') GROUP BY COALESCE(fee_kind, 'pass')",
            (driver_id, since)).fetchall()}
        taken = conn.execute("SELECT COALESCE(SUM(pass_part), 0) AS p, COALESCE(SUM(fee_part), 0) AS f FROM payouts "
                             "WHERE driver_id = ? AND created_at >= ?", (driver_id, since)).fetchone()
    pass_owed = round(max(charged.get("pass", 0.0) - float(taken["p"]), 0.0), 2)
    fee_owed = round(max(charged.get("ride_fee", 0.0) - float(taken["f"]), 0.0), 2)
    return {"pass": pass_owed, "fee": fee_owed, "total": round(pass_owed + fee_owed, 2)}


def still_owed(driver_id: int) -> float:
    return owed_today(driver_id)["total"]


def trip_fare(ride: dict) -> float:
    """The driver's part of what the rider paid: the fare, without Raahi's booking fee or any GST."""
    bill = ride["quote"].get("bill")
    if bill:
        return bill["driver_fare"]
    return round(ride["fare"] - (ride["quote"].get("booking_fee") or 0.0), 2)


def payout_view(row: dict) -> dict:
    view = {k: row[k] for k in ("id", "ride_id", "fare", "charge", "deduction", "amount", "still_owed",
                                "status", "mode", "created_at")}
    view["held"] = row["status"] == "held"
    # The driver's receipt for what was deducted: GST-inclusive, so taxable value + GST.
    view["receipt"] = [{"what": what, "amount": row[part], "taxable": round(row[part] - row[gst], 2), "gst": row[gst]}
                       for what, part, gst in (("Daily pass", "pass_part", "pass_gst"), ("Per-ride fee", "fee_part", "fee_gst"))
                       if row.get(part)]
    return view


def _send(driver_id: int, amount: float, reference: str) -> tuple[str, str | None, str | None]:
    account = account_of(driver_id)
    if amount <= 0:
        return "nothing_to_send", None, None
    if account is None:
        return "held", None, None          # sent as soon as the driver adds a UPI ID or bank account
    # Demo payout: recorded as sent, no money moves. A real launch sends it through the gateway here.
    return "processed", "UPI" if account.get("kind") == "upi" else "IMPS", "demo_" + secrets.token_hex(6)


async def pay_driver(ride: dict) -> dict | None:
    """Called once, right after the rider's payment is captured. Simulated drivers get nothing."""
    driver_id = ride.get("driver_id")
    if not driver_id:
        return None
    with appdb.connect() as conn:
        done = conn.execute("SELECT * FROM payouts WHERE ride_id = ?", (ride["id"],)).fetchone()
    if done:
        return payout_view(dict(done))
    owed = owed_today(driver_id)
    split = business.payout_for(trip_fare(ride), owed["total"])
    pass_part = round(min(split["deduction"], owed["pass"]), 2)        # the pass first, then the fees
    fee_part = round(split["deduction"] - pass_part, 2)
    a = ride["quote"].get("business") or {}
    pass_gst, fee_gst = business.fee_gst(pass_part, a)["gst"], business.fee_gst(fee_part, a)["gst"]
    status, mode, reference = _send(driver_id, split["amount"], f"ride-{ride['id']}")
    with appdb.connect() as conn:
        payout_id = conn.execute(
            "INSERT INTO payouts (ride_id, driver_id, fare, charge, deduction, amount, still_owed, pass_part, fee_part, "
            "pass_gst, fee_gst, status, mode, reference, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ride["id"], driver_id, split["fare"], ride.get("driver_fee") or 0.0, split["deduction"], split["amount"],
             split["still_owed"], pass_part, fee_part, pass_gst, fee_gst, status, mode, reference, time.time())).lastrowid
        row = dict(conn.execute("SELECT * FROM payouts WHERE id = ?", (payout_id,)).fetchone())
    view = payout_view(row)
    await hub.send(driver_id, {"type": "payout", "payout": view, "today": today_summary(driver_id)})
    return view


def release_held(driver_id: int) -> int:
    """Send payouts that waited for the driver's payout details."""
    with appdb.connect() as conn:
        held = [dict(r) for r in conn.execute("SELECT * FROM payouts WHERE driver_id = ? AND status IN ('held', 'failed')",
                                              (driver_id,)).fetchall()]
    for row in held:
        status, mode, reference = _send(driver_id, row["amount"], f"ride-{row['ride_id']}")
        with appdb.connect() as conn:
            conn.execute("UPDATE payouts SET status = ?, mode = ?, reference = ? WHERE id = ?",
                         (status, mode, reference, row["id"]))
    return len(held)


def today_summary(driver_id: int) -> dict:
    with appdb.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM payouts WHERE driver_id = ? AND created_at >= ? ORDER BY id DESC",
                                              (driver_id, day_start())).fetchall()]
    r = lambda x: round(x, 2)   # noqa: E731
    return {"payouts": [payout_view(row) for row in rows], "rides": len(rows),
            "fares": r(sum(x["fare"] for x in rows)), "deductions": r(sum(x["deduction"] for x in rows)),
            "sent": r(sum(x["amount"] for x in rows if x["status"] not in ("held", "failed"))),
            "held": r(sum(x["amount"] for x in rows if x["status"] in ("held", "failed"))),
            "still_owed": still_owed(driver_id)}


# ---------------------------------------------------------------- the driver app
class AccountBody(BaseModel):
    upi: str | None = Field(None, max_length=270)
    account_number: str | None = Field(None, max_length=30)
    ifsc: str | None = Field(None, max_length=15)


@router.get("/driver/payouts")
def my_payouts(user: dict = Depends(require_driver)):
    a = business.merge(appdb.get_setting("business_model"))
    return {**today_summary(user["id"]), "account": masked_account(user["id"]), "gstin": a["gstin"] or None,
            "gst_pct": a["raahi_gst_pct"], "demo": True}


@router.get("/driver/payout-account")
def my_account(user: dict = Depends(require_driver)):
    return {"account": masked_account(user["id"])}


@router.put("/driver/payout-account")
def set_my_account(body: AccountBody, user: dict = Depends(require_driver)):
    saved = save_account(user["id"], clean_account(body.upi, body.account_number, body.ifsc, user["name"]))
    released = release_held(user["id"])
    return {"account": saved, "released": released}

