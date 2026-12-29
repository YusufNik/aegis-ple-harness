The lateral wind package for **Building A2 (Northern Divide Data Campus, Lewis and Clark County, Montana)** is complete, verified, and delivered to:

**`/filesystem/final_batch4__structural_task5_wind_diaphragm_shear__blind/output/submission.zip`** (`264,921` bytes; exact 5 required files at archive root).

---

### 1. Deliverables Packaged in `output/submission.zip`
1. **`lateral_schedule.xlsx`** (`23,467` bytes) — 9 worksheets matching `lateral_schedule_template.xlsx` headings verbatim (`DeckZones`, `ChordSchedule`, `Piers`, `ShearWalls`, `Diaphragm`, `Chords`, `Drift`, `Convergence`, `Cost`), reporting ASD (`0.6W`) magnitudes at mesh level `L2` (`H = 5.0 ft`), with zero blank/`TBD`/`N/A` cells and zero Excel errors.
2. **`diaphragm_plan.dxf`** (`77,272` bytes) — AC1024 DXF in feet on the building grid (`X` east, `Y` north, origin SW corner), populated across all 7 required layers (`S-GRID`, `S-DIAP-ZONE`, `S-DIAP-SHEAR`, `S-WALL-REAC`, `S-CHRD`, `S-COLL`, `S-ANNO-TEXT`), showing both `TRANSVERSE` (`W01`) and `LONGITUDINAL` (`W07`) diaphragm unit shears and shear wall reactions with prominent **ASD (`0.6W`)** basis banner.
3. **`constraint_register.xlsx`** (`16,875` bytes) — Sheet `Register` (`144` atomic rows `<= 150` cap), 100% active governing corpus traceability, zero superseded/archive citations, zero packed multi-limit rows, zero prose-only rows, and zero citation mismatches.
4. **`calculations.pdf`** (`273,086` bytes) — 6-page 8.5 × 11 in portrait calculation package stating **ASD (`0.6W`)** on every page header and Page 1 banner, covering wind pressures, parapet/screen wall cantilever lever transfer, as-built panel/pier take-off, VE-1 verification, `L1/L2/L3` mesh convergence, diaphragm reactions & shear wall loads, deck zone shears (with embedded `W01`/`W07` shear contour maps), chord/collector checks (with embedded deck zone layout plan), `E1`/`B1`/`T1` connection & overturning checks, deflection/drift checks, and installed cost summary.
5. **`design_basis.md`** (`8,479` bytes) — Design basis narrative carrying both mandatory `Spec 01 33 00 §1.6` tables (`Kzt`, `Ke`, `q_h_psf`, `screen_wall_top_ft`, `asbuilt_opening_panel`, `asd_combination`, `omega_d`, `analysis_method`, `mesh_level`; and governing wind scenario per wall line) plus full conflict-resolution prose across all issued vs. superseded documents.

---

### 2. Key Verified Engineering Results (ASD `0.6W`, Mesh Level `L2`)
- **Wind Basis (`EOR-NDDC-A2-S01 Rev 2`, `NDDC-AHJ-014`, `TS-2026-02`, `ALTA-2025-77`)**:
  - Risk Category `III`, `V = 115 mph`, Exposure `C`, `Kd = 0.85`, `Kzt = 1.19`, `zg = 3,940.0 ft` NAVD 88 → `Ke = 0.867077`.
  - Velocity pressures (strength / `0.6W` ASD): `q_h (28 ft) = 28.7458 / 17.2475 psf`, `q_31 = 29.3684 / 17.6210 psf`, `q_36 = 30.3076 / 18.1846 psf`.
- **As-Built Geometry (`NDDC-A2_Federated_Model_2026.ifc`, `SR-2026-118`, `S-201 Rev C`)**:
  - Net roof diaphragm area = **`39,600 sf`** (`240 × 180 ft` minus NE generator yard notch `2,400 sf` and interior mechanical well `1,200 sf`).
  - `63` precast wall panels, `11` openings, **`73` active piers** (`>= 2.0 ft` per `EOR §5.4`).
  - As-built overrides over superseded 2024 `PC-S01`: (a) north mechanical screen wall panels `N108–N111` (`x = 96–168 ft`) solid precast to **`36.00 ft`** (`z_c/h = 32/28 = 1.1429` parapet lever transfer); (b) field-cut opening `S14-O1` in panel `S14` (`x = 194.5–202.5 ft`), leaving `S14-P1` (`2.5 ft`, `k = 5.70 kip/in`) and neglecting right leg (`1.5 ft < 2.0 ft`).
- **Governing Shear Wall Reactions (`ShearWalls`, ASD magnitudes at `L2`)**:
  - `S`: **`32.63 kips`** (`W06`) | `E`: **`21.11 kips`** (`W05`) | `N1`: **`22.37 kips`** (`W07`) | `W`: **`49.54 kips`** (`W01`) | `N2`: **`28.83 kips`** (`W08`) | `E2`: **`45.65 kips`** (`W01`).
  - Global force (`Fx, Fy`) and centroid moment (`Mz`) equilibrium verified to `< 1e-6 kips` and `< 1e-4 kip-ft` across all 12 scenarios (`W01–W12`).
- **Optimized Roof Deck (`4 <= 4` distinct types, `OBD §4.6`; `Z22` `G'` × `1.15` per `CDS-B36 Note 4`)**:
  - `D22-36/4-2` (`Z13, Z21, Z22 [G'=20.47], Z23, Z31, Z32, Z41`; `24,200 sf`, `$73,810.00`), `D22-36/4-4` (`Z11`; `3,600 sf`, `$12,024.00`), `D22-36/7-4` (`Z33, Z42, Z43`; `8,200 sf`, `$32,390.00`), `D16-36/9-4` (`Z12`; `3,600 sf`, `$21,672.00`).
  - Max deck ASD unit shear DCR = **`0.915`** (`Z33`: `771.0 / 842.55 plf` in `W08`).
- **Chords & Collectors (`KRS-CH`, `$2.85/lb`)**:
  - `C-E2 = PL12x3/4` (`40 ft`, `$3,488.40`), `K-N2 = PL4x3/8` (`180 ft`, `$2,616.30`), remaining 10 lines `PL3x3/8` (`1,080 ft`, `$11,788.74`). Total = `$17,893.44`. Max chord/collector DCR = **`0.665`** (`C-N2`).
- **Panel Connections & Stability (`KRS-CN`, `EOR §5.7–5.8`)**:
  - `B1` base shear: worst panel **`E201 = 13.76 kips <= 14.00 kips`** (`DCR = 0.983 <= 1.00`).
  - `E1` deck-to-panel embeds: **`199` embeds** (`$36,815.00`) using endpoint-inclusive fencepost spacing `>= max(2, ceil(L/8) + 1, ceil(V_panel / 4.20))`.
  - `T1` base tie-downs: **`10` panels** (`S01, N201, N202, N204, E201, E202, E203, E204, N112, W01`; `$24,500.00`); max untied overturning ratio across all 53 untied panels = **`0.985 <= 1.00`**.
- **Deflection, Drift & Total Cost**:
  - Max relative diaphragm deflection: **`X = 0.3965 in`**, **`Y = 0.5461 in <= 0.5500 in`** (`OBD §4.4`, `EOR §8.2`).
  - Max precast pier drift: **`0.0411 in << 0.8400 in = h/400`** (`EOR §8.3`).
  - **Total Installed Cost**: **`$219,104.44 <= $310,000.00`** (`OBD §4.7`, `$90,895.56` under cap).

---

### 3. Hard-Gate & Deterministic Audit Verification
- **VE-1 Benchmark (`EOR §9.8`)**: Exact match (`240 elem / 273 nodes`, `R_x=0 = R_x=100 = 10.0000 kips`, `max v = 185.23 plf`, `max chord = 2.5711 kips`, `max uy = 0.166896 in`).
- **Mesh Convergence (`EOR §9.7`)**: `L1 (10 ft, 396 elem): 49.4048 k`, `L2 (5 ft, 1,584 elem): 49.5438 k`, `L3 (2.5 ft, 6,336 elem): 49.6120 k` → **`0.137% <= 5.0%` PASS**.
- **`audit_zip`**: **`PASS`** (`5/5` required files, CRC OK, all 5 inner deliverables `PASS`, 0 Excel errors, 0 packed rows, 0 placeholders).
- **`audit_tables_reconcile`**: **`PASS`** (`0` arithmetic errors, `0` key-set mismatches, `0` quantity mismatches across all 8 reconciled worksheets).
- **`audit_constraint_register`**: `144 <= 150` rows, `0` citation mismatches, `0` secondary cross-references, `0` superseded citations, `0` packed rows, `0` prose-only rows, `0` uncovered IFC `Pset_*`, `98.4%` clause-candidate coverage (`19/19` active named governing docs; superseded `PC-S01` intentionally excluded per `T-204` & `EOR §5.3`).
- **`audit_dxf` & Visual Inspection**: **`PASS`** (`258` entities, `0` degenerate entities, all 7 layers populated; visual PNG checks of both `diaphragm_plan.dxf` and `calculations.pdf` confirmed clean typography and legible non-overlapping annotations).