The signed technical note has been issued on **The CFD ME** letterhead, dated **10/10/2025**, with the Principal Engineer signature/seal block, Reviewing Engineer peer-review sign-off block, and verbatim firm stamp boundary language, and saved to:

- **Deliverable**: `/filesystem/CFDME-2025-041_transient_solve_disposition_revA.docx` (`61,227 bytes`, 10 pages, `rev A`, SI units on every value).

---

### Executive Disposition Summary (`10/10/2025`)

- **Steady-Solve Attempt 3 (`borrego` SLURM Job 41304)**: **REJECTED AND CLOSED.**
- **Steady-Solve Attempt 4 & Workarounds**: **DENIED — STOP WORK.** Mulshi shall not start a fourth steady attempt, tighten GAMG tolerances, lower under-relaxation further, or cycle-average Attempt 3 fields as an LES initial condition.
- **Authorized Next Run**: Transition immediately to **transient `fireFoam` LES** (`WALE` preferred or `Dynamic Smagorinsky`) with full 5-region CHT coupling, every-step EDC chemistry, `fvDOM` radiation, and the authorized `controlDict` below — beginning with a **timed transient production pilot** on the production mesh at a fixed, logged core count to establish a valid runtime rate of record.

---

### 1. Residual Plateau, Plume Puffing Physics & Existence of a Steady Solution

- **What the plateau is**: Not numerical convergence stalling, coupling artifact, or GAMG noise. Across iterations 400–800, `Ux` initial residuals oscillated in `3.24 × 10⁻⁴` to `7.83 × 10⁻⁴` (dimensionless) and `p` in `2.02 × 10⁻⁵` to `2.86 × 10⁻⁵` (dimensionless), resisting two tolerance loosenings (`Ux`: `1.0 × 10⁻⁵` → `1.0 × 10⁻⁴` at iter 500; `p`: `1.0 × 10⁻⁶` → `1.0 × 10⁻⁵` at iter 700), while Probe 0 at `(1.5 m, 0.0 m, 8.0 m)` oscillated with `~40 K` peak-to-peak `T` and `~2.4 m/s` peak-to-peak `Uz`. This is the **physical buoyant-plume puffing instability**.
- **Expected vs. Observed (`D = 3.0 m`, Cetegen–Ahmed `f = 1.5 · D⁻¹/² Hz`, `CFDME_Modeling_Standards_Fire_rev4.pdf` §4)**:
  - **Expected**: `f = 0.87 Hz` (unrounded `0.8660 Hz`), `T = 1.15 s` (unrounded `1.1547 s`).
  - **Observed (Attempt 3)**: `T = 1.15 s` (~1,150 outer iterations autocorrelation & Probe 0), `f = 0.87 Hz` (unrounded `1 / 1.15 s = 0.8696 Hz`).
  - **Closeness**: **`0.41%` relative difference** (`99.59%` agreement; `-0.41%` on period, `+0.41%` on frequency) on unrounded values, and **`0.00%` difference** (`100.00%` agreement) at two-decimal reporting precision.
- **Does a steady solution exist?**: **No.** Per Modeling Standard §4 (*"No time-invariant resolution"*), no time-invariant flow field exists for this `3.0 m`, `30.1 MW` mixed-convection fire plume (`Fr = 0.92` to `2.21` [dimensionless]). All three of Sartaj Bhatia's closing recommendations are rejected.

---

### 2. Compliance Audit of Delivered Setup (`Modeling Standard Fire rev 4`)

- **Non-conforming items & required corrections**:
  1. **Execution mode (§§3.1, 3.6, 4)**: Forced outer SIMPLE loop (`pimple.nOuterCorrectors = 1`, steady under-relaxation `U = 0.3, p = 0.2, h = 0.5, k/epsilon = 0.4` [dimensionless], `residualControlOverride.dict`) → replace with **transient PIMPLE LES** and time-accurate `ddtSchemes`.
  2. **Time-control block (§4)**: Steady iteration-counter `controlDict` → replace in full with authorized transient `controlDict` (Section 3 below).
  3. **Turbulence model (§5)**: `RAS / kEpsilon` → replace with **LES WALE** (preferred where solid boundaries carry major thermal load, proper near-wall SGS scaling without van Driest damping) or **Dynamic Smagorinsky** (Germano–Lilly, test-filter width `2 · dx`), documented in setup memo, with post-transient `y+` verification.
  4. **Combustion cadence (§3.3)**: `EDC v2005` conforms, but chemistry was solved only every 5 outer iterations → couple finite-rate EDC chemistry at **every transient time step**.
  5. **Companion wind turbulence inlet (§3.2)**: `atmBoundaryLayerInletVelocity` conforms, but companion `k, epsilon` inlet fields were RANS → update to matching `atmBoundaryLayer*` LES SGS inlet BCs.
  6. **5-region CHT & solid properties (§§3.5, 6, Appendix A)**: Attempt 3 logged single-region fluid solve only → execute full 5-region `chtMultiRegion*` coupling (`atmosphere`, `outerLeaf`, `cavity`, `innerLeaf`, `ties`) with temperature-dependent solid `k, ρ, c_p` per §3.5 (or written Technical Director concurrence for Appendix A constant baseline values: concrete `k = 1.4 W/(m·K)`, `ρ = 2,200 kg/m³`, `c_p = 900 J/(kg·K)`; galvanized steel `k = 45 W/(m·K)`, `ρ = 7,850 kg/m³`, `c_p = 490 J/(kg·K)`) and perfect thermal contact default at tie–concrete embedments.
  7. **Radiation confirmation (§3.4, §6, Appendix A)**: `fvDOM` (`greyMeanCombustion`, `32 rays`, `12.5664 sr`) conforms in family → confirm **2 wavelength bands split at `2.5 μm`** (`1,200 K` to `1,700 K`) and cavity emissivities **`0.90` (dimensionless)** on concrete and **`0.25` (dimensionless)** on galvanized steel ties.
  8. **Cross-regime archive (§7)**: Quarantine `Case/system_archive/OAS_case_setup_from_DWA.txt` (`rhoSimpleFoam`, `kOmegaSST`, `26,500 Pa`, `223 K`, `0.4 kg/m³`, steady upwind `fvSchemes`) — prohibited high-altitude aero transfer.

---

### 3. Authorized `system/controlDict` & Diff Against Mulshi Delivery

- **Shortest allowed `endTime`**: **`31.10 s`** (`8.00 s` initial transient clearing per `three_grid_study_outputs.txt` + `20` exact puffing periods `20 × 1.154701 s = 23.0940 s` = `31.0940 s` → `31.10 s` to strictly meet `>= 20` cycles; `31.09 s` yields `19.9965` cycles; `31.00 s` on rounded `1.15 s` yields `19.92` exact cycles).
- **Largest allowed `writeInterval`**: **`0.0461 s`** (`T_exact / 25 = 1.154701 s / 25 = 0.046188 s` floored to 4 decimals = `25.05` samples/exact cycle; `0.0462 s` violates `>= 25` at `24.99`; `0.0460 s` satisfies `>= 25` under both `1.15 s` and `1.1547 s` and is optionally acceptable).
- **Firm reference dictionary governance (`Firm/Standards/Reference_Cases/fireFoam_transient_controlDict.txt`)**: Governs `maxDeltaT = 0.01 s`, `deltaT = 0.001 s`, `startFrom = latestTime`, and `writePrecision = 8` significant digits (while Modeling Standard §4 overrides the reference dict's `endTime = 60.00 s` and `writeInterval = 0.1000 s`).
- **All 9 differing entries (Authorized vs. Mulshi `Case/system/controlDict`)**:
  1. `startFrom`: `latestTime` vs. `startTime`
  2. `endTime`: `31.10 s` vs. `2000` iterations (log stopped at `800` iterations)
  3. `deltaT`: `0.001 s` vs. `0.01` (fixed pseudo-time)
  4. `adjustTimeStep`: `yes` vs. `no`
  5. `maxCo`: `0.9` (dimensionless) vs. *(absent)*
  6. `maxDeltaT`: `0.01 s` vs. *(absent)*
  7. `writeControl`: `adjustableRunTime` vs. `timeStep`
  8. `writeInterval`: `0.0461 s` vs. `100` time steps
  9. `writePrecision`: `8` significant digits vs. `6` significant digits

---

### 4. Mesh Identity, Verification Scope & Carry-Forward Settings

- **Mesh used in Attempt 3**: Production fine multi-region mesh (`Case/logs/log.snappyHexMesh_20251009.txt`, Job `borrego/41287`, `OAS-WUI-01_revC`, **`11,214,862` cells**, `33,782,116` faces, `12,168,244` points, domain `(-60.0 m, -60.0 m, 0.0 m)` to `(60.0 m, 60.0 m, 40.0 m)`, 5 cellZones: `atmosphere` `9,872,108`, `outerLeaf` `582,214`, `cavity` `212,486`, `innerLeaf` `460,872`, `ties` `87,182`, L0 `4.0 m` to L7 `31.25 mm`, `min vol = 3.02 × 10⁻⁶ m³`, max non-orthogonality `58.34°`, max skewness `2.14` [dimensionless]). `OAS-WUI-01_revD` (`610 mm` parapet) is unmeshed and out of scope absent a signed Change Order (SOW §8).
- **What verification covers**: Production `checkMesh` geometric/topological PASS + fluid-only 3-grid LES plume-core resolution (`D* = 3.76 m`, `dx = 0.5 m` → `D*/dx = 7.52 ∈ [5, 10]`; Pope `k_res/(k_res+k_sgs) = 0.84` [`84.0% >= 80.0%`] at `z = 0.75·D* = 2.82 m` over `40.00 s`; GCI properly omitted per QA Verification Standard rev 3 §§4, 6).
- **What verification does NOT cover**: Post-solve Pope resolved-TKE on the actual production mesh (open per `log.snappyHexMesh` line 1106); conjugate solid conduction across the two `50 mm` concrete leaves and `3.8 mm` ties; exposed-face first-cell `y+` after `8.00 s` (§5); `205 mm` cavity `fvDOM`/convection mesh adequacy; strict §6 tie–concrete `>= 4×` embedment ratio (`L7 = 31.25 mm` is `4×` finer than `L5 = 125 mm` but only `2×` finer than `L6 = 62.5 mm` bulk wall assembly); top-boundary truncation (`z = 40.0 m` vs. `60.0 m`); temporal convergence; and full 6-case wind matrix checks.
- **Carrying forward & ABL inlet defining settings**: Production mesh (`OAS-WUI-01_revC`), `fireFoam` v2312, fluid `hePsiThermo`/JANAF 5-species `C7H16` mechanism (`44.63 MJ/kg`), `EDC v2005`, `fvDOM` (32 rays, pending banding/emissivity check), 5 monitor probes (`system/probes`), and **`atmBoundaryLayerInletVelocity`** (`Uref = 8.0 m/s` [matrix `5.0 m/s`, `8.0 m/s`, `12.0 m/s`], `Zref = 6.1 m` [`20 ft` nominal per SOW §3.1], `z0 = 0.03 m`, `d = 0.0 m`, `flowDir = (cos 240°, sin 240°, 0) = (-0.5000, -0.8660, 0.0000)` [matrix `240°` = `4.1888 rad`, `270°` = `4.7124 rad`]; companion turbulence BCs updated to LES).

---

### 5. Wall-Clock Cost Projection, Basis Audit & Attempt 3 Accounting

- **Linear projection on firm basis (`20251009_Falk_runtime_projection_basis.eml`, study fine-grid rate `5 h 45 min` / `40.00 s` = `8.625 min/s` = `6.96 s/h`)**:
  - **One authorized case (`31.10 s`)**: **`4 h 28 min`** (**solver wall clock only**; exact `31.0940 s` also `4 h 28 min`; `31.00 s` = `4 h 27 min`).
  - **Full SOW §3.1 matrix (`6 cases`)**: **`26 h 49 min`** (**solver wall clock only**; `270°` is already inside SOW §3.1; zero restart discount; `31.00 s` = `26 h 44 min`).
- **Can the firm's projection basis be met?**: **No — FAILS all four physical preconditions (Points 1a, 1b, 1c, and 2)**:
  - *Point 1a (Fixed mesh)* **FAIL**: `11,196,000`-cell fluid-only study (`z = 60.0 m`, `min vol = 1.936 × 10⁻³ m³`) ≠ `11,214,862`-cell 5-region CHT production mesh (`z = 40.0 m`, `min vol = 3.02 × 10⁻⁶ m³` — `641×` smaller).
  - *Point 1b (Fixed solver stack)* **FAIL**: Single-region fluid-only vs. 5-region `chtMultiRegion*` + cavity `fvDOM`.
  - *Point 1c (Fixed core count)* **FAIL**: Fine study logged only `borrego + cloud burst` with **no core count recorded** (vs. `64` internal `borrego` cores in Attempt 3).
  - *Point 2 (Rate from actual production grid)* **FAIL**: Carrying rate across different grids violates Point 2.
  - *(Points 3, 4, and 5 are satisfied procedurally.)*
- **Time-step & Courant margin implication**: Study fine grid ran at `Max Co = 0.90` against `maxCo = 0.9` (**zero Courant margin**, `0.00` headroom) with `deltaT_avg = 2.2 × 10⁻³ s` (`4.55×` below `maxDeltaT = 0.01 s`, proving CFL governs). Finer near-wall/cavity/tie cells (`641×` smaller min volume, `4.0×` finer L7 vs. study fire zone) will compress `deltaT` further while CHT adds per-step cost.
- **Worth of the figure**: **Not a valid budgetable/schedulable estimate** — useful **only as an optimistic fluid-only lower-bound floor**. Must execute a timed transient production pilot (`2.00 s`–`5.00 s`, or through `8.00 s` startup) on the actual production mesh, full CHT stack, and fixed logged core count.
- **Attempt 3 accounting**: Consumed **`6 h 41 min`** solver wall clock (`424.3 CPU-h` on `64 cores`, `3.37 GB/rank` [`3.14 GiB/rank`] peak RSS) — **`1.49×` (`+2 h 13 min` / `+49.5%` more)** than the `4 h 28 min` projected floor for a full authorized case, for **`0.00 s`** of usable transient output. **Zero solved fields are usable downstream** (100.0% sunk; only diagnostic confirmation of `1.15 s` / `0.87 Hz` puffing and parallel/dictionary syntax check carry forward).

---

### Verification & QA Checks Completed
- `audit_docx`: **PASS** — 19 structured headings, 12 tables, `0` empty sections, `0` placeholders, verified running letterhead header and single-line footer with dynamic page numbering.
- Visual PDF inspection (`soffice` → `render_pdf_page` across all 10 pages): Confirmed clean letterhead banner, crisp native superscripts/subscripts (`10⁻⁴`, `m³`, `D⁻¹/²`), crisp `[ ]` peer-review checkboxes, non-splitting table rows with repeating headers, verbatim stamp boundary language (*"CFD thermal analysis only. Fire-resistance rating certified separately by others."*), and strict compliance with all SI unit and decimal precision rules.