"""
The business model of one ride: where each rupee of the fare goes.

    Rider pays the fare (GST included)
      - GST, paid to the government
      = Net fare
      - Platform commission  -> Raahi's revenue
      = Driver payout         -> minus the driver's fuel = driver's take-home

    Raahi's profit = commission - payment processing - per-trip insurance - operations

Two models. "commission" is the one above. "subscription" (the default for new rides) takes no
commission, ever: the rider pays the trip fare plus a small booking fee on top, both on
Raahi's QR payment page. The booking fee is Raahi's; the trip fare is the driver's and is paid
out instantly after the ride, less the daily pass (with the first ride of the day) and a flat
fee per ride after the free ones (10). Raahi's revenue is the pass, the per-ride fees and the
booking fee.

GST (daily pass model):
  * The rider pays fare + booking fee + GST, as separate lines. The booking fee is GST-exclusive:
    GST on it (raahi_gst_pct, 18%) is added on top. GST on the fare (fare_gst_pct, 5%, which an
    e-commerce operator may owe under Section 9(5) of the CGST Act) is added too while
    fare_gst_to_rider is on; the legal position is unsettled, so admins can switch it off.
  * All GST collected is Raahi's tax liability and is never taken from the driver.
  * The pass and the per-ride fee are GST-inclusive: the driver pays exactly the listed amount,
    and Raahi's revenue is that amount less the GST inside it (₹85 = ₹72.03 + ₹12.97 GST).
  * Money is worked out in whole paise, so the lines of a bill always add up to its total.

Every number below is a DEMO ASSUMPTION an admin can edit, not a published tariff or real
company accounts. The assumptions in force are saved with each ride when it is booked, so
editing them later changes new rides only and never rewrites the books for old ones.
"""
from fares import VEHICLES

DEFAULT_ASSUMPTIONS = {
    "raahi_gst_pct": 18.0,           # GST on Raahi's own revenue: pass, per-ride fee, booking fee
    "fare_gst_pct": 5.0,             # GST on the ride fare (Section 9(5) CGST)
    "fare_gst_to_rider": True,       # add fare GST to the rider's bill (switch off without a code change)
    "gstin": "",                     # Raahi's GSTIN, printed on receipts once filled
    "commission_gst_pct": 5.0,       # GST inside a commission app's fare, for the comparison
    "payment_pct": 2.0,              # payment processing fee on everything the rider pays
    "insurance_per_ride": 2.0,       # per-trip accident cover for rider and driver
    "ops_per_ride": 3.0,             # support, maps, servers, marketing, spread per ride
    "pickup_km": 1.5,                # driver's empty drive to the pickup
    "payout_fee": 3.0,               # processing charge for each instant payout to a driver
    "commission_pct": {"bike": 15.0, "erickshaw": 10.0, "auto": 12.0, "cab": 20.0, "shared": 20.0},
    # Driver's fuel or charging cost per km. Shared cabs are priced per seat, so their
    # cost is per seat too (a cab's ~₹7.5/km over about three filled seats).
    "fuel_per_km": {"bike": 2.5, "erickshaw": 0.8, "auto": 3.5, "cab": 7.5, "shared": 2.5},
    # Zero-commission daily pass, the model Jammu's drivers asked for.
    "model": "subscription",
    # The pass is charged once per driver per day, with their first ride, whatever the vehicle.
    # Shared cabs are booked per seat, so for them each seat is one ride: the 10 covered rides,
    # the fee after them and the booking fee all count seats.
    "daily_pass": {"bike": 75.0, "erickshaw": 35.0, "auto": 85.0, "cab": 200.0, "shared": 200.0},
    "free_rides": 10,                # rides a day the pass covers
    "per_ride_fee": {"bike": 7.0, "erickshaw": 2.0, "auto": 10.0, "cab": 20.0, "shared": 15.0},
    # Bike and e-rickshaw fares are small, so their booking fee carries Raahi's per-ride costs
    # (with ₹3 instant payouts, ₹3 and ₹5 left Raahi at ~₹0 and a loss on a 10-ride day).
    "booking_fee": {"bike": 5.0, "erickshaw": 7.0, "auto": 5.0, "cab": 10.0, "shared": 5.0},   # rider pays, on top
}
PER_VEHICLE = ("commission_pct", "fuel_per_km", "daily_pass", "per_ride_fee", "booking_fee")
MODELS = ("subscription", "commission")

GSTIN = __import__("re").compile(r"[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][0-9A-Z]Z[0-9A-Z]")
LIMITS = {
    "raahi_gst_pct": (0, 28), "fare_gst_pct": (0, 28), "commission_gst_pct": (0, 28), "payment_pct": (0, 10), "insurance_per_ride": (0, 100),
    "ops_per_ride": (0, 200), "pickup_km": (0, 20), "payout_fee": (0, 50), "commission_pct": (0, 50), "fuel_per_km": (0, 50),
    "daily_pass": (0, 1000), "free_rides": (0, 100), "per_ride_fee": (0, 200), "booking_fee": (0, 100),
}


def merge(saved: dict | None) -> dict:
    """Saved assumptions over the defaults, so a new field never breaks an old setting."""
    saved = dict(saved or {})
    if "gst_pct" in saved:
        # The old single "GST %" was the GST inside a fare: it lives on for the comparison.
        saved.setdefault("commission_gst_pct", saved.pop("gst_pct"))
    out = {**DEFAULT_ASSUMPTIONS, **saved}
    for key in PER_VEHICLE:
        out[key] = {**DEFAULT_ASSUMPTIONS[key], **((saved or {}).get(key) or {})}
    return out


def validate(values: dict) -> dict:
    clean = merge(values)
    if clean["model"] not in MODELS:
        raise ValueError("Model must be subscription or commission.")
    for key, (low, high) in LIMITS.items():
        items = clean[key].items() if isinstance(clean[key], dict) else [(None, clean[key])]
        for vehicle, value in items:
            if vehicle is not None and vehicle not in VEHICLES:
                raise ValueError(f"Unknown vehicle: {vehicle}")
            if not isinstance(value, (int, float)) or not low <= value <= high:
                name = key.replace("_", " ") + (f" ({vehicle})" if vehicle else "")
                raise ValueError(f"{name} must be between {low} and {high}.")
    if not isinstance(clean["fare_gst_to_rider"], bool):
        raise ValueError("Charge fare GST to rider must be on or off.")
    clean["gstin"] = str(clean.get("gstin") or "").strip().upper()
    if clean["gstin"] and not GSTIN.fullmatch(clean["gstin"]):
        raise ValueError("GSTIN must be 15 characters, like 01ABCDE1234F1Z5.")
    return clean


def booking_fee(vehicle: str, assumptions: dict) -> float:
    """What the rider pays Raahi on top of the trip fare under the daily pass model."""
    a = merge(assumptions)
    return a["booking_fee"][vehicle] if a["model"] == "subscription" else 0.0


def driver_fee(ride_of_day: int, vehicle: str, assumptions: dict) -> float:
    """What the driver owes Raahi for their n-th ride of the day: the pass with the first, the flat
    fee after the free rides, nothing in between. Always nothing under the commission model."""
    a = merge(assumptions)
    if a["model"] != "subscription":
        return 0.0
    if ride_of_day == 1:
        return a["daily_pass"][vehicle]
    return a["per_ride_fee"][vehicle] if ride_of_day > a["free_rides"] else 0.0


def paise(rupees: float) -> int:
    return int(round(rupees * 100))


def rupees_of(p: int) -> float:
    return p / 100


def rider_bill(trip_fare: float, booking: float, assumptions: dict) -> dict:
    """
    What the rider pays, line by line, worked out in paise so the lines add up exactly:
    fare (the driver's) + booking fee (Raahi's) + GST (fare GST if switched on + GST on the fee).
    """
    a = merge(assumptions)
    fare_p, book_p = paise(trip_fare), paise(booking)
    fare_on = bool(a["fare_gst_to_rider"]) and a["model"] == "subscription"
    fare_gst_p = round(fare_p * a["fare_gst_pct"] / 100) if fare_on else 0
    book_gst_p = round(book_p * a["raahi_gst_pct"] / 100)
    total_p = fare_p + book_p + fare_gst_p + book_gst_p
    return {"driver_fare": rupees_of(fare_p), "booking_fee": rupees_of(book_p),
            "fare_gst": rupees_of(fare_gst_p), "booking_gst": rupees_of(book_gst_p),
            "gst": rupees_of(fare_gst_p + book_gst_p), "total": rupees_of(total_p),
            "fare_gst_pct": a["fare_gst_pct"] if fare_on else 0.0, "raahi_gst_pct": a["raahi_gst_pct"],
            "fare_gst_on": fare_on}


def fee_gst(amount: float, assumptions: dict) -> dict:
    """The pass and per-ride fee are GST-inclusive: split an amount into taxable value + GST."""
    a = merge(assumptions)
    amount_p = paise(amount)
    taxable_p = round(amount_p * 100 / (100 + a["raahi_gst_pct"]))
    return {"amount": rupees_of(amount_p), "taxable": rupees_of(taxable_p), "gst": rupees_of(amount_p - taxable_p)}


def ride_economics(fare: float, km: float, vehicle: str, normal_fare: float | None,
                   assumptions: dict, driver_fee: float = 0.0, booking: float = 0.0, bill: dict | None = None) -> dict:
    """
    One ride's money. Daily pass model: `fare` is the trip fare plus the booking fee (before GST),
    `booking` the booking fee in it, `driver_fee` the pass or per-ride fee this ride carried, and
    `bill` the rider's bill as saved at booking (worked out from the settings when missing).
    Commission model: `fare` is what the rider paid, GST included, as a commission app works.
    """
    a = merge(assumptions)
    subscription = a["model"] == "subscription"
    r = lambda x: round(x, 2)   # noqa: E731
    if subscription:
        trip = fare - booking
        bill = bill or rider_bill(trip, booking, a)
        total = bill["total"]
        fee = fee_gst(driver_fee, a)
        commission, net_fare = 0.0, trip
        booking_rev = bill["booking_fee"]                       # GST-exclusive: the whole fee is Raahi's
        revenue = booking_rev + fee["taxable"]
        gst = bill["fare_gst"] + bill["booking_gst"] + fee["gst"]   # all of it Raahi's to pay over
        driver_payout = bill["driver_fare"] - fee["amount"]
        fee_amount, fare_gst, booking_gst, fee_tax = fee["amount"], bill["fare_gst"], bill["booking_gst"], fee["gst"]
    else:
        total = fare
        gst = fare * a["commission_gst_pct"] / (100 + a["commission_gst_pct"])
        net_fare = fare - gst
        commission = net_fare * a["commission_pct"][vehicle] / 100
        revenue, booking_rev, driver_payout = commission, 0.0, net_fare - commission
        fee_amount, fare_gst, booking_gst, fee_tax = 0.0, gst, 0.0, 0.0
    driver_fuel = (km + a["pickup_km"]) * a["fuel_per_km"][vehicle]
    payment_fee = total * a["payment_pct"] / 100                  # on everything the rider pays
    platform_costs = payment_fee + a["insurance_per_ride"] + a["ops_per_ride"] + a["payout_fee"]
    profit = revenue - platform_costs
    return {
        "fare": r(total), "gst": r(gst), "net_fare": r(net_fare), "model": a["model"],
        "fare_gst": r(fare_gst), "booking_gst": r(booking_gst), "fee_gst": r(fee_tax),
        "commission_pct": 0.0 if subscription else a["commission_pct"][vehicle], "commission": r(commission),
        "booking_fee": r(booking_rev), "driver_fee": r(fee_amount), "revenue": r(revenue),
        "driver_payout": r(driver_payout), "driver_fuel": r(driver_fuel),
        "driver_net": r(driver_payout - driver_fuel),
        "payment_fee": r(payment_fee), "insurance": r(a["insurance_per_ride"]), "ops": r(a["ops_per_ride"]),
        "payout_fee": r(a["payout_fee"]),
        "platform_costs": r(platform_costs), "profit": r(profit),
        "margin_pct": r(profit / total * 100) if total else 0.0,
        # What dynamic pricing added (or took off) compared with the plain fare card.
        "pricing_effect": r(fare - booking - normal_fare) if normal_fare is not None else 0.0,
    }


SUM_KEYS = ("fare", "gst", "fare_gst", "booking_gst", "fee_gst", "commission", "booking_fee", "driver_fee", "revenue", "driver_payout", "driver_fuel", "driver_net",
            "payment_fee", "insurance", "ops", "payout_fee", "platform_costs", "profit", "pricing_effect")


def summarise(rows: list) -> dict:
    """Totals and per-ride averages over a list of ride_economics results."""
    totals = {k: round(sum(e[k] for e in rows), 2) for k in SUM_KEYS}
    n = len(rows)
    totals["rides"] = n
    totals["avg_profit"] = round(totals["profit"] / n, 2) if n else 0.0
    totals["avg_fare"] = round(totals["fare"] / n, 2) if n else 0.0
    totals["margin_pct"] = round(totals["profit"] / totals["fare"] * 100, 2) if totals["fare"] else 0.0
    totals["loss_rides"] = sum(1 for e in rows if e["profit"] < 0)
    return totals


# ---------------------------------------------------------------- a driver's day, and guards
# A typical trip length per vehicle (demo assumption), and the day the admin dashboard and the
# warnings look at: the 10 rides the pass covers.
TYPICAL_KM = {"erickshaw": 3, "bike": 5, "auto": 5, "cab": 10, "shared": 40}
DAY_RIDES = 10


def typical_trip(vehicle: str) -> int:
    v = VEHICLES[vehicle]
    return round(v["base"] + v["per_km"] * TYPICAL_KM[vehicle])


def commission_cut(trip: float, vehicle: str, assumptions: dict) -> float:
    """What a commission app would take from the driver on one trip of this fare (GST excluded)."""
    a = merge(assumptions)
    return trip * 100 / (100 + a["commission_gst_pct"]) * a["commission_pct"][vehicle] / 100


def driver_day(vehicle: str, assumptions: dict, rides: int = DAY_RIDES) -> dict:
    """One driver's day under the daily pass, built from the settings, next to a commission app."""
    a = merge(assumptions)
    km, trip = TYPICAL_KM[vehicle], typical_trip(vehicle)
    booking = booking_fee(vehicle, a)
    bill = rider_bill(trip, booking, a)
    charges = [driver_fee(n, vehicle, a) for n in range(1, rides + 1)]
    per_ride = [ride_economics(trip + booking, km, vehicle, trip, a, driver_fee=c, booking=booking, bill=bill)
                for c in charges]
    fees = sum(charges)
    revenue = sum(e["revenue"] for e in per_ride)
    gst = sum(e["gst"] for e in per_ride)
    costs = sum(e["platform_costs"] for e in per_ride)
    payout_fees = sum(e["payout_fee"] for e in per_ride)
    old = commission_cut(trip, vehicle, a) * rides
    r = lambda x: round(x, 2)   # noqa: E731
    return {"km": km, "rides": rides, "trip_fare": trip, "booking_fee": booking, "bill": bill,
            "rider_pays": r(bill["total"] * rides), "driver_fees": r(fees), "driver_gets": r(trip * rides - fees),
            "booking_revenue": r(booking * rides), "fee_revenue": r(revenue - booking * rides),
            "raahi_revenue": r(revenue), "gst_payable": r(gst), "raahi_costs": r(costs), "payout_fees": r(payout_fees),
            "raahi_profit": r(revenue - costs), "raahi_profit_before_payouts": r(revenue - costs + payout_fees),
            "driver_pays": r(fees), "old_commission": r(old), "driver_saves": r(old - fees)}


def warnings(assumptions: dict) -> list:
    """Settings that would leave a driver worse off than on a commission app. A warning, not a block."""
    a = merge(assumptions)
    if a["model"] != "subscription":
        return []
    out = []
    for vehicle in VEHICLES:
        label = VEHICLES[vehicle]["label"]
        trip = typical_trip(vehicle)
        one = commission_cut(trip, vehicle, a)
        if a["daily_pass"][vehicle] > one * DAY_RIDES:
            out.append(f"{label}: the daily pass (₹{a['daily_pass'][vehicle]:g}) is more than a commission app would take "
                       f"on a {DAY_RIDES}-ride day (about ₹{one * DAY_RIDES:.0f} on ₹{trip} trips).")
        if a["per_ride_fee"][vehicle] > one:
            out.append(f"{label}: the fee after {a['free_rides']} rides (₹{a['per_ride_fee'][vehicle]:g}) is more than "
                       f"a commission app's cut on one ride (about ₹{one:.0f} on a ₹{trip} trip).")
    return out


def payout_for(fare: float, owed: float) -> dict:
    """
    The instant payout for one ride: the driver's trip fare, less what they owe Raahi so far
    (this ride's pass or per-ride fee, plus whatever a smaller earlier fare could not cover).
    A deduction never exceeds the fare; the rest waits for the next payout.
    """
    deduction = round(min(max(owed, 0.0), fare), 2)
    return {"fare": round(fare, 2), "deduction": deduction, "amount": round(fare - deduction, 2),
            "still_owed": round(max(owed, 0.0) - deduction, 2)}
