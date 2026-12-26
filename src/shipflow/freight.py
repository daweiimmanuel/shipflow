"""Freight arithmetic. Plain code, so agents choose between options but never do the maths."""

import math
import sqlite3
from dataclasses import dataclass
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


@dataclass(frozen=True)
class Quote:
    weight_lb: int
    options: list[Option]
    note: str | None = None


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


def _arrival(ship_date: date, transit_days: int, closed_weekdays: list[str]) -> date:
    eta = add_business_days(ship_date, transit_days)
    while WEEKDAYS[eta.weekday()] in closed_weekdays:
        eta = add_business_days(eta, 1)
    return eta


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

    # For a full truckload max_lb is the limit of one truck, and more trucks can be added.
    rates = conn.execute(
        "SELECT * FROM freight_rates WHERE zone = ? AND min_lb <= ? AND (max_lb >= ? OR mode = 'FTL')",
        (zone, weight, weight),
    ).fetchall()
    if not rates:
        return Quote(weight, [], f"No rate covers {weight:,} lb to zone {zone}.")

    excluded = {c.casefold() for c in excluded_carriers}
    ship_date = add_business_days(received, 1)
    options = []
    for rate in rates:
        if rate["carrier"].casefold() in excluded or (needs_liftgate and rate["liftgate_cents"] is None):
            continue
        trucks = _trucks(weight, pallets, rate["max_lb"]) if rate["mode"] == "FTL" else 1
        cost = rate["base_cents"] * trucks + rate["cents_per_lb"] * weight
        if needs_liftgate:
            cost += rate["liftgate_cents"]
        eta = _arrival(ship_date, rate["transit_days"], closed_weekdays)
        options.append(
            Option(rate["id"], rate["carrier"], rate["mode"], cost, ship_date, eta, eta <= needed_by, trucks)
        )
    options.sort(key=lambda o: (o.cost_cents, o.eta, o.rate_id))
    note = None if options else f"{len(rates)} rates cover {weight:,} lb, but none meets the requirements given."
    return Quote(weight, options, note)
