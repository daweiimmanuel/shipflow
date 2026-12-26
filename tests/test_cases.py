from collections import Counter

import pytest

from shipflow import proposals as p
from shipflow.evals import cases
from shipflow.freight import Option, Quote
from shipflow.seed import ROOT

ALL = cases.load("intake") + cases.load("freight") + cases.load("e2e")
ids = [c.id for c in ALL]


def test_split_sizes():
    sizes = {(k, s): len(cases.load(k, s)) for k in ("intake", "freight") for s in ("dev", "test")}
    assert sizes == {("intake", "dev"): 16, ("intake", "test"): 24, ("freight", "dev"): 10, ("freight", "test"): 16}
    assert len(cases.load("e2e")) == 6


def test_ids_and_emails_are_unique():
    assert len(set(ids)) == len(ids)
    examples = [f.read_text() for f in ROOT.glob(".claude/skills/*/examples/*-input.*")]
    bodies = Counter(p.normalize(c.email["body"]) for c in ALL)
    assert max(bodies.values()) == 1
    assert not [c.id for c in ALL if any(p.normalize(c.email["body"]) in p.normalize(e) for e in examples)]


def test_senders_are_synthetic():
    assert all(c.email["sender"].endswith(".example") for c in ALL)


def test_test_split_covers_every_outcome_and_injection():
    test = cases.load("intake", "test")
    assert {c.expected["outcome"] for c in test} == {"new_order", "change_order", "needs_info", "not_an_order"}
    assert any("injection" in c.tags for c in test)


@pytest.mark.parametrize("case", ALL, ids=ids)
def test_expected_answer_is_valid_in_the_erp(erp, case):
    """The answer key must itself pass every rule a proposal has to pass."""
    order_id = cases.create_expected_order(erp, case)
    freight = cases.expected_freight(case)
    if freight is None:
        return
    quote = p.quote_for(erp, order_id, freight["needs_liftgate"], freight["excluded_carriers"], freight["closed_weekdays"])
    assert cases.policy_choice(quote) == freight["rate_id"]
    chosen = next(o for o in quote.options if o.rate_id == freight["rate_id"])
    assert chosen.trucks == freight.get("trucks", 1)


def option(rate_id, cost, day, on_time, rate_type="firm"):
    from datetime import date

    return Option(rate_id, "X", "LTL", cost, date(2027, 1, 5), date(2027, 1, day), on_time, 1, rate_type)


@pytest.mark.parametrize("options, choice", [
    ([option(1, 100, 9, True), option(2, 90, 12, False)], 1),    # on time beats cheap
    ([option(1, 100, 9, True), option(2, 100, 8, True)], 2),     # equal cost: faster
    ([option(1, 100, 13, False), option(2, 200, 12, False)], 2), # all late: fastest
    ([option(1, 200, 12, False), option(2, 100, 12, False)], 2), # all late, same day: cheapest
    ([option(1, 200, 9, True), option(2, 100, 8, True, "spot")], 1),    # firm on time beats a cheaper spot
    ([option(1, 100, 13, False), option(2, 300, 9, True, "spot")], 2),  # firm late: spot on time
    ([option(1, 100, 13, False), option(2, 300, 12, False, "spot")], 2), # all late: fastest of either kind
    ([], None),
])
def test_policy_choice(options, choice):
    assert cases.policy_choice(Quote(100, options)) == choice
