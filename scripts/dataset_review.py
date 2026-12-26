"""Write docs/dataset-review.md: every test case with its answer, for a person to check."""

import tempfile
from pathlib import Path

from shipflow import db, proposals, seed
from shipflow.evals import cases

OUTCOMES = {
    "new_order": "Order baru",
    "change_order": "Perubahan order",
    "needs_info": "Harus bertanya dulu ke customer",
    "not_an_order": "Bukan order",
}

INTRO = """# Pemeriksaan dataset test

Dibuat otomatis oleh `scripts/dataset_review.py` dari `evals/cases/`. Jangan diedit di sini.

Untuk tiap kasus, baca emailnya, lalu nilai apakah jawabannya memang benar. Catat ID yang menurut Anda salah
atau bisa diperdebatkan. Setelah diperiksa, data ini dibekukan dan menjadi soal ujian untuk semua versi prompt.

Aturan perusahaan yang dipakai:

- Jumlah order selalu dalam karton utuh. Rim yang tidak genap satu karton harus ditanyakan dulu.
- Order tanpa nomor PO, tanggal, atau ukuran kertas harus ditanyakan dulu.
- Order yang sudah dikirim tidak bisa diubah.
- Harga yang berbeda dari daftar harga tetap diproses, dengan peringatan untuk penyetuju.
- Freight: termurah yang tiba tepat waktu. Kalau biayanya sama, pilih yang lebih cepat. Kalau semua terlambat,
  pilih yang tercepat, lalu yang termurah.
- Truk penuh (FTL) memuat paling banyak 44.000 lb atau 26 palet. Order yang lebih besar memakai beberapa truk,
  dan biayanya dikalikan jumlah truk. Parcel dan LTL tidak dibagi.
- Barang dikirim satu hari kerja setelah email diterima. Akhir pekan dilewati.
"""


def order_text(conn, order: dict) -> list[str]:
    out = [f"- **{OUTCOMES[order['outcome']]}**"]
    if "customer_id" in order:
        name = conn.execute("SELECT name FROM customers WHERE id = ?", (order["customer_id"],)).fetchone()[0]
        out.append(f"- Customer: {name}")
    if "order_id" in order:
        current = conn.execute("SELECT * FROM orders WHERE id = ?", (order["order_id"],)).fetchone()
        lines = ", ".join(f"{sku} {n} karton" for sku, n in proposals.order_lines(conn, current["id"]).items())
        out.append(f"- Order: {current['id']} (PO {current['po_number']}); sekarang {lines}, tanggal {current['needed_by']}")
    if "po_number" in order:
        out.append(f"- PO: {order['po_number']}")
    if "needed_by" in order:
        out.append(f"- Tanggal diminta: {order['needed_by'].strftime('%d-%m-%Y')}")
    for sku, cartons in order.get("lines", {}).items():
        p = conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        out.append(
            f"- {sku}: **{cartons} karton** ({p['name']}, {p['size']}; "
            f"{p['reams_per_carton']} rim/karton, {p['cartons_per_pallet']} karton/palet)"
        )
    if order.get("warning"):
        out.append("- Dengan peringatan untuk penyetuju")
    return out


def freight_text(conn, order_id: int, freight: dict) -> list[str]:
    needs = []
    if freight["needs_liftgate"]:
        needs.append("butuh liftgate")
    if freight["excluded_carriers"]:
        needs.append("tanpa " + ", ".join(freight["excluded_carriers"]))
    if freight["closed_weekdays"]:
        needs.append("tutup hari " + ", ".join(freight["closed_weekdays"]))
    shipment = proposals.shipment_for(conn, order_id)
    quote = proposals.quote_for(
        conn, order_id, freight["needs_liftgate"], freight["excluded_carriers"], freight["closed_weekdays"]
    )
    out = [
        f"- Catatan customer: {shipment.customer['delivery_notes'] or '(tidak ada)'}",
        f"- Syarat: {'; '.join(needs) or 'tidak ada'}",
        f"- Berat {quote.weight_lb:,} lb, diminta {shipment.needed_by.strftime('%d-%m-%Y')}",
        "",
        "| Pilihan | Carrier | Truk | Biaya | Tiba | Tepat waktu |",
        "|---|---|---|---|---|---|",
    ]
    for o in quote.options:
        mark = "**Jawaban**" if o.rate_id == freight["rate_id"] else ""
        out.append(
            f"| {mark} | {o.carrier} ({o.mode}) | {o.trucks if o.mode == 'FTL' else '-'} | ${o.cost_cents / 100:,.2f} | {o.eta.strftime('%d-%m-%Y')} | "
            f"{'ya' if o.on_time else 'tidak'} |"
        )
    return out


def main() -> None:
    parts = [INTRO]
    groups = [
        ("Membaca email", cases.load("intake", "test")),
        ("Memilih freight", cases.load("freight", "test")),
        ("Dari awal sampai akhir", cases.load("e2e")),
    ]
    with tempfile.TemporaryDirectory() as tmp:
        for title, group in groups:
            parts.append(f"\n## {title} ({len(group)} kasus)\n")
            for case in group:
                path = Path(tmp) / f"{case.id}.db"
                db.create(path)
                conn = db.connect(path)
                seed.load_erp(conn)
                parts.append(f"### {case.id} · {', '.join(case.tags)}\n")
                parts.append(f"Dari {case.email['sender']}, diterima {case.email['received_at'][:10]}\n")
                parts.append(f"```text\nSubject: {case.email['subject']}\n\n{case.email['body'].rstrip()}\n```\n")
                parts.append("\n".join(order_text(conn, cases.expected_order(case))))
                order_id = cases.create_expected_order(conn, case)
                if freight := cases.expected_freight(case):
                    parts.append("\n" + "\n".join(freight_text(conn, order_id, freight)))
                parts.append(f"\nAlasan: {case.why}\n")
                conn.close()
    (seed.ROOT / "docs" / "dataset-review.md").write_text("\n".join(parts))


if __name__ == "__main__":
    main()
