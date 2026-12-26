"""The `shipflow` command."""

import argparse
from pathlib import Path

from shipflow import db, seed

DEFAULT_DB = seed.ROOT / "var" / "shipflow.db"


def reset(args) -> None:
    db.create(args.db)
    conn = db.connect(args.db)
    seed.load_erp(conn)
    conn.close()
    print(f"ERP reset: {args.db}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="shipflow", description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    commands = parser.add_subparsers(required=True, metavar="command")
    commands.add_parser("reset", help="recreate the ERP from synthetic data").set_defaults(func=reset)
    args = parser.parse_args(argv)
    args.func(args)
