"""
The business model of one ride: where each rupee of the fare goes.

    Rider pays the fare (GST included)
      - GST, paid to the government
      = Net fare
      - Platform commission  -> Raahi's revenue
      = Driver payout         -> minus the driver's fuel = driver's take-home

    Raahi's profit = commission - payment processing - per-trip insurance - operations

Two models. "commission" is the one above. "subscription" (the default for new rides) takes no
commission: the driver buys a daily pass with the first ride of the day, rides after the free
ones (10) cost a flat fee each, and a small booking fee can be added to a vehicle's fare (on
bikes and e-rickshaws, whose fares are too small to carry the costs otherwise). Raahi's revenue
is then the pass, the per-ride fees and the booking fee; the rest of the fare is the driver's.

Every number below is a DEMO ASSUMPTION an admin can edit, not a published tariff or real
company accounts. The assumptions in force are saved with each ride when it is booked, so
editing them later changes new rides only and never rewrites the books for old ones.
"""
from fares import VEHICLES

DEFAULT_ASSUMPTIONS = {
    "gst_pct": 5.0,                  # GST on passenger transport via an aggregator
    "payment_pct": 2.0,              # payment gateway fee on the fare
    "insurance_per_ride": 2.0,       # per-trip accident cover for rider and driver
    "ops_per_ride": 3.0,             # support, maps, servers, marketing, spread per ride
    "pickup_km": 1.5,                # driver's empty drive to the pickup
    "commission_pct": {"bike": 15.0, "erickshaw": 10.0, "auto": 12.0, "cab": 20.0, "shared": 20.0},
    # Driver's fuel or charging cost per km. Shared cabs are priced per seat, so their
    # cost is per seat too (a cab's ~₹7.5/km over about three filled seats).
    "fuel_per_km": {"bike": 2.5, "erickshaw": 0.8, "auto": 3.5, "cab": 7.5, "shared": 2.5},
    # Zero-commission daily pass, the model Jammu's drivers asked for.
    "model": "subscription",
    # Set so that on a typical day, and on a busy one, the driver pays less than the old
    # commission and Raahi still covers its per-ride costs (see driver_day in rides.py).
    "daily_pass": {"bike": 60.0, "erickshaw": 20.0, "auto": 75.0, "cab": 150.0, "shared": 150.0},
    "free_rides": 10,                # rides a day the pass covers
    "per_ride_fee": {"bike": 5.0, "erickshaw": 2.0, "auto": 10.0, "cab": 15.0, "shared": 15.0},
    "booking_fee": {"bike": 1.0, "erickshaw": 5.0, "auto": 0.0, "cab": 0.0, "shared": 0.0},   # paid by the rider
}
PER_VEHICLE = ("commission_pct", "fuel_per_km", "daily_pass", "per_ride_fee", "booking_fee")
MODELS = ("subscription", "commission")

LIMITS = {
    "gst_pct": (0, 28), "payment_pct": (0, 10), "insurance_per_ride": (0, 100),
    "ops_per_ride": (0, 200), "pickup_km": (0, 20), "commission_pct": (0, 50), "fuel_per_km": (0, 50),
    "daily_pass": (0, 1000), "free_rides": (0, 100), "per_ride_fee": (0, 200), "booking_fee": (0, 100),
}


def merge(saved: dict | None) -> dict:
    """Saved assumptions over the defaults, so a new field never breaks an old setting."""
    out = {**DEFAULT_ASSUMPTIONS, **(saved or {})}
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


def ride_economics(fare: float, km: float, vehicle: str, normal_fare: float | None,
                   assumptions: dict, driver_fee: float = 0.0, booking: float = 0.0) -> dict:
    """booking: the booking fee inside `fare`; driver_fee: what the driver owed Raahi for this ride."""
    a = merge(assumptions)
    gst = fare * a["gst_pct"] / (100 + a["gst_pct"])
    net_fare = fare - gst
    subscription = a["model"] == "subscription"
    commission = 0.0 if subscription else net_fare * a["commission_pct"][vehicle] / 100
    booking_net = booking * 100 / (100 + a["gst_pct"]) if subscription else 0.0
    fee = driver_fee if subscription else 0.0
    revenue = commission + booking_net + fee
    driver_payout = net_fare - commission - booking_net - fee
    driver_fuel = (km + a["pickup_km"]) * a["fuel_per_km"][vehicle]
    payment_fee = fare * a["payment_pct"] / 100
    platform_costs = payment_fee + a["insurance_per_ride"] + a["ops_per_ride"]
    profit = revenue - platform_costs
    r = lambda x: round(x, 2)
    return {
        "fare": r(fare), "gst": r(gst), "net_fare": r(net_fare), "model": a["model"],
        "commission_pct": 0.0 if subscription else a["commission_pct"][vehicle], "commission": r(commission),
        "booking_fee": r(booking_net), "driver_fee": r(fee), "revenue": r(revenue),
        "driver_payout": r(driver_payout), "driver_fuel": r(driver_fuel),
        "driver_net": r(driver_payout - driver_fuel),
        "payment_fee": r(payment_fee), "insurance": r(a["insurance_per_ride"]), "ops": r(a["ops_per_ride"]),
        "platform_costs": r(platform_costs), "profit": r(profit),
        "margin_pct": r(profit / fare * 100) if fare else 0.0,
        # What dynamic pricing added (or took off) compared with the plain fare card.
        "pricing_effect": r(fare - normal_fare) if normal_fare is not None else 0.0,
    }


SUM_KEYS = ("fare", "gst", "commission", "booking_fee", "driver_fee", "revenue", "driver_payout", "driver_fuel", "driver_net",
            "payment_fee", "insurance", "ops", "platform_costs", "profit", "pricing_effect")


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
