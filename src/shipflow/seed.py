"""Load the synthetic ERP data."""

import json
import sqlite3
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ERP_DATA = ROOT / "data" / "erp"


def _read(name: str) -> list[dict]:
    return yaml.safe_load((ERP_DATA / f"{name}.yaml").read_text())


def _insert(conn: sqlite3.Connection, table: str, row: dict) -> None:
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    values = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in row.values()]
    conn.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", values)


def load_erp(conn: sqlite3.Connection) -> None:
    for product in _read("products"):
        _insert(conn, "products", product)
    for customer in _read("customers"):
        aliases = customer.pop("aliases", {})
        _insert(conn, "customers", customer)
        for alias, sku in aliases.items():
            _insert(conn, "product_aliases", {"customer_id": customer["id"], "alias": alias, "sku": sku})
    for rate in _read("freight_rates"):
        _insert(conn, "freight_rates", rate)
    for order in _read("orders"):
        lines = order.pop("lines")
        _insert(conn, "orders", order)
        for sku, cartons in lines.items():
            conn.execute(
                "INSERT INTO order_lines SELECT ?, sku, ?, price_cents FROM products WHERE sku = ?",
                (order["id"], cartons, sku),
            )
    conn.commit()


def load_rows(conn: sqlite3.Connection, tables: dict[str, list[dict]]) -> None:
    """Add rows on top of the base ERP data, for example what one evaluation case needs."""
    for table, rows in tables.items():
        for row in rows:
            _insert(conn, table, row)
    conn.commit()


def load_email(conn: sqlite3.Connection, email: dict) -> str:
    _insert(conn, "emails", email)
    conn.commit()
    return email["id"]
