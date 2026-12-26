"""Evaluation cases: an email, the state it starts from, and the correct answer."""

import sqlite3
from dataclasses import dataclass

import yaml

from shipflow import proposals, seed
from shipflow.freight import Quote
from shipflow.proposals import Evidence, Line, NewOrder, OrderChange

CASES = seed.ROOT / "evals" / "cases"
SPLITS = {"intake": ("dev", "test"), "freight": ("dev", "test"), "e2e": (None,)}


@dataclass(frozen=True)
class Case:
    id: str
    kind: str
    split: str
    tags: list[str]
    email: dict
    setup: dict | None
    expected: dict
    why: str


def load(kind: str, split: str | None = None) -> list[Case]:
    found = []
    for name in SPLITS[kind]:
        if split and name and name != split:
            continue
        path = CASES / kind / f"{name}.yaml" if name else CASES / f"{kind}.yaml"
        for raw in yaml.safe_load(path.read_text()):
            email = {"id": f"email-{raw['id']}"} | raw["email"]
            found.append(
                Case(raw["id"], kind, name or "test", raw["tags"], email, raw.get("setup"), raw["expected"], raw["why"])
            )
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


def expected_order(case: Case) -> dict:
    if case.kind == "freight":
        return case.setup
    return case.expected["intake"] if case.kind == "e2e" else case.expected


def expected_freight(case: Case) -> dict | None:
    if case.kind == "freight":
        return case.expected
    return case.expected["freight"] if case.kind == "e2e" else None


def create_expected_order(conn: sqlite3.Connection, case: Case, run_id: str = "setup") -> int | None:
    """Load the email and store the correct order proposal. This is where a freight case starts."""
    seed.load_email(conn, case.email)
    order = expected_order(case)
    if order["outcome"] not in proposals.ORDER_KINDS:
        return None
    lines = [Line(sku=sku, cartons=cartons) for sku, cartons in order.get("lines", {}).items()]
    if order["outcome"] == "new_order":
        payload = NewOrder(customer_id=order["customer_id"], po_number=order["po_number"],
                           needed_by=order["needed_by"], lines=lines)
    else:
        payload = OrderChange(order_id=order["order_id"], needed_by=order.get("needed_by"), lines=lines or None)
    fields = ["order_id", "po_number", "needed_by"] + [f"line:{line.sku}" for line in lines]
    evidence = [Evidence(field=f, quote=case.email["subject"]) for f in fields]
    return proposals.create(conn, run_id=run_id, email_id=case.email["id"], kind=order["outcome"],
                            payload=payload, evidence=evidence)
