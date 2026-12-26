import json
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient
from helpers import (
    add_disruption, add_email, add_production, add_shipment, add_spot, create_change, create_freight, create_order,
    dump_erp,
)

from shipflow import approvals, exceptions
from shipflow import proposals as p
from shipflow.web.app import create_app

HOST = "http://127.0.0.1:8000"


@pytest.fixture
def client(erp_path):
    return TestClient(create_app(erp_path), base_url=HOST, headers={"origin": HOST})


@pytest.fixture
def pending(erp):
    add_email(erp)
    return create_order(erp)


def text(response):
    """What a person reads, without tags."""
    return " ".join(re.sub(r"<[^>]+>", " ", response.text).split())


def add_run(conn, id="r1", email_id="E1", mode="replay", status="completed", error=None):
    conn.execute(
        """INSERT INTO runs (id, email_id, mode, prompt_version, model, status, error, cost_usd, started_at)
           VALUES (?, ?, ?, 'v3', 'claude-test-model', ?, ?, 0.12, '2026-12-30T10:00:00+00:00')""",
        (id, email_id, mode, status, error),
    )
    conn.commit()


# --- what the reviewer sees -------------------------------------------------


def test_email_html_is_escaped(client, erp):
    add_email(erp, body="PO 88213 <script>alert(1)</script> 2 pallets needed by January 14")
    html = client.get(f"/review/{create_order(erp)}").text
    assert "<script>alert(1)" not in html and "&lt;script&gt;alert(1)" in html


def test_order_shows_values_next_to_their_evidence(client, pending):
    page = client.get(f"/review/{pending}")
    for value in ("Bright Press", "88213", "Jan 14, 2027", "NF-2011", "80"):
        assert value in text(page)
    # The email wraps this quote over a reply marker and uses curly quotes. It is still found and marked.
    assert re.search(r"<mark[^>]*>[^<]*2 pallets", page.text)
    for anchor in re.findall(r'href="#(ev-[^"]+)"', page.text):
        assert f'id="{anchor}"' in page.text


def test_change_shows_before_and_after(client, erp):
    add_email(erp)
    change = create_change(erp, cartons=80, needed_by=date(2027, 1, 14))
    before = erp.execute("SELECT cartons FROM order_lines WHERE order_id = 'SO-1001' AND sku = 'NF-2011'").fetchone()[0]
    assert re.search(rf"\b{before}\b.*\b80\b", text(client.get(f"/review/{change}")))
    client.post(f"/review/{change}/approve")
    assert re.search(rf"\b{before}\b.*\b80\b", text(client.get(f"/review/{change}")))


def test_warnings_are_shown(client, erp):
    add_email(erp)
    payload = p.NewOrder(customer_id="C01", po_number="88213", needed_by=date(2027, 1, 14),
                         lines=[p.Line(sku="NF-2011", cartons=80)], warnings=["The email says $1.00 per carton."])
    evidence = [p.Evidence(field=f, quote="PO 88213") for f in ("po_number", "needed_by", "line:NF-2011")]
    id = p.create(erp, run_id="r1", email_id="E1", kind="new_order", payload=payload, evidence=evidence)
    assert "The email says $1.00 per carton." in text(client.get(f"/review/{id}"))


def test_spot_premium_is_shown(client, erp, pending):
    add_disruption(erp, "capacity", zone=2)
    add_spot(erp, 940, zone=2, base=60000, per_lb=1, transit=2)
    create_freight(erp, pending, rate_id=940)
    freight = p.all_for(erp)[-1].payload
    page = text(client.get(f"/review/{pending}"))
    assert "Spot rate" in page
    assert f"${(freight.cost_cents - freight.firm_cents) / 100:,.2f} more" in page


def test_split_shows_both_deliveries_and_the_message(client, erp):
    add_production(erp)
    [exception_id] = exceptions.scan(erp)
    quotes = p.quote_fulfilment(erp, exception_id, False, [], [])
    chosen = [quotes["ready"].options[0], quotes["rest"].options[0]]
    order = erp.execute("SELECT po_number FROM orders WHERE id = 'SO-1010'").fetchone()
    body = " and ".join(f"{o.eta:%B} {o.eta.day}" for o in chosen)
    id = p.create_fulfilment(
        erp, run_id="r1", exception_id=exception_id, plan="split", rate_ids=[o.rate_id for o in chosen],
        needs_liftgate=False, excluded_carriers=[], closed_weekdays=[], complete_only=False, reason="Late otherwise",
        evidence=[], message=p.Message(subject=f"PO {order['po_number']}", body=body),
    )
    page = text(client.get(f"/review/{id}"))
    assert "Delivery 1 of 2" in page and "Delivery 2 of 2" in page
    assert body in page and "not send" in page
    client.post(f"/review/{id}/approve")
    assert "outbox" in text(client.get(f"/review/{id}"))


def test_delay_shows_old_and_new_date(client, erp):
    add_shipment(erp)
    add_disruption(erp, "congestion", zone=2, delay_days=2, note="Storm at the depot")
    [exception_id] = exceptions.scan(erp)
    details = exceptions.get(erp, exception_id).details
    new = date.fromisoformat(details["new_eta"])
    po = erp.execute("SELECT po_number FROM orders WHERE id = 'SO-1001'").fetchone()[0]
    id = p.create_delay_notice(erp, run_id="r1", exception_id=exception_id,
                               message=p.Message(subject=f"PO {po}", body=f"{new:%B} {new.day}"))
    page = text(client.get(f"/review/{id}"))
    assert "Jan 7, 2027" in page and f"{new:%b} {new.day}, 2027" in page and "Storm at the depot" in page


def test_replay_label_shows_date_and_prompt(client, erp, pending):
    add_run(erp)
    page = text(client.get(f"/review/{pending}"))
    assert "Replay" in page and "Dec 30, 2026" in page and "prompt v3" in page


def test_agent_steps_are_shown(client, erp, pending):
    add_run(erp)
    erp.execute(
        "INSERT INTO run_events (run_id, seq, agent, type, tool, input) VALUES ('r1', 1, 'intake', 'tool_call', ?, ?)",
        ("get_email", json.dumps({"email_id": "E1"})),
    )
    erp.commit()
    page = text(client.get(f"/review/{pending}"))
    assert "Agent steps (1)" in page and "get_email" in page


# --- the queue --------------------------------------------------------------


def test_home_opens_the_first_open_item(client, pending):
    response = client.get("/", follow_redirects=False)
    assert (response.status_code, response.headers["location"]) == (303, f"/review/{pending}")


def test_empty_queue_message(client):
    page = client.get("/")
    assert page.status_code == 200 and "Nothing to review" in text(page)


def test_freight_is_part_of_its_order_not_a_second_item(client, erp, pending):
    freight = create_freight(erp, pending)
    assert "1 to review" in text(client.get(f"/review/{pending}"))
    response = client.get(f"/review/{freight}", follow_redirects=False)
    assert response.headers["location"].startswith(f"/review/{pending}")
    client.post(f"/review/{pending}/approve")
    assert "1 to review" in text(client.get(f"/review/{pending}"))
    client.post(f"/review/{freight}/approve")
    assert "0 to review" in text(client.get(f"/review/{pending}"))


def test_failed_run_is_visible(client, erp):
    add_email(erp)
    add_run(erp, status="failed", error="Claude stopped without a result.")
    page = client.get("/")
    assert "Bright Press" in text(page) and "Failed" in text(page)
    assert "Claude stopped without a result." in text(page) and "2 pallets" in text(page)


def test_unknown_item_is_a_readable_404(client):
    for path in ("/review/99", "/runs/nope"):
        response = client.get(path)
        assert response.status_code == 404 and "not found" in text(response).lower()


# --- decisions --------------------------------------------------------------


def test_opening_pages_changes_nothing(client, erp, pending):
    create_freight(erp, pending)
    before = dump_erp(erp)
    client.get("/")
    client.get(f"/review/{pending}")
    assert dump_erp(erp) == before


def test_approve_shows_created_order(client, erp, pending):
    page = client.post(f"/review/{pending}/approve")
    order_id = p.get(erp, pending).applied_order_id
    assert page.status_code == 200 and order_id and f"Order {order_id} created" in text(page)


def test_freight_disabled_until_order_approved(client, erp, pending):
    freight = create_freight(erp, pending)
    page = client.get(f"/review/{pending}")
    assert f"/review/{freight}/approve" not in page.text
    assert "Approve the order first" in text(page)
    refused = client.post(f"/review/{freight}/approve")
    assert refused.status_code == 409 and "Approve the order first" in text(refused)
    assert f"/review/{freight}/approve" in client.post(f"/review/{pending}/approve").text


def test_reject_without_reason_shows_error_next_to_field(client, erp, pending):
    page = client.post(f"/review/{pending}/reject", data={"reason": "  "})
    assert page.status_code == 422 and p.get(erp, pending).status == "pending"
    field = re.search(r"<textarea[^>]*>", page.text).group()
    error_id = re.search(r'aria-describedby="([^" ]+)', field).group(1)
    assert 'aria-invalid="true"' in field and re.search(rf'id="{error_id}"[^>]*>\s*Give a reason', page.text)


def test_reject_shows_the_reason(client, erp, pending):
    page = client.post(f"/review/{pending}/reject", data={"reason": "Wrong <b>size</b>"})
    assert p.get(erp, pending).status == "rejected"
    assert "Wrong &lt;b&gt;size&lt;/b&gt;" in page.text


def test_stale_explains_what_changed(client, erp, pending):
    freight = create_freight(erp, pending)
    client.post(f"/review/{pending}/approve")
    erp.execute("UPDATE freight_rates SET base_cents = base_cents + 100, version = version + 1 WHERE id = 221")
    erp.commit()
    page = text(client.post(f"/review/{freight}/approve"))
    assert "Crestway Lines" in page and "Nothing was changed" in page


def test_second_click_reports_the_first_decision(client, erp, pending):
    approvals.reject(erp, pending, "Duplicate")
    page = client.post(f"/review/{pending}/approve")
    assert "Duplicate" in text(page)
    assert erp.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0


def test_needs_info_reply_is_marked_as_not_sent(client, erp):
    add_email(erp)
    id = p.create(erp, run_id="r1", email_id="E1", kind="needs_info", evidence=[],
                  payload=p.NeedsInfo(reason="No quantity", question="How many cartons?"))
    page = text(client.get(f"/review/{id}"))
    assert "How many cartons?" in page and "not send" in page
    client.post(f"/review/{id}/approve")
    assert erp.execute("SELECT status FROM emails").fetchone()[0] == "handled"


# --- only this browser page may decide --------------------------------------


@pytest.mark.parametrize("origin", ["https://evil.example", "null", "http://127.0.0.1:9999", ""])
def test_cross_origin_post_refused(client, erp, pending, origin):
    assert client.post(f"/review/{pending}/approve", headers={"origin": origin}).status_code == 403
    assert p.get(erp, pending).status == "pending"


def test_post_without_origin_refused(erp_path, erp, pending):
    bare = TestClient(create_app(erp_path), base_url=HOST)
    assert bare.post(f"/review/{pending}/approve").status_code == 403


def test_other_host_names_are_refused(client, pending):
    # A web page can point its own domain at 127.0.0.1 (DNS rebinding).
    assert client.get(f"/review/{pending}", headers={"host": "evil.example"}).status_code == 403


def test_pages_forbid_inline_scripts_and_framing(client, pending):
    policy = client.get(f"/review/{pending}").headers["content-security-policy"]
    assert "default-src 'none'" in policy and "script-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy


def test_next_item_is_offered_only_when_this_one_is_finished(client, erp, pending):
    add_email(erp, id="E2", body="PO 88214 2 pallets needed by January 14")
    evidence = [p.Evidence(field=f, quote="PO 88214") for f in ("po_number", "needed_by", "line:NF-2011")]
    second = create_order(erp, run_id="r2", po="88214", email_id="E2", evidence=evidence)
    freight = create_freight(erp, second, run_id="r2")
    assert "Next:" not in client.post(f"/review/{second}/approve").text
    assert f'href="/review/{pending}">Next:' in client.post(f"/review/{freight}/approve").text
