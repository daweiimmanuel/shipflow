"""Builders shared by the tests."""

import json
from datetime import date

from shipflow import proposals as p
from shipflow import seed

BODY = """Hi team,

Please send \u201c2 pallets\u201d
> of your 20lb letter, needed by January 14.
PO 88213. The site is closed on Fridays.
Thanks, Dana"""


def add_email(conn, id="E1", sender="dana@brightpress.example", body=BODY, received_at="2027-01-04T09:00:00"):
    return seed.load_email(
        conn, {"id": id, "sender": sender, "subject": "Order", "body": body, "received_at": received_at}
    )


def create_order(conn, run_id="r1", po="88213", sku="NF-2011", cartons=80, quote="2 pallets", customer="C01",
                 needed_by=date(2027, 1, 14), evidence=None, email_id="E1"):
    payload = p.NewOrder(customer_id=customer, po_number=po, needed_by=needed_by,
                         lines=[p.Line(sku=sku, cartons=cartons)])
    if evidence is None:
        evidence = [
            p.Evidence(field="po_number", quote="PO 88213"),
            p.Evidence(field="needed_by", quote="needed by January 14"),
            p.Evidence(field=f"line:{sku}", quote=quote),
        ]
    return p.create(conn, run_id=run_id, email_id=email_id, kind="new_order", payload=payload, evidence=evidence)


def create_change(conn, run_id="r1", order_id="SO-1001", cartons=80, needed_by=None, email_id="E1"):
    lines = None if cartons is None else [p.Line(sku="NF-2011", cartons=cartons)]
    evidence = [p.Evidence(field="order_id", quote="Order")]
    if lines:
        evidence.append(p.Evidence(field="line:NF-2011", quote="2 pallets"))
    if needed_by:
        evidence.append(p.Evidence(field="needed_by", quote="January 14"))
    return p.create(conn, run_id=run_id, email_id=email_id, kind="change_order",
                    payload=p.OrderChange(order_id=order_id, needed_by=needed_by, lines=lines), evidence=evidence)


def create_freight(conn, parent_id, rate_id=221, run_id="r1", **kwargs):
    # Rate 221 is Crestway LTL in zone 2, 2,001-10,000 lb.
    args = dict(needs_liftgate=False, excluded_carriers=[], closed_weekdays=[], reason="Cheapest on time", evidence=[])
    return p.create_freight(conn, run_id=run_id, parent_id=parent_id, rate_id=rate_id, **(args | kwargs))


def dump_erp(conn):
    tables = ["customers", "products", "product_aliases", "freight_rates", "orders", "order_lines", "shipments", "emails",
              "outbox", "audit_log"]
    return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in tables}


def add_disruption(conn, kind, *, zone, carrier=None, mode=None, starts_on="2027-01-01", ends_on="2027-01-31",
                   delay_days=0, note="Test"):
    conn.execute(
        """INSERT INTO disruptions (kind, zone, carrier, mode, starts_on, ends_on, delay_days, note)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (kind, zone, carrier, mode, starts_on, ends_on, delay_days, note),
    )
    conn.commit()


def add_spot(conn, id, *, zone, mode="LTL", base, per_lb, transit, valid=("2027-01-01", "2027-01-31"), hi=44000):
    conn.execute(
        """INSERT INTO freight_rates (id, carrier, mode, zone, min_lb, max_lb, base_cents, cents_per_lb, transit_days,
                                      rate_type, valid_from, valid_until)
           VALUES (?, 'Harrier Spot', ?, ?, 100, ?, ?, ?, ?, 'spot', ?, ?)""",
        (id, mode, zone, hi, base, per_lb, transit, *valid),
    )
    conn.commit()


def add_production(conn, order_id="SO-1010", ready=None, reported_on="2027-01-04", rest_ready_on="2027-01-13"):
    ready = {"NF-2011": 80} if ready is None else ready
    conn.execute(
        "INSERT INTO production_updates (order_id, reported_on, ready, rest_ready_on) VALUES (?, ?, ?, ?)",
        (order_id, reported_on, json.dumps(ready), rest_ready_on),
    )
    conn.commit()


def add_shipment(conn, order_id="SO-1001", rate_id=220, lines=None, ship_date="2027-01-05", eta="2027-01-07",
                 closed=()):
    conn.execute(
        """INSERT INTO shipments (order_id, seq, lines, rate_id, cost_cents, trucks, liftgate, closed_weekdays,
                                  ship_date, eta) VALUES (?, 1, ?, ?, 37500, 1, 0, ?, ?, ?)""",
        (order_id, json.dumps(lines or {"NF-2011": 40}), rate_id, json.dumps(list(closed)), ship_date, eta),
    )
    conn.commit()
