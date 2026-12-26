# Catatan serah terima

Untuk sesi yang melanjutkan proyek ini. Hapus berkas ini di Tugas 12, sebelum repo dibuat publik.

- Rancangan: `docs/superpowers/specs/2026-12-26-shipflow-design.md`. Rencana: `docs/superpowers/plans/2026-12-26-shipflow.md`, dikerjakan langsung di sesi (superpowers:executing-plans).
- Pengguna berbahasa Indonesia dan ingin bahasa yang sederhana. Tenggat lamaran 3 Januari 2027.
- Tugas 1 sampai 7 selesai, kecuali uji langsung pertama di Tugas 7. Program evaluasi Tugas 8 selesai, biayanya belum diukur. Layar Review (Tugas 10) selesai, kecuali tes browser untuk `shipflow demo` yang menunggu Tugas 9.
- Model: `claude-sonnet-5-6` untuk semua agen dan semua versi prompt, dipilih pengguna.
- Langkah berikutnya: pengguna menekan "Run workflow" pada workflow Evaluate (3 kasus, maksimal $3). Ambil hasilnya dengan `git pull`, laporkan biayanya, lalu BERHENTI. Evaluasi penuh hanya jalan setelah pengguna menyetujui biayanya.
- Soal ujian sudah disetujui pengguna dan dibekukan (`evals/cases/FROZEN.sha256`).
- Hanya data sintetis. API key hanya dari `ANTHROPIC_API_KEY`, lewat secret GitHub Actions, bukan sesi cloud: jangan ditampilkan, ditulis ke berkas, atau diminta lewat chat.
- Angka evaluasi dan rekaman harus dari run asli. Jangan membuat PR atau membuat repo publik tanpa diminta.
- Tes: jalankan tiap `tests/test_*.py` dalam proses terpisah secara paralel, supaya selesai dalam beberapa detik.

## Buku catatan pengerjaan

# SDD ledger — plan: docs/superpowers/plans/2026-12-26-shipflow.md
Executor: inline (user: "Sudah sesuai silahkan dikerjakan", recommended option).
Pre-flight:
- T1->T3: spec has freight version fields on orders; decisions.applied_version read by approvals. OK
- T2->T3: quote() takes zone/lines; quote_for() resolves them from proposal. OK
- T3->T4: propose_freight omits cost/eta, server computes. OK
- T3->T5/T8: expected fields match payload names. OK
- T4->T7: tool lists shared constants. OK
- T5->T6: T5 test compares cases with skill examples, created in T6. Ruling: T5 test globs examples (empty now), becomes effective in T6 — no order change — cost: none.
- T3: 'reject duplicate PO in pending/approved' vs replay on clean DB. OK
- T5 stop: user must check truth before T8 test eval; T6 may proceed only after stop per plan.
Task 1: complete (commits ef858c1..c261e56, tests: uv run pytest -q → exit 0 — 19 passed in 0.99s (log: task-1-tests.log))
Task 2: Ruling: quote() gains closed_weekdays (e.g. ['Fri']); arrival moves to the next open business day — customer notes include 'closed on Fridays' and the plan's quote() could not express it — cost if wrong: one extra tool argument to remove.
Task 2: complete (commits c261e56..83555e6, tests: uv run pytest -q → exit 0 — 35 passed in 1.56s (log: task-2-tests.log))
Task 3: Ruling: customer/order must match the sender's email domain — an email must not create or change another customer's order; spec's validation list did not mention it — cost if wrong: legitimate mail from an unknown domain ends in needs_info.
Task 3: Ruling: evidence is required per decided field (po_number, needed_by, line:<sku>, liftgate, excluded_carriers, closed_weekdays) — the review screen highlights evidence per field, so a missing quote would leave a blank — cost if wrong: extra agent turns.
Task 3: Ruling: change_order lines carry only changed SKUs with new totals; shipped orders cannot be changed; removals go to needs_info — spec left it open — cost if wrong: small schema change.
Task 3: Ruling: freight gets its own create_freight() that recomputes cost/eta; create() handles the four intake kinds — cost: none.
Task 3: complete (commits 83555e6..544e050, tests: uv run pytest -q → exit 0 — 78 passed in 3.94s (log: task-3-tests.log))
Task 4: complete (commits 544e050..e60bede, tests: uv run pytest -q → exit 0 — 97 passed in 6.37s (log: task-4-tests.log))
Task 5: Ruling: rename Bluebird Express -> Kestrel Express, Bluebird ground zone 2 transit 3 days — first removes an arguable answer, second makes a true cost tie decided by speed possible — cost if wrong: none.
Task 5: Ruling: one YAML file per split instead of one per case — easier to read and review — cost: none.
Task 5: Ruling: reams that do not fill whole cartons -> needs_info (company policy taught by the Skill) — ERP stores whole cartons — cost if wrong: one test label.
Task 5: Ruling: policy tie-break when all options are late: fastest, then cheapest — spec only says fastest — cost: none.
Task 5: complete (commits e60bede..9aa4232, tests: uv run pytest -q → exit 0 — 176 passed in 10.39s (log: task-5-tests.log))
Task 5: STOP for user review of docs/dataset-review.md. After OK: freeze test split, start Task 6.
Post-Task 5 (user chose B): multi-truck FTL. FT15, FT16 added; freight test split is 16. orders.freight_trucks added.
Ruling: also limit trucks by floor space (26 pallets), not only 44,000 lb — cardstock fills the floor first — cost if wrong: truck count on light-pallet orders.
Ruling: parcel/LTL are not split; zone 4 above 20,000 lb still has no rate and goes to a person — cost if wrong: add zone 4 FTL rates.
Still waiting: user approval of docs/dataset-review.md (46 cases) before Task 6.
User: "Buat semua saja" -> spot, partial, congestion all in scope. Tasks 5A-5C added to plan; spec section 15.
Ruling: no third agent and no third Skill (user asked for 1 orchestrator + 2 agents, two Skills); freight agent handles disruptions — cost if wrong: longer select-freight Skill.
Ruling: firm on time beats a cheaper spot rate (volume commitment) — cost if wrong: one test label and one Skill rule.
Ruling: wait if the complete order can still be on time, otherwise split unless customer takes complete deliveries only — cost if wrong: exception labels.
Ruling: customer messages go to outbox, never sent; customer may opt out of a split — cost: none.
Task 5A: complete (commits 2314e2b..7b6da34, tests: uv run pytest -q → exit 0 — 210 passed in 12.30s (log: task-5A-tests.log))
Task 5B: complete (commits 7b6da34..57becd3, tests: bash /tmp/claude-0/s/698328396688/scratchpad/ptest.sh → exit 0 — 239 passed, 0 failed (log: task-5B-tests.log))
Task 5C: complete (commits 57becd3..b2f5bb4, tests: bash /tmp/claude-0/s/698328396688/scratchpad/ptest.sh → exit 0 — 258 passed, 0 failed (log: task-5C-tests.log))
Task 5C: STOP for user review of docs/dataset-review.md (57 cases). After OK: freeze test splits, start Task 6 (select-freight also covers spot, shortage, delay).
Note for Task 7: add run_exception. Task 8: grade fulfilment/delay_notice; test split is 24 intake, 18 freight, 6 exceptions, 9 e2e, so paid eval grows vs spec estimate.
User approved the 57-case answer key and the four disruption rules (reply: Ya lanjutkan). Test split frozen.
Task 6: complete (commits b2f5bb4..054fe22, tests: bash /tmp/claude-0/s/698328396688/scratchpad/ptest.sh → exit 0 — 273 passed, 0 failed (log: task-6-tests.log))
Task 7: Ruling: MCP server started per role (SHIPFLOW_ROLE) — wire check with a local fake API showed AgentDefinition.tools does not filter inline MCP tools — cost if wrong: none, stricter.
Task 7: wait_for_background_agents dropped (only affects ClaudeSDKClient); CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1 instead. Wire harness: scratchpad/wire/go.sh.
Task 7 remaining: Step 6 first live run, needs API key.
Task 7: complete (commits 054fe22..1dd98f5, tests: bash /tmp/claude-0/s/698328396688/scratchpad/ptest.sh → exit 0 — 285 passed, 0 failed (log: task-7-tests.log))
Env: created cloud env "shipflow". Anthropic keys CANNOT be saved as network secrets; request_credential refuses. Live runs need the user's own computer, or an env variable + new session. User decision pending. Do not use dummy/session credentials.
Task 8: Ruling: freight/shortage score = right rate(s) and plan; requirement flags are supporting fields (spec section 10) — cost if wrong: re-grade from stored results.
Task 8: Ruling: --max-cost is a hard cap: reserves the per-run limit for every running case — cost: may stop slightly early.
Task 8: Ruling: message wording is not auto-graded beyond the server-checked PO and dates — said in README.
Task 8: harness built and committed (476 tests pass; real SDK exercised against local fake API, results only in scratchpad). NOT complete: Step "measure cost" (`uv run shipflow eval --prompt v2 --limit 1 --max-cost 3`) needs a key; no attached computer. Waiting for user: run on own computer (recommended) or env variable + new session.
Task 10: review screen built (`shipflow serve`), 511 tests pass. Checked in a real browser: 375/768/1440 px no overflow, contrast >= 4.5:1, order+freight approved by keyboard only with and without JS, foreign page refused (403).
Task 10: Ruling: new table run_events stores agent steps (spec wants them on screen, nothing stored them); replay (Task 9) must fill it through agents.store_event — cost if wrong: small schema change.
Task 10: Ruling: freight is reviewed on its order's page and counts as one queue item; a failed run without a proposal gets its own page /runs/{id}.
Task 10: Ruling: "Compare options" table added to freight, so the approver sees what was not chosen — cost if wrong: delete one block.
Task 10 remaining: tests/e2e/test_review_browser.py runs `shipflow demo`, which Task 9 creates; write it then. Nav has only Review until Task 11 adds Orders and Evals.
User chose option B for the key (env variable in environment "shipflow", new session), then asked to continue with the screen here.
Model: user chose claude-sonnet-5-6 for all agents and all prompt versions ("Pakai Sonnet saja"). It is the default now, no SHIPFLOW_MODEL needed. Do not measure or evaluate with another model.
Live runs: Anthropic-hosted cloud sessions withhold ANTHROPIC_API_KEY from commands and may block Console keys (code.claude.com/docs/en/cloud-environments). Do not work around it. User chose GitHub Actions: `.github/workflows/eval.yml`, started by the user only ("Run workflow"), secret ANTHROPIC_API_KEY in the repository. Results come back as a commit under evals/results; `git pull` to read them. Rehearsed with a local fake API only, not yet run on GitHub.
Ruling: checkout pinned by commit SHA, uv installed from PyPI by version, key only in the evaluation step — cost if wrong: none, stricter.
First run on GitHub (2026-12-26): workflow and key work, all 3 cases failed with "Credit balance is too low", cost $0. Waiting for the user to add credit and press Run workflow again. The 3 failures stay in errors.jsonl and count as technical failures.
