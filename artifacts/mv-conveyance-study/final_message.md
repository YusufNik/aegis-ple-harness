# Pacific Crest Space Force Annex — 13.8 kV Site Distribution Conveyance Study (FA4610-26-R-0031) — Updated Final Deliverable

All Round-1 independent peer-review findings have been verified against the governing project documents, resolved across both `conveyance_study.xlsx` and `conveyance_study_report.md`, repackaged into `/filesystem/final_batch4__electrical_task12_conveyance_study__blind/output/submission.zip` (`69,573 bytes`, CRC verified), and re-audited with deterministic verification tools.

---

## 1. Resolution of Round-1 Peer-Review Findings

1. **Surety Bond Effective Rate (`RFP §3.6` & `Surety_Bond_Rate_Letter_2026.pdf`) — FIXED**:
   - Corrected the Sierra Surety Class B graduated schedule in the estimate engine to the exact project letter tiers (`$25.00/$1,000` first `$100k`; `$15.00/$1,000` next `$300k`; `$10.00/$1,000` next `$1,600k`; `$7.50/$1,000` next `$500k`; `$6.50/$1,000` over `$2.5M`) plus the `3%` duration surcharge (`15 - 12 = 3 months × 1%/mo`).
   - On the final recommended 7-item sum of `(Direct + JOOH + HOOH + Profit) = $1,095,175.66`, the base premium is `$13,951.76`, total premium with `3%` surcharge is **`$14,370.31`**, and the exact effective bond rate in `Markups!B5` is **`1.3121%`** (cascading live through `Alternatives!O2:U35` and `Items!I2:J8`, and synchronized verbatim in `conveyance_study_report.md`).
2. **Item `C03` Reinforced Encasement Extension Beyond Parking Lot `P-1` (`PCSFA-IEDS Rev 3 §4.3`, `UFGS 33 71 02 §3.7.8.1`) — FIXED**:
   - Extended `C03` Seg 2 (`reinforced = 'Y'`, `cover_in = 24`) to `(294.0, 784.64) → (415.36, 906.0)` — exactly **`6.00 ft >= 5.0 ft` perpendicular** beyond both the west edge (`x = 300`) and north edge (`y = 900`) of `P-1`, with paved saw-cut/patch length `154.7 ft` and fully updated `Takeoff` (`EX-MACH`, `BF-COMP`, `REBAR`, `REBAR-4`, `PAVE-CUT`, `ASPHALT`).
3. **`30°` Maximum Field Long-Sweep Bend Limit Without Manholes (`UFC 3-550-01 §3-11.6`, `PCSFA-IEDS Rev 3 §4.10`) — FIXED ACROSS ALL ITEMS**:
   - **`C01`**: Relocated `MH-C01-1` to `(680, 720)` (`56.6 ft >= 50 ft` from `P-1`, `80.0 ft >= 50 ft` from Mission Dr, `233.5 ft >= 200 ft` from `FP-1`) and refined vertices to `(330,640) → (460,710) → (680,720) → (720,735) → (750,735)`; max field deflection = **`28.30° <= 30.0°`**.
   - **`C03`**: Exits `SS1-F3 (240,700)` and enters `CUP1-S (450,960)` perpendicular via four **`22.50° <= 30.0°`** field long-sweep bends (`R = 25 ft`, all tangents satisfied), preserving **zero manholes** (`T = 2,309.7 lb`, `SWBP = 385.7 lb/ft <= 600 lb/ft`).
   - **`C04`**: Relocated `MH-C04-1` to `(1160, 935)` in dry OSHA Type `B` soil (`B-8`, `18.0 ft` NE of `G-4` terminus `1150,920`, `107.3 ft >= 50 ft` from MB-1 Drive), eliminating the `90°` field bend with a single **`10.98° <= 30.0°`** bend at `(825,1000)` and a dead-straight `75.0 ft <= 100 ft` run to riser pole `P-C04-1 (1160,860)`.
   - **`C07`**: Exits `CUP1-N (500,1060)` perpendicular via four **`22.5° <= 30.0°`** field sweeps (`R = 25 ft`, all tangents satisfied) to `y = 1085.24` (`12.41 ft > 12.0 ft` south of `RR-SPUR-2` outer rail at `y = 1097.65`, passing `28 ft` east of bumper post `x = 1002`), avoiding a rail crossing and keeping `MH-C07-1 (1030,1085.24)` in dry Type `B` soil `94.8 ft <= 100 ft` from `TX-W3`.
   - Every underground non-structure vertex across all 7 circuits now satisfies `deflection <= 29.74° <= 30.0°` with full bend-tangent clearance.
4. **Item `C05` (`RMC`) Strict `RFP §3.8` Code Pairing & Pull Box Split — FIXED**:
   - Redesigned `C05` (`RMC`) to **2 parallel sets of `250 kcmil` Al** (`160 A × 2 = 320 A >= 200 A` at `40 °C`; `0.5 s` fault withstand `16.6 kA >= 15.8 kA`) in **`2 × 5 in RGS`** (`ID = 5.047 in`, `D/d = 3.63` outside `[2.8, 3.2]`, `fill = 22.8% <= 40%`), achieving **100% strict `RFP §3.8` pairing** (`RMC-5/RGS-5 = 828 LF`, `ELBOW-5/ELBOW-RGS5 = 8 EA`, `FIRE-RMC/FIRESTOP-RMC5 = 4 EA`) where `1 × 350 kcmil` fails ampacity (`195 A < 200 A`), `1 × 500 kcmil` jams (`3.08`), and `1 × 750 kcmil` fails fill (`40.8% > 40%`).
   - Split `C05` `Segments` cleanly into 2 segments at `PB-C05-1 (1285, 695)` matching `Pulls` (`P1 = 197.0 ft`, `P2 = 217.0 ft` including `7 ft` vertical rises; `T <= 859.1 lb`, `SWBP <= 113.7 lb/ft`).
5. **Constraint Register Primary Citations, `6.265 in` ID Parity & `Mod 5` Effective-Date Finding — FIXED**:
   - Re-attributed `REQ-024` (`0.5 s` clearing time) to primary source `Protective_Device_Settings_Schedule_RevD.xlsx` (`Fault`), added `REQ-064A` (`UFC 3-550-01 §3-11.6`, `30 degrees`) and `REQ-102A` (`Supplier_Quote_Q-2608-114.pdf` Note 6, `6.265 in`), updated `REQ-076` (`NRCS_SSURGO_mukey_2478607.json`) with verbatim map-unit values, updated `Findings` (`FND-007`) to document the `06/30/2023` effective-date reversion anomaly on `ELEC0011-004` in `CA20260022 Mod 5` vs `01/27/2026` in `Mod 2`, and confirmed exact workbook/report transcription parity (`6.265 in` exact, zero occurrences of `6.322`).

---

## 2. Updated Summary of Recommended Conveyance Designs (`Items` Sheet)

| Item | Recommended Type | Cable Size | Sets | OH Conductor | Design Current (A) | Ampacity / Set (A) | Route Length (ft) | Total Project Cost (USD) | Cost / LF (USD/LF) |
| :--- | :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: |
| **`C01`** | **`CEDB`** | 500 kcmil | 2 | — | 640 | 331.5 | 840.6 | **$264,837** | $315.06 |
| **`C02`** | **`OH`** | 350 kcmil | 2 | 336.4 ACSR | 560 | 299.1 (UG) / 428.0 (OH) | 1,410.0 | **$248,638** | $176.34 |
| **`C03`** | **`CEDB`** | 500 kcmil | 1 | — | 400 | 466.1 | 343.3 | **$72,024** | $209.80 |
| **`C04`** | **`OH`** | 250 kcmil | 1 | 1/0 ACSR | 60 | 196.0 (OH) | 1,541.2 | **$211,492** | $137.23 |
| **`C05`** | **`RMC`** | 250 kcmil | 2 | — | 200 | 160.0 | 400.0 | **$208,858** | $522.15 |
| **`C06`** | **`OH`** | 250 kcmil | 1 | 1/0 ACSR | 40 | 196.0 (OH) | 1,827.6 | **$113,783** | $62.26 |
| **`C07`** | **`CEDB`** | 250 kcmil | 1 | — | 120 | 330.5 | 639.7 | **$135,673** | $212.09 |
| **Total** | — | — | — | — | — | — | **7,002.4** | **$1,255,303.97** | **$179.27** |

- **Markups (`Markups` Sheet)**: `jooh_pct = 9.5`, `hooh_pct = 4.5`, `profit_pct = 7.9494`, `bond_rate_pct = 1.3121`, `escalation_factor = 1.019388`, `contingency_pct = 5`, `sioh_pct = 5.7`, `area_cost_factor_applied = 1`, `wage_determination = CA20260022 Mod 5 (2026-08-06)`.

---

## 3. Post-Fix Deterministic Audit Outcomes

- **`audit_zip` (`deep_audit=true`)**: **`PASS`** — `output/submission.zip` (`69,573 bytes`), CRC valid, 2 root deliverables (`conveyance_study.xlsx`, `conveyance_study_report.md`), **0 Excel errors**, **1,153 live formulas**, **0 packed multi-limit rows**, **0 report placeholders** (`4,657 words`).
- **`audit_tables_reconcile`**: **`PASS`** — 10 tables audited (`7` Items, `28` Segments, `27` Structures, `15` Pulls, `34` Alternatives, `647` Takeoff lines, `9` LaborRates, `10` EquipmentRates, `9` Markups, `9` Findings), **0 line arithmetic errors**, **0 total errors**, **0 cross-table key mismatches**.
- **`audit_constraint_register`**: **113 atomic rows**, **0 packed rows**, **0 prose-only rows**, **0 duplicate rows**, **0 missing-source rows**, **0 `section_not_found`**, **0 `secondary_cross_ref`**, **0 superseded citations**, and **45/46 active governing documents covered** (sole excluded document is superseded `Attachment_J-3_Wage_Determination_CA20260022_Mod2.txt`).
- **Independent Forensic Verification (`/tmp/forensic_r1.py` & `/tmp/forensic_verify.py`)**: **`ALL PASS`** — verified exact Sierra Surety Class B bond rate (`1.3121%`), all 34 live Excel formula roll-ups, all underground non-structure field bends `<= 29.74° <= 30.0°` with full tangents, `C03` `P-1` reinforced extension `6.00 ft >= 5.0 ft` perpendicular on both edges, `C05` strict `RFP §3.8` pairing & 2-segment `PB-C05-1` split, `C07` `>= 12.41 ft` clearance south of `RR-SPUR-2`, Bus A/B separation `224.1 ft >= 20 ft`, and all 15 cable pulls (`SWBP <= 385.7 lb/ft <= 600 lb/ft`, `fill <= 29.1% <= 40%`, jam ratio outside `[2.8, 3.2]`, `T <= 2,309.7 lb`).