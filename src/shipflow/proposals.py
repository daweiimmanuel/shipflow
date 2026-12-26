"""What agents may propose, and the checks every proposal passes before it is stored."""

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date

from pydantic import BaseModel

from shipflow import exceptions, freight
from shipflow.exceptions import DeliveryException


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
    ship_date: date
    eta: date
    on_time: bool
    reason: str


class Message(BaseModel):
    """A draft for the customer. Approval puts it in the outbox; nothing sends it."""

    subject: str
    body: str


class PlannedShipment(BaseModel):
    lines: list[Line]
    rate_id: int
    cost_cents: int
    trucks: int
    rate_type: str
    firm_cents: int | None
    ship_date: date
    eta: date
    on_time: bool


class Fulfilment(BaseModel):
    """How to deliver an order that production could only finish in part."""

    order_id: str
    plan: str
    shipments: list[PlannedShipment]
    needs_liftgate: bool
    excluded_carriers: list[str]
    closed_weekdays: list[str]
    complete_only: bool
    reason: str
    message: Message | None = None


class DelayNotice(BaseModel):
    order_id: str
    shipment_id: int
    old_eta: date
    new_eta: date
    on_time: bool
    message: Message


PAYLOADS: dict[str, type[BaseModel]] = {
    "new_order": NewOrder,
    "change_order": OrderChange,
    "needs_info": NeedsInfo,
    "not_an_order": NotAnOrder,
    "freight": Freight,
    "fulfilment": Fulfilment,
    "delay_notice": DelayNotice,
}
KINDS = tuple(PAYLOADS)
ORDER_KINDS = ("new_order", "change_order")


@dataclass(frozen=True)
class Proposal:
    id: int
    run_id: str
    email_id: str | None
    parent_id: int | None
    exception_id: int | None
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
        exception_id=row["exception_id"],
        kind=row["kind"],
        payload=PAYLOADS[row["kind"]].model_validate_json(row["payload"]),
        evidence=[Evidence(**e) for e in json.loads(row["evidence"])],
        base_versions=json.loads(row["base_versions"]),
        status=row["effective"],
        reason=row["reason"],
        applied_order_id=row["applied_order_id"],
    )


def all_for(conn: sqlite3.Connection, run_id: str | None = None) -> list[Proposal]:
    """Every proposal, or only those of one run, oldest first."""
    rows = conn.execute("SELECT id FROM proposals WHERE ?1 IS NULL OR run_id = ?1 ORDER BY id", (run_id,)).fetchall()
    return [get(conn, row["id"]) for row in rows]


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

    option = _pick(quote, rate_id)

    required = _requirements(
        needs_liftgate=needs_liftgate, excluded_carriers=excluded_carriers, closed_weekdays=closed_weekdays
    )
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
        ship_date=option.ship_date,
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


def create_fulfilment(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    exception_id: int,
    plan: str,
    rate_ids: list[int],
    needs_liftgate: bool,
    excluded_carriers: list[str],
    closed_weekdays: list[str],
    complete_only: bool,
    reason: str,
    evidence: list[Evidence],
    message: Message | None,
) -> int:
    """Wait for the whole order (one rate), or split it into what is ready and the rest (two rates)."""
    exception = _open_exception(conn, run_id, exception_id, "shortage")
    if plan not in ("wait", "split"):
        raise ProposalError("plan must be wait or split.")
    if complete_only and plan == "split":
        raise ProposalError("complete_only means the customer takes no part deliveries, so the plan must be wait.")
    order = _row(conn, "orders", "id", exception.order_id, "order")
    customer = _row(conn, "customers", "id", order["customer_id"], "customer")
    needs = dict(needs_liftgate=needs_liftgate, excluded_carriers=excluded_carriers, closed_weekdays=closed_weekdays)
    _check_evidence(
        evidence, _requirements(**needs, complete_only=complete_only), customer["delivery_notes"], "the delivery notes"
    )

    parts = _parts(conn, exception)
    keys = ["complete"] if plan == "wait" else ["ready", "rest"]
    if plan == "split" and "ready" not in parts:
        raise ProposalError("Nothing is ready yet, so the order cannot be split.")
    if len(rate_ids) != len(keys):
        raise ProposalError(f"The plan {plan} needs {len(keys)} rate id(s): {', '.join(keys)}.")
    quotes = quote_fulfilment(conn, exception_id, **needs)
    shipments = []
    for key, rate_id in zip(keys, rate_ids):
        option = _pick(quotes[key], rate_id)
        lines = [Line(sku=sku, cartons=cartons) for sku, cartons in parts[key][0].items()]
        shipments.append(
            PlannedShipment(
                lines=lines, rate_id=rate_id, cost_cents=option.cost_cents, trucks=option.trucks,
                rate_type=option.rate_type, firm_cents=option.firm_cents, ship_date=option.ship_date,
                eta=option.eta, on_time=option.on_time,
            )
        )
    if message:
        _check_message(message, order["po_number"], [s.eta for s in shipments])
    elif plan == "split" or not all(s.on_time for s in shipments):
        raise ProposalError("Add a message: the customer must hear about a split or late delivery.")

    versions = _order_versions(conn, order, customer, rate_ids)
    payload = Fulfilment(
        order_id=order["id"], plan=plan, shipments=shipments, **needs, complete_only=complete_only, reason=reason,
        message=message,
    )
    return _store(conn, run_id, None, None, "fulfilment", payload, evidence, versions, exception_id)


def create_delay_notice(conn: sqlite3.Connection, *, run_id: str, exception_id: int, message: Message) -> int:
    """The new date was worked out when the exception was opened. The agent only writes the message."""
    exception = _open_exception(conn, run_id, exception_id, "delay")
    order = _row(conn, "orders", "id", exception.order_id, "order")
    customer = _row(conn, "customers", "id", order["customer_id"], "customer")
    details = exception.details
    new_eta = date.fromisoformat(details["new_eta"])
    _check_message(message, order["po_number"], [new_eta])
    payload = DelayNotice(
        order_id=order["id"], shipment_id=details["shipment_id"], old_eta=details["old_eta"], new_eta=new_eta,
        on_time=details["new_eta"] <= order["needed_by"], message=message,
    )
    versions = _order_versions(conn, order, customer, [])
    return _store(conn, run_id, None, None, "delay_notice", payload, [], versions, exception_id)


def quote_fulfilment(
    conn: sqlite3.Connection,
    exception_id: int,
    needs_liftgate: bool,
    excluded_carriers: list[str],
    closed_weekdays: list[str],
) -> dict[str, freight.Quote]:
    """Quotes for the complete order, for what is ready now, and for the rest."""
    exception = _exception(conn, exception_id, "shortage")
    order = _row(conn, "orders", "id", exception.order_id, "order")
    zone = _row(conn, "customers", "id", order["customer_id"], "customer")["zone"]
    return {
        key: _quote(
            conn, zone=zone, lines=list(lines.items()), received=available,
            needed_by=date.fromisoformat(order["needed_by"]), needs_liftgate=needs_liftgate,
            excluded_carriers=excluded_carriers, closed_weekdays=closed_weekdays,
        )
        for key, (lines, available) in _parts(conn, exception).items()
    }


def _parts(conn, exception: DeliveryException) -> dict[str, tuple[dict[str, int], date]]:
    """Cartons in each possible shipment, and the day they are available."""
    lines = order_lines(conn, exception.order_id)
    ready = {sku: min(n, exception.details["ready"].get(sku, 0)) for sku, n in lines.items()}
    rest = {sku: n - ready[sku] for sku, n in lines.items()}
    now = date.fromisoformat(exception.details["reported_on"])
    later = date.fromisoformat(exception.details["rest_ready_on"])
    parts = {"complete": (lines, later)}
    if any(ready.values()) and any(rest.values()):
        parts["ready"] = ({sku: n for sku, n in ready.items() if n}, now)
        parts["rest"] = ({sku: n for sku, n in rest.items() if n}, later)
    return parts


def _exception(conn, exception_id: int, kind: str) -> DeliveryException:
    exception = exceptions.get(conn, exception_id)
    if exception is None:
        raise ProposalError(f"Unknown exception {exception_id}.")
    if exception.kind != kind:
        raise ProposalError(f"Exception {exception_id} is a {exception.kind}, not a {kind}.")
    return exception


def _open_exception(conn, run_id: str, exception_id: int, kind: str) -> DeliveryException:
    exception = _exception(conn, exception_id, kind)
    for row in conn.execute("SELECT id FROM proposals WHERE exception_id = ?", (exception_id,)):
        if get(conn, row["id"]).status in ("pending", "approved"):
            raise ProposalError(f"Exception {exception_id} is already covered by proposal {row['id']}.")
    if conn.execute("SELECT 1 FROM proposals WHERE run_id = ?", (run_id,)).fetchone():
        raise ProposalError("This run already recorded a proposal. Do not submit another one.")
    return exception


def _order_versions(conn, order, customer, rate_ids: list[int]) -> dict[str, int]:
    versions = {f"orders:{order['id']}": order["version"], f"customers:{customer['id']}": customer["version"]}
    for rate_id in rate_ids:
        versions[f"freight_rates:{rate_id}"] = _row(conn, "freight_rates", "id", rate_id, "rate")["version"]
    for sku in order_lines(conn, order["id"]):
        versions[f"products:{sku}"] = _row(conn, "products", "sku", sku, "SKU")["version"]
    return versions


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
    return _quote(
        conn,
        zone=shipment.customer["zone"],
        lines=shipment.lines,
        received=shipment.received,
        needed_by=shipment.needed_by,
        needs_liftgate=needs_liftgate,
        excluded_carriers=excluded_carriers,
        closed_weekdays=closed_weekdays,
    )


def _quote(conn, **shipment) -> freight.Quote:
    try:
        return freight.quote(conn, **shipment)
    except ValueError as error:
        raise ProposalError(str(error)) from error


def _pick(quote: freight.Quote, rate_id: int) -> freight.Option:
    option = next((o for o in quote.options if o.rate_id == rate_id), None)
    if option is None:
        valid = ", ".join(str(o.rate_id) for o in quote.options) or "none"
        raise ProposalError(f"Rate {rate_id} does not fit this shipment and its requirements. Valid rates: {valid}.")
    return option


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
    return _normalized(text)[0]


def locate(text: str, quote: str) -> tuple[int, int] | None:
    """Where the quote is in the original text, as start and end."""
    haystack, positions = _normalized(text)
    needle = normalize(quote)
    start = haystack.find(needle) if needle else -1
    return None if start < 0 else (positions[start], positions[start + len(needle) - 1] + 1)


def _normalized(text: str) -> tuple[str, list[int]]:
    """The comparable text, and for each of its characters the position in the original."""
    text = text.translate(_QUOTES)
    markers = {i for m in re.finditer(r"^[ \t]*(>[ \t]*)+", text, re.MULTILINE) for i in range(*m.span())}
    out, positions = [], []
    for i, char in enumerate(text):
        if i in markers:
            continue
        if char.isspace():
            char = " " if out and out[-1] != " " else ""
        for c in char.casefold():
            out.append(c)
            positions.append(i)
    if out and out[-1] == " ":
        out.pop(), positions.pop()
    return "".join(out), positions


def _email_text(email: sqlite3.Row) -> str:
    # PO numbers are often only in the subject.
    return f"{email['subject']}\n{email['body']}"


def _requirements(**values) -> list[str]:
    """Delivery requirements in use. Each one needs evidence."""
    return [name for name, value in values.items() if value]


def _check_message(message: Message, po_number: str, dates: list[date]) -> None:
    text = f"{message.subject}\n{message.body}"
    wanted = {po_number: re.escape(po_number)} | {f"{d:%B} {d.day}": rf"{d:%B} {d.day}(?!\d)|{d.isoformat()}" for d in dates}
    missing = [name for name, pattern in wanted.items() if not re.search(pattern, text, re.IGNORECASE)]
    if missing:
        raise ProposalError(f"The message to the customer must mention: {', '.join(missing)}.")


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


def _store(conn, run_id, email_id, parent_id, kind, payload, evidence, versions, exception_id=None) -> int:
    cursor = conn.execute(
        """INSERT INTO proposals (run_id, email_id, parent_id, exception_id, kind, payload, evidence, base_versions)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (run_id, email_id, parent_id, exception_id, kind, payload.model_dump_json(),
         json.dumps([e.model_dump() for e in evidence]), json.dumps(versions)),
    )
    conn.commit()
    return cursor.lastrowid
