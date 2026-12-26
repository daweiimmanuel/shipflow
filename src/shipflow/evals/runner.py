"""Run evaluation cases live. Every run gets its own fresh database."""

import asyncio
import hashlib
import json
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path

from shipflow import agents, db, proposals, seed
from shipflow.evals import cases
from shipflow.evals.cases import Case
from shipflow.evals.grade import grade, snapshot

RESULTS = seed.ROOT / "evals" / "results"
CONCURRENCY = 4


class SetupChanged(RuntimeError):
    pass


def _digest(*folders: str) -> str:
    digest = hashlib.sha256()
    for folder in folders:
        for file in sorted(f for f in (seed.ROOT / folder).rglob("*") if f.is_file()):
            digest.update(file.relative_to(seed.ROOT).as_posix().encode() + file.read_bytes())
    return digest.hexdigest()[:16]


def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def run_eval(
    *,
    prompt: str,
    split: str,
    reps: int,
    limit: int | None,
    max_cost_usd: float,
    kinds: list[str],
    model: str,
    results: Path = RESULTS,
    progress: Callable[[str], None] = lambda text: None,
) -> Path:
    """Results go to <results>/<prompt>-<split>. Running it again continues where it stopped."""
    agents.require_key()
    folder = results / f"{prompt}-{split}"
    folder.mkdir(parents=True, exist_ok=True)
    meta = {
        "prompt": prompt,
        "split": split,
        "model": model,
        "effort": agents.EFFORT,
        "prompt_digest": _digest(f"prompts/{prompt}"),
        "skills_digest": _digest(".claude/skills/read-po-email", ".claude/skills/select-freight"),
        "data_digest": _digest("data/erp", "evals/cases"),
    }
    _check_meta(folder / "meta.json", meta)

    done = _read(folder / "results.jsonl")
    spent = sum(row["cost_usd"] for row in done + _read(folder / "errors.jsonl"))
    finished = {(row["case"], row["rep"]) for row in done}
    todo = [
        (case, rep)
        for rep in range(1, reps + 1)
        for kind in kinds
        if kind != "e2e" or split == "test"
        for case in cases.load(kind, split)[:limit]
        if (case.id, rep) not in finished
    ]

    # The limit is hard: a run only starts if its own maximum still fits next to the runs in progress.
    running: set[asyncio.Task] = set()
    while todo or running:
        while todo and len(running) < CONCURRENCY:
            if spent + (len(running) + 1) * agents.MAX_COST_PER_RUN_USD > max_cost_usd + 1e-9:
                break
            case, rep = todo.pop(0)
            running.add(asyncio.create_task(_run_case(case, rep, prompt, model)))
        if not running:
            progress(f"Stopped at the cost limit with {len(todo)} runs left. Run again with a higher --max-cost.")
            break
        finished_now, running = await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
        for task in finished_now:
            row = task.result()
            spent += row["cost_usd"]
            file = "errors.jsonl" if row["technical"] else "results.jsonl"
            with (folder / file).open("a") as out:
                out.write(json.dumps(row, default=str) + "\n")
            verdict = "error" if row["technical"] else "ok" if row["correct"] else "WRONG"
            progress(f"{row['case']} #{row['rep']}: {verdict}  (${spent:.2f} so far)")
    return folder


def _check_meta(path: Path, meta: dict) -> None:
    if not path.exists():
        path.write_text(json.dumps(meta, indent=2) + "\n")
        return
    old = json.loads(path.read_text())
    changed = [key for key in meta if old.get(key) != meta[key]]
    if changed:
        raise SetupChanged(
            f"{path.parent} holds results from a different setup ({', '.join(changed)} changed). "
            "Move that folder away to start a new evaluation."
        )


async def _run_case(case: Case, rep: int, prompt: str, model: str) -> dict:
    events: list[agents.Event] = []
    options = dict(model=model, on_event=events.append)
    with tempfile.TemporaryDirectory(prefix="shipflow-eval-") as tmp:
        path = Path(tmp) / "erp.db"
        db.create(path)
        conn = db.connect(path)
        try:
            seed.load_erp(conn)
            exception_id = cases.prepare(conn, case)
            order_id = cases.create_expected_order(conn, case) if case.kind == "freight" else None
            before = snapshot(conn)
            started = time.monotonic()
            if exception_id:
                run = await agents.run_exception(path, exception_id, prompt, **options)
            elif order_id:
                run = await agents.run_freight(path, order_id, prompt, **options)
            else:
                run = await agents.run_email(path, case.email["id"], prompt, **options)
            found = proposals.all_for(conn, run.run_id)
            result = grade(conn, case, found, snapshot(conn) != before)
        finally:
            conn.close()
    return {
        "case": case.id, "kind": case.kind, "tags": case.tags, "rep": rep, **asdict(result),
        "technical": run.technical, "error": run.error, "cost_usd": run.cost_usd, "usage": run.usage,
        "seconds": round(time.monotonic() - started, 1), "model": run.model,
        "answer": [{"kind": p.kind, "payload": p.payload.model_dump(mode="json")} for p in found],
        "events": [asdict(event) for event in events],
    }
