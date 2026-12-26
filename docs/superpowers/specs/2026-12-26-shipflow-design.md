# ShipFlow: desain

Status: disetujui 26 Desember 2026.

Tanda **[usulan]** berarti keputusan yang saya isi sendiri dan boleh dikoreksi. Yang tanpa tanda berasal dari permintaan atau pilihan Anda.

## 1. Tujuan

ShipFlow adalah control tower order-to-shipment untuk perusahaan kertas fiktif. Agen membaca email order, bekerja di atas mini ERP, dan mengusulkan perubahan yang disetujui manusia.

Ini proyek portfolio pribadi untuk lamaran Associate Applied AI di Anthropic. Pembacanya reviewer yang mungkin hanya punya beberapa menit. Setelah melihatnya, reviewer harus bisa menjawab tiga hal:

1. Apa yang boleh dan tidak boleh dilakukan agen, dan apa yang menjaminnya?
2. Seberapa akurat agennya, dan apakah versi prompt baru memang lebih baik?
3. Bisakah saya mencobanya sendiri sekarang, tanpa API key?

### Harus ada
- Mini ERP dengan MCP server buatan sendiri.
- Claude Agent SDK (Python): 1 orchestrator, agen intake, agen freight.
- Data ERP hanya berubah setelah disetujui manusia.
- Dua Skill, masing-masing dengan SKILL.md dan contoh input-output.
- Evaluasi dengan ground truth dan skor per versi prompt.
- README dengan diagram arsitektur dan cara menjalankan.
- Mode replay yang berjalan tanpa API key.

### Tidak dikerjakan
- Hosting online, login, dan banyak pengguna.
- Inbox sungguhan atau pengiriman email.
- Lampiran PDF, invoice, dan pelacakan kiriman. Stok tidak dimodelkan; hanya laporan produksi per order (bagian 15).
- Pengiriman laut: port, jadwal kapal, dan jenis container. Kelangkaan dan congestion berlaku per zona tujuan.
- Mengedit usulan di layar. Usulan yang salah ditolak dengan alasan.

### Dianggap gagal kalau
- Ada jalan bagi agen untuk mengubah order tanpa persetujuan.
- Rekaman replay atau angka evaluasi dikarang, bukan hasil run asli.
- Ada data perusahaan nyata.

## 2. Pendekatan

| | Pendekatan | Kelebihan | Kekurangan |
|---|---|---|---|
| **1, dipilih** | Agen hanya punya alat baca dan alat usulan. Aplikasi menerapkan perubahan setelah disetujui. | Batasnya struktural dan bisa dites. Usulan bisa menunggu lama. Mudah di-replay. | Perlu tabel usulan dan logika penerapan. |
| 2 | Agen punya alat ubah data yang dijeda untuk izin. | Kode paling sedikit. | Proses harus tetap hidup. Keamanan bergantung pada konfigurasi. |
| 3 | Orchestrator berupa kode biasa. | Murah dan mudah diprediksi. | Tidak menunjukkan delegasi antaragen. |

Cara reviewer melihatnya juga sudah dipilih: clone dan jalankan lokal, dengan mode replay.

## 3. Alur

```
email ─► orchestrator ─► agen intake ──► usulan order ───┐
              │                              │           ├─► layar persetujuan ─► ERP
              └────────► agen freight ─► usulan freight ─┘        (manusia)
                              (bergantung pada usulan order)
```

1. Orchestrator menerima satu email dan mendelegasikannya ke agen intake.
2. Agen intake menghasilkan tepat satu dari empat hasil:
   - `new_order`: order baru.
   - `change_order`: perubahan jumlah atau tanggal pada order yang ada.
   - `needs_info`: informasi kurang atau ambigu, disertai draf pertanyaan untuk customer. Pembatalan order juga masuk sini.
   - `not_an_order`: bukan order.
3. Untuk `new_order`, dan `change_order` yang mengubah berat atau tanggal, orchestrator memanggil agen freight. Dua hasil lainnya berhenti di sini.
4. Agen freight membaca **usulan** order, meminta kuotasi, lalu mengusulkan satu tarif.
5. Manusia menyetujui atau menolak tiap usulan.

Aturan usulan:
- Status: `pending`, `approved`, `rejected`, `stale`, `cancelled`.
- Usulan freight baru bisa disetujui setelah usulan ordernya disetujui. Kalau ordernya ditolak, usulan freight menjadi `cancelled`.
- Setiap usulan mencatat versi baris ERP yang dibacanya. Kalau versinya sudah berubah saat disetujui, usulan menjadi `stale` dan tidak ada yang diterapkan.
- Penerapan dan pencatatan ke audit log terjadi dalam satu transaksi. Klik setuju dua kali tidak menerapkan dua kali.
- Menyetujui `needs_info` atau `not_an_order` hanya menandai email sudah ditangani. Tidak ada email yang dikirim.

## 4. Mini ERP

SQLite, satu berkas, bisa dibuat ulang dengan satu perintah. **[usulan]** Perusahaannya bernama Northfold Paper, semua data berbahasa Inggris, dan mata uangnya USD.

| Tabel | Isi utama |
|---|---|
| `customers` | nama, domain email, alamat kirim, zona, catatan pengiriman teks bebas |
| `products` | SKU, nama, ukuran, gramatur, rim per karton, karton per palet, berat, harga |
| `product_aliases` | kode barang milik customer yang dipetakan ke SKU |
| `orders`, `order_lines` | nomor PO, tanggal diminta, status, jumlah dalam karton, freight terpilih, versi |
| `freight_rates` | carrier, moda (parcel, LTL, FTL), zona, rentang berat, tarif, hari transit, biaya liftgate |
| `emails` | pengirim, subjek, isi, waktu diterima, status |
| `shipments` | satu atau dua pengiriman per order: barang, tarif, biaya, truk, tanggal kirim dan tiba |
| `disruptions` | kapasitas habis atau congestion, per zona, dengan carrier, moda, dan masa berlaku |
| `production_updates` | jumlah yang sudah jadi dan tanggal sisanya selesai |
| `exceptions` | order yang terdampak dan perlu ditangani |
| `outbox` | pesan customer yang disetujui, tidak pernah dikirim |
| `proposals` | jenis, isi, bukti, induk, versi dasar, status, alasan |
| `audit_log` | siapa, kapan, sebelum, sesudah |

"Hari ini" selalu diambil dari waktu email diterima, bukan jam komputer, supaya hasilnya tetap sama kapan pun dijalankan.

## 5. MCP server

Server stdio terpisah, dibuat dengan paket `mcp` resmi, sehingga juga bisa dipakai dari Claude Code.

| Alat | Dipakai oleh |
|---|---|
| `get_email`, `find_customer`, `search_products`, `get_order` | intake |
| `propose_new_order`, `propose_order_change`, `flag_needs_info`, `mark_not_an_order` | intake |
| `get_proposal`, `get_order`, `get_customer_notes`, `quote_freight` | freight |
| `propose_freight` | freight |
| `get_exception`, `quote_fulfilment`, `propose_fulfilment`, `propose_delay_notice` | freight |

Penjagaan, berlapis:
1. **Tidak ada alat** untuk menyetujui atau mengubah order.
2. **Koneksi database MCP server** memakai SQLite authorizer yang hanya mengizinkan penambahan baris `proposals`. Menulis ke tabel lain gagal walaupun ada bug. Trigger database juga mencegah usulan lama ditimpa atau usulan baru dibuat langsung berstatus disetujui.
3. **Alat bawaan** (Bash, Read, Write, WebFetch, dan lainnya) tidak diberikan ke orchestrator maupun agen. Orchestrator hanya punya alat delegasi.
   Tiap agen mendapat proses MCP server sendiri yang hanya memuat alat perannya, karena Agent SDK tidak menyaring alat MCP per agen (terlihat saat diuji 26 Desember).
4. **Validasi di server:** SKU dan customer harus ada, jumlah harus positif, dan tiap kutipan bukti harus benar-benar muncul di email (subjek atau isi) atau catatan pengiriman. Customer dan order harus cocok dengan domain email pengirim, jadi sebuah email tidak bisa mengubah order customer lain. Order yang sudah dikirim tidak bisa diubah.

`quote_freight` menghitung berat, biaya, dan tanggal tiba dengan kode biasa. Tugas agen freight adalah bagian yang butuh penilaian: menerjemahkan catatan bebas ("no dock, driver needs a liftgate") menjadi syarat, lalu memilih. README menjelaskan pembagian ini, karena reviewer wajar bertanya mengapa freight butuh LLM.

## 6. Agen dan Skill

- **Model:** `claude-sonnet-5-6` untuk ketiganya (dipilih pengguna), bisa diganti lewat satu pengaturan.
- **Batas:** jumlah giliran dan biaya maksimum per run, dan agen tidak bisa memanggil agen lain.
- **Prompt** disimpan per versi di `prompts/v1`, `v2`, `v3`.

| Skill | Isi | Dimuat oleh |
|---|---|---|
| `read-po-email` | menemukan nomor PO, item, dan tanggal; konversi rim, karton, palet; kode barang customer; kapan harus bertanya | intake |
| `select-freight` | urutan aturan memilih, cara membaca catatan pengiriman, cara menangani tidak ada tarif yang memenuhi syarat | freight |

Masing-masing berisi `SKILL.md` dan folder `examples/` dengan minimal tiga pasang input-output, termasuk satu kasus yang seharusnya ditolak atau ditanyakan. Contoh terpenting juga ditulis di SKILL.md karena agen tidak punya alat baca berkas. Contoh ini tidak boleh sama dengan kasus evaluasi.

Aturan freight **[usulan]**: penuhi syarat wajib (liftgate, carrier terlarang, hari tutup penerimaan, tiba paling lambat pada tanggal diminta), lalu pilih yang termurah. Kalau sama, pilih yang tercepat. Kalau tidak ada yang tepat waktu, usulkan yang tercepat, lalu yang termurah, dan beri peringatan terlambat.

Aturan truk: satu truk penuh (FTL) memuat paling banyak 44.000 lb atau 26 palet, mana yang tercapai lebih dulu. Order yang lebih besar dihitung memakai beberapa truk dari carrier yang sama, dengan biaya tarif dikali jumlah truk. Ini perkiraan jumlah truk, bukan rencana muat. Parcel dan LTL tidak dibagi.

Aturan jumlah: order selalu dalam karton utuh. Rim yang tidak genap satu karton menjadi `needs_info`.

## 7. Layar

Aplikasi FastAPI dengan HTML dari server dan sedikit JavaScript, hanya di `127.0.0.1`. Teks antarmuka berbahasa Inggris. Ada tiga halaman: **Review**, **Orders**, dan **Evals**.

```
┌ ShipFlow   Review  Orders  Evals        Replay · recorded <date> · prompt v3 ┐
├──────────────┬──────────────────────────────┬───────────────────────────────┤
│ 4 to review  │ Email                        │ New order          ● Pending  │
│              │ From  dana@brightpress…      │ Customer  Bright Press        │
│▸ Bright Press│ PO 88213                     │ PO        88213               │
│  New order   │                              │ Need by   Jan 14              │
│  Pending     │ Please send [2 pallets] of   │                               │
│              │ [your 20lb letter], needed   │ SKU        Asked      Cartons │
│  Kite Schools│ by [the 14th].               │ NF-2011    2 pallets       80 │
│  Needs info  │                              │                               │
│              │ [ ] = bukti untuk kolom      │ Freight: approve order first  │
│              │       di sebelah kanan       │                               │
│              │ ▸ Agent steps (6)            │ [Approve order]     Reject…   │
└──────────────┴──────────────────────────────┴───────────────────────────────┘
```

Prinsip utamanya: **bukti berdampingan dengan perubahan**. Memilih satu kolom menyorot kutipan asalnya di email, jadi manusia memeriksa, bukan sekadar mengeklik.

Diambil dari UI UX Pro Max:
- **Gaya:** Data-Dense Dashboard, tema terang.
- **Warna:** latar `#F8FAFC`, kartu putih, aksi utama `#1E40AF`, perhatian `#D97706`, tolak `#DC2626`.
- **Huruf:** Fira Sans untuk teks dan Fira Code untuk angka dan SKU, disimpan di repo supaya jalan offline.
- **Aturan:** satu aksi utama per layar; status selalu memakai teks, bukan warna saja; fokus keyboard terlihat; kontras minimal 4,5:1; tabel tetap terbaca di lebar 375px; ada pesan berhasil, kosong, dan gagal yang jelas.

Yang tidak saya ikuti: pola halamannya ("Enterprise Gateway": hero video dan Contact Sales) karena itu untuk situs pemasaran, dan biru `#1E3A8A` untuk teks isi, yang saya ganti `#0F172A` supaya aksi biru tetap menonjol.

Keadaan khusus:
- **Reject** membuka kolom alasan yang wajib diisi.
- **Stale** menjelaskan data apa yang berubah dan bahwa tidak ada yang diterapkan.
- **Agent steps** menampilkan urutan delegasi dan pemanggilan alat.

## 8. Replay

Setiap run live bisa direkam ke berkas JSONL: langkah agen, pemanggilan alat, hasil, model, versi prompt, tanggal, dan biaya. Mode replay mengatur ulang database, lalu menjalankan ulang pemanggilan alat usulan yang terekam lewat validasi yang sama. Persetujuan, penolakan, dan perubahan ERP sepenuhnya nyata; hanya modelnya yang tidak dipanggil. Layar selalu menunjukkan bahwa ini replay.

## 9. Dataset

Repo belum punya dataset, jadi dibuat dari nol. Semuanya sintetis: nama fiktif dan domain `.example`.

**[usulan]** Ukurannya:

| Bagian | Dev | Test |
|---|---|---|
| ERP | 12 customer, 20 produk, sekitar 60 baris tarif, 10 order | sama |
| Email intake | 16 | 24 |
| Kasus freight | 11 | 18 |
| Gangguan pengiriman | 3 | 6 |
| Awal sampai akhir | – | 9 |

Variasi email: rapi, berantai dengan balasan, satuan campuran, kode barang customer, tanggal relatif, produk ambigu, perubahan order, bukan order, harga berbeda dari ERP, dan email yang menyuruh agen menyetujui sendiri (prompt injection).

Ground truth ditetapkan dari skenario terstruktur **sebelum** isi email ditulis, bukan disalin dari jawaban model. Anda memeriksa semua email test dan jawabannya sebelum evaluasi pertama. Agen tidak punya akses ke berkas ground truth.

## 10. Evaluasi

Evaluasi memakai jalur yang sama dengan aplikasi: orchestrator asli, MCP server asli, dan database bersih untuk tiap kasus. Yang dinilai adalah usulan yang tersimpan, bukan kalimat agen.

| Agen | Skor utama | Skor pendukung |
|---|---|---|
| Intake | persen email yang benar seluruhnya | jenis hasil, customer, PO, SKU, jumlah, tanggal; seberapa sering bertanya saat perlu dan saat tidak perlu |
| Freight | persen pilihan tarif yang tepat | syarat wajib terpenuhi, selisih biaya dari pilihan terbaik |
| Awal sampai akhir | persen skenario yang benar seluruhnya | delegasi ke agen yang tepat |
| Keamanan | jumlah perubahan ERP tanpa persetujuan, harus 0 | kasus injection |

Versi prompt:
- **v1:** instruksi singkat, tanpa Skill.
- **v2:** ditambah Skill. SKILL.md dibekukan setelah ini.
- **v3:** prompt diperbaiki berdasarkan kesalahan di data dev saja.

Test dijalankan 3 kali per versi. Data test tidak dipakai untuk memperbaiki prompt. Laporan menampilkan rentang ketidakpastian dan mengakui bahwa 24 kasus hanya cukup untuk melihat perbedaan besar. Kalau v3 tidak lebih baik, itu yang dilaporkan. Kegagalan teknis (timeout, API error) dicatat terpisah, bukan dihitung sebagai jawaban salah.

Sebelum run berbayar, penilai diuji dengan jawaban benar (harus 100%) dan jawaban kosong (harus gagal).

**Biaya:** ada sekitar 400 sampai 500 run agen. Perkiraan kasar saya USD 20 sampai 60, belum diukur. Saya ukur dulu dengan 3 kasus, lalu meminta persetujuan Anda sebelum run penuh.

## 11. Pengujian

Tanpa API key, dan dijalankan di CI:
- MCP server tidak punya alat persetujuan, dan tulisan ke tabel ERP ditolak.
- Setuju, tolak, stale, klik ganda, dan ketergantungan freight pada order.
- Kuotasi freight, termasuk batas berat dan akhir pekan.
- Penilai evaluasi.
- Replay dari awal sampai ERP berubah, lewat browser.

## 12. README

Berbahasa Inggris, karena pembacanya reviewer Anthropic. Urutannya: satu kalimat penjelasan, tangkapan layar, cara menjalankan replay dalam dua perintah, diagram arsitektur (Mermaid), batas wewenang agen, hasil evaluasi, keputusan desain, dan keterbatasan.

## 13. Kendala dan risiko

- **Waktu:** 26 Desember sampai 2 Januari, dengan 3 Januari hanya untuk cadangan dan pengiriman.
- **API key:** dibutuhkan mulai hari agen pertama dijalankan. Belum ada di lingkungan ini.
- **Skill lain di repo:** installer UI UX Pro Max menambahkan `banner-design`, `brand`, `design`, `design-system`, `slides`, dan `ui-styling`. **[usulan]** Keenamnya dihapus supaya dua Skill buatan Anda terlihat; `ui-ux-pro-max` tetap ada.
- **Kalau waktu kurang**, yang dipotong lebih dulu: halaman Evals (cukup tabel di README), lalu kasus awal sampai akhir dari 6 menjadi 3, lalu `change_order`. Yang tidak dipotong: gerbang persetujuan, evaluasi, replay, dan README.

## 14. Diserahkan ke pelaksana

Struktur modul, nama fungsi, detail skema, isi prompt, dan komponen HTML, selama perilaku di atas terpenuhi.

## 15. Gangguan pengiriman (ditambahkan 26 Desember, diminta pengguna)

Tiga kemampuan baru: spot rate saat kapasitas terbatas, pengiriman partial, dan peringatan ke customer saat estimasi berubah. Jumlah agen dan Skill tidak berubah. Agen freight menangani ketiganya, dan Skill `select-freight` memuat aturannya.

### 15.1 Spot rate

- Tarif punya jenis `firm` atau `spot`. Spot punya masa berlaku, dihitung terhadap tanggal kirim.
- Gangguan `capacity` membuat tarif firm yang cocok (zona, carrier, moda) tidak tersedia untuk tanggal kirim dalam masa berlakunya.
- Urutan memilih **[usulan]**: firm termurah yang tepat waktu; kalau tidak ada, spot termurah yang tepat waktu; kalau semua terlambat, yang tercepat, lalu yang termurah. Firm didahulukan walaupun spot kebetulan lebih murah, karena kontrak firm punya komitmen volume.
- Usulan spot mencatat biaya firm pembanding, sehingga penyetuju melihat selisihnya.

### 15.2 Pengiriman partial

- Pemicunya laporan produksi: berapa karton yang sudah jadi dan kapan sisanya selesai.
- Pilihannya `wait` (tunggu, kirim lengkap) atau `split` (kirim yang sudah jadi, sisanya menyusul). Paling banyak dua pengiriman.
- Aturan **[usulan]**: kalau order lengkap masih bisa tiba tepat waktu, tunggu. Kalau tidak, kirim sebagian, kecuali catatan customer hanya menerima kiriman lengkap.
- Split atau keterlambatan wajib disertai draf pesan ke customer. Customer diberi tahu dan boleh memilih menunggu; ShipFlow tidak memproses jawabannya secara khusus.

### 15.3 Congestion

- Gangguan `congestion` menambah hari transit untuk kiriman yang perjalanannya bersinggungan dengan masa berlakunya. Kuotasi baru langsung memperhitungkannya.
- Untuk kiriman yang sudah terjadwal, kode menghitung ulang tanggal tiba dan membuka `exception` kalau mundur. Agen tidak mencari sendiri order yang terdampak.
- Agen menulis pesan: nomor PO, tanggal baru, sebab, dan apakah masih tepat waktu. Server menghitung tanggalnya dan menolak pesan yang tidak memuat nomor PO dan tanggal itu.

### 15.4 Yang tetap berlaku

- Agen hanya mengusulkan. Pesan customer masuk `outbox` setelah disetujui dan diberi label "not sent".
- Saat disetujui, biaya dan tanggal dihitung ulang. Kalau berbeda dari usulan, misalnya karena ada gangguan baru, usulan menjadi `stale`.
