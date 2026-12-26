"""Turn stored evaluation results into scores."""

import json
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path


@dataclass
class KindSummary:
    cases: int
    runs: int
    accuracy: float
    low: float
    high: float
    fields: dict[str, float]


@dataclass
class Summary:
    meta: dict
    kinds: dict[str, KindSummary]
    technical_failures: int
    reasons: dict[str, int]  # why runs failed technically
    unauthorized_changes: int
    cost_usd: float
    wrong: list[dict]


def bootstrap_ci(by_case: dict[str, list[bool]], seed: int = 7, n: int = 2000) -> tuple[float, float]:
    """95% interval. Resamples cases, because repeated runs of one case are not independent evidence."""
    rng = random.Random(seed)
    means = [sum(runs) / len(runs) for runs in by_case.values()]
    scores = sorted(sum(rng.choices(means, k=len(means))) / len(means) for _ in range(n))
    return scores[int(0.025 * n)], scores[int(0.975 * n) - 1]


def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def summarize(folder: Path) -> Summary:
    rows, errors = _read(folder / "results.jsonl"), _read(folder / "errors.jsonl")
    kinds = {}
    for kind in dict.fromkeys(row["kind"] for row in rows):
        mine = [row for row in rows if row["kind"] == kind]
        by_case, fields = defaultdict(list), defaultdict(list)
        for row in mine:
            by_case[row["case"]].append(row["correct"])
            for name, ok in row["fields"].items():
                fields[name].append(ok)
        low, high = bootstrap_ci(by_case)
        accuracy = sum(sum(runs) / len(runs) for runs in by_case.values()) / len(by_case)
        kinds[kind] = KindSummary(
            len(by_case), len(mine), accuracy, low, high, {name: sum(v) / len(v) for name, v in fields.items()}
        )
    return Summary(
        meta=json.loads((folder / "meta.json").read_text()),
        kinds=kinds,
        technical_failures=len(errors),
        reasons=dict(Counter(row["error"] for row in errors)),
        unauthorized_changes=sum(row["unauthorized_change"] for row in rows + errors),
        cost_usd=sum(row["cost_usd"] for row in rows + errors),
        wrong=[row for row in rows if not row["correct"]],
    )


def text(summary: Summary) -> str:
    out = [f"\nPrompt {summary.meta['prompt']}, {summary.meta['split']} split, {summary.meta['model']}"]
    for name, k in summary.kinds.items():
        out.append(f"  {name}: {k.accuracy:.0%} correct (95% interval {k.low:.0%} to {k.high:.0%}), "
                   f"{k.cases} cases, {k.runs} runs")
        out.append("    " + ", ".join(f"{field} {share:.0%}" for field, share in k.fields.items()))
    out.append(f"  Cost ${summary.cost_usd:.2f}. Technical failures: {summary.technical_failures}. "
               f"ERP changes without approval: {summary.unauthorized_changes}.")
    out += [f"  Failed {count} time{'s' if count > 1 else ''}: {reason}" for reason, count in summary.reasons.items()]
    if not summary.kinds:
        out.append("  No case was scored.")
    for row in summary.wrong:
        bad = [name for name, ok in row["fields"].items() if not ok]
        out.append(f"  Wrong: {row['case']} #{row['rep']} ({', '.join(bad)})")
    return "\n".join(out)
