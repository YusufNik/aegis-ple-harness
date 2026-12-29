### Deliverable Summary

The completed electrical device takeoff, location schedule, priced bill of materials, compliance register, and basis of estimate have been packaged to:

- **`/filesystem/final_batch4__electrical_task17_ec_0205_d100__blind/output/submission.zip`** (`13,403 bytes`, 5 root files: `takeoff.csv`, `locations.csv`, `bom.csv`, `register.csv`, `basis.md`).

---

### Key Verified Engineering Results

#### 1. Device Takeoff (`takeoff.csv` — 242 Total Devices across 15 Active Scheduled Marks)

| Type Mark | Description (per E-002) | Qty | Source Sheets & Basis |
|---|---|---:|---|
| `R1` | RECEPTACLE, DUPLEX, 20 A, 125 V, WALL-MOUNTED | **51** | E-201 (11 drawn − 4 ADD-02 = 7), E-202 (14), E-203 (4), E-204 (4), E-231 (9), E-232 (7), E-233 (6) |
| `R2` | RECEPTACLE, QUADRAPLEX, 20 A, 125 V, WALL-MOUNTED | **8** | E-201 (+2 ADD-02 Item 02-1), E-232 (3), E-233 (3) |
| `R3` | RECEPTACLE, DUPLEX, GROUND-FAULT CIRCUIT INTERRUPTER, 20 A | **8** | E-231 (3), E-232 (3), E-233 (2) |
| `R4` | RECEPTACLE, DUPLEX, ISOLATED GROUND, 20 A, 125 V | **6** | E-202 (4), E-233 (2) |
| `R5` | RECEPTACLE, DUPLEX, WEATHER-RESISTANT, WITH EXTRA-DUTY WHILE-IN-USE COVER | **32** | E-201 (4 drawn in Entry Vestibule) + Keynote `<2>` (28 CRAHs per Rev 2 `A-101`/`A-102`/`M-101`/`E-211`) |
| `R6` | RECEPTACLE, DUPLEX, EMERGENCY BRANCH, 20 A, 125 V | **4** | E-201 (1), E-203 (1), E-231 (1), E-233 (1) |
| `R7` | BOX, OUTLET, FLOOR, TWO-GANG, IN ACCESS FLOOR | **6** | Keynote `<3>` (6 PDUs `PDU-01..06` per `A-101`/`A-102`/`A-601`/`E-101`: E-202=5, E-204=1) |
| `R8` | RECEPTACLE, SINGLE, 50 A, 250 V, WALL-MOUNTED | **0** | Zero instances on all plans; no keyed note (C4 / E-03) |
| `J1` | BOX, JUNCTION, 100 MM SQUARE, CONCEALED | **38** | E-201 (11), E-202 (7), E-203 (7), E-204 (8), E-231 (4), E-232 (1) |
| `P1` | BOX, PULL, 300 X 300 X 150 MM, SURFACE | **7** | E-201 (1), E-202 (1), E-203 (1), E-231 (2), E-232 (1), E-233 (1) |
| `F1` | APPLIANCE, NOTIFICATION, VISIBLE, WALL-MOUNTED | **12** | E-211 Keynote `<1>` (8 N/S structural column bays `A1–A4, D1–D4`) + Keynote `<4>` (4 egress doors `D-01, D-02, D-04, D-05` on `A-102`) |
| `F2` | APPLIANCE, NOTIFICATION, AUDIBLE-VISIBLE, WALL-MOUNTED | **4** | E-211 (1), E-231 (2), E-233 (1) |
| `F3` | STATION, MANUAL, FIRE ALARM, WALL-MOUNTED | **3** | E-211 (2), E-233 (1) |
| `F4` | DETECTOR, SMOKE, PHOTOELECTRIC, CEILING-MOUNTED | **6** | E-211 (6 ceiling detectors in 3×2 grid) |
| `F5` | DETECTOR, SMOKE, PHOTOELECTRIC, IN ACCESS FLOOR | **30** | E-211 (25 in 5×5 grid), E-232 (2), E-233 (3) |
| `F6` | DETECTOR, SMOKE, PROJECTED BEAM, WALL-MOUNTED | **0** | Zero instances on all plans; no keyed note (C4 / E-03) |
| `D1` | DETECTOR, SMOKE, DUCT, FURNISHED UNDER DIVISION 23 | **27** | E-211 (25), E-231 (1 at CRAH-01), E-232 (1 at CRAH-04) |
| **Total** | | **242** | **141 aggregated rows in `locations.csv`** |

#### 2. Unresolved Non-Legend Symbols (`E-04` / `E-04b`)
Two instances of a non-legend symbol (square enclosing a rotated diamond, absent from `E-001`) were identified on the enlarged PDU Gallery plans, excluded from all quantities (`qty = 0`), and logged in `basis.md` for RFI resolution:
1. **`E-232`** — PDU Gallery 2 of 7, Grid Bay **`A4`** (`x = 25.20 m, y = 5.28 m`, immediately above an `R1`)
2. **`E-233`** — PDU Gallery 6 of 7, Grid Bay **`C4`** (`x = 25.20 m, y = 18.72 m`, immediately below an `R1`)

#### 3. Governing Issues, Condition Split, and Catalogue Qualification
- **Governing Issues**: Rev 2 (`2026-07-27`, `IN-ROW CRAH UNITS ADDED`) governs the 28-CRAH census across the plans; **Addendum No. 02 (`2026-08-07`)** postdates Rev 2 and governs `E-201` Grid Bay `A1` Rev-2 cloud (`−4 R1`, `+2 R2` at the two southmost deleted positions, both `DRY-MASONRY`).
- **Condition Split (242 devices)**: `DRY-STUD`: **72**, `DRY-MASONRY`: **48**, `ACCESS-FLOOR`: **36**, `CEILING`: **33**, `RATED-2HR`: **29**, `DAMP`: **14**, `IG`: **6**, `EMERGENCY`: **4**.
- **Catalogue Qualification**: Per the brief, `product_data/device_catalogue_2026.md` carries no extra-duty while-in-use hood; no BOM line is carried for it, `DEV-GFCI-20` (UL wet-location WR+GFCI) is used on all 43 GFCI/WR/DAMP receptacles, and the omission is explicitly documented in `basis.md`.

#### 4. Priced Bill of Materials (`bom.csv`) — Pricing, Spare Stock, and Cartons
- **Basket Total (Required Work Scope — 84 Attribution Rows Only)**: **`$17,995.21`**
- **Purchase Order Total (17 `(PURCHASE)`/`(STOCK)` Rows — 5% Spare Stock + Whole Cartons)**: **`$21,168.10`**
- Every catalogue item (17/17) is priced at its exact `price_list_2026Q2.md` required-quantity band rate (Band 2 across all 17 items), with purchase quantities satisfying `purchase_qty >= required_qty * 1.05` (exact rational arithmetic) and rounded up to exact multiples of each line's printed carton size (`1`, `10`, or `25`).

---

### Deterministic Verification & Audit Outcomes

| Verification Check | Result | Details |
|---|---|---|
| `audit_zip` (`output/submission.zip`) | **PASS** | `crc_ok=true`, 5/5 required files present, 0 zero-byte files, 0 placeholder matches, 0 NaN/error cells |
| `audit_tables_reconcile` | **PASS** | `key_set_mismatch_count=0`, `quantity_mismatch_count=0`, `bom_anchor_mismatch_count=0`, `line_arithmetic_error_count=0`, `purchase_shortfall_count=0` |
| `audit_constraint_register` | **PASS** | All 23 clauses (`E-01`–`E-22` incl. `E-04b`) present, `0` high-priority uncovered docs, `0` citation mismatches, `0` packed multi-limit rows, `0` duplicates |
| Independent Python ZIP Verifier | **PASS** | All 23 end-to-end assertions passed directly against `output/submission.zip` and `product_data/price_list_2026Q2.md` |
| Dual-Pass CV + 1:1 Visual Symbol Audit | **PASS** | 100% of all 200 drawn symbols inspected at 1:1 pixel resolution across all 8 device sheets + full `A-102` coordinate overlay |