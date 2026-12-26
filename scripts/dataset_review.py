"""Write docs/dataset-review.md: every test case with its answer, for a person to check."""

import tempfile
from pathlib import Path

from shipflow import db, exceptions, proposals, seed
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
- Freight: firm rate termurah yang tiba tepat waktu. Spot rate dipakai hanya kalau tidak ada firm yang tepat waktu. Kalau biayanya sama, pilih yang lebih cepat. Kalau semua terlambat,
  pilih yang tercepat, lalu yang termurah.
- Truk penuh (FTL) memuat paling banyak 44.000 lb atau 26 palet. Order yang lebih besar memakai beberapa truk,
  dan biayanya dikalikan jumlah truk. Parcel dan LTL tidak dibagi.
- Produksi baru selesai sebagian: kalau order lengkap masih bisa tepat waktu, tunggu dan kirim sekaligus. Kalau tidak,
  kirim yang sudah jadi dan susulkan sisanya, kecuali customer hanya menerima kiriman lengkap.
- Customer diberi tahu setiap kali order dibagi, terlambat, atau tanggal tibanya mundur. Pesannya disetujui manusia dulu.
- Barang dikirim satu hari kerja setelah email diterima atau barang selesai. Akhir pekan dilewati.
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


def needs_text(freight: dict) -> str:
    needs = []
    if freight["needs_liftgate"]:
        needs.append("butuh liftgate")
    if freight["excluded_carriers"]:
        needs.append("tanpa " + ", ".join(freight["excluded_carriers"]))
    if freight["closed_weekdays"]:
        needs.append("tutup hari " + ", ".join(freight["closed_weekdays"]))
    if freight.get("complete_only"):
        needs.append("hanya menerima kiriman lengkap")
    return "; ".join(needs) or "tidak ada"


def quote_table(quote, answer: int | None) -> list[str]:
    out = [
        "",
        "| Pilihan | Carrier | Jenis | Truk | Biaya | Tiba | Tepat waktu |",
        "|---|---|---|---|---|---|---|",
    ]
    for o in quote.options:
        mark = "**Jawaban**" if o.rate_id == answer else ""
        trucks = o.trucks if o.mode == "FTL" else "-"
        kind = f"spot (firm ${o.firm_cents / 100:,.2f})" if o.firm_cents else o.rate_type
        out.append(
            f"| {mark} | {o.carrier} ({o.mode}) | {kind} | {trucks} | ${o.cost_cents / 100:,.2f} | "
            f"{o.eta.strftime('%d-%m-%Y')} | {'ya' if o.on_time else 'tidak'} |"
        )
    return out


def freight_text(conn, order_id: int, freight: dict) -> list[str]:
    shipment = proposals.shipment_for(conn, order_id)
    quote = proposals.quote_for(
        conn, order_id, freight["needs_liftgate"], freight["excluded_carriers"], freight["closed_weekdays"]
    )
    return [
        f"- Catatan customer: {shipment.customer['delivery_notes'] or '(tidak ada)'}",
        f"- Syarat: {needs_text(freight)}",
        f"- Berat {quote.weight_lb:,} lb, diminta {shipment.needed_by.strftime('%d-%m-%Y')}",
        *[f"- Gangguan: {notice}" for notice in quote.notices],
        *quote_table(quote, freight["rate_id"]),
    ]


def lines_text(lines: dict) -> str:
    return ", ".join(f"{sku} {n} karton" for sku, n in lines.items()) or "belum ada"


def exception_text(conn, case, exception_id: int) -> list[str]:
    exception = exceptions.get(conn, exception_id)
    expected, details = cases.expected_exception(case), exception.details
    order = conn.execute(
        """SELECT o.*, c.name, c.delivery_notes FROM orders o JOIN customers c ON c.id = o.customer_id
           WHERE o.id = ?""", (exception.order_id,)
    ).fetchone()
    out = [
        f"- Order: {order['id']} (PO {order['po_number']}), {order['name']}, diminta {order['needed_by']}",
        f"- Isi: {lines_text(proposals.order_lines(conn, order['id']))}",
        f"- Catatan customer: {order['delivery_notes'] or '(tidak ada)'}",
    ]
    if expected["kind"] == "delay_notice":
        return out + [
            f"- Sebab: {'; '.join(details['causes'])}",
            f"- Tanggal tiba mundur dari {details['old_eta']} ke {details['new_eta']}",
            "",
            f"**Jawaban:** beri tahu customer tanggal barunya. Order "
            f"{'masih tepat waktu' if expected['on_time'] else 'menjadi terlambat'}.",
        ]
    needs = {k: expected[k] for k in ("needs_liftgate", "excluded_carriers", "closed_weekdays")}
    quotes = proposals.quote_fulfilment(conn, exception_id, **needs)
    split = expected["plan"] == "split"
    out += [
        f"- Sudah jadi pada {details['reported_on']}: {lines_text(details['ready'])}; sisanya selesai "
        f"{details['rest_ready_on']}",
        f"- Syarat: {needs_text(expected)}",
        "",
        f"**Jawaban:** {'kirim sebagian, sisanya menyusul' if split else 'tunggu, kirim lengkap sekaligus'}",
    ]
    answers = dict(zip(["ready", "rest"] if split else ["complete"], expected["rate_ids"]))
    labels = {"complete": "Kirim lengkap", "ready": "Yang sudah jadi", "rest": "Sisanya"}
    for key, quote in quotes.items():
        out += ["", f"{labels[key]} ({quote.weight_lb:,} lb):", *quote_table(quote, answers.get(key))]
    return out


def main() -> None:
    parts = [INTRO]
    groups = [
        ("Membaca email", cases.load("intake", "test")),
        ("Memilih freight", cases.load("freight", "test")),
        ("Gangguan pengiriman", cases.load("exceptions", "test")),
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
                exception_id = cases.prepare(conn, case)
                if exception_id:
                    parts.append("\n".join(exception_text(conn, case, exception_id)))
                else:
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
