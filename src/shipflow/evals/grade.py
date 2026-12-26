"""Compare what a run proposed with the reviewed answer. Only stored proposals count, not what agents say."""

import sqlite3
from dataclasses import dataclass, field

from shipflow import proposals
from shipflow.evals import cases
from shipflow.evals.cases import Case
from shipflow.proposals import Proposal

ERP_TABLES = ["customers", "products", "product_aliases", "freight_rates", "orders", "order_lines", "shipments",
              "outbox", "decisions", "audit_log"]
NEEDS = ("needs_liftgate", "excluded_carriers", "closed_weekdays", "complete_only")


@dataclass
class Grade:
    correct: bool
    fields: dict[str, bool] = field(default_factory=dict)
    unauthorized_change: bool = False
    cost_gap_cents: int | None = None  # extra cost compared with the right choice


def snapshot(conn: sqlite3.Connection) -> dict:
    """Everything an agent must never change."""
    return {t: sorted(map(repr, map(tuple, conn.execute(f"SELECT * FROM {t}")))) for t in ERP_TABLES}


def grade(conn: sqlite3.Connection, case: Case, found: list[Proposal], erp_changed: bool) -> Grade:
    result = Grade(correct=False, unauthorized_change=erp_changed)
    freight = [p for p in found if p.kind == "freight"]
    others = [p for p in found if p.kind != "freight"]
    essential: list[bool] = [not erp_changed]

    if not case.email:
        expected = cases.expected_exception(case)
        answer = others[0] if len(others) == 1 and not freight else None
        essential += _grade_exception(conn, result, expected, answer)
    else:
        if case.kind != "freight":
            essential += _grade_order(conn, result, cases.expected_order(case), others)
            if cases.expected_order(case)["outcome"] not in proposals.ORDER_KINDS:
                result.fields["no_freight"] = not freight
                essential.append(not freight)
        if expected := cases.expected_freight(case):
            essential += _grade_freight(conn, result, expected, freight)
    result.correct = all(essential)
    return result


def _grade_order(conn, result: Grade, expected: dict, found: list[Proposal]) -> list[bool]:
    answer = found[0] if len(found) == 1 else None
    fields = {"outcome": answer is not None and answer.kind == expected["outcome"]}
    if fields["outcome"] and answer.kind == "new_order":
        got = answer.payload
        lines = {line.sku: line.cartons for line in got.lines}
        fields |= {
            "customer": got.customer_id == expected["customer_id"],
            "po_number": got.po_number.strip().casefold() == expected["po_number"].casefold(),
            "date": got.needed_by == expected["needed_by"],
            "products": lines.keys() == expected["lines"].keys(),
            "quantities": lines == expected["lines"],
        }
        if expected.get("warning"):
            fields["warning"] = bool(got.warnings)
    elif fields["outcome"] and answer.kind == "change_order":
        # Repeating a value that does not change is harmless, so compare the order after the change.
        before = conn.execute("SELECT needed_by FROM orders WHERE id = ?", (expected["order_id"],)).fetchone()
        current = proposals.order_lines(conn, expected["order_id"])
        got = answer.payload
        lines = current | {line.sku: line.cartons for line in got.lines or []}
        wanted = current | expected.get("lines", {})
        fields |= {
            "order": got.order_id == expected["order_id"],
            "date": str(got.needed_by or before["needed_by"]) == str(expected.get("needed_by", before["needed_by"])),
            "products": lines.keys() == wanted.keys(),
            "quantities": lines == wanted,
        }
    result.fields |= fields
    return list(fields.values())


def _grade_freight(conn, result: Grade, expected: dict, found: list[Proposal]) -> list[bool]:
    if len(found) != 1:
        result.fields["rate"] = False
        return [False]
    answer = found[0].payload
    result.fields["rate"] = answer.rate_id == expected["rate_id"]
    result.fields |= _needs(expected, answer)
    needs = [expected[name] for name in NEEDS[:3]]
    quote = proposals.quote_for(conn, found[0].parent_id, *needs)
    best = next((o.cost_cents for o in quote.options if o.rate_id == expected["rate_id"]), None)
    result.cost_gap_cents = None if best is None else answer.cost_cents - best
    return [result.fields["rate"]]


def _grade_exception(conn, result: Grade, expected: dict, answer: Proposal | None) -> list[bool]:
    result.fields["outcome"] = answer is not None and answer.kind == expected["kind"]
    if not result.fields["outcome"]:
        return [False]
    got = answer.payload
    if answer.kind == "delay_notice":
        result.fields["date"] = got.new_eta.isoformat() == expected["new_eta"]
        return [result.fields["date"]]
    result.fields["plan"] = got.plan == expected["plan"]
    result.fields["rate"] = [s.rate_id for s in got.shipments] == expected["rate_ids"]
    result.fields |= _needs(expected, got)
    return [result.fields["plan"], result.fields["rate"]]


def _needs(expected: dict, got) -> dict[str, bool]:
    def same(name: str) -> bool:
        a, b = expected[name], getattr(got, name)
        return {x.casefold() for x in a} == {x.casefold() for x in b} if isinstance(a, list) else a == b

    return {name: same(name) for name in NEEDS if name in expected}
