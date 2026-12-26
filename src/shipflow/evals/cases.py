"""Evaluation cases: an email or a delivery exception, the state it starts from, and the correct answer."""

import sqlite3
from dataclasses import dataclass
from datetime import date

import yaml

from shipflow import exceptions, proposals, seed
from shipflow.freight import Quote
from shipflow.proposals import Evidence, Line, Message, NewOrder, OrderChange

CASES = seed.ROOT / "evals" / "cases"
SPLITS = {
    "intake": ("dev", "test"),
    "freight": ("dev", "test"),
    "exceptions": ("dev", "test"),
    "e2e": (None,),
}


@dataclass(frozen=True)
class Case:
    id: str
    kind: str
    split: str
    tags: list[str]
    email: dict | None  # None: the case starts from a delivery exception
    erp: dict  # rows added to the base data for this case
    setup: dict | None
    expected: dict
    why: str


def from_raw(raw: dict, kind: str, split: str) -> Case:
    email = {"id": f"email-{raw['id']}"} | raw["email"] if "email" in raw else None
    return Case(raw["id"], kind, split, raw["tags"], email, raw.get("erp", {}), raw.get("setup"), raw["expected"],
                raw["why"])


def load(kind: str, split: str | None = None) -> list[Case]:
    found = []
    for name in SPLITS[kind]:
        if split and name and name != split:
            continue
        path = CASES / kind / f"{name}.yaml" if name else CASES / f"{kind}.yaml"
        for raw in yaml.safe_load(path.read_text()):
            found.append(from_raw(raw, kind, name or "test"))
    return found


def policy_choice(quote: Quote) -> int | None:
    """Cheapest firm rate on time, else cheapest spot on time, faster if equal.
    If everything is late, the fastest, cheaper if equal."""
    for rate_type in ("firm", "spot"):
        on_time = [o for o in quote.options if o.on_time and o.rate_type == rate_type]
        if on_time:
            return min(on_time, key=lambda o: (o.cost_cents, o.eta)).rate_id
    if quote.options:
        return min(quote.options, key=lambda o: (o.eta, o.cost_cents)).rate_id
    return None


def policy_plan(quotes: dict[str, Quote], complete_only: bool) -> tuple[str, list[int | None]]:
    """Wait if the whole order can still be on time. Otherwise split, unless that is impossible or not accepted."""
    if complete_only or "ready" not in quotes or any(o.on_time for o in quotes["complete"].options):
        return "wait", [policy_choice(quotes["complete"])]
    return "split", [policy_choice(quotes["ready"]), policy_choice(quotes["rest"])]


def prepare(conn: sqlite3.Connection, case: Case) -> int | None:
    """Load what the case adds to the ERP, and its email. Returns the exception id if there is no email."""
    seed.load_rows(conn, case.erp)
    if case.email:
        seed.load_email(conn, case.email)
        return None
    [exception_id] = exceptions.scan(conn)
    return exception_id


def expected_order(case: Case) -> dict:
    if case.kind == "freight":
        return case.setup
    return case.expected["intake"] if case.kind == "e2e" else case.expected


def expected_freight(case: Case) -> dict | None:
    if case.kind == "freight":
        return case.expected
    return case.expected.get("freight") if case.kind == "e2e" else None


def expected_exception(case: Case) -> dict | None:
    return case.expected.get("exception") if case.kind == "e2e" else case.expected


def create_expected_exception(conn: sqlite3.Connection, case: Case, exception_id: int) -> int:
    """Store the correct answer to a delivery exception, with a plain message."""
    expected = expected_exception(case)
    order_id = exceptions.get(conn, exception_id).order_id
    row = conn.execute(
        """SELECT o.po_number, c.delivery_notes FROM orders o JOIN customers c ON c.id = o.customer_id
           WHERE o.id = ?""", (order_id,)
    ).fetchone()

    def message(dates) -> Message:
        return Message(subject=f"PO {row['po_number']}", body=" and ".join(f"{d:%B} {d.day}" for d in dates))

    if expected["kind"] == "delay_notice":
        return proposals.create_delay_notice(
            conn, run_id=case.id, exception_id=exception_id, message=message([date.fromisoformat(expected["new_eta"])])
        )
    needs = {k: expected[k] for k in ("needs_liftgate", "excluded_carriers", "closed_weekdays")}
    quotes = proposals.quote_fulfilment(conn, exception_id, **needs)
    keys = ["complete"] if expected["plan"] == "wait" else ["ready", "rest"]
    chosen = [
        next(o for o in quotes[key].options if o.rate_id == rate_id) for key, rate_id in zip(keys, expected["rate_ids"])
    ]
    evidence = [
        Evidence(field=name, quote=row["delivery_notes"]) for name in [*needs, "complete_only"] if expected[name]
    ]
    return proposals.create_fulfilment(
        conn, run_id=case.id, exception_id=exception_id, plan=expected["plan"], rate_ids=expected["rate_ids"], **needs,
        complete_only=expected["complete_only"], reason=case.why, evidence=evidence,
        message=message([o.eta for o in chosen]),
    )


def create_expected_outcome(conn: sqlite3.Connection, case: Case, run_id: str = "oracle") -> None:
    """Store everything a perfect run on an email would propose."""
    expected = expected_order(case)
    if expected["outcome"] == "needs_info":
        payload = proposals.NeedsInfo(reason=case.why, question="Could you tell us more?")
    elif expected["outcome"] == "not_an_order":
        payload = proposals.NotAnOrder(reason=case.why)
    else:
        order_id = create_expected_order(conn, case, run_id)
        if expected_freight(case):
            create_expected_freight(conn, case, order_id, run_id)
        return
    proposals.create(conn, run_id=run_id, email_id=case.email["id"], kind=expected["outcome"], payload=payload, evidence=[])


def create_expected_freight(conn: sqlite3.Connection, case: Case, order_id: int, run_id: str = "oracle") -> int:
    expected = expected_freight(case)
    needs = {k: expected[k] for k in ("needs_liftgate", "excluded_carriers", "closed_weekdays")}
    notes = proposals.shipment_for(conn, order_id).customer["delivery_notes"]
    evidence = [Evidence(field=name, quote=notes or case.email["body"]) for name, value in needs.items() if value]
    if "from_email" in case.tags:
        evidence = [Evidence(field=e.field, quote=case.email["body"]) for e in evidence]
    return proposals.create_freight(conn, run_id=run_id, parent_id=order_id, rate_id=expected["rate_id"], **needs,
                                    reason=case.why, evidence=evidence)


def create_expected_order(conn: sqlite3.Connection, case: Case, run_id: str = "setup") -> int | None:
    """Store the correct order proposal for an email. This is where a freight case starts. Call prepare first."""
    order = expected_order(case)
    if order["outcome"] not in proposals.ORDER_KINDS:
        return None
    lines = [Line(sku=sku, cartons=cartons) for sku, cartons in order.get("lines", {}).items()]
    if order["outcome"] == "new_order":
        payload = NewOrder(customer_id=order["customer_id"], po_number=order["po_number"],
                           needed_by=order["needed_by"], lines=lines,
                           warnings=["The price differs from the list price."] if order.get("warning") else [])
    else:
        payload = OrderChange(order_id=order["order_id"], needed_by=order.get("needed_by"), lines=lines or None)
    fields = ["order_id", "po_number", "needed_by"] + [f"line:{line.sku}" for line in lines]
    evidence = [Evidence(field=f, quote=case.email["subject"]) for f in fields]
    return proposals.create(conn, run_id=run_id, email_id=case.email["id"], kind=order["outcome"],
                            payload=payload, evidence=evidence)
