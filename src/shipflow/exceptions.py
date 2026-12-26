"""Find orders whose delivery plan no longer holds. Plain code decides what is affected, never an agent."""

import json
import sqlite3
from dataclasses import dataclass
from datetime import date

from shipflow import freight


@dataclass(frozen=True)
class DeliveryException:
    id: int
    kind: str
    order_id: str
    details: dict


def get(conn: sqlite3.Connection, exception_id: int) -> DeliveryException | None:
    row = conn.execute("SELECT * FROM exceptions WHERE id = ?", (exception_id,)).fetchone()
    return row and DeliveryException(row["id"], row["kind"], row["order_id"], json.loads(row["details"]))


def scan(conn: sqlite3.Connection) -> list[int]:
    """Open an exception for every new shortage and every shipment that will arrive later than planned."""
    found = _shortages(conn) + _delays(conn)
    opened = []
    for kind, order_id, source, details in found:
        cursor = conn.execute(
            "INSERT INTO exceptions (kind, order_id, source, details) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
            (kind, order_id, source, json.dumps(details)),
        )
        if cursor.rowcount:
            opened.append(cursor.lastrowid)
    conn.commit()
    return opened


def shipment_eta(conn: sqlite3.Connection, shipment: sqlite3.Row) -> date:
    """When a planned shipment will arrive, given the disruptions known now."""
    return freight.arrival(conn, **_trip(conn, shipment))


def _trip(conn, shipment: sqlite3.Row) -> dict:
    rate = conn.execute("SELECT * FROM freight_rates WHERE id = ?", (shipment["rate_id"],)).fetchone()
    return dict(
        zone=rate["zone"],
        carrier=rate["carrier"],
        mode=rate["mode"],
        ship_date=date.fromisoformat(shipment["ship_date"]),
        transit_days=rate["transit_days"],
        closed_weekdays=json.loads(shipment["closed_weekdays"]),
    )


def _shortages(conn) -> list[tuple]:
    found = []
    for update in conn.execute(
        """SELECT u.* FROM production_updates u JOIN orders o ON o.id = u.order_id
           WHERE o.status = 'confirmed' ORDER BY u.id"""
    ).fetchall():
        ready = json.loads(update["ready"])
        lines = conn.execute("SELECT sku, cartons FROM order_lines WHERE order_id = ?", (update["order_id"],))
        if any(ready.get(line["sku"], 0) < line["cartons"] for line in lines):
            details = {"reported_on": update["reported_on"], "ready": ready, "rest_ready_on": update["rest_ready_on"]}
            found.append(("shortage", update["order_id"], f"production_updates:{update['id']}", details))
    return found


def _delays(conn) -> list[tuple]:
    found = []
    for shipment in conn.execute("SELECT * FROM shipments ORDER BY id").fetchall():
        new_eta = shipment_eta(conn, shipment).isoformat()
        if new_eta > shipment["eta"]:
            details = {
                "shipment_id": shipment["id"],
                "old_eta": shipment["eta"],
                "new_eta": new_eta,
                "causes": freight.congestion_notes(conn, **_trip(conn, shipment)),
            }
            found.append(("delay", shipment["order_id"], f"shipments:{shipment['id']}:{new_eta}", details))
    return found
