from datetime import date

import pytest
from helpers import add_email, create_change, create_freight, create_order

from shipflow import approvals
from shipflow import proposals as p


@pytest.fixture(autouse=True)
def email(erp):
    add_email(erp)


def test_quote_matches_across_wraps_and_smart_quotes(agent_conn):
    assert create_order(agent_conn, quote='"2 pallets" of your 20LB letter') > 0


@pytest.mark.parametrize("quote", ["900 pallets", "", "  "])
def test_fabricated_or_empty_quote_rejected(agent_conn, quote):
    with pytest.raises(p.ProposalError, match="not found in the email"):
        create_order(agent_conn, quote=quote)


def test_missing_evidence_names_the_field(agent_conn):
    with pytest.raises(p.ProposalError, match="needed_by, line:NF-2011"):
        create_order(agent_conn, evidence=[p.Evidence(field="po_number", quote="PO 88213")])


def test_duplicate_po_in_open_proposal_rejected(agent_conn):
    create_order(agent_conn, run_id="r1")
    with pytest.raises(p.ProposalError, match="88213"):
        create_order(agent_conn, run_id="r2")


def test_duplicate_po_in_orders_rejected(agent_conn):
    with pytest.raises(p.ProposalError, match="SO-1001"):
        create_order(agent_conn, po="88190")


def test_po_can_be_proposed_again_after_rejection(erp):
    approvals.reject(erp, create_order(erp, run_id="r1"), "wrong quantity")
    assert create_order(erp, run_id="r2") == 2


@pytest.mark.parametrize("kwargs, message", [
    ({"sku": "NF-9"}, "NF-9"),
    ({"customer": "C99"}, "C99"),
    ({"cartons": 0}, "at least 1"),
    ({"needed_by": date(2026, 1, 14)}, "before the email"),
    ({"customer": "C02"}, "brightpress.example"),
])
def test_invalid_order_rejected(agent_conn, kwargs, message):
    with pytest.raises(p.ProposalError, match=message):
        create_order(agent_conn, **kwargs)


def test_second_outcome_in_same_run_rejected(agent_conn):
    create_order(agent_conn)
    with pytest.raises(p.ProposalError, match="already"):
        p.create(agent_conn, run_id="r1", email_id="E1", kind="not_an_order",
                 payload=p.NotAnOrder(reason="spam"), evidence=[])


@pytest.mark.parametrize("kwargs, message", [
    ({"order_id": "SO-9"}, "SO-9"),
    ({"order_id": "SO-1002"}, "brightpress.example"),
    ({"cartons": None}, "nothing"),
    ({"cartons": 40}, "nothing"),
])
def test_invalid_change_rejected(agent_conn, kwargs, message):
    with pytest.raises(p.ProposalError, match=message):
        create_change(agent_conn, **kwargs)


def test_shipped_order_cannot_change(erp, agent_conn):
    add_email(erp, id="E2", sender="desk@pinecrest.example")
    with pytest.raises(p.ProposalError, match="shipped"):
        create_change(agent_conn, order_id="SO-1006", email_id="E2")


def test_freight_is_costed_by_the_server(agent_conn):
    freight = p.get(agent_conn, create_freight(agent_conn, create_order(agent_conn)))
    # 4,000 lb: 9500 + (8 + 2*2) * 4000
    assert (freight.payload.cost_cents, freight.payload.eta, freight.payload.on_time) == (57500, date(2027, 1, 7), True)
    assert freight.parent_id == 1


def test_freight_rate_must_fit_the_requirements(agent_conn):
    order = create_order(agent_conn)
    with pytest.raises(p.ProposalError, match="Rate 101"):
        create_freight(agent_conn, order, rate_id=101)
    with pytest.raises(p.ProposalError, match="Rate 231"):  # Ironwood offers no liftgate
        create_freight(agent_conn, order, rate_id=231, needs_liftgate=True,
                       evidence=[p.Evidence(field="needs_liftgate", quote="closed on Fridays")])


def test_freight_requirement_needs_evidence(agent_conn):
    with pytest.raises(p.ProposalError, match="closed_weekdays"):
        create_freight(agent_conn, create_order(agent_conn), closed_weekdays=["Fri"])


def test_freight_evidence_may_come_from_delivery_notes(erp, agent_conn):
    erp.execute("UPDATE customers SET delivery_notes='No dock here.' WHERE id='C01'")
    erp.commit()
    order = create_order(agent_conn)
    assert create_freight(agent_conn, order, needs_liftgate=True,
                          evidence=[p.Evidence(field="needs_liftgate", quote="no dock")])


def test_freight_only_for_orders_and_only_once(agent_conn):
    order = create_order(agent_conn)
    freight = create_freight(agent_conn, order)
    with pytest.raises(p.ProposalError, match="already"):
        create_freight(agent_conn, order)
    with pytest.raises(p.ProposalError, match="not an order"):
        create_freight(agent_conn, freight)


def test_freight_for_a_change_uses_the_changed_order(agent_conn):
    change = create_change(agent_conn, cartons=80)  # SO-1001 was 40 cartons
    assert p.quote_for(agent_conn, change, False, [], []).weight_lb == 4000


def test_unknown_proposal(agent_conn):
    with pytest.raises(p.ProposalError, match="99"):
        p.get(agent_conn, 99)


@pytest.mark.parametrize("text, quote, found", [
    ("Send \u201c2 pallets\u201d\n> of  letter", '"2 PALLETS" of letter', "\u201c2 pallets\u201d\n> of  letter"),
    ("  a  b  ", "b", "b"),
    ("Stra\u00dfe 5", "STRASSE 5", "Stra\u00dfe 5"),
    ("nothing here", "pallets", None),
    ("text", "  ", None),
])
def test_locate_returns_the_original_text(text, quote, found):
    span = p.locate(text, quote)
    assert (span and text[slice(*span)]) == found
