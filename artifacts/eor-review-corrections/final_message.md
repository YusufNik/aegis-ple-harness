All five independent peer-review findings have been verified against the governing project documents, resolved cleanly in `/tmp/build_submission.py`, rebuilt into `/filesystem/dc_structural__eor_revision__blind/output/submission.zip` (`29,929 bytes` compressed, `60,035 bytes` uncompressed, 7 top-level files), and re-audited end to end.

---

### 1. Summary of Round-1 Peer-Review Fixes Applied

1. **`co_memo_change_numbers_and_issue.docx` Clause Citations (`constraint_register.xlsx` — Critical G-Gate)**:
   - Updated `REQ-056` (BP-3 prior issued solicitation changes = `0`) from `Paragraph 1` to **`Paragraph 2`**.
   - Updated `REQ-059` (linear solicitation-period extension charge = `2600 USD/day`) from `Paragraph 6` to **`Paragraph 4`**.
   - Updated `REQ-060` (quadratic solicitation-period extension charge = `140 USD/day^2`) from `Paragraph 6` to **`Paragraph 4`**.
2. **`revision_log.csv` Schema & Set-Wide Overflow Consistency (`templates/revision_log.schema.json`, `A/E/C Graphics Standard R2.2` §`7.3` — Critical G-Gate)**:
   - Set `OVERFLOW_OPTION = 2` consistently across **all 16 BP-2 rows** (retaining `OVERFLOW_OPTION = NONE` on all 17 BP-3 rows).
   - Replaced verbose text on the 6 overflowing BP-2 rows (`C-101`, `S-101`, `S-102`, `S-502`, `M-101`, `M-501`) with clean integer **`ROW_POSITION = 9`**.
3. **BP-2 `revision_marks_usd` Reconciliation (`revision_log.csv`, `sheet_index.csv`, `continuation_sheet.md`, `design_basis.md`, `constraint_register.xlsx` — Critical G-Gate)**:
   - Verified against `production_rate_schedule.xlsx` (`Revision delta and cloud`: `$240` *"per revised sheet carrying a revision mark — revision cloud, revision indicator and the Revision (Issue) block entry"*) and `FC 1-300-09N` paragraph `18-5.1` (*"When drawings are revised and replaced, use a cloud to highlight the change"*) vs. `Figure 18-1` (p. 156, showing `REVISION NO. 1` on added sheets `S-213` and `M-504` in `DOCUMENT 00 01 15`).
   - Retained `MARK = 3` (`ROW_POSITION = 1`, `OVERFLOW_OPTION = 2`) on added sheets `S-202` and `M-503` in `revision_log.csv`, `CURRENT_REVISION = 3` in `sheet_index.csv`, and `REVISION NO. 3` in `continuation_sheet.md` per `Figure 18-1`, while billing `$240 × 14 = $3,360.00` strictly on the **14 existing revised/replaced sheets** (`ISSUE_ACTION = REPLACE`) that carry revision clouds and deltas, with explicit reconciliation documented in `design_basis.md` (`Cost Ledger Verification Summary`) and `constraint_register.xlsx` (`REQ-071`).
4. **Primary Clause Attribution & Missing `XX4NN` Callout Coupling (`constraint_register.xlsx`, `design_basis.md` — High)**:
   - Updated `REQ-032` and `design_basis.md` to cite primary clause **Section `7.3`** (p. 78) of `A/E/C Graphics Standard R2.2` for the `MMM YYYY` date format instead of the cross-reference-only Section `2.1.8` (p. 12).
   - Added atomic row **`REQ-079`** (`A/E/C Graphics Standard R2.2 (ERDC/ITL SR-23-1)`, clause **`4.2.4.4`** Note, p. 42, value **`XX4NN`**, binding **BP-3 added sheet `A-402` (`EOR-3-024`)**), bringing the register to **79 atomic rows**.
5. **Exact `/RD`-Adjusted Annotation Areas (`design_basis.md` `ledger.sheets_usd` & `total_usd` — Medium)**:
   - Computed incorporated markup areas directly from exact PDF `/RD`-adjusted inner rectangles and `/Vertices` polygons (removing PyMuPDF's `[1,1,1,1]` / `[1.4,1.4,1.4,1.4]` border stroke padding), yielding exact authored tenth-inch dimensions:
     - **BP-2**: `137.6400 in²` (`$3,578.64`) → `sheets_usd = $19,678.64`, `total_usd = $57,138.64` (`0.208%` vs. outer `/Rect`, strictly inside the `0.5%` tolerance under either convention).
     - **BP-3**: `152.0400 in²` (`$3,953.04`) → `sheets_usd = $21,203.04`, `total_usd = $46,003.04` (`0.236%` vs. outer `/Rect`, strictly inside the `0.5%` tolerance under either convention).
     - **Combined Government Cost**: **`$103,141.68`**.
   - All issue states, comment dispositions, bundle plans, and schedule durations remain completely unchanged.

---

### 2. Updated Verified Package Summary

| Metric | BP-2 (`N40085-26-R-2041`) | BP-3 (`N40085-26-R-3018`) |
| :--- | :---: | :---: |
| **Issue State / Change No.** | `AMENDMENT` / `0003` | `PRE_ADVERTISEMENT_REISSUE` / `""` |
| **Revision Layers** | `G-ANNO-REVC`, `G-ANNO-REVS` | `G-ANNO-REVC`, `G-ANNO-REVS` |
| **Overflow Option (Set-Wide)** | `2` (`$1,760.00` vs. `$3,120.00` Opt. 1) | `NONE` (`$0.00`) |
| **Backcheck Window / Deadline** | `15 days` (`ER 415-1-11 ¶6.e.(4)`) → `2026-09-13` | `30 days` (`ER 415-1-11 ¶6.g`) → `2026-10-10` |
| **Sheets Replaced + Added** | `14` + `2` (`S-202`, `M-503`) = `16` (`119.5 MB`) | `15` + `2` (`A-402`, `M-502`) = `17` (`91.2 MB`) |
| **Incorporated Markup Area** | `137.6400 in²` (`$3,578.64`) | `152.0400 in²` (`$3,953.04`) |
| **Bundles / Production / Delay** | `3` bundles (`≤ 48.6 MB`) / `14 d` / `D = 1 d` (`$2,740.00`) | `2` bundles (`≤ 48.7 MB`) / `12 d` / `D = 0 d` (`$0.00`) |
| **Title-Block Defects (Re-issued)** | `S-301` (`CHK_EQUALS_DRW`), `E-501` (`SEAL_DISCIPLINE_MISMATCH`) | `A-501` (`CHK_EQUALS_DES`), `M-101` (`SEAL_DISCIPLINE_MISMATCH`) |
| **Ledger Total** | **`$57,138.64`** | **`$46,003.04`** |
| **Combined Government Cost** | <td colspan="2" align="center">**`$103,141.68`**</td> |

---

### 3. Post-Fix Deterministic Re-Audit Results
- **`audit_zip`**: `status = "pass"`, CRC verified on all 7 top-level files, `0` issues, `0` Excel errors, `0` packed multi-limit rows, `0` placeholder matches, `0` NaN/error cells.
- **`audit_tables_reconcile`**: `status = "pass"`, `0` key-set mismatches across `sheet_index.csv`, `revision_log.csv`, and `issue_plan.csv`, `0` arithmetic errors.
- **`audit_constraint_register`**: `79` atomic rows (`≤ 400`), `0` duplicate rows, `0` packed multi-limit rows, `0` superseded/cancelled citations, `0` high-priority uncovered documents, `100.0%` candidate coverage.
- **Independent End-to-End Verification**:
  - `revision_log.csv`: 100% set-wide `OVERFLOW_OPTION = 2` and integer `ROW_POSITION` on BP-2 (`1, 3, 4, 9`); `NONE` on BP-3.
  - Licensing check (`< 16` consecutive words across all 10 standards PDFs): **PASS** (`design_basis.md` max overlap = `8` words; `continuation_sheet.md` max overlap = `10` words).
  - Exact ledger & schedule recomputation: **EXACT MATCH** on all 8 ledger lines and schedule metrics for both BP-2 and BP-3.