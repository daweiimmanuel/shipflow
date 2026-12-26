"""Collect what the review screen shows. Nothing here changes the database."""

import json
import sqlite3
from datetime import date

from shipflow import exceptions, proposals
from shipflow.proposals import Proposal, ProposalError

KINDS = {
    "new_order": "New order",
    "change_order": "Order change",
    "needs_info": "Needs information",
    "not_an_order": "Not an order",
    "freight": "Freight",
    "fulfilment": "Shortage",
    "delay_notice": "Delay",
}
STATUS = {
    "pending": "To review",
    "approved": "Approved",
    "rejected": "Rejected",
    "stale": "Outdated",
    "cancelled": "Cancelled",
}
NEEDS = {
    "needs_liftgate": "Liftgate",
    "excluded_carriers": "Not with",
    "closed_weekdays": "Closed on",
    "complete_only": "Complete orders only",
}


class NotFound(LookupError):
    pass


def _get(conn, proposal_id: int) -> Proposal:
    try:
        return proposals.get(conn, proposal_id)
    except ProposalError:
        raise NotFound(f"Item {proposal_id} was not found.") from None


def _one(conn, sql: str, *args) -> sqlite3.Row | None:
    return conn.execute(sql, args).fetchone()


def root_id(conn, proposal_id: int) -> int:
    """Freight is reviewed on the page of its order."""
    return _get(conn, proposal_id).parent_id or proposal_id


def _freight(conn, root: int) -> Proposal | None:
    row = _one(conn, "SELECT max(id) AS id FROM proposals WHERE parent_id = ?", root)
    return _get(conn, row["id"]) if row["id"] else None


# --- queue ------------------------------------------------------------------


def queue(conn) -> dict:
    """Items that need a decision, runs that failed, and what was decided."""
    result = {"open": [], "failed": [], "done": []}
    for row in conn.execute("SELECT id FROM proposals WHERE parent_id IS NULL ORDER BY id").fetchall():
        root = _get(conn, row["id"])
        freight = _freight(conn, root.id)
        status, group = STATUS[root.status], "open" if root.status == "pending" else "done"
        if root.status == "approved" and freight and freight.status != "approved":
            status = f"Freight {STATUS[freight.status].lower()}"
            group = "open" if freight.status == "pending" else "done"
        customer = _customer(conn, root.email_id, root.exception_id)
        result[group].append(
            {"href": f"/review/{root.id}", "customer": customer, "kind": KINDS[root.kind], "status": status}
        )
    # A failed run stays visible until another run on the same item gets a result.
    for run in conn.execute(
        """SELECT * FROM runs r WHERE status <> 'completed' AND NOT EXISTS (
             SELECT 1 FROM proposals p WHERE p.email_id = r.email_id OR p.exception_id = r.exception_id)
           ORDER BY started_at"""
    ).fetchall():
        result["failed"].append({
            "href": f"/runs/{run['id']}",
            "customer": _customer(conn, run["email_id"], run["exception_id"]),
            "kind": "No proposal",
            "status": "Failed" if run["status"] == "failed" else "Agents are working",
        })
    return result


def _customer(conn, email_id: str | None, exception_id: int | None) -> str:
    if exception_id:
        return _one(
            conn,
            """SELECT c.name FROM exceptions e JOIN orders o ON o.id = e.order_id JOIN customers c ON c.id = o.customer_id
               WHERE e.id = ?""",
            exception_id,
        )["name"]
    if not email_id:
        return "Unknown sender"
    sender = _one(conn, "SELECT sender FROM emails WHERE id = ?", email_id)["sender"]
    row = _one(conn, "SELECT name FROM customers WHERE email_domain = ?", sender.rsplit("@", 1)[-1].casefold())
    return row["name"] if row else sender


# --- pages ------------------------------------------------------------------


def proposal_page(conn, proposal_id: int) -> dict:
    root = _get(conn, proposal_id)
    freight = _freight(conn, root.id)
    evidence = [(p.id, e) for p in (root, freight) if p for e in p.evidence]
    source, links = _source(conn, root.email_id, root.exception_id, _customer_id(conn, root), evidence)
    page = {
        "here": f"/review/{root.id}",
        "customer": _customer(conn, root.email_id, root.exception_id),
        "kind": KINDS[root.kind],
        "root": _decision(conn, root),
        "payload": root.payload,
        "source": source,
        "quotes": links.get(root.id, {}),
        "run": _run(conn, root.run_id),
    }
    if root.kind in proposals.ORDER_KINDS:
        page["order"] = _new_order(conn, root) if root.kind == "new_order" else _changed_order(conn, root)
        page["freight"] = freight and _freight_view(conn, freight, page["order"]["needed_by"], links)
    if root.kind == "fulfilment":
        page["needs"] = _needs(root.payload)
        page["deliveries"] = [_delivery(conn, s) for s in root.payload.shipments]
    page["result"] = _result(conn, root, freight)
    return page


def run_page(conn, run_id: str) -> dict:
    """A run without any proposal."""
    run = _run(conn, run_id)
    if run is None:
        raise NotFound(f"Run {run_id} was not found.")
    source, _ = _source(conn, run["email_id"], run["exception_id"], None, [])
    return {
        "here": f"/runs/{run_id}",
        "customer": _customer(conn, run["email_id"], run["exception_id"]),
        "kind": "No proposal",
        "source": source,
        "run": run,
    }


def _run(conn, run_id: str) -> dict | None:
    run = _one(conn, "SELECT * FROM runs WHERE id = ?", run_id)
    if run is None:
        return None
    steps = conn.execute("SELECT * FROM run_events WHERE run_id = ? ORDER BY seq", (run_id,)).fetchall()
    return dict(run) | {
        "steps": [dict(s) | {"input": json.loads(s["input"]) if s["input"] else None} for s in steps]
    }


def _customer_id(conn, root: Proposal) -> str | None:
    if root.kind == "new_order":
        return root.payload.customer_id
    order_id = getattr(root.payload, "order_id", None)
    return order_id and _one(conn, "SELECT customer_id FROM orders WHERE id = ?", order_id)["customer_id"]


# --- left side: where the proposal comes from -------------------------------


def _source(conn, email_id, exception_id, customer_id, evidence) -> tuple[dict, dict]:
    """The texts to check against, with every quote marked, and a link from each field to its quote."""
    source, texts = {}, {}
    if email_id:
        email = _one(conn, "SELECT * FROM emails WHERE id = ?", email_id)
        source["email"] = {"sender": email["sender"], "received": email["received_at"]}
        texts |= {"subject": email["subject"], "body": email["body"].strip("\n")}
    if exception_id:
        source["exception"] = _exception(conn, exception_id)
        customer_id = customer_id or source["exception"]["customer_id"]
    if customer_id:
        customer = _one(conn, "SELECT * FROM customers WHERE id = ?", customer_id)
        source["customer"] = dict(customer)
        texts["notes"] = customer["delivery_notes"]

    spans = {name: [] for name in texts}
    links: dict[int, dict] = {}
    for number, (proposal_id, item) in enumerate(evidence):
        link = {"quote": item.quote, "number": number, "anchor": None}
        links.setdefault(proposal_id, {})[item.field] = link
        for name, text in texts.items():
            if span := proposals.locate(text, item.quote):
                spans[name].append((*span, link))
                break
    for name, text in texts.items():
        source[name] = _segments(name, text, spans[name])
    return source, links


def _segments(name: str, text: str, spans: list[tuple[int, int, dict]]) -> list[dict]:
    """Cut the text where a quote starts or ends, so that overlapping quotes can each be highlighted."""
    cuts = sorted({0, len(text), *(edge for start, end, _ in spans for edge in (start, end))})
    segments = []
    for start, end in zip(cuts, cuts[1:]):
        inside = [link for a, b, link in spans if a <= start and end <= b]
        anchor = f"ev-{name}-{start}" if inside else None
        for a, _, link in spans:
            if a == start:
                link["anchor"] = anchor
        segments.append({"text": text[start:end], "anchor": anchor, "numbers": [link["number"] for link in inside]})
    return segments


def _exception(conn, exception_id: int) -> dict:
    found = exceptions.get(conn, exception_id)
    order = _one(conn, "SELECT * FROM orders WHERE id = ?", found.order_id)
    view = {"kind": found.kind, "customer_id": order["customer_id"], "order": dict(order), **found.details}
    if found.kind == "shortage":
        view["lines"] = [
            _product(conn, sku) | {"cartons": n, "ready": min(n, found.details["ready"].get(sku, 0))}
            for sku, n in proposals.order_lines(conn, found.order_id).items()
        ]
    return view


# --- right side: what would change ------------------------------------------


def _decision(conn, proposal: Proposal) -> dict:
    stale = _one(conn, "SELECT stale FROM decisions WHERE proposal_id = ?", proposal.id)
    return {
        "id": proposal.id,
        "kind": proposal.kind,
        "status": proposal.status,
        "label": STATUS[proposal.status],
        "reason": proposal.reason,
        "stale": [_describe(conn, proposal, name) for name in json.loads(stale["stale"])] if stale else [],
    }


def _describe(conn, proposal: Proposal, name: str) -> str:
    table, key = name.split(":", 1)
    if table == "freight_rates":
        rate = _one(conn, "SELECT * FROM freight_rates WHERE id = ?", key)
        return f"The price, date or availability of {rate['carrier']} ({rate['mode']}) changed."
    if table == "orders" and proposal.kind == "new_order":
        return f"This PO already exists as order {key}."
    return {
        "orders": f"Order {key} was changed.",
        "customers": f"The record of customer {key} was changed.",
        "products": f"Product {key} was changed.",
        "production_updates": "A newer production report arrived.",
        "shipments": "The arrival date moved again.",
    }[table]


def _product(conn, sku: str) -> dict:
    row = _one(conn, "SELECT * FROM products WHERE sku = ?", sku)
    return {"sku": sku, "name": row["name"], "size": row["size"], "price_cents": row["price_cents"]}


def _new_order(conn, root: Proposal) -> dict:
    lines = [_product(conn, line.sku) | {"cartons": line.cartons} for line in root.payload.lines]
    return {
        "needed_by": root.payload.needed_by,
        "lines": lines,
        "total_cents": sum(line["cartons"] * line["price_cents"] for line in lines),
    }


def _changed_order(conn, root: Proposal) -> dict:
    """The order before and after. Once approved, "before" comes from the audit log."""
    payload = root.payload
    audit = _one(conn, "SELECT before FROM audit_log WHERE proposal_id = ? AND entity LIKE 'orders:%'", root.id)
    if audit:
        before = json.loads(audit["before"])
    else:
        before = dict(_one(conn, "SELECT * FROM orders WHERE id = ?", payload.order_id))
        before["lines"] = proposals.order_lines(conn, payload.order_id)
    after = before["lines"] | {line.sku: line.cartons for line in payload.lines or []}
    old_date = date.fromisoformat(before["needed_by"])
    return {
        "id": payload.order_id,
        "po_number": before["po_number"],
        "old_date": old_date,
        "needed_by": payload.needed_by or old_date,
        "lines": [
            _product(conn, sku) | {"before": before["lines"].get(sku, 0), "cartons": cartons}
            for sku, cartons in after.items()
        ],
    }


def _needs(payload) -> list[dict]:
    needs = []
    for field, label in NEEDS.items():
        value = getattr(payload, field, None)
        if value:
            needs.append({"field": field, "label": f"{label} {', '.join(value)}" if isinstance(value, list) else label})
    return needs


def _delivery(conn, choice) -> dict:
    rate = _one(conn, "SELECT * FROM freight_rates WHERE id = ?", choice.rate_id)
    lines = [_product(conn, line.sku) | {"cartons": line.cartons} for line in getattr(choice, "lines", [])]
    return {"choice": choice, "carrier": rate["carrier"], "mode": rate["mode"], "lines": lines}


def _freight_view(conn, freight: Proposal, needed_by: date, links: dict) -> dict:
    payload = freight.payload
    options = []
    if freight.status == "pending":
        needs = (payload.needs_liftgate, payload.excluded_carriers, payload.closed_weekdays)
        options = proposals.quote_for(conn, freight.parent_id, *needs).options
    return _delivery(conn, payload) | {
        "decision": _decision(conn, freight),
        "needs": _needs(payload),
        "quotes": links.get(freight.id, {}),
        "needed_by": needed_by,
        "options": options,
    }


# --- outcome ----------------------------------------------------------------


def _result(conn, root: Proposal, freight: Proposal | None) -> dict | None:
    """What the latest decision did, in one sentence."""
    last = freight if freight and freight.status not in ("pending", "cancelled") else root
    if last.status == "pending":
        return None
    if last.status == "stale":
        return {
            "tone": "attention",
            "title": "Nothing was changed, because the data moved on",
            "details": _decision(conn, last)["stale"],
            "text": "Run the agents again on this item to get a new proposal.",
        }
    if last.status == "rejected":
        subject = "Freight" if last.kind == "freight" else "Proposal"
        return {"tone": "neutral", "title": f"{subject} rejected", "text": f"Reason: {last.reason}"}
    order_id = last.applied_order_id
    title, text = {
        "new_order": (f"Order {order_id} created", ""),
        "change_order": (f"Order {order_id} updated", ""),
        "freight": (f"Freight added to order {order_id}", ""),
        "fulfilment": (f"Delivery plan of order {order_id} updated", ""),
        "delay_notice": (f"Arrival date of order {order_id} updated", ""),
        "needs_info": ("Email marked as handled", ""),
        "not_an_order": ("Email marked as handled", "No order was created."),
    }[last.kind]
    if getattr(last.payload, "message", None):
        text = "The message to the customer is in the outbox. It was not sent."
    if last is root and freight and freight.status == "pending":
        text = "Now check the freight below."
    return {"tone": "good", "title": title, "text": text}
