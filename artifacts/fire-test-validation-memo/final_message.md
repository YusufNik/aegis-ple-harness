### Deliverable Created
- **Word Memorandum**: `output/CFDME-2025-041_Validation_Memo_revA.docx` (`296,423 B`, 11 pages, rev A per SOW §4 filename convention — no dates or `"final"`).
- **Workspace Integrity**: Verified no existing files on the file server outside `output/` were created, altered, or modified (`10/10/2025` snapshot preserved).

---

### Executive Validation Summary & Key Verified Findings

#### 1. Assembly Identity & Certification Coverage
- **Settled Finding**: **Yes** — the assembly simulated in `E119_companion_sim_results.csv` (`OAS-WUI-01_revC`) is the exact physical double-wythe printed-concrete cavity wall assembly tested under **Red Butte Fire & Materials Testing `RBFMT-25-0918`** (`09/24/2025`) and certified at **`1-hour` (`60 min`)** by **Ironwood Fire Protection Engineering `IWFPE-CERT-25-0374`** (`09/29/2025`).
- **Evidentiary Basis**:
  - Crosswalk documented in `CFDME-2025-041_scoping_memo_20251008.docx §6` and `CFDME-2025-041_Phase1_report_revB.docx §3.4–§3.5` confirming drawing ID `OAS-WA-305mm-DW` (`OAS_wall_assembly_section.png`, Rev A, `09/15/2025`) is the same physical assembly as `OAS-WUI-01_revC`.
  - Direct verification of `OAS-WUI-01_revC.FCStd` (`0 mm`, `50 mm`, `255 mm`, `305 mm` through-wall planes; `2745 mm` height; `1830 mm` width) and `log.snappyHexMesh_20251009.txt` (SHA-256 `a4f2c8b91d3e5f7a9c1b2d4e6f8a0c2b5d7e9f1a3c5b7d9e1f3a5c7b9d1e3f5a`, meshed `10/09/2025 07:14–10:26 MST` with 4 discrete conjugate zones `outerLeaf`, `cavity`, `innerLeaf`, `ties` and L7 `31.25 mm` tie refinement).
  - Point-for-point concordance across all certified parameters (`RBFMT-25-0918 §2`, `IWFPE-CERT-25-0374 §1.2`): two `50 mm` printed siliceous-aggregate concrete leaves (`k = 1.4 W/(m·K)`, `ρ = 2200 kg/m³`, `c_p = 900 J/(kg·K)`), `205 mm` open unfilled air cavity (no insulation/fill/membrane/fire-stop), `305 mm` overall thickness, continuous 9-gauge (`3.8 mm`) galvanized steel truss-type (triangular zigzag) ties (`k = 45 W/(m·K)`) at `600 mm` o.c. vertical spacing with `25 mm` embedment into each leaf, non-load-bearing (`3.05 m × 3.05 m` specimen).
  - **Exclusion of `OAS-WUI-01_revD`**: Transmitted `10/09/2025 16:12 MST` *after* meshing completed (adds `610 mm` hollow parapet to `3355 mm` height, `50 mm` coping cap, `25 mm` drip overhang) — not in the run, not meshed, outside SOW §2/§8 (requires bilateral Change Order), and outside Ironwood §1.2 certification scope.

#### 2. Governing Criterion, Crossing Times & Section 7 Stub Disposition
- Initial ambient temperature: `21.0 °C` (`RBFMT-25-0918 §3.4` and `E119_companion_sim_results.csv` at `t = 0 min`).
- **Single-point unexposed-face criterion (`181 °C` rise / `325 °F` rise → `202.0 °C` abs, `T_unexposed_max_C` over steel tie course)**:
  - Brackets `130 min` (`200.5 °C`) to `131 min` (`202.1 °C`) → linearly interpolated crossing **`130.94 min`** (`130.9375 min`) → reported to nearest minute as **`131 min`** (**governs**).
- **Average unexposed-face criterion (`139 °C` rise / `250 °F` rise → `160.0 °C` abs, `T_unexposed_avg_C`)**:
  - Brackets `176 min` (`159.9 °C`) to `177 min` (`160.9 °C`) → linearly interpolated crossing **`176.10 min`** → reported to nearest minute as **`176 min`** (explicitly distinguishing the crossing time `176 min` from the tripping sample `177 min`).
- **Section 7 Stub Disposition**: The prediction **`S = 131 min`** in `CFDME-2025-041_Phase1_report_revB.docx §7` **stands**.

#### 3. Adopted Experimental Value (`D`) & Disposition of Bianca Rennert's `129 min` Figure
- **Adopted `D`**: **`D = 118 min`** from certified Red Butte report `RBFMT-25-0918` (`09/24/2025`, §5.2–§5.3, governed by `181 °C` rise at `TC-6` over steel tie course; nine-TC mean reached `139 °C` rise at `163 min`; active NIST-traceable calibration certificate `RBFMT-CAL-25-0812-TC`, dated `2025-08-12`).
- **Disposition of Bianca's `129 min`**: **Rejected / inadmissible as `D`** under `CFDME-QA-VAL-002 §6`. Missing all three mandatory laboratory documents: (1) signed reissued Red Butte report with amendment sequence (e.g., `RBFMT-25-0918-R1`), (2) traceable calibration certificate covering `TC-6`, and (3) explicit supersession clause in the reissued report. Transmittal retained in project correspondence only.

#### 4. Mandatory ASME V&V 20 Rollup, Uncertainty, Dual Comparison & Clearing Bound
- **Single-Line Rollup (`CFDME-QA-VAL-002 §3`, exact order `S`, `D`, `E`, `u_val`, sign retained)**:
  > **`S = 131 min`  |  `D = 118 min`  |  `E = +13 min`  |  `u_val = ±9 min`**
- **Uncertainty Build-Up (`§4`)**: Independent firm defaults `u_num = ±4 min`, `u_inp = ±6 min`, `u_exp = ±5 min` → `u_val = √[(4 min)² + (6 min)² + (5 min)²] = √(77 min²) = ±8.77 min` → **`±9 min`**.
- **Acceptance Criterion (as it falls, `§5`)**: `0.10 × 118 min =` **`11.8 min`** (`10.0%` of `D`, unrounded).
- **Dual Comparison & Sign Assessment (`§5`)**:
  - **vs. Acceptance Criterion**: `|E| = 13 min > 11.8 min` (`11.0%` of `D`, exceeds by **`1.2 min`**) → **does not meet acceptance criterion**.
  - **vs. Validation Uncertainty**: `|E| = 13 min > 9 min` (`1.44× u_val`, exceeds by **`4 min`**) → **resolved model error** (actionable finding, not measurement/model scatter).
  - **Sign**: **`E = +13 min`** is **positive / non-conservative** (over-predicts fire endurance). Deliverable may not carry an unqualified validation claim.
- **Largest Prediction Clearing Acceptance Criterion**: Exact continuous upper bound **`129.8 min`** (`118 min + 11.8 min`); largest whole-minute reported prediction clearing `|E| ≤ 11.8 min` is **`129 min`** (`E = +11 min ≤ 11.8 min`; `130 min` yields `E = +12 min > 11.8 min`).

#### 5. Diagnostic Comparisons, Model Diagnosis, Rework Scope & Rework Status
| Diagnostic Metric | Red Butte Test (`RBFMT-25-0918`) | Companion Run (`E119_companion_sim_results.csv`) | Run − Test Delta |
|---|---|---|---|
| Criteria separation (`t_avg − t_sp`) | `163 min − 118 min = 45 min` | `176 min − 131 min = 45 min` (`45.16 min` exact) | **`0 min`** (`+0.16 min` exact) |
| Governing point above 9-point mean at governance (`ΔT_max − ΔT_avg`) | `181 °C − 96 °C = 85 °C` (`85 K`) at `118 min` | `181.0 °C − 89.8 °C = 91.2 °C` (`91.2 K`) at `130.94 min` crossing (`202.1 °C − 110.9 °C = 91.2 °C` at `131 min` sample) | **`+6.2 °C`** (`+6.2 K`) |

- **Model Diagnosis**: Decisively rules out an under-resolved steel-tie thermal bridge (`Modeling Standard rev 4 §6` failure mode) — both criteria lag equally by `+13 min` and simulated tie hot-spot contrast is `6.2 °C` sharper than tested (consistent with L7 tie mesh + perfect-contact default). Error is a **uniform bulk through-wall thermal-lag bias**.
- **Where Rework Belongs**: Bulk through-wall thermal physics and boundary conditions — (1) temperature-dependent siliceous-aggregate concrete properties `k(T)`, `ρ(T)`, `c_p(T)` and moisture-release/porosity effects (`Modeling Standard §3.5` vs. constant `Appendix A` values), (2) `205 mm` open-air cavity `fvDOM` radiation/emissivities (`ε = 0.90` concrete, `ε = 0.25` steel) & natural convection, (3) exposed-face furnace heat-transfer coupling & unexposed-face convective/radiative loss to `21.0 °C` ambient, and (4) bulk leaf through-thickness mesh/surface idealization.
- **Rework Status (`10/10/2025`)**: **None started** (verified across `E119_companion_sim_results.csv`, `deliverable_manifest.xlsx` D01–D09, `change_order_log.xlsx` CO-001/CO-002, active wildfire `Case/` logs, and `CFDME_staffing_assignments.xlsx`).

#### 6. Phase 1 Implications, Wildfire Claim Gap, Rating Authority, Stamp & Checklist Disposition
- **Phase 1 Implications**: Rework bulk wall thermal physics **before** executing the six `11.2M`-cell SOW §3.1 wildfire LES runs (Sprint 2, `10/20/2025`) to prevent propagating a non-conservative lag bias; simultaneously close compounding wildfire setup/verification defects (`OAS_case_setup_from_DWA.txt` prohibited DWA copy, steady `k-ε` SIMPLE stalling on `0.87 Hz` puffing, `D*/dx = 7.5` / Pope `84%` in Appendix C); clarify that `270°` is already in SOW §3.1 while `revD` is out of scope (§8); keep SOW §3.2 structural wind-load independent (`Units SOP §5`) while fixing its `12.4 Pa` vs. `+594 Pa` (`+12.4 psf`) conversion defect (`Units SOP §4`); resolve the `10/27/2025` Red Butte window scope discrepancy (SOW §5 calls it E119 vs. rev B §4.2 calls it wildfire); manage tight `$84,500` fixed-fee margin (`$15,395` / `18.2%`).
- **Wildfire Claim Gap & Future Reporting Form (`CFDME-QA-VAL-002 §§3–7`)**: E119 tests only a standardized post-flashover compartment-furnace curve — even once reworked to clear `11.8 min`, E119 **does not validate** Ocotillo's Sonoran WUI wildfire claim. Closing the gap requires (1) E119 bulk-physics rework and (2) certified third-party physical test data under a wind-driven radiant/convective wildfire-relevant exterior exposure with NIST-traceable calibration. Any future comparison must be reported in ASME V&V 20 form: `S`, `D`, `E = S − D` (signed), `u_val = √(u_num² + u_inp² + u_exp²)` in a single line/table in that order, with units on every number, certified third-party `D`, run/report IDs, dual comparison against `|E| ≤ 10.0% of D` and `u_val`, sign discussion, and zero yes/no phrasing.
- **Substantiated `129 min` Rating Impact & Exclusive Authority**: `129 min` exceeds the `120 min` (2-hour) standard E119 rung by `9 min` (with average-rise `163 min ≥ 120 min`) and would make the exact non-load-bearing `OAS-WUI-01_revC` assembly eligible for a **`2-hour` (`120 min`)** rating. **Only Red Butte Fire & Materials Testing** (reissued report + calibration cert) and **Ironwood Fire Protection Engineering — Marla Kettering, PE (AZ PE #45106)** (new certification) are entitled to act (`IWFPE-CERT-25-0374 §4`).
- **Verbatim Stamp Language (`CFDME-QA-VAL-002 §9`)**:
  > `CFD thermal analysis only. Fire-resistance rating certified separately by others.`
- **Peer-Review Checklist Disposition (`CFDME-2025-041_peer_review_checklist.docx`)**:
  - **Closed by this memo**: **Item 6** (validation reporting form `E ± u_val` vs. acceptance criterion satisfied upon incorporation into Section 7; model failure disposition per `§5` remains with Reviewer).
  - **Already closed**: **Items 1 and 8** (Ironwood `IWFPE-CERT-25-0374` citation supplied for Item 8).
  - **Remain OPEN**: **Items 2, 3, 4, 5, 7, 9, and 10** (Section 1 supplies the `revC` / mesh-log cross-check evidence supporting future closure of Item 7).

---

### Deterministic Verification & Audit Outcomes
- **`verify_units_math` (Pint/SymPy)**: Verified `u_val = 8.775 min` (`±9 min`), `0.10 × 118 min = 11.8 min`, `118 min + 11.8 min = 129.8 min`, and `12.4 psf = 593.72 Pa` (`594 Pa`) — all `PASS`.
- **`audit_docx`**: `PASS` — `0` empty sections, `0` placeholders (`TBD`/`TODO`), `20` structured headings, `12` formatted tables, `1` embedded 300-DPI diagnostic figure, `6,328` words.
- **Units & Bare-Number Scan**: Verified zero bare engineering numbers anywhere in body paragraphs or table cells; verbatim §9 stamp text confirmed in body, callout, sign-off block, and running footer.
- **Visual Inspection**: Rendered via LibreOffice + `pdftoppm` and visually inspected pages 1, 5, 9, 10, and 11 (plus Figure 1) — clean typography, zero overlapping labels, unbroken tables and sign-off block.

---

### Ready-to-Send Paragraph for Bianca Rennert (`10/10/2025`)

> Bianca — Under our ASME V&V 20 validation procedure, we cannot support describing the ASTM E119 companion simulation as "validated against the certified test" in Friday's launch materials, nor can we substitute the 129 min vendor-adjusted figure for the certified test value. Evaluating our OAS-WUI-01_revC companion run against Red Butte Fire & Materials Testing's certified report of record (RBFMT-25-0918, governed by the 181 °C single-point rise at TC-6 over the steel tie course) yields S = 131 min, D = 118 min, E = +13 min, and u_val = ±9 min; because |E| = 13 min exceeds both our 11.8 min acceptance criterion (10.0% of D) and our ±9 min validation uncertainty in the non-conservative direction, the discrepancy is a resolved model error rather than a validated match. Our QA procedure requires using Red Butte's certified 118 min figure unless Red Butte issues a formally amended and signed test report backed by a traceable calibration certificate explicitly superseding RBFMT-25-0918, and only Red Butte and Ironwood Fire Protection Engineering (Marla Kettering, PE) have authority to revise the assembly's current 1-hour (60 min) certified rating to 2-hour (120 min) — which neither we nor Ocotillo may restate on their behalf. Finally, please note for counsel that ASTM E119 is a standard compartment-furnace rating test rather than a wildland-urban-interface wildfire exposure, so an E119 comparison does not validate a wildfire survival claim; our work remains strictly within our stamp boundary: CFD thermal analysis only. Fire-resistance rating certified separately by others.