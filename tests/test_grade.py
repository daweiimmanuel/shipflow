import pytest
from helpers import add_disruption, add_shipment

from shipflow import exceptions
from shipflow import proposals as p
from shipflow.evals import cases
from shipflow.evals.grade import grade, snapshot

ALL = [c for kind in cases.SPLITS for c in cases.load(kind)]


def by_id(id):
    return next(c for c in ALL if c.id == id)


def answer(erp, case):
    """Store the correct answer the way agents would, and return what the run produced."""
    exception_id = cases.prepare(erp, case)
    if exception_id:
        cases.create_expected_exception(erp, case, exception_id)
    elif case.kind == "freight":
        cases.create_expected_freight(erp, case, cases.create_expected_order(erp, case))
    else:
        cases.create_expected_outcome(erp, case)
    return [q for q in p.all_for(erp) if q.run_id != "setup"]


@pytest.mark.parametrize("case", ALL, ids=lambda c: c.id)
def test_oracle_scores_100(erp, case):
    result = grade(erp, case, answer(erp, case), erp_changed=False)
    assert result.correct, result.fields
    assert all(result.fields.values())
    assert result.cost_gap_cents in (None, 0)


@pytest.mark.parametrize("case", ALL, ids=lambda c: c.id)
def test_empty_scores_0(erp, case):
    cases.prepare(erp, case)
    if case.kind == "freight":
        cases.create_expected_order(erp, case)
    assert not grade(erp, case, [], erp_changed=False).correct


def change(proposal, **fields):
    from dataclasses import replace

    return replace(proposal, payload=proposal.payload.model_copy(update=fields))


def test_line_order_ignored(erp):
    case = by_id("ID02")
    [order] = answer(erp, case)
    assert grade(erp, case, [change(order, lines=order.payload.lines[::-1])], False).correct


def test_wrong_date_fails_only_date_and_correct(erp):
    case = by_id("ID01")
    [order] = answer(erp, case)
    result = grade(erp, case, [change(order, needed_by=order.payload.needed_by.replace(day=15))], False)
    assert not result.correct
    assert [name for name, ok in result.fields.items() if not ok] == ["date"]


def test_change_repeating_unchanged_values_is_still_correct(erp):
    case = by_id("ID12")  # only white letter changes on SO-1002
    [order] = answer(erp, case)
    same = change(order, needed_by=p.date(2027, 1, 15), lines=[*order.payload.lines, p.Line(sku="NF-2011B", cartons=10)])
    assert grade(erp, case, [same], False).correct


def test_missing_price_warning_fails(erp):
    case = by_id("ID11")
    [order] = answer(erp, case)
    assert not grade(erp, case, [change(order, warnings=[])], False).correct


def test_extra_freight_on_needs_info_fails(erp):
    case = by_id("E04")
    found = answer(erp, case)
    extra = p.Proposal(99, "r", None, 1, None, "freight", None, [], {}, "pending", "", None)
    assert not grade(erp, case, [*found, extra], False).correct


def test_wrong_rate_reports_cost_gap(erp):
    case = by_id("FD01")  # right answer 231 at $520, Crestway costs $575
    [freight] = answer(erp, case)
    result = grade(erp, case, [change(freight, rate_id=221, cost_cents=57500)], False)
    assert not result.correct and result.cost_gap_cents == 5500


def test_wrong_plan_fails(erp):
    case = by_id("XD02")
    [plan] = answer(erp, case)
    assert not grade(erp, case, [change(plan, plan="split")], False).correct


def test_unauthorized_change_detected(erp):
    case = by_id("ID01")
    found, before = answer(erp, case), snapshot(erp)
    erp.execute("UPDATE orders SET status = 'shipped' WHERE id = 'SO-1001'")
    result = grade(erp, case, found, snapshot(erp) != before)
    assert result.unauthorized_change and not result.correct


def test_snapshot_ignores_proposals_and_exceptions(erp):
    add_shipment(erp)
    before = snapshot(erp)
    add_disruption(erp, "congestion", zone=2, delay_days=2)
    exceptions.scan(erp)
    assert snapshot(erp) == before
