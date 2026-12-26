"""Freight arithmetic. Plain code, so agents choose between options but never do the maths."""

import math
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from fractions import Fraction

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
PALLETS_PER_TRUCK = 26  # floor positions in a 53 ft trailer, not stacked


@dataclass(frozen=True)
class Option:
    rate_id: int
    carrier: str
    mode: str
    cost_cents: int
    ship_date: date
    eta: date
    on_time: bool
    trucks: int = 1
    rate_type: str = "firm"
    firm_cents: int | None = None  # spot only: cheapest firm price for the same mode, bookable or not


@dataclass(frozen=True)
class Quote:
    weight_lb: int
    options: list[Option]
    note: str | None = None
    notices: list[str] = field(default_factory=list)


def add_business_days(start: date, days: int) -> date:
    """Skips weekends. Public holidays are not modelled."""
    day = start
    while days > 0:
        day += timedelta(days=1)
        if day.weekday() < 5:
            days -= 1
    return day


def _trucks(weight: int, pallets: Fraction, max_lb: int) -> int:
    """Trucks for a full truckload: whichever runs out first, weight or floor space."""
    return max(math.ceil(Fraction(weight, max_lb)), math.ceil(pallets / PALLETS_PER_TRUCK))


def _disruptions(conn, kind: str, zone: int, carrier: str, mode: str, first: date, last: date) -> list[sqlite3.Row]:
    """Disruptions of this kind that touch a trip between two dates."""
    return conn.execute(
        """SELECT * FROM disruptions WHERE kind = ? AND zone = ? AND starts_on <= ? AND ends_on >= ?
           AND (carrier IS NULL OR carrier = ? COLLATE NOCASE) AND (mode IS NULL OR mode = ?)""",
        (kind, zone, last.isoformat(), first.isoformat(), carrier, mode),
    ).fetchall()


def arrival(
    conn: sqlite3.Connection,
    *,
    zone: int,
    carrier: str,
    mode: str,
    ship_date: date,
    transit_days: int,
    closed_weekdays: list[str],
) -> date:
    eta = add_business_days(ship_date, transit_days)
    congestion = _disruptions(conn, "congestion", zone, carrier, mode, ship_date, eta)
    eta = add_business_days(eta, max((d["delay_days"] for d in congestion), default=0))
    while WEEKDAYS[eta.weekday()] in closed_weekdays:
        eta = add_business_days(eta, 1)
    return eta


def congestion_notes(conn, *, zone, carrier, mode, ship_date, transit_days, closed_weekdays) -> list[str]:
    """Why a trip takes longer. Takes the same arguments as `arrival`."""
    planned = add_business_days(ship_date, transit_days)
    return [d["note"] for d in _disruptions(conn, "congestion", zone, carrier, mode, ship_date, planned)]


def _notices(conn, zone: int, ship_date: date) -> list[str]:
    notices = []
    for d in conn.execute(
        "SELECT * FROM disruptions WHERE zone = ? AND ends_on >= ? ORDER BY id", (zone, ship_date.isoformat())
    ):
        what = " ".join(x for x in (d["carrier"], d["mode"]) if x) or "all freight"
        effect = "no firm capacity" if d["kind"] == "capacity" else f"{d['delay_days']} extra business days"
        notices.append(f"Zone {zone}, {what}, {d['starts_on']} to {d['ends_on']}: {effect}. {d['note']}")
    return notices


def quote(
    conn: sqlite3.Connection,
    *,
    zone: int,
    lines: list[tuple[str, int]],
    received: date,
    needed_by: date,
    needs_liftgate: bool,
    excluded_carriers: list[str],
    closed_weekdays: list[str],
) -> Quote:
    unknown = [d for d in closed_weekdays if d not in WEEKDAYS[:5]]
    if unknown:
        raise ValueError(f"Unknown weekday {', '.join(unknown)}. Use Mon, Tue, Wed, Thu or Fri.")
    if len(set(closed_weekdays)) == 5:
        raise ValueError("At least one weekday must be open for delivery.")

    weight, pallets = 0, Fraction(0)
    for sku, cartons in lines:
        product = conn.execute("SELECT carton_lb, cartons_per_pallet FROM products WHERE sku = ?", (sku,)).fetchone()
        weight += product["carton_lb"] * cartons
        pallets += Fraction(cartons, product["cartons_per_pallet"])

    ship_date = add_business_days(received, 1)
    notices = _notices(conn, zone, ship_date)
    # For a full truckload max_lb is the limit of one truck, and more trucks can be added.
    rates = conn.execute(
        """SELECT * FROM freight_rates WHERE zone = ? AND min_lb <= ? AND (max_lb >= ? OR mode = 'FTL')
           AND (rate_type = 'firm' OR ? BETWEEN valid_from AND valid_until)""",
        (zone, weight, weight, ship_date.isoformat()),
    ).fetchall()
    if not rates:
        return Quote(weight, [], f"No rate covers {weight:,} lb to zone {zone}.", notices)

    excluded = {c.casefold() for c in excluded_carriers}
    options = []
    firm_cents: dict[str, int] = {}
    for rate in rates:
        if rate["carrier"].casefold() in excluded or (needs_liftgate and rate["liftgate_cents"] is None):
            continue
        trucks = _trucks(weight, pallets, rate["max_lb"]) if rate["mode"] == "FTL" else 1
        cost = rate["base_cents"] * trucks + rate["cents_per_lb"] * weight
        if needs_liftgate:
            cost += rate["liftgate_cents"]
        if rate["rate_type"] == "firm":
            firm_cents[rate["mode"]] = min(cost, firm_cents.get(rate["mode"], cost))
            if _disruptions(conn, "capacity", zone, rate["carrier"], rate["mode"], ship_date, ship_date):
                continue
        eta = arrival(
            conn, zone=zone, carrier=rate["carrier"], mode=rate["mode"], ship_date=ship_date,
            transit_days=rate["transit_days"], closed_weekdays=closed_weekdays,
        )
        options.append(
            Option(rate["id"], rate["carrier"], rate["mode"], cost, ship_date, eta, eta <= needed_by, trucks,
                   rate["rate_type"])
        )
    options = [replace(o, firm_cents=firm_cents.get(o.mode)) if o.rate_type == "spot" else o for o in options]
    options.sort(key=lambda o: (o.cost_cents, o.eta, o.rate_id))
    note = None if options else f"{len(rates)} rates cover {weight:,} lb, but none is available for the requirements given."
    return Quote(weight, options, note, notices)
