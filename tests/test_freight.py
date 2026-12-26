from datetime import date

import pytest
from helpers import add_disruption

from shipflow.freight import add_business_days, quote

MON, THU = date(2027, 1, 4), date(2027, 1, 14)


@pytest.fixture
def rates(erp):
    """Replace the tariff with one small, hand-checkable table."""
    erp.execute("DELETE FROM freight_rates")

    def add(id, carrier="Alpha", zone=2, lo=0, hi=10000, base=5000, per_lb=10, transit=2, lift=7500, mode="LTL",
            rate_type="firm", valid=(None, None)):
        erp.execute(
            "INSERT INTO freight_rates VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (id, carrier, mode, zone, lo, hi, base, per_lb, transit, lift, rate_type, *valid),
        )

    return add


def ask(erp, lines=(("NF-2011", 80),), zone=2, received=MON, needed_by=THU, liftgate=False, excluded=(), closed=()):
    return quote(
        erp, zone=zone, lines=list(lines), received=received, needed_by=needed_by,
        needs_liftgate=liftgate, excluded_carriers=list(excluded), closed_weekdays=list(closed),
    )


def test_business_days_skip_weekend():
    assert add_business_days(date(2027, 1, 8), 1) == date(2027, 1, 11)


def test_business_days_from_a_saturday():
    assert add_business_days(date(2027, 1, 9), 1) == date(2027, 1, 11)


def test_cost_and_eta(erp, rates):
    rates(1)
    q = ask(erp, liftgate=True)
    assert q.weight_lb == 4000
    o = q.options[0]
    assert (o.cost_cents, o.ship_date, o.eta, o.on_time) == (52500, date(2027, 1, 5), date(2027, 1, 7), True)


def test_liftgate_fee_only_when_needed(erp, rates):
    rates(1)
    assert ask(erp).options[0].cost_cents == 45000


@pytest.mark.parametrize("lo, hi, found", [(4000, 5000, 1), (3000, 4000, 1), (4001, 5000, 0), (3000, 3999, 0)])
def test_weight_band_edges_inclusive(erp, rates, lo, hi, found):
    rates(1, lo=lo, hi=hi)
    assert len(ask(erp).options) == found


def test_excluded_carrier_absent_ignoring_case(erp, rates):
    rates(1, carrier="Alpha")
    rates(2, carrier="Beta")
    assert [o.carrier for o in ask(erp, excluded=["alpha"]).options] == ["Beta"]


def test_liftgate_unavailable_rate_absent(erp, rates):
    rates(1, lift=None)
    rates(2)
    assert [o.rate_id for o in ask(erp, liftgate=True).options] == [2]
    assert [o.rate_id for o in ask(erp).options] == [1, 2]


def test_late_option_kept_with_on_time_false(erp, rates):
    rates(1, transit=9)
    o = ask(erp).options[0]
    assert (o.eta, o.on_time) == (date(2027, 1, 18), False)


def test_arrival_on_closed_day_moves_to_next_open_day(erp, rates):
    rates(1, transit=3)  # would arrive Friday 8 January
    o = ask(erp, closed=["Fri"], needed_by=date(2027, 1, 8)).options[0]
    assert (o.eta, o.on_time) == (date(2027, 1, 11), False)


def test_unknown_closed_weekday_rejected(erp, rates):
    rates(1)
    with pytest.raises(ValueError, match="Frday"):
        ask(erp, closed=["Frday"])


def test_sorted_by_cost_then_eta(erp, rates):
    rates(1, base=9000)
    rates(2, base=5000, transit=4)
    rates(3, base=5000, transit=1)
    assert [o.rate_id for o in ask(erp).options] == [3, 2, 1]


def test_no_rate_returns_empty_with_note(erp):
    q = ask(erp, zone=4, lines=[("NF-2011", 401)])  # 20,050 lb, no truckload in zone 4
    assert q.options == []
    assert "No rate covers 20,050 lb to zone 4" in q.note


@pytest.mark.parametrize("sku, cartons, trucks", [
    ("NF-2011", 880, 1),  # 44,000 lb, exactly one full truck
    ("NF-2011", 881, 2),
    ("NF-2011", 1761, 3),
    ("NF-6511", 780, 1),  # 37,440 lb on 26 pallets, exactly one full floor
    ("NF-6511", 781, 2),  # still under 44,000 lb, but a 27th pallet
])
def test_full_truckload_is_priced_per_truck(erp, rates, sku, cartons, trucks):
    rates(1, mode="FTL", lo=10001, hi=44000, base=140000, per_lb=0, lift=None)
    o = ask(erp, lines=[(sku, cartons)]).options[0]
    assert (o.trucks, o.cost_cents) == (trucks, trucks * 140000)


def test_part_pallets_of_different_products_share_a_pallet(erp, rates):
    rates(1, mode="FTL", lo=10001, hi=44000, base=140000, per_lb=0, lift=None)
    # 25.5 + 0.5 pallets
    assert ask(erp, lines=[("NF-6511", 765), ("NF-1111", 15)]).options[0].trucks == 1


def test_ltl_is_never_split_over_trucks(erp, rates):
    rates(1, lo=10001, hi=20000)
    assert ask(erp, lines=[("NF-2011", 401)]).options == []


def test_note_says_when_requirements_removed_every_rate(erp, rates):
    rates(1, lift=None)
    q = ask(erp, liftgate=True)
    assert q.options == []
    assert "requirements" in q.note


# Orders received Monday ship on Tuesday 5 January.


@pytest.mark.parametrize("fields, left", [
    ({}, [2]),
    ({"carrier": "alpha"}, [2, 3]),
    ({"mode": "FTL"}, [1, 2, 3]),
    ({"zone": 3}, [1, 2, 3]),
    ({"ends_on": "2027-01-05"}, [2]),
    ({"ends_on": "2027-01-04"}, [1, 2, 3]),
    ({"starts_on": "2027-01-06"}, [1, 2, 3]),
])
def test_capacity_removes_only_matching_firm_rates(erp, rates, fields, left):
    rates(1, carrier="Alpha")
    rates(2, carrier="Alpha", rate_type="spot", base=6000, valid=("2027-01-01", "2027-01-31"))
    rates(3, carrier="Beta", base=7000)
    add_disruption(erp, "capacity", **({"zone": 2} | fields))
    assert [o.rate_id for o in ask(erp).options] == left


@pytest.mark.parametrize("valid, found", [
    (("2027-01-05", "2027-01-05"), 1), (("2027-01-06", "2027-01-31"), 0), (("2026-12-01", "2027-01-04"), 0),
])
def test_spot_rate_only_while_valid(erp, rates, valid, found):
    rates(1, rate_type="spot", valid=valid)
    assert len(ask(erp).options) == found


def test_spot_shows_cheapest_firm_price_even_without_capacity(erp, rates):
    rates(1, base=5000)
    rates(2, base=4000, lift=None)  # cannot do the liftgate, so not a fair comparison
    rates(3, base=1000, mode="FTL")
    rates(4, base=9000, rate_type="spot", valid=("2027-01-01", "2027-01-31"))
    add_disruption(erp, "capacity", zone=2, mode="LTL")
    spot = next(o for o in ask(erp, liftgate=True).options if o.rate_type == "spot")
    assert (spot.cost_cents, spot.firm_cents) == (56500, 52500)


@pytest.mark.parametrize("fields, eta", [
    ({}, 11),                             # Thursday 7 + 2 business days
    ({"starts_on": "2027-01-07"}, 11),    # begins on the planned arrival day
    ({"starts_on": "2027-01-08"}, 7),
    ({"ends_on": "2027-01-04"}, 7),
    ({"carrier": "Beta"}, 7),
])
def test_congestion_adds_business_days_when_the_trip_overlaps(erp, rates, fields, eta):
    rates(1)
    add_disruption(erp, "congestion", **({"zone": 2, "delay_days": 2} | fields))
    assert ask(erp).options[0].eta == date(2027, 1, eta)


def test_congestion_delay_then_closed_day(erp, rates):
    rates(1)
    add_disruption(erp, "congestion", zone=2, delay_days=1)  # Friday, closed
    assert ask(erp, closed=["Fri"]).options[0].eta == date(2027, 1, 11)


def test_notices_explain_disruptions(erp, rates):
    rates(1)
    add_disruption(erp, "capacity", zone=2, mode="FTL", note="Truck shortage")
    add_disruption(erp, "congestion", zone=2, delay_days=2, note="Snow on the pass")
    add_disruption(erp, "congestion", zone=3, delay_days=2, note="Elsewhere")
    notices = " | ".join(ask(erp).notices)
    assert "Truck shortage" in notices and "Snow on the pass" in notices and "Elsewhere" not in notices
