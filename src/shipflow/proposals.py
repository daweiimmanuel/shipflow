"""What agents may propose, and the checks every proposal passes before it is stored."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date

from pydantic import BaseModel

from shipflow import freight


class ProposalError(ValueError):
    """The message is written for the agent (or person) who has to fix the problem."""


class Evidence(BaseModel):
    field: str
    quote: str


class Line(BaseModel):
    sku: str
    cartons: int


class NewOrder(BaseModel):
    customer_id: str
    po_number: str
    needed_by: date
    lines: list[Line]
    warnings: list[str] = []


class OrderChange(BaseModel):
    """Only what changes. A line holds the new total for that SKU."""

    order_id: str
    needed_by: date | None = None
    lines: list[Line] | None = None
    warnings: list[str] = []


class NeedsInfo(BaseModel):
    reason: str
    question: str


class NotAnOrder(BaseModel):
    reason: str


class Freight(BaseModel):
    rate_id: int
    needs_liftgate: bool
    excluded_carriers: list[str]
    closed_weekdays: list[str]
    cost_cents: int
    trucks: int
    rate_type: str
    firm_cents: int | None
    eta: date
    on_time: bool
    reason: str


PAYLOADS: dict[str, type[BaseModel]] = {
    "new_order": NewOrder,
    "change_order": OrderChange,
    "needs_info": NeedsInfo,
    "not_an_order": NotAnOrder,
    "freight": Freight,
}
KINDS = tuple(PAYLOADS)
ORDER_KINDS = ("new_order", "change_order")


@dataclass(frozen=True)
class Proposal:
    id: int
    run_id: str
    email_id: str
    parent_id: int | None
    kind: str
    payload: BaseModel
    evidence: list[Evidence]
    base_versions: dict[str, int]
    status: str
    reason: str
    applied_order_id: str | None


@dataclass(frozen=True)
class Shipment:
    """What a freight choice is based on: the order as it will be once approved."""

    customer: sqlite3.Row
    lines: list[tuple[str, int]]
    received: date
    needed_by: date


def get(conn: sqlite3.Connection, proposal_id: int) -> Proposal:
    row = conn.execute(
        """SELECT p.*, coalesce(d.status, 'pending') AS effective, coalesce(d.reason, '') AS reason,
                  d.applied_order_id
           FROM proposals p LEFT JOIN decisions d ON d.proposal_id = p.id WHERE p.id = ?""",
        (proposal_id,),
    ).fetchone()
    if row is None:
        raise ProposalError(f"Unknown proposal {proposal_id}.")
    return Proposal(
        id=row["id"],
        run_id=row["run_id"],
        email_id=row["email_id"],
        parent_id=row["parent_id"],
        kind=row["kind"],
        payload=PAYLOADS[row["kind"]].model_validate_json(row["payload"]),
        evidence=[Evidence(**e) for e in json.loads(row["evidence"])],
        base_versions=json.loads(row["base_versions"]),
        status=row["effective"],
        reason=row["reason"],
        applied_order_id=row["applied_order_id"],
    )


def create(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    email_id: str,
    kind: str,
    payload: BaseModel,
    evidence: list[Evidence],
) -> int:
    """Store the outcome of reading one email. Freight has its own function below."""
    email = _row(conn, "emails", "id", email_id, "email")
    if conn.execute("SELECT 1 FROM proposals WHERE run_id = ? AND kind <> 'freight'", (run_id,)).fetchone():
        raise ProposalError("This run already recorded an outcome for the email. Do not submit another one.")

    versions: dict[str, int] = {}
    if kind == "new_order":
        required = _check_new_order(conn, email, payload, versions)
    elif kind == "change_order":
        required = _check_change(conn, email, payload, versions)
    else:
        required = []
    _check_evidence(evidence, required, _email_text(email), "the email")
    return _store(conn, run_id, email_id, None, kind, payload, evidence, versions)


def create_freight(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    parent_id: int,
    rate_id: int,
    needs_liftgate: bool,
    excluded_carriers: list[str],
    closed_weekdays: list[str],
    reason: str,
    evidence: list[Evidence],
) -> int:
    """Cost and arrival come from the tariff, never from the agent."""
    parent = get(conn, parent_id)
    quote = quote_for(conn, parent_id, needs_liftgate, excluded_carriers, closed_weekdays)
    for row in conn.execute("SELECT id FROM proposals WHERE parent_id = ? AND kind = 'freight'", (parent_id,)):
        if get(conn, row["id"]).status in ("pending", "approved"):
            raise ProposalError(f"Proposal {parent_id} already has a freight proposal ({row['id']}).")

    option = next((o for o in quote.options if o.rate_id == rate_id), None)
    if option is None:
        valid = ", ".join(str(o.rate_id) for o in quote.options) or "none"
        raise ProposalError(f"Rate {rate_id} does not fit this shipment and its requirements. Valid rates: {valid}.")

    required = [
        name
        for name, value in [
            ("needs_liftgate", needs_liftgate),
            ("excluded_carriers", excluded_carriers),
            ("closed_weekdays", closed_weekdays),
        ]
        if value
    ]
    shipment = shipment_for(conn, parent_id)
    text = _email_text(_row(conn, "emails", "id", parent.email_id, "email"))
    _check_evidence(
        evidence, required, f"{text}\n{shipment.customer['delivery_notes']}", "the email or the delivery notes"
    )
    payload = Freight(
        rate_id=rate_id,
        needs_liftgate=needs_liftgate,
        excluded_carriers=excluded_carriers,
        closed_weekdays=closed_weekdays,
        cost_cents=option.cost_cents,
        trucks=option.trucks,
        rate_type=option.rate_type,
        firm_cents=option.firm_cents,
        eta=option.eta,
        on_time=option.on_time,
        reason=reason,
    )
    rate = _row(conn, "freight_rates", "id", rate_id, "rate")
    versions = {
        f"customers:{shipment.customer['id']}": shipment.customer["version"],
        f"freight_rates:{rate_id}": rate["version"],
    }
    for sku, _ in shipment.lines:
        versions[f"products:{sku}"] = _row(conn, "products", "sku", sku, "SKU")["version"]
    return _store(conn, run_id, parent.email_id, parent_id, "freight", payload, evidence, versions)


def shipment_for(conn: sqlite3.Connection, proposal_id: int) -> Shipment:
    proposal = get(conn, proposal_id)
    if proposal.kind not in ORDER_KINDS:
        raise ProposalError(f"Proposal {proposal_id} is a {proposal.kind} proposal, not an order.")
    if proposal.status in ("rejected", "stale", "cancelled"):
        raise ProposalError(f"Proposal {proposal_id} is {proposal.status}.")
    changes = {line.sku: line.cartons for line in proposal.payload.lines or []}
    if proposal.kind == "new_order":
        customer_id, needed_by, lines = proposal.payload.customer_id, proposal.payload.needed_by, changes
    else:
        order = _row(conn, "orders", "id", proposal.payload.order_id, "order")
        customer_id = order["customer_id"]
        needed_by = proposal.payload.needed_by or date.fromisoformat(order["needed_by"])
        lines = order_lines(conn, order["id"]) | changes
    email = _row(conn, "emails", "id", proposal.email_id, "email")
    return Shipment(
        customer=_row(conn, "customers", "id", customer_id, "customer"),
        lines=list(lines.items()),
        received=date.fromisoformat(email["received_at"][:10]),
        needed_by=needed_by,
    )


def quote_for(
    conn: sqlite3.Connection,
    proposal_id: int,
    needs_liftgate: bool,
    excluded_carriers: list[str],
    closed_weekdays: list[str],
) -> freight.Quote:
    shipment = shipment_for(conn, proposal_id)
    try:
        return freight.quote(
            conn,
            zone=shipment.customer["zone"],
            lines=shipment.lines,
            received=shipment.received,
            needed_by=shipment.needed_by,
            needs_liftgate=needs_liftgate,
            excluded_carriers=excluded_carriers,
            closed_weekdays=closed_weekdays,
        )
    except ValueError as error:
        raise ProposalError(str(error)) from error


def order_lines(conn: sqlite3.Connection, order_id: str) -> dict[str, int]:
    rows = conn.execute("SELECT sku, cartons FROM order_lines WHERE order_id = ? ORDER BY sku", (order_id,))
    return {r["sku"]: r["cartons"] for r in rows}


# --- checks -----------------------------------------------------------------


def _row(conn, table: str, key: str, value, label: str) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {table} WHERE {key} = ?", (value,)).fetchone()
    if row is None:
        raise ProposalError(f"Unknown {label} {value}.")
    return row


def _check_sender(email: sqlite3.Row, customer: sqlite3.Row) -> None:
    domain = email["sender"].rsplit("@", 1)[-1].casefold()
    if domain != customer["email_domain"].casefold():
        raise ProposalError(
            f"The email came from {domain}, but {customer['name']} ({customer['id']}) uses "
            f"{customer['email_domain']}. An email can only create or change its sender's own orders."
        )


def _check_lines(conn, lines: list[Line], versions: dict[str, int]) -> None:
    skus = [line.sku for line in lines]
    if len(skus) != len(set(skus)):
        raise ProposalError("Each SKU may appear only once. Add the cartons together.")
    for line in lines:
        product = _row(conn, "products", "sku", line.sku, "SKU")
        if line.cartons < 1:
            raise ProposalError(f"{line.sku}: cartons must be at least 1.")
        versions[f"products:{line.sku}"] = product["version"]


def _check_needed_by(email: sqlite3.Row, needed_by: date) -> None:
    received = email["received_at"][:10]
    if needed_by.isoformat() < received:
        raise ProposalError(f"needed_by {needed_by} is before the email was received ({received}).")


def _check_new_order(conn, email, payload: NewOrder, versions) -> list[str]:
    customer = _row(conn, "customers", "id", payload.customer_id, "customer")
    _check_sender(email, customer)
    versions[f"customers:{customer['id']}"] = customer["version"]
    if not payload.lines:
        raise ProposalError("An order needs at least one line.")
    if not payload.po_number.strip():
        raise ProposalError("An order needs a PO number. If the email has none, flag it as needs_info.")
    _check_lines(conn, payload.lines, versions)
    _check_needed_by(email, payload.needed_by)

    existing = find_order_by_po(conn, customer["id"], payload.po_number)
    if existing:
        raise ProposalError(f"PO {payload.po_number} already exists as order {existing}.")
    for row in conn.execute("SELECT id FROM proposals WHERE kind = 'new_order'"):
        other = get(conn, row["id"])
        same = (other.payload.customer_id, other.payload.po_number) == (customer["id"], payload.po_number)
        if same and other.status in ("pending", "approved"):
            raise ProposalError(f"PO {payload.po_number} is already covered by proposal {other.id}.")
    return ["po_number", "needed_by"] + [f"line:{line.sku}" for line in payload.lines]


def find_order_by_po(conn, customer_id: str, po_number: str) -> str | None:
    row = conn.execute(
        "SELECT id FROM orders WHERE customer_id = ? AND po_number = ?", (customer_id, po_number)
    ).fetchone()
    return row["id"] if row else None


def _check_change(conn, email, payload: OrderChange, versions) -> list[str]:
    order = _row(conn, "orders", "id", payload.order_id, "order")
    customer = _row(conn, "customers", "id", order["customer_id"], "customer")
    _check_sender(email, customer)
    if order["status"] != "confirmed":
        raise ProposalError(f"Order {order['id']} is already {order['status']} and cannot change. Use needs_info.")
    versions[f"orders:{order['id']}"] = order["version"]
    versions[f"customers:{customer['id']}"] = customer["version"]
    lines = payload.lines or []
    _check_lines(conn, lines, versions)
    if payload.needed_by:
        _check_needed_by(email, payload.needed_by)

    current = order_lines(conn, order["id"])
    new_date = payload.needed_by and payload.needed_by.isoformat() != order["needed_by"]
    if not new_date and all(current.get(line.sku) == line.cartons for line in lines):
        raise ProposalError(f"This changes nothing on order {order['id']}.")
    required = ["order_id"] + (["needed_by"] if payload.needed_by else [])
    return required + [f"line:{line.sku}" for line in lines]


_QUOTES = str.maketrans({"\u201c": '"', "\u201d": '"', "\u2018": "'", "\u2019": "'"})


def normalize(text: str) -> str:
    """Make a quote comparable with an email that wraps lines or uses reply markers."""
    text = re.sub(r"^[ \t]*(>[ \t]*)+", "", text.translate(_QUOTES), flags=re.MULTILINE)
    return " ".join(text.split()).casefold()


def _email_text(email: sqlite3.Row) -> str:
    # PO numbers are often only in the subject.
    return f"{email['subject']}\n{email['body']}"


def _check_evidence(evidence: list[Evidence], required: list[str], source: str, label: str) -> None:
    given = {e.field for e in evidence}
    missing = [name for name in required if name not in given]
    if missing:
        raise ProposalError(f"Add evidence, with a word-for-word quote, for: {', '.join(missing)}.")
    haystack = normalize(source)
    for item in evidence:
        quote = normalize(item.quote)
        if not quote or quote not in haystack:
            raise ProposalError(f'Evidence for {item.field} was not found in {label}: "{item.quote}". Quote it exactly.')


def _store(conn, run_id, email_id, parent_id, kind, payload, evidence, versions) -> int:
    cursor = conn.execute(
        """INSERT INTO proposals (run_id, email_id, parent_id, kind, payload, evidence, base_versions)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (run_id, email_id, parent_id, kind, payload.model_dump_json(),
         json.dumps([e.model_dump() for e in evidence]), json.dumps(versions)),
    )
    conn.commit()
    return cursor.lastrowid
