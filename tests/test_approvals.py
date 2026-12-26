import json
from datetime import date

import pytest
from helpers import add_disruption, add_email, create_change, create_freight, create_order, dump_erp

from shipflow import proposals as p
from shipflow.approvals import approve, reject


@pytest.fixture(autouse=True)
def email(erp):
    add_email(erp)


@pytest.fixture
def order(agent_conn):
    return create_order(agent_conn)


def order_count(erp):
    return erp.execute("SELECT count(*) FROM orders").fetchone()[0]


def test_erp_unchanged_until_approved(erp, agent_conn):
    before = dump_erp(erp)
    proposal = create_order(agent_conn)
    create_freight(agent_conn, proposal)
    assert dump_erp(erp) == before
    d = approve(erp, proposal)
    assert (d.status, d.order_id) == ("approved", "SO-1011")
    line = erp.execute("SELECT * FROM order_lines WHERE order_id='SO-1011'").fetchone()
    assert (line["sku"], line["cartons"], line["price_cents"]) == ("NF-2011", 80, 4200)


def test_double_approve_applies_once(erp, order):
    assert approve(erp, order) == approve(erp, order)
    assert order_count(erp) == 11


def test_rejected_cannot_be_approved_later(erp, order):
    reject(erp, order, "Wrong SKU")
    assert approve(erp, order).status == "rejected"
    assert order_count(erp) == 10


def test_stale_applies_nothing(erp, order):
    erp.execute("UPDATE products SET version=version+1 WHERE sku='NF-2011'")
    erp.commit()
    d = approve(erp, order)
    assert (d.status, d.stale) == ("stale", ["products:NF-2011"])
    assert order_count(erp) == 10


def test_stale_order_cancels_its_freight(erp, agent_conn, order):
    freight = create_freight(agent_conn, order)
    erp.execute("UPDATE products SET version=version+1 WHERE sku='NF-2011'")
    erp.commit()
    approve(erp, order)
    assert p.get(erp, freight).status == "cancelled"


def test_freight_blocked_until_parent_approved(erp, agent_conn, order):
    freight = create_freight(agent_conn, order)
    with pytest.raises(p.ProposalError, match="Approve the order first"):
        approve(erp, freight)
    approve(erp, order)
    assert approve(erp, freight).status == "approved"
    [row] = erp.execute("SELECT * FROM shipments WHERE order_id='SO-1011'").fetchall()
    assert (row["rate_id"], row["cost_cents"], row["eta"]) == (221, 57500, "2027-01-07")
    assert json.loads(row["lines"]) == {"NF-2011": 80}


def test_freight_stale_when_rate_changes(erp, agent_conn, order):
    freight = create_freight(agent_conn, order)
    approve(erp, order)
    erp.execute("UPDATE freight_rates SET base_cents=1, version=version+1 WHERE id=221")
    erp.commit()
    assert approve(erp, freight).stale == ["freight_rates:221"]


def test_freight_stale_when_order_changed_after_approval(erp, agent_conn, order):
    freight = create_freight(agent_conn, order)
    approve(erp, order)
    erp.execute("UPDATE orders SET version=version+1 WHERE id='SO-1011'")
    erp.commit()
    assert approve(erp, freight).stale == ["orders:SO-1011"]


def test_freight_stale_when_product_weight_changes(erp, agent_conn, order):
    freight = create_freight(agent_conn, order)
    approve(erp, order)
    erp.execute("UPDATE products SET carton_lb=60, version=version+1 WHERE sku='NF-2011'")
    erp.commit()
    assert approve(erp, freight).stale == ["products:NF-2011"]


def test_rejecting_order_cancels_freight(erp, agent_conn, order):
    freight = create_freight(agent_conn, order)
    reject(erp, order, "Duplicate")
    assert p.get(erp, freight).status == "cancelled"


def test_freight_applies_after_change_order_approved(erp, agent_conn):
    change = create_change(agent_conn, cartons=80, needed_by=date(2027, 1, 14))
    freight = create_freight(agent_conn, change)
    assert approve(erp, change).order_id == "SO-1001"
    assert approve(erp, freight).status == "approved"
    row = erp.execute("SELECT * FROM orders WHERE id='SO-1001'").fetchone()
    assert (row["needed_by"], row["version"]) == ("2027-01-14", 3)
    assert [r[0] for r in erp.execute("SELECT rate_id FROM shipments WHERE order_id='SO-1001'")] == [221]
    assert erp.execute("SELECT cartons FROM order_lines WHERE order_id='SO-1001'").fetchone()[0] == 80


def test_change_can_add_a_sku(erp, agent_conn):
    change = p.create(
        agent_conn, run_id="r1", email_id="E1", kind="change_order",
        payload=p.OrderChange(order_id="SO-1001", lines=[p.Line(sku="NF-2411", cartons=5)]),
        evidence=[p.Evidence(field="order_id", quote="Order"), p.Evidence(field="line:NF-2411", quote="2 pallets")],
    )
    approve(erp, change)
    lines = dict(erp.execute("SELECT sku, cartons FROM order_lines WHERE order_id='SO-1001'").fetchall())
    assert lines == {"NF-2011": 40, "NF-2411": 5}


@pytest.mark.parametrize("reason", ["", "   "])
def test_reject_requires_reason(erp, order, reason):
    with pytest.raises(p.ProposalError, match="reason"):
        reject(erp, order, reason)
    assert p.get(erp, order).status == "pending"


def test_approval_writes_audit_before_and_after(erp, agent_conn):
    approve(erp, create_change(agent_conn, cartons=80), actor="sam")
    row = erp.execute("SELECT * FROM audit_log").fetchone()
    assert (row["actor"], row["entity"]) == ("sam", "orders:SO-1001")
    assert json.loads(row["before"])["lines"] == {"NF-2011": 40}
    assert json.loads(row["after"])["lines"] == {"NF-2011": 80}


def test_needs_info_approval_only_marks_email_handled(erp, agent_conn):
    proposal = p.create(agent_conn, run_id="r1", email_id="E1", kind="needs_info",
                        payload=p.NeedsInfo(reason="No PO", question="What is the PO number?"), evidence=[])
    before = dump_erp(erp)
    approve(erp, proposal)
    after = dump_erp(erp)
    assert erp.execute("SELECT status FROM emails").fetchone()[0] == "handled"
    for table in set(before) - {"emails", "audit_log"}:
        assert before[table] == after[table]


def test_failure_while_applying_rolls_everything_back(erp, order):
    erp.execute("CREATE TRIGGER boom BEFORE INSERT ON audit_log BEGIN SELECT RAISE(ABORT, 'boom'); END")
    erp.commit()
    with pytest.raises(Exception, match="boom"):
        approve(erp, order)
    assert order_count(erp) == 10
    assert p.get(erp, order).status == "pending"


def test_truck_count_reaches_the_order(erp):
    parent = create_order(erp, cartons=1200)  # 60,000 lb
    freight = create_freight(erp, parent, rate_id=241)
    assert p.get(erp, freight).payload.trucks == 2
    order_id = approve(erp, parent).order_id
    approve(erp, freight)
    order = erp.execute("SELECT trucks, cost_cents FROM shipments WHERE order_id = ?", (order_id,)).fetchone()
    assert tuple(order) == (2, 310000)


@pytest.mark.parametrize("kind, delay", [("capacity", 0), ("congestion", 3)])
def test_disruption_after_the_proposal_makes_freight_stale(erp, kind, delay):
    parent = create_order(erp)
    freight = create_freight(erp, parent)
    approve(erp, parent)
    add_disruption(erp, kind, zone=2, delay_days=delay)
    decision = approve(erp, freight)
    assert (decision.status, decision.stale) == ("stale", ["freight_rates:221"])
