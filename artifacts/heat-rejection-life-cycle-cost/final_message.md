All three Round 1 Peer Review findings have been resolved, all eight deliverables have been regenerated and cross-verified inside **`/filesystem/final_batch4__mechanical_task3_ct_heat_lcc__blind/output/submission.zip`** (`103,104` bytes), and `work/verify_zip.py` passed 100% of DXF, XLSX, register, and design-basis checks.

---

### 1. Peer Review Findings Resolved

1. **ANNEX Reclaimed Water Allocation Margin & Exact EnergyPlus Psychrometric Alignment (`work/sim_engine.py`, `CT_SCHEDULE_ANNEX.dxf`, `CT_CALC_*.xlsx`, `design_basis.md`):**
   - Audited all psychrometric helpers line-by-line against `vendor_data/EnergyPlus_src_Psychrometrics.hh/.cc` and `CondenserLoopTowers.cc`; updated `psy_w_fn_tdb_rh_pb` (`work/sim_engine.py`) to match `Psychrometrics.hh` verbatim (`0.62198` and `max(pb - pdew, 1000.0)`). Confirmed `DC-02 §5.5` (`500 * GPM * Range`) and `DC-02 §7` (water density polynomial) match verbatim.
   - Adjusted ANNEX's wet-bulb-following reset offset from `+11.4 °F` to **`+11.55 °F`** (`CWSMIN = 79.5 °F`, `CWSOFFSET = 11.55 °F`, formatted losslessly on `CT_SCHEDULE_ANNEX.dxf`). This lowers ANNEX `AnnualMakeup_kgal` to **`12,573.0 kgal/yr`** (`27.0 kgal/yr` / `0.214%` below the amended `12,600 kgal/yr` hard cap in `PW-LTR-019 §1`, and also strictly below `12,600 kgal/yr` at `12,598.6 kgal/yr` under the alternative ASHRAE-2017 `1.006*(Tdb-Twb)` formulation) while preserving **`NetSavings_USD = $260,664.46`**, which is **`99.09%`** of the exact continuous global optimum (`$263,052.95`, strictly inside the 1.0% hard net-savings requirement).
   - Regenerated all three plant workbooks (`CT_CALC_CUP.xlsx`, `CT_CALC_ANNEX.xlsx`, `CT_CALC_LAB.xlsx`) and `design_basis.md` with updated achieved values, LCC totals, and relative margins.

2. **`constraint_register.csv` Clause Corrections & Completeness (`143` atomic rows, `0` superseded/cancelled citations):**
   - Corrected `EC-01 Rev 0` clause citations to match `specs/EC-01_Life_Cycle_Cost_Analysis_Criteria.docx` verbatim across all clauses `1` through `8` (`1`: governing net-savings rule; `2`: base date `2025-10-01` & constant-dollar basis; `3`: 1-year construction schedule to `2026-10-01` occupancy & investment timing; `4`: 2025 NIST Annual Supplement DOE FEMP real discount rate & AZ commercial electricity UPV*; `5`: Basic Design baseline; `6`: `SATURATED-EXIT` water pricing, UT-01 GS-L rates, non-fuel O&M; `7`: 26-year study period, cell-only replacement, straight-line salvage; `8`: `LifeCycleCost` reporting).
   - Added missing atomic rows for **`DC-02 Rev 3` clause `5.2`** (annual population exceedance percentiles: `1.0% WB + 5 °F = 80.0 °F` design and `0.4% WB + 5 °F = 81.0 °F` N−1 redundancy), **`10 CFR Part 436`** clauses `436.14(a)`, `436.14(b)`, `436.14(d)(2)(i)`, `436.14(f)`, `436.14(g)`, `436.16(c)`, `436.17(b)`, `436.17(d)`, `436.18(e)`, `436.19`, and `436.20`, and **`PW-LTR-014` clause `4`** (separate makeup and blowdown metering per plant with monthly Authority reporting).
   - Split multi-parameter vendor rows (`VD-01` and `VD-05`) into atomic single-requirement rows (`CR-110a`–`CR-110e`, `CR-119a`–`CR-119d`), with programmatic verification guaranteeing zero citations to superseded/cancelled documents.

3. **CUP Roof Clearance Alignment (`CT_SCHEDULE_CUP.dxf` vs `design_basis.md`):**
   - Shifted CUP cells `CT-1` and `CT-2` east by `1.0 ft` from `x ∈ [14.0, 34.0]` to **`x ∈ [15.0, 35.0]`** (still strictly inside `CUP-S1` `[0, 46]` with `12.0 ft` inter-cell aisle to `CT-3`/`CT-4` at `[47.0, 67.0]`). West-face air-inlet clearance is now `15.0 - 8.0 = 7.0 ft`, so **every air-inlet clearance across all three plants is strictly `>= 7.0 ft`** (exceeding `VD-01`'s `6.0 ft` minimum) and matches `design_basis.md` §6 verbatim.

---

### 2. Updated Deliverable Summary (`output/submission.zip`, 8 Files)

| Parameter | CUP | ANNEX | LAB |
|---|---|---|---|
| **Schedule DXF / Calc XLSX** | `CT_SCHEDULE_CUP.dxf` / `CT_CALC_CUP.xlsx` | `CT_SCHEDULE_ANNEX.dxf` / `CT_CALC_ANNEX.xlsx` | `CT_SCHEDULE_LAB.dxf` / `CT_CALC_LAB.xlsx` |
| **Model × Cells / Material / Elim.** | `CTX-0600-S × 4` / `SS-304` / `DE-2` | `CTX-0600-S × 4` / `SS-304` / `DE-2` | `CTX-0900-H × 3` / `SS-304` / `DE-2` |
| **Design Flow (`GPMTOTAL` / cell)** | `1,800 gpm` (`450/cell`) | `1,800 gpm` (`450/cell`) | `2,025 gpm` (`675/cell`) |
| **Reset (`CWSMIN` / `CWSOFFSET`)** | `65.5 °F` / `+11.4 °F` | `79.5 °F` / `+11.55 °F` | `57.5 °F` / `+8.6 °F` |
| **Design WB / Achieved / Sched CWS** | `80.0` / `85.36` / `86.0 °F` | `80.0` / `85.69` / `86.5 °F` | `80.0` / `85.99` / `87.0 °F` |
| **Scheduled COC / Max Allowable** | `4.14` / `4.1421` (`PSI 5.600`) | `4.00` / `4.0009` (`PSI 5.600`) | `3.87` / `3.8794` (`PSI 5.602`) |
| **Annual Makeup / Allocation** | `9,589.1` / `10,300 kgal/yr` | `12,573.0` / `12,600 kgal/yr` | `16,992.0` / `17,400 kgal/yr` |
| **Peak Coincident Demand / MCC** | `514.64` / `528.00 kW` | `570.91` / `590.00 kW` | `633.48` / `641.14 kW` |
| **Life-Cycle Net Savings (`USD`)** | **`$246,330.63`** | **`$260,664.46`** | **`$293,946.98`** |
| **Governing Constraint (Margin)** | `structural capacity` (`0.0250`) | `water allocation` (`0.0021`) | `electrical capacity` (`0.0119`) |

- **Package-level files updated in `output/submission.zip`:**
  - `constraint_register.csv` (`25,246` bytes, `143` atomic rows, `0` forbidden/superseded citations)
  - `design_basis.md` (`13,046` bytes, exact parseable `GOVERNING CONSTRAINT` and `CONFLICT 1–3` lines, fully synchronized tables and prose)
- **Verification Status:** `work/verify_zip.py` passed 100% across all 8 archived files (all `180` OffDesign bins summing to `8,760.00 hr`, exact DXF/XLSX schedule agreement, full `M-401 Rev C` / `S-401 Rev C` geometry and clearance checks, `WaterBalance` / `Energy` / `LifeCycleCost` arithmetic identities, and zero hard-gate violations). No live world-apps apply to this task.