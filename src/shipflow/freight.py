"""Freight arithmetic. Plain code, so agents choose between options but never do the maths."""

import sqlite3
from dataclasses import dataclass
from datetime import date, timedelta

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class Option:
    rate_id: int
    carrier: str
    mode: str
    cost_cents: int
    ship_date: date
    eta: date
    on_time: bool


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

    weight = 0
    for sku, cartons in lines:
        carton_lb = conn.execute("SELECT carton_lb FROM products WHERE sku = ?", (sku,)).fetchone()[0]
        weight += carton_lb * cartons

    rates = conn.execute(
        "SELECT * FROM freight_rates WHERE zone = ? AND min_lb <= ? AND max_lb >= ?", (zone, weight, weight)
    ).fetchall()
    if not rates:
        return Quote(weight, [], f"No rate covers {weight:,} lb to zone {zone}.")

    excluded = {c.casefold() for c in excluded_carriers}
    ship_date = add_business_days(received, 1)
    options = []
    for rate in rates:
        if rate["carrier"].casefold() in excluded or (needs_liftgate and rate["liftgate_cents"] is None):
            continue
        cost = rate["base_cents"] + rate["cents_per_lb"] * weight
        if needs_liftgate:
            cost += rate["liftgate_cents"]
        eta = _arrival(ship_date, rate["transit_days"], closed_weekdays)
        options.append(Option(rate["id"], rate["carrier"], rate["mode"], cost, ship_date, eta, eta <= needed_by))
    options.sort(key=lambda o: (o.cost_cents, o.eta, o.rate_id))
    note = None if options else f"{len(rates)} rates cover {weight:,} lb, but none meets the requirements given."
    return Quote(weight, options, note)
