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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="shipflow", description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(required=True, metavar="command")
    commands.add_parser("reset", help="recreate the ERP from synthetic data").set_defaults(func=reset)
    live = commands.add_parser("run", help="run the agents live on one item (needs ANTHROPIC_API_KEY)")
    subject = live.add_mutually_exclusive_group(required=True)
    subject.add_argument("--email", metavar="ID")
    subject.add_argument("--proposal", type=int, metavar="ID", help="an order proposal that needs freight")
    subject.add_argument("--exception", type=int, metavar="ID")
    live.add_argument("--prompt", default="v2")
    live.add_argument("--model")
    live.set_defaults(func=run)
    args = parser.parse_args(argv)
    args.func(args)
