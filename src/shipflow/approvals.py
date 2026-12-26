"""The human gate. This is the only code that changes orders."""

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field

from shipflow import proposals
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
        _decide(conn, proposal, actor, "approved", "", order_id, version)
        if proposal.kind != "freight":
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
    if proposal.kind == "freight" and not stale and _quote_moved(conn, proposal):
        stale.append(f"freight_rates:{proposal.payload.rate_id}")
    if proposal.kind == "new_order":
        existing = proposals.find_order_by_po(conn, proposal.payload.customer_id, proposal.payload.po_number)
        if existing:
            stale.append(f"orders:{existing}")
    return stale


def _quote_moved(conn, proposal: Proposal) -> bool:
    """A new disruption changes no row this proposal read, so price the choice again."""
    p = proposal.payload
    quote = proposals.quote_for(conn, proposal.parent_id, p.needs_liftgate, p.excluded_carriers, p.closed_weekdays)
    now = next((o for o in quote.options if o.rate_id == p.rate_id), None)
    return now is None or (now.cost_cents, now.eta, now.trucks) != (p.cost_cents, p.eta, p.trucks)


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
    return order | {"lines": proposals.order_lines(conn, order_id)}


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
    payload = proposal.payload
    conn.execute(
        """UPDATE orders SET freight_rate_id = ?, freight_cents = ?, freight_trucks = ?, liftgate = ?, eta = ?,
                  version = version + 1 WHERE id = ?""",
        (payload.rate_id, payload.cost_cents, payload.trucks, payload.needs_liftgate, payload.eta.isoformat(),
         order_id),
    )
    return order_id


def _mark_email_handled(conn, proposal, actor) -> None:
    before = conn.execute("SELECT status FROM emails WHERE id = ?", (proposal.email_id,)).fetchone()["status"]
    conn.execute("UPDATE emails SET status = 'handled' WHERE id = ?", (proposal.email_id,))
    conn.execute(
        "INSERT INTO audit_log (proposal_id, actor, entity, before, after) VALUES (?, ?, ?, ?, ?)",
        (proposal.id, actor, f"emails:{proposal.email_id}", json.dumps({"status": before}),
         json.dumps({"status": "handled"})),
    )
