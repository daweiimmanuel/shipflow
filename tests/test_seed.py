from shipflow import cli, db, seed


def test_seed_counts(erp):
    def count(table):
        return erp.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    assert (count("customers"), count("products"), count("orders")) == (12, 20, 10)
    assert 50 <= count("freight_rates") <= 70


def test_all_domains_are_synthetic(erp):
    domains = [r[0] for r in erp.execute("SELECT email_domain FROM customers")]
    assert all(d.endswith(".example") for d in domains)


def test_pack_sizes_used_in_the_docs(erp):
    p = erp.execute("SELECT * FROM products WHERE sku='NF-2011'").fetchone()
    assert (p["reams_per_carton"], p["cartons_per_pallet"], p["carton_lb"]) == (10, 40, 50)


def test_zone_4_has_no_full_truckload(erp):
    zones = {r[0] for r in erp.execute("SELECT DISTINCT zone FROM freight_rates WHERE mode='FTL'")}
    assert zones == {1, 2, 3}


def test_load_email(erp):
    email_id = seed.load_email(
        erp,
        {"id": "E1", "sender": "a@brightpress.example", "subject": "PO", "body": "hi",
         "received_at": "2027-01-04T09:00:00"},
    )
    row = erp.execute("SELECT * FROM emails WHERE id=?", (email_id,)).fetchone()
    assert (row["status"], row["body"]) == ("new", "hi")


def test_reset_command_recreates_database(tmp_path, capsys):
    path = tmp_path / "nested" / "shipflow.db"
    cli.main(["--db", str(path), "reset"])
    conn = db.connect(path)
    conn.execute("DELETE FROM audit_log")
    conn.execute("UPDATE orders SET status='changed'")
    conn.commit()
    conn.close()
    cli.main(["--db", str(path), "reset"])
    conn = db.connect(path)
    assert conn.execute("SELECT count(*) FROM orders WHERE status='changed'").fetchone()[0] == 0
