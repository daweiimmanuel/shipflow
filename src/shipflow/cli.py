"""The `shipflow` command."""

import argparse
import asyncio
import sys
from pathlib import Path

from shipflow import db, seed

DEFAULT_DB = seed.ROOT / "var" / "shipflow.db"


def reset(args) -> None:
    db.create(args.db)
    conn = db.connect(args.db)
    seed.load_erp(conn)
    conn.close()
    print(f"ERP reset: {args.db}")


def run(args) -> None:
    from shipflow import agents  # imported here so that other commands start without the SDK

    def show(event) -> None:
        if event.type == "tool_call":
            print(f"  {event.agent}: {event.tool} {event.input}")
        elif event.is_error:
            print(f"  {event.agent}: refused: {event.output}")

    options = dict(prompt_version=args.prompt, model=args.model or agents.DEFAULT_MODEL, on_event=show)
    try:
        if args.email:
            result = asyncio.run(agents.run_email(args.db, args.email, **options))
        elif args.exception:
            result = asyncio.run(agents.run_exception(args.db, args.exception, **options))
        else:
            result = asyncio.run(agents.run_freight(args.db, args.proposal, **options))
    except agents.MissingKey as error:
        sys.exit(str(error))
    print(f"{result.status}: proposals {result.proposal_ids}, ${result.cost_usd:.3f}, run {result.run_id}")
    if result.error:
        sys.exit(result.error)


def serve(args) -> None:
    import uvicorn

    from shipflow.web.app import create_app

    if not args.db.exists():
        sys.exit(f"{args.db} does not exist. Create it with `shipflow reset`.")
    print(f"ShipFlow is at http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    uvicorn.run(create_app(args.db), host="127.0.0.1", port=args.port, log_level="warning")


def evaluate(args) -> None:
    from shipflow import agents
    from shipflow.evals import cases, report, runner

    try:
        path = asyncio.run(
            runner.run_eval(
                prompt=args.prompt, split=args.split, reps=args.reps, limit=args.limit, max_cost_usd=args.max_cost,
                kinds=args.kind or list(cases.SPLITS), model=args.model or agents.DEFAULT_MODEL, progress=print,
            )
        )
    except (agents.MissingKey, runner.SetupChanged) as error:
        sys.exit(str(error))
    summary = report.summarize(path)
    print(report.text(summary))
    if not summary.kinds:
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="shipflow", description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(required=True, metavar="command")
    commands.add_parser("reset", help="recreate the ERP from synthetic data").set_defaults(func=reset)
    web = commands.add_parser("serve", help="open the review screen on this computer")
    web.add_argument("--port", type=int, default=8000)
    web.set_defaults(func=serve)
    live = commands.add_parser("run", help="run the agents live on one item (needs ANTHROPIC_API_KEY)")
    subject = live.add_mutually_exclusive_group(required=True)
    subject.add_argument("--email", metavar="ID")
    subject.add_argument("--proposal", type=int, metavar="ID", help="an order proposal that needs freight")
    subject.add_argument("--exception", type=int, metavar="ID")
    live.add_argument("--prompt", default="v2")
    live.add_argument("--model")
    live.set_defaults(func=run)
    score = commands.add_parser("eval", help="score a prompt version live (needs ANTHROPIC_API_KEY, costs money)")
    score.add_argument("--prompt", required=True)
    score.add_argument("--split", choices=["dev", "test"], default="dev")
    score.add_argument("--kind", action="append", choices=["intake", "freight", "exceptions", "e2e"])
    score.add_argument("--reps", type=int, default=1)
    score.add_argument("--limit", type=int, help="only the first N cases of each kind")
    score.add_argument("--max-cost", type=float, required=True, help="hard limit in USD")
    score.add_argument("--model")
    score.set_defaults(func=evaluate)
    args = parser.parse_args(argv)
    args.func(args)
