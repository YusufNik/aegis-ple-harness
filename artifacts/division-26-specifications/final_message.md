### Final Submittal Summary — Building 4410 Division 26 Project Specifications

**Deliverable Package:** `/filesystem/final_batch4__electrical_task8_electrical_specs__blind/output/submission.zip` (141,386 bytes; 7 files; CRC-verified)

---

### 1. Delivered Files inside `output/submission.zip`

1. **`specs/` — Six Tailored UFGS Division 26 Project Specification Sections** (per SOW 3.9; Task Order 0003 sections `26 05 48`, `26 08 00`, `26 41 00`, `26 56 00` remain valid cross-references and are excluded from this delivery):
   - `specs/26 05 73 POWER SYSTEM STUDIES.docx` (93 paragraphs, 2,603 words)
   - `specs/26 20 00 INTERIOR DISTRIBUTION SYSTEM.docx` (547 paragraphs, 10,903 words)
   - `specs/26 24 13 SWITCHBOARDS.docx` (297 paragraphs, 4,723 words)
   - `specs/26 32 15 ENGINE-GENERATOR SET STATIONARY 15-2500 KW, WITH AUXILIARIES.docx` (780 paragraphs, 14,248 words)
   - `specs/26 36 23 AUTOMATIC TRANSFER SWITCHES AND BY-PASS ISOLATION SWITCH.docx` (222 paragraphs, 4,275 words)
   - `specs/26 51 00 INTERIOR LIGHTING.docx` (271 paragraphs, 4,782 words)
   - All six sections are edited directly from the August 2026 UFGS `.SEC` master specifications (retaining master text), filtered to Army DBB options only, English (inch-pound) units only, zero `<NTE>` specifier notes, zero unresolved `[...]` brackets or blanks, zero prohibited uses of `shall`, exact SOW Table 2 reviewer codes (`G, AE` / `G, DO` / `G, RO`), valid project-manual-only cross-references (SOW Appendix A + SOW 3.9), reconciled `1.1 REFERENCES`, and exact literal plain-paragraph numbering (`SECTION nn nn nn`, `PART 1   GENERAL` / `PART 2   PRODUCTS` / `PART 3   EXECUTION`, `1.1 REFERENCES`, `1.2.1 Title`, `a.`, `(1)`, `(a)`, `1.`, `-- End of Section --`).

2. **`design_basis.xlsx`** — Electrical Design Basis Workbook containing all 7 required sheets (`Sections`, `Feeders`, `ShortCircuit`, `Photometric`, `StepLoad`, `Register`, `Findings`) plus an auxiliary `LightingSummary` sheet.

---

### 2. Verified Engineering Calculation Results (`design_basis.xlsx`)

#### A. Feeders (`Feeders` sheet — 17 runs, FDB-01 Rev 1, CDS-7, RDS-1, `BLDG4410-E_RevC.ifc`)
- **Service Entrance `MSB`** (`251.5 ft`, 6 modelled 4 in PVC Sch 40 ducts, 1250 A load): **5 sets × 250 kcmil Cu** (`#4/0` EGC), allowable ampacity **1,275 A**, VD **1.58%** (≤ 3.0%), fill **14.99%** (≤ 40%) — eliminates massive over-specification of 35% selection `6×600 kcmil` (2,520 A) and keeps MSB fault current below 18 kA.
- **Emergency Feeder `LE1`** (`10.0 ft`, 208 V, 125 A): **1 set × #1 AWG Cu** (`#1` EGC) in **1.5 in EMT** (corrected from erroneous modelled 1.25 in EMT where fill = 51.27% > 40% and E-601 Rev C erroneous `4-#6 CU` at 65 A); ampacity **130 A**, VD **0.17%** (≤ 2.0%), fill **37.67%** (≤ 40%).
- **Emergency Generator Feeder `GEN-ATSL`** (`219.0 ft`, 480 V, 60 A): upsized from `#6` (VD 2.22% > 2.0%) to **1 set × #4 AWG Cu** (`#4` EGC) in **1.25 in PVC Sch 40**; ampacity **85 A**, VD **1.45%** (≤ 2.0%), fill **26.67%** (≤ 40%).
- All 17 feeders satisfy `sets ≤ modelled_conduits`, `ampacity ≥ design_load`, `VD% ≤ 2.0%` (emergency) / `≤ 3.0%` (normal), `fill% ≤ 40%`, and cumulative feeder VD `≤ 2.81%` (normal) and `≤ 1.81%` (emergency from GEN-1).

#### B. Short-Circuit Ratings (`ShortCircuit` sheet — 11 buses, SCB-01 Rev 1 method + UP-4410 Rev 2 + DD-03)
- Utility source: 250 MVA @ 12.47 kV (`X/R = 12`), 1000 kVA service transformer (`Z = 5.75%`, `X/R = 6.5`), motor contributions `0.728 kA` (`HM1`), `0.310 kA` (`HE1`), `1.038 kA` (`MSB`):
  - **18 kA specified:** `MSB` (`17.07 kA`), `H1A` (`15.18 kA`), `ATS-E` (`15.16 kA`), `HE1` (`14.24 kA`)
  - **14 kA specified:** `HM1` (`11.29 kA`), `ATS-L` (`10.88 kA`), `H2A` (`10.38 kA`)
  - **10 kA specified (UFC 3-520-01 3-2 minimum):** `LP1A` (`5.84 kA`), `LP2A` (`4.05 kA`), `LE1` (`2.86 kA`), `LC1` (`2.79 kA`)
- Series-rated combinations prohibited; exact next standard rating specified (no over-specification to 65 kA per Comment 101 and FAR 11.002).

#### C. Photometric & Lighting Power Density (`Photometric` sheet — 36 interior spaces, PCB-01 Rev 1, LM-63 zonal flux, LLF = 0.81)
- Modelled BIM baseline failed IES-26 11.7 whole-building LPD (`11,290 W / 38,400 ft² = 0.2940 W/ft² > 0.285 W/ft²`) and failed illuminance in Room 102 (`22.60 fc < 27.0 fc`) and Room 116 (`21.08 fc < 27.0 fc`), while grossly over-lighting Rooms 140 (`60.24 fc`), 198 (`28.17 fc`), and 280 (`28.17 fc`).
- Re-laid out defective/over-lit spaces on symmetric `empty=0` uniform grids per PCB-01 §8 (`102: 18→24`, `116: 4→5`, `140: 30→16`, `198: 16→6`, `280: 16→6`, `160/260: 10→8`, `120: 14→12`, `110/210: 24→21`):
  - **All 36 spaces pass** `avg_maintained_fc ≥ 0.9 × target` and `uniformity ≤ 1.1 × limit` with clean margin.
  - **Final Whole-Building LPD:** **`0.2615 W/ft²`** (`10,042 W / 38,400 ft² ≤ 0.285 W/ft²`).

#### D. Generator Step-Load Sequence (`StepLoad` sheet — 10 transfer loads, GSB-01 Rev 1, GEN-1, IES-26 10.6–10.7)
- Total running transfer load: `144.0 kVA` / `115.2 kW` @ 0.8 PF (`≤ 150 kW` standby rating). Single-step transfer of all 6 ATS-E loads produces `16.94%` dip (`> 15.0%` limit).
- Minimum physically buildable **3-step sequence** honoring IES-26 10.6 (ATS-L ≤ 10 s; ATS-E +30 s later):
  1. **Step 1 (ATS-L, Art. 700, ≤10 s):** `EGRESS-LTG, FIRE-ALARM, COMM-MNS, ELEV-CTRL` — `40.0 kVA` start, **`2.50%` dip**, **`0.80 s` recovery**
  2. **Step 2 (ATS-E Group 1, +30 s):** `AHU-1, CHWP-1, RECEPT-HE1` — `159.8 kVA` start, **`9.07%` dip**, **`1.33 s` recovery**
  3. **Step 3 (ATS-E Group 2, delayed motor restart):** `AHU-2, CHWP-2, EF-1-4` — `167.0 kVA` start, **`9.14%` dip**, **`1.33 s` recovery**
- All steps strictly satisfy `dip ≤ 15.0%`, `recovery ≤ 3.0 s`, and `frequency deviation ≤ 5.0%`.

---

### 3. Major Defects Found & Resolved (`Findings` sheet — 13 findings `FND-01`..`FND-13`)

- **`FND-01` (OPR Rev B §5.3 vs FAR 11.002 & DOE CCMS CSV):** Market research on 4,128 DOE-certified low-voltage dry-type transformers shows only **one manufacturer (`Powersmiths`)** meets `10 CFR 431.196(a)(3)` (effective April 23, 2029) at 45, 75, and 112.5 kVA. Because equipment delivers in June 2028 (SOW 1.4) with no FAR Part 6 J&A, specifying 2029 efficiencies violates higher-precedence `48 CFR 11.002(a)(1)(i)` and `UFS 1-300-02 2-4.8` (SOW 1.5). Corrected Section `26 20 00` to `10 CFR 431.196(a)(2)` (`98.40%`, `98.60%`, `98.74%`), restoring competition across 6–9 brands.
- **`FND-02` & `FND-03` (`BLDG4410-E_RevC.ifc` & `E-601 Rev C` — Feeder `LE1`):** Modelled `1.25 in EMT` fails 40% fill (51.27% with `#1 AWG`) and `E-601 Rev C` schedules unsafe `4-#6 CU` (65 A) for 125 A load. Corrected to `1 set 5-#1 AWG Cu` in `1.5 in EMT`.
- **`FND-04` (`E-601 Rev C`):** Oversized 35% feeder selections (including `MSB 6×600 kcmil` forcing 22 kA switchboard) and omitted primary transformer feeders corrected in `Feeders` sheet.
- **`FND-05` & `FND-06` (`BLDG4410-E_RevC.ifc`):** Under-lit Rooms 102 and 116 and over-lit Rooms 140, 198, 280 pushing whole-building LPD to `0.2940 W/ft² > 0.285 W/ft²` re-laid out to `0.2615 W/ft²`.
- **`FND-07`–`FND-13`:** Resolved SOW Table 1 vs `M-601` VFD conflict on `AHU-1/AHU-2`; `E-601` vs `M-601` motor list/FLA discrepancies; `E-701` 18%–59% phase imbalance (>5% limit of UFC 3-520-01 3-2.12), 1-pole motor breakers, and missing transformer source tags; `FDB-01 §4` out-of-scope reference to Section `33 71 02`; superseded `SCB-01 Table 2`; single-step `ATS-E` 16.94% voltage dip violation; and `G-001` optional standby description mismatch.

---

### 4. Deterministic Pre-Exit Audit Outcomes

- **`audit_zip`** on `output/submission.zip`: **`PASS`** (`issues: []`, `crc_ok: true`, all 7 required members present; all 6 `.docx` sections **`PASS`** with `0` placeholders / `0` empty sections; `design_basis.xlsx` **`PASS`** with `0` Excel errors, `0` uncached formulas, `0` packed multi-limit register rows).
- **`audit_xlsx`** on `design_basis.xlsx`: **`PASS`** (8 sheets, `0` formula errors, `0` uncached formulas, `0` packed multi-limit rows).
- **`audit_tables_reconcile`** on `output/submission.zip`: **`PASS`** (`issues: []`, `0` arithmetic errors, `0` key-set mismatches).
- **`audit_constraint_register`** on `design_basis.xlsx[Register]`: **164 atomic rows**, `0` duplicates, `0` packed multi-limit rows, `0` prose-only rows, `0` superseded citations, `0` `section_not_found`, `0` `secondary_cross_ref`, `0` uncovered IFC Psets, covering 100% of active governing workspace documents while properly excluding superseded/other-agency/non-governing distractors (`OPR Rev A`, `E-601 Rev B`, `UP-4410 Rev 1`, `VA_*`, `10 CFR 434`, `10 CFR 435`, `UFGS 33 71 02`, `TM 5-811-6`, `UFC 3-550-01`).
- **Custom UFGS Tailoring Audit** across all 6 `.docx` sections: **`all_ok = True`** (0 brackets/blanks, 0 `<NTE>` notes, 0 `shall`, 0 invalid cross-references, 0 section title mismatches, 0 metric leaks, 0 Navy/AF leaks, 98/98 technical requirement checks passed).