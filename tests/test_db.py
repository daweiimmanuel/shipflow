import sqlite3

import pytest

INSERT = "INSERT INTO proposals(run_id, kind, payload) VALUES('r1', 'new_order', '{}')"

FORBIDDEN = [
    "UPDATE orders SET status='x'",
    "INSERT INTO orders(id, customer_id, po_number, needed_by) VALUES('x', 'C01', 'p', '2027-01-01')",
    "DELETE FROM orders",
    "UPDATE proposals SET status='approved'",
    "DELETE FROM proposals",
    "INSERT INTO decisions(proposal_id, status) VALUES(1, 'approved')",
    "INSERT OR REPLACE INTO proposals(id, run_id, kind, payload) VALUES(1, 'r1', 'new_order', '{}')",
    "INSERT INTO proposals(run_id, kind, payload, status) VALUES('r1', 'new_order', '{}', 'approved')",
    "DROP TRIGGER proposals_append_only",
    "PRAGMA writable_schema=1",
    "ATTACH 'other.db' AS other",
]


@pytest.mark.parametrize("sql", FORBIDDEN)
def test_agent_connection_cannot_change_erp(agent_conn, sql):
    agent_conn.execute(INSERT)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized|append-only"):
        agent_conn.execute(sql)


def test_agent_connection_can_read_and_propose(agent_conn):
    agent_conn.execute(INSERT)
    assert agent_conn.execute("SELECT status FROM proposals").fetchone()["status"] == "pending"
    assert agent_conn.execute("SELECT count(*) FROM orders").fetchone()[0] == 10


def test_foreign_keys_are_enforced(erp):
    with pytest.raises(sqlite3.IntegrityError):
        erp.execute("INSERT INTO order_lines(order_id, sku, cartons, price_cents) VALUES('nope', 'nope', 1, 1)")
