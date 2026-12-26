"""The human gate. This is the only code that changes orders."""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field

from shipflow import exceptions, proposals
from shipflow.proposals import Proposal, ProposalError

_KEYS = {"customers": "id", "products": "sku", "orders": "id", "freight_rates": "id"}


@dataclass(frozen=True)
class Decision:
    status: str
    order_id: str | None = None
    stale: list[str] = field(default_factory=list)


@contextmanager
def _transaction(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def approve(conn: sqlite3.Connection, proposal_id: int, actor: str = "operator") -> Decision:
    """Apply a proposal once. If the ERP moved on since it was made, apply nothing."""
    with _transaction(conn):
        proposal = proposals.get(conn, proposal_id)
        if proposal.status != "pending":
            return _existing(conn, proposal_id)
        parent = _approved_parent(conn, proposal)

        stale = _stale_rows(conn, proposal, parent)
        if stale:
            _decide(conn, proposal, actor, "stale", "The ERP changed after this was proposed.", stale=stale)
            return Decision("stale", None, stale)

        order_id = version = None
        if proposal.kind == "new_order":
            order_id, version = _audited(conn, proposal, actor, None, _apply_new_order)
        elif proposal.kind == "change_order":
            order_id, version = _audited(conn, proposal, actor, proposal.payload.order_id, _apply_change)
        elif proposal.kind == "freight":
            order_id, version = _audited(conn, proposal, actor, parent["applied_order_id"], _apply_freight)
        elif proposal.kind == "fulfilment":
            order_id, version = _audited(conn, proposal, actor, proposal.payload.order_id, _apply_fulfilment)
        elif proposal.kind == "delay_notice":
            order_id, version = _audited(conn, proposal, actor, proposal.payload.order_id, _apply_delay)
        _decide(conn, proposal, actor, "approved", "", order_id, version)
        if proposal.email_id and proposal.kind != "freight":
            _mark_email_handled(conn, proposal, actor)
        return Decision("approved", order_id)


def reject(conn: sqlite3.Connection, proposal_id: int, reason: str, actor: str = "operator") -> Decision:
    if not reason.strip():
        raise ProposalError("Give a reason for rejecting this proposal.")
    with _transaction(conn):
        proposal = proposals.get(conn, proposal_id)
        if proposal.status != "pending":
            return _existing(conn, proposal_id)
        _decide(conn, proposal, actor, "rejected", reason.strip())
        return Decision("rejected")


def _existing(conn, proposal_id: int) -> Decision:
    row = conn.execute("SELECT * FROM decisions WHERE proposal_id = ?", (proposal_id,)).fetchone()
    return Decision(row["status"], row["applied_order_id"], json.loads(row["stale"]))


def _approved_parent(conn, proposal: Proposal) -> sqlite3.Row | None:
    if proposal.kind != "freight":
        return None
    parent = conn.execute(
        "SELECT * FROM decisions WHERE proposal_id = ? AND status = 'approved'", (proposal.parent_id,)
    ).fetchone()
    if parent is None:
        raise ProposalError("Approve the order first. This freight belongs to it.")
    return parent


def _stale_rows(conn, proposal: Proposal, parent: sqlite3.Row | None) -> list[str]:
    expected = dict(proposal.base_versions)
    if parent is not None:
        # Approving the order bumped its version, so compare with the version that approval left behind.
        expected[f"orders:{parent['applied_order_id']}"] = parent["applied_version"]
    stale = []
    for name, version in expected.items():
        table, key = name.split(":", 1)
        row = conn.execute(f"SELECT version FROM {table} WHERE {_KEYS[table]} = ?", (key,)).fetchone()
        if row is None or row["version"] != version:
            stale.append(name)
    if not stale and proposal.kind in ("freight", "fulfilment"):
        stale += _moved_rates(conn, proposal)
    if not stale and proposal.kind == "delay_notice":
        stale += _moved_shipment(conn, proposal.payload)
    if proposal.kind == "new_order":
        existing = proposals.find_order_by_po(conn, proposal.payload.customer_id, proposal.payload.po_number)
        if existing:
            stale.append(f"orders:{existing}")
    return stale


def _moved_rates(conn, proposal: Proposal) -> list[str]:
    """A new disruption or production report changes no row this proposal read, so price the choice again."""
    p = proposal.payload
    needs = (p.needs_liftgate, p.excluded_carriers, p.closed_weekdays)
    if proposal.kind == "freight":
        chosen = [(proposals.quote_for(conn, proposal.parent_id, *needs), p)]
    else:
        newer = conn.execute(
            """SELECT max(u.id) FROM production_updates u, exceptions e
               WHERE e.id = ? AND u.order_id = e.order_id
               AND u.id > CAST(replace(e.source, 'production_updates:', '') AS INTEGER)""",
            (proposal.exception_id,),
        ).fetchone()[0]
        if newer:
            return [f"production_updates:{newer}"]
        quotes = proposals.quote_fulfilment(conn, proposal.exception_id, *needs)
        keys = ["complete"] if p.plan == "wait" else ["ready", "rest"]
        chosen = [(quotes[key], shipment) for key, shipment in zip(keys, p.shipments)]
    moved = []
    for quote, choice in chosen:
        now = next((o for o in quote.options if o.rate_id == choice.rate_id), None)
        if now is None or (now.cost_cents, now.eta, now.trucks) != (choice.cost_cents, choice.eta, choice.trucks):
            moved.append(f"freight_rates:{choice.rate_id}")
    return moved


def _moved_shipment(conn, notice: proposals.DelayNotice) -> list[str]:
    shipment = conn.execute("SELECT * FROM shipments WHERE id = ?", (notice.shipment_id,)).fetchone()
    if shipment is None or exceptions.shipment_eta(conn, shipment) != notice.new_eta:
        return [f"shipments:{notice.shipment_id}"]
    return []


def _decide(conn, proposal, actor, status, reason, order_id=None, version=None, stale=()) -> None:
    conn.execute(
        """INSERT INTO decisions (proposal_id, status, reason, actor, applied_order_id, applied_version, stale)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (proposal.id, status, reason, actor, order_id, version, json.dumps(list(stale))),
    )
    if status in ("rejected", "stale"):
        conn.execute(
            """INSERT INTO decisions (proposal_id, status, reason, actor)
               SELECT id, 'cancelled', ?, ? FROM proposals
               WHERE parent_id = ? AND id NOT IN (SELECT proposal_id FROM decisions)""",
            (f"The order proposal is {status}.", actor, proposal.id),
        )


# --- changes to the ERP -----------------------------------------------------


def _snapshot(conn, order_id: str) -> dict:
    order = dict(conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone())
    shipments = conn.execute("SELECT * FROM shipments WHERE order_id = ? ORDER BY seq", (order_id,))
    return order | {"lines": proposals.order_lines(conn, order_id), "shipments": [dict(s) for s in shipments]}


def _audited(conn, proposal, actor, order_id, apply) -> tuple[str, int]:
    before = json.dumps(_snapshot(conn, order_id)) if order_id else None
    order_id = apply(conn, proposal, order_id)
    after = _snapshot(conn, order_id)
    conn.execute(
        "INSERT INTO audit_log (proposal_id, actor, entity, before, after) VALUES (?, ?, ?, ?, ?)",
        (proposal.id, actor, f"orders:{order_id}", before, json.dumps(after)),
    )
    return order_id, after["version"]


def _set_lines(conn, order_id: str, lines) -> None:
    for line in lines:
        conn.execute(
            """INSERT INTO order_lines (order_id, sku, cartons, price_cents)
               SELECT ?, sku, ?, price_cents FROM products WHERE sku = ?
               ON CONFLICT (order_id, sku) DO UPDATE SET cartons = excluded.cartons""",
            (order_id, line.cartons, line.sku),
        )


def _apply_new_order(conn, proposal, _order_id) -> str:
    number = conn.execute("SELECT max(CAST(substr(id, 4) AS INTEGER)) + 1 FROM orders").fetchone()[0]
    order_id = f"SO-{number}"
    payload = proposal.payload
    conn.execute(
        "INSERT INTO orders (id, customer_id, po_number, needed_by) VALUES (?, ?, ?, ?)",
        (order_id, payload.customer_id, payload.po_number, payload.needed_by.isoformat()),
    )
    _set_lines(conn, order_id, payload.lines)
    return order_id


def _apply_change(conn, proposal, order_id) -> str:
    needed_by = proposal.payload.needed_by
    conn.execute(
        "UPDATE orders SET needed_by = coalesce(?, needed_by), version = version + 1 WHERE id = ?",
        (needed_by and needed_by.isoformat(), order_id),
    )
    _set_lines(conn, order_id, proposal.payload.lines or [])
    return order_id


def _apply_freight(conn, proposal, order_id) -> str:
    shipment = proposals.shipment_for(conn, proposal.parent_id)
    choice = proposal.payload
    _set_shipments(conn, order_id, choice, [(dict(shipment.lines), choice.ship_date, choice)])
    return order_id


def _apply_fulfilment(conn, proposal, order_id) -> str:
    plan = proposal.payload
    _set_shipments(
        conn, order_id, plan, [({line.sku: line.cartons for line in s.lines}, s.ship_date, s) for s in plan.shipments]
    )
    if plan.message:
        _queue_message(conn, proposal, order_id)
    return order_id


def _apply_delay(conn, proposal, order_id) -> str:
    notice = proposal.payload
    conn.execute("UPDATE shipments SET eta = ? WHERE id = ?", (notice.new_eta.isoformat(), notice.shipment_id))
    conn.execute("UPDATE orders SET version = version + 1 WHERE id = ?", (order_id,))
    _queue_message(conn, proposal, order_id)
    return order_id


def _set_shipments(conn, order_id: str, needs, shipments) -> None:
    """Replace the delivery plan of an order."""
    conn.execute("DELETE FROM shipments WHERE order_id = ?", (order_id,))
    for seq, (lines, ship_date, choice) in enumerate(shipments, start=1):
        conn.execute(
            """INSERT INTO shipments (order_id, seq, lines, rate_id, cost_cents, trucks, liftgate, closed_weekdays,
                                      ship_date, eta) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (order_id, seq, json.dumps(lines), choice.rate_id, choice.cost_cents, choice.trucks, needs.needs_liftgate,
             json.dumps(needs.closed_weekdays), ship_date.isoformat(), choice.eta.isoformat()),
        )
    conn.execute("UPDATE orders SET version = version + 1 WHERE id = ?", (order_id,))


def _queue_message(conn, proposal, order_id: str) -> None:
    message = proposal.payload.message
    conn.execute(
        """INSERT INTO outbox (proposal_id, order_id, recipient, subject, body)
           SELECT ?, o.id, c.contact_email, ?, ? FROM orders o JOIN customers c ON c.id = o.customer_id WHERE o.id = ?""",
        (proposal.id, message.subject, message.body, order_id),
    )


def _mark_email_handled(conn, proposal, actor) -> None:
    before = conn.execute("SELECT status FROM emails WHERE id = ?", (proposal.email_id,)).fetchone()["status"]
    conn.execute("UPDATE emails SET status = 'handled' WHERE id = ?", (proposal.email_id,))
    conn.execute(
        "INSERT INTO audit_log (proposal_id, actor, entity, before, after) VALUES (?, ?, ?, ?, ?)",
        (proposal.id, actor, f"emails:{proposal.email_id}", json.dumps({"status": before}),
         json.dumps({"status": "handled"})),
    )
