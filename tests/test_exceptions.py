import json

import pytest
from helpers import add_disruption, add_production, add_shipment, dump_erp

from shipflow import exceptions
from shipflow import proposals as p
from shipflow.approvals import approve, reject

# SO-1010: Northgate College, zone 1, 120 cartons NF-2011, needed Thursday 14 January.
# By default 80 are ready on the 4th and the rest on the 13th, so the full order would arrive on the 15th.
NEEDS = dict(needs_liftgate=False, excluded_carriers=[], closed_weekdays=[])
SPLIT_MESSAGE = p.Message(
    subject="Your order NGC-1187",
    body="We can deliver 80 cartons on January 8 and the other 40 on January 15. Tell us if you would rather wait.",
)


def shortage(erp, **kwargs):
    add_production(erp, **kwargs)
    [id] = exceptions.scan(erp)
    return id


def propose(conn, exception_id, plan="split", rate_ids=(131, 110), message=SPLIT_MESSAGE, **kwargs):
    args = NEEDS | dict(run_id="r1", complete_only=False, reason="The full order would be late", evidence=[]) | kwargs
    return p.create_fulfilment(conn, exception_id=exception_id, plan=plan, rate_ids=list(rate_ids), message=message, **args)


def delay(erp, **kwargs):
    add_shipment(erp, **kwargs)
    add_disruption(erp, "congestion", zone=2, delay_days=2, note="Snow on the pass")
    [id] = exceptions.scan(erp)
    return id


def notice(conn, exception_id, body="PO 88190 will now arrive on January 11, still in time.", run_id="r1"):
    return p.create_delay_notice(conn, run_id=run_id, exception_id=exception_id, message=p.Message(subject="Delay", body=body))


# --- finding affected orders ------------------------------------------------


def test_scan_opens_each_exception_once(erp):
    assert shortage(erp) == 1
    assert exceptions.scan(erp) == []


def test_scan_ignores_a_fully_produced_order(erp):
    add_production(erp, ready={"NF-2011": 120})
    assert exceptions.scan(erp) == []


def test_scan_finds_later_arrival_with_its_cause(erp):
    found = exceptions.get(erp, delay(erp))
    assert (found.kind, found.order_id) == ("delay", "SO-1001")
    assert (found.details["old_eta"], found.details["new_eta"]) == ("2027-01-07", "2027-01-11")
    assert "Snow on the pass" in found.details["causes"][0]


def test_scan_leaves_unaffected_shipments_alone(erp):
    add_shipment(erp)
    add_disruption(erp, "congestion", zone=3, delay_days=2)
    assert exceptions.scan(erp) == []


def test_scan_respects_closed_days(erp):
    add_shipment(erp, closed=["Mon"])
    add_disruption(erp, "congestion", zone=2, delay_days=2)
    [id] = exceptions.scan(erp)
    assert exceptions.get(erp, id).details["new_eta"] == "2027-01-12"


# --- partial shipments --------------------------------------------------------


def test_quotes_for_complete_ready_and_rest(erp):
    quotes = p.quote_fulfilment(erp, shortage(erp), **NEEDS)
    assert {k: q.weight_lb for k, q in quotes.items()} == {"complete": 6000, "ready": 4000, "rest": 2000}
    assert not any(o.on_time for o in quotes["complete"].options)
    assert all(o.ship_date.isoformat() == "2027-01-05" for o in quotes["ready"].options)


def test_nothing_ready_leaves_only_complete(erp):
    assert set(p.quote_fulfilment(erp, shortage(erp, ready={}), **NEEDS)) == {"complete"}


def test_split_creates_two_shipments_that_add_up(erp, agent_conn):
    exception_id = shortage(erp)
    before = dump_erp(erp)
    proposal = propose(agent_conn, exception_id)
    assert dump_erp(erp) == before
    assert approve(erp, proposal).order_id == "SO-1010"
    rows = erp.execute("SELECT * FROM shipments ORDER BY seq").fetchall()
    assert [(json.loads(r["lines"]), r["cost_cents"], r["eta"]) for r in rows] == [
        ({"NF-2011": 80}, 44000, "2027-01-08"), ({"NF-2011": 40}, 39000, "2027-01-15"),
    ]
    assert p.order_lines(erp, "SO-1010") == {"NF-2011": 120}


def test_wait_creates_one_shipment_and_needs_no_message_when_on_time(erp, agent_conn):
    exception_id = shortage(erp, rest_ready_on="2027-01-08")  # ships Monday 11, Ironwood arrives on the 14th
    proposal = propose(agent_conn, exception_id, plan="wait", rate_ids=[131], message=None)
    approve(erp, proposal)
    [row] = erp.execute("SELECT * FROM shipments").fetchall()
    assert (json.loads(row["lines"]), row["eta"]) == ({"NF-2011": 120}, "2027-01-14")
    assert erp.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0


@pytest.mark.parametrize("change, error", [
    ({"message": None}, "message"),
    ({"message": p.Message(subject="Order", body="80 on January 8, 40 on January 15.")}, "NGC-1187"),
    ({"message": p.Message(subject="NGC-1187", body="80 on January 8, 40 later.")}, "January 15"),
    ({"message": p.Message(subject="NGC-1187", body="80 on January 18, 40 on January 15.")}, "January 8"),
    ({"rate_ids": [131]}, "2 rate"),
    ({"rate_ids": [131, 999]}, "Rate 999"),
    ({"plan": "wait", "rate_ids": [111], "message": None}, "message"),  # late, so the customer must know
    ({"plan": "both"}, "wait or split"),
    ({"complete_only": True}, "complete_only"),
])
def test_bad_fulfilment_rejected(erp, agent_conn, change, error):
    with pytest.raises(p.ProposalError, match=error):
        propose(agent_conn, shortage(erp), **change)


def test_split_impossible_when_nothing_is_ready(erp, agent_conn):
    with pytest.raises(p.ProposalError, match="Nothing is ready"):
        propose(agent_conn, shortage(erp, ready={}))


def test_approved_message_waits_in_the_outbox(erp, agent_conn):
    proposal = propose(agent_conn, shortage(erp))
    assert erp.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
    approve(erp, proposal)
    approve(erp, proposal)
    [row] = erp.execute("SELECT * FROM outbox").fetchall()
    assert (row["recipient"], row["order_id"]) == ("purchasing@northgate.example", "SO-1010")


def test_reject_changes_nothing(erp, agent_conn):
    proposal = propose(agent_conn, shortage(erp))
    before = dump_erp(erp)
    reject(erp, proposal, "Customer prefers to wait")
    assert dump_erp(erp) == before


@pytest.mark.parametrize("what", ["order", "production", "disruption"])
def test_fulfilment_goes_stale(erp, agent_conn, what):
    proposal = propose(agent_conn, shortage(erp))
    if what == "order":
        erp.execute("UPDATE orders SET version = version + 1 WHERE id = 'SO-1010'")
        erp.commit()
    elif what == "production":
        add_production(erp, ready={"NF-2011": 100}, reported_on="2027-01-05")
    else:
        add_disruption(erp, "congestion", zone=1, delay_days=2)
    assert approve(erp, proposal).status == "stale"
    assert erp.execute("SELECT count(*) FROM shipments").fetchone()[0] == 0


def test_one_open_proposal_per_exception(erp, agent_conn):
    exception_id = shortage(erp)
    first = propose(agent_conn, exception_id)
    with pytest.raises(p.ProposalError, match=f"proposal {first}"):
        propose(agent_conn, exception_id, run_id="r2")
    reject(erp, first, "Try again")
    propose(agent_conn, exception_id, run_id="r3")


# --- delay notices --------------------------------------------------------------


def test_delay_notice_updates_eta_and_queues_message(erp, agent_conn):
    proposal = notice(agent_conn, delay(erp))
    assert erp.execute("SELECT eta FROM shipments").fetchone()[0] == "2027-01-07"
    approve(erp, proposal)
    assert erp.execute("SELECT eta FROM shipments").fetchone()[0] == "2027-01-11"
    assert erp.execute("SELECT recipient FROM outbox").fetchone()[0] == "dana@brightpress.example"
    assert exceptions.scan(erp) == []


def test_delay_notice_must_state_po_and_new_date(erp, agent_conn):
    exception_id = delay(erp)
    with pytest.raises(p.ProposalError, match="January 11"):
        notice(agent_conn, exception_id, "PO 88190 will be late.")
    with pytest.raises(p.ProposalError, match="88190"):
        notice(agent_conn, exception_id, "Your order arrives on January 11.")


def test_delay_notice_stale_when_the_delay_changes(erp, agent_conn):
    proposal = notice(agent_conn, delay(erp))
    add_disruption(erp, "congestion", zone=2, delay_days=4)
    assert approve(erp, proposal).status == "stale"


def test_wrong_kind_of_exception_rejected(erp, agent_conn):
    with pytest.raises(p.ProposalError, match="shortage"):
        notice(agent_conn, shortage(erp))
