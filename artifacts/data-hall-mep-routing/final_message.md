# Engineering Summary — Data Hall 1 (`hall_seed000_d000`) Coordinated IFC4 MEP Model

## 1. Deliverables Produced
- **`output/solution.py`** — Self-contained, deterministic Python script (`ifcopenshell==0.8.4` + `numpy` + stdlib only; no network; no runtime PNG reads; runtime **~2.5 s** ≪ 300 s limit). Writes one IFC4 file to `sys.argv[1]` (default `output/model.ifc`).
- **`output/model.ifc`** (466 KiB) — Generated IFC4 coordination model in millimetre project units (`IfcSIUnit` `MILLI` `METRE`), with placement-matrix translations in metres, 2D profiles only (`IfcRectangleProfileDef`, `IfcCircleProfileDef`), full spatial hierarchy (`IfcProject` → `IfcSite` → `IfcBuilding` → `IfcBuildingStorey`), and `Pset_DCM_*` property sets on 100% of physical elements.
- **`output/reconciliation.json`** — Diagnostic drawing-note reconciliation log documenting all 15 governing dimensional, clearance, size, spacing, and datum rules reconciled across the 7 sheets (`A-101`, `A-301`, `A-601`, `A-602`, `M-101`, `E-101`, `F-101`, Rev 2 `2026-07-27`).

---

## 2. Rebuilt Coordination Background (Exact per 7-Sheet Drawing Set)
- **Hall & Access Floor (`A-101`, `A-301`, `A-602`)**: `27000 × 21000 mm` internal plan, `600 × 600 mm` tile grid; 1 `IfcSlab` (`FLOOR`) access-floor panel (`35 mm` thick, `Z = [-35.0, 0.0] mm`, structural slab datum `-900.0 mm`, soffit `+3600.0 mm`).
- **Structural Columns (`A-101`, `A-301` Note 4)**: **6** `IfcColumn` (`COLUMN`), `600 × 600 × 3600 mm` (`Z = [0.0, 3600.0] mm`) at grids `A/B/C` (`X = 8400, 16800, 25200 mm`) × `1/2` (`Y = 8400, 16800 mm`).
- **Server Cabinets (`A-101`, `A-601`)**: **128** `IfcFurniture` (`PredefinedType="USERDEFINED"`, `ObjectType="Rack"`) across Rows A–F (`119 × C1 600×1200 mm`, `9 × N1 800×1200 mm`, `2000 mm` high, 42U, 8.0 kW, 1363 kg) accumulated West→East from `X = 1800 mm` with common cross-aisle east edge at `X = 11400 mm` and exact footprint-centre facing rotations (`66 NORTH` on B/D/F, `62 SOUTH` on A/C/E).
- **CRAH Units (`A-101`, `A-601`, `M-101`)**: **22** `IfcUnitaryEquipment` (`AIRHANDLER`) — **4 perimeter** (`CRAH-01..04`, `1200×900×2000 mm`, facing NORTH at tiles `B01, P01, AC01, AQ01`) and **18 in-row** (`CRAH-A01..F03`, `600×1200×2000 mm`, positioned at all `CU` bays).
- **PDUs (`A-101`, `A-601`, `E-101`)**: **6** `IfcElectricDistributionBoard` (`DISTRIBUTIONBOARD`), `762×813×1959 mm`, 225 kVA, at `X_sw = row_x_end + 1800 mm` (`PDU-01..06` at tiles `AJ05, AK10, AJ14, AK19, AJ23, AK28`), front flush with each served row front face.
- **Cold-Aisle Containment (`A-101`, `A-301`, `A-602`)**: **4** `IfcSlab` (`ROOF`) panels (`CAC-BC` at `Y = 7200`, `CAC-DE` at `Y = 12600`, West `[1800..10200]` and East `[11400..19800]`, `1400 mm` wide × `55.5 mm` thick, underside `+2000.0 mm`) and **8** `IfcDoor` (`DOOR`) end doors (`60 × 1400 × 2055.5 mm`, `2 mm` clear outside each segment end).
- **Sprinkler Heads (`F-101`, `A-301`)**: **79** `IfcFireSuppressionTerminal` (`SPRINKLER`) — **63 ceiling** pendent heads on the `1500 + 3000k` grid (deflector `+3574.6 mm`, with the 2 column-conflicting heads at B2/C2 relocated clear to `(16420, 16450)` and `(25525, 16400)`) and **16 in-aisle** heads beneath `CAC-BC` and `CAC-DE` (deflector `+1890.0 mm`).

---

## 3. Coordinated MEP Routing & Code-Compliance Verification

### Route Summary (Straight Axis-Aligned Segments, Shared-Aisle Optimization)
Because `CT-1 (127 mm) + 300 mm + BW-1 (147 mm) = 574 mm > 514.6 mm` available overhead height (`+2600..+3114.6 mm`), routing **`CT-1` in the under-floor plenum** (explicitly permitted by `A-301` Note 3 and `A-602`) while keeping **`BW-1` and `CHW-1` on separate overhead tiers** guarantees exact `(0, 9900)` entry reach for all three services, zero floor penetrations, and `2713 mm` tray–busway separation everywhere. All trunks sit at `X = 1400 mm` inside the West service strip (`0..1800 mm`, `A-101` Keyed Note 2), using `2.0 mm` physical clearance gaps at perpendicular junctions so adjacent solids never overlap or coplanar-touch.

| Service | IFC4 Class / PredefinedType | Section (mm) | Zone & Elevation `Z` (mm) | Segments | Connected Components | Centreline Length (m) |
|---|---|---|---|---:|---:|---:|
| Telecom Tray (`CT-1`) | `IfcCableCarrierSegment` / `CABLELADDERSEGMENT` | `683 W × 127 H` | Under-floor `[-220.0, -93.0]` | 5 | 1 | **61.709** |
| Power Busway (`BW-1`) | `IfcCableSegment` / `BUSBARSEGMENT` | `128 W × 147 H` | Overhead `[+2620.0, +2767.0]` | 5 | 1 | **62.264** |
| Chilled Water (`CHW-1`) | `IfcPipeSegment` / `RIGIDSEGMENT` | `168.3` insulated OD (DN100 bare `114.3`) | Overhead `[+2820.0, +2988.3]` | 6 | 1 | **88.838** |
| **Total Route Length** | — | — | — | **16** | **3 (1/svc)** | **212.811** |

- **Diagnostic Supports & Terminations**: **170** non-clashing horizontal saddle supports (`IfcBuildingElementProxy`, `ObjectType ∈ {"TraySupport", "BuswayHanger", "PipeHanger"}`, spacing `≤ 1450 mm ≤ 1500 mm` max per NEC Art. 368 / `E-101` Note 4, all overhead supports `Z ≥ +2603 mm`) and **7** service termination/drop markers (`ObjectType ∈ {"ServiceTermination", "BuswayTap", "PipeTermination", "PipeDrop"}`).

### Hard-Gate & Code-Compliance Audit Results
| Gate / Requirement | Limit / Spec | Verified Result | Status |
|---|---|---|---|
| **G0 — IFC4 Schema (`express_rules=True`)** | 0 errors | `0` errors (`audit_ifc` + container `ifcopenshell.validate`) | **PASS** |
| **G1 — Zero Hard Clashes (`> 2 mm`)** | 0 clashes | `0` container `ifcclash` pairs, `0` BVH hard clashes, `0` micro-overlaps, `0` MEP coplanar touches | **PASS** |
| **G2 — Connectivity & Entry `(0, 9900)`** | 1 component/svc, reaches entry | 1 component each (`CT-1`, `BW-1`, `CHW-1`), max joint gap `2.49 mm`, XY entry distance `0.00 mm` | **PASS** |
| **G2 — Row Coverage (`≥ 80%` within `2500 mm`)** | `≥ 80%` all 6 rows × 3 svcs | **90.0%–100.0%** continuous X-projection; **83.3%–100.0%** direct rack count; **100.0%** within `2500 mm` 2D | **PASS** |
| **G2 — CHW to All 22 CRAHs (`≤ 2500 mm`)** | `≤ 2500 mm` (18 in-row + 4 perimeter) | Max XY box distance `816.3 mm`, max XY center `1416.3 mm`, max 3D center `2306.3 mm` (`CRAH-04` `1201.7 mm` XY / `2181.0 mm` 3D) | **PASS** |
| **G3 — Overhead Clear Height** | `≥ +2600.0 mm` | Lowest overhead route `BW-1` at `+2620.0 mm` (supports `+2603.0 mm`) | **PASS** |
| **G3 — Ceiling Sprinkler Standoff** | `≥ 460.0 mm` below `+3574.6 mm` (and clear of `450 mm` NFPA 13 band) | Highest overhead top `CHW-1` at `+2988.3 mm` → **`586.3 mm` clear** | **PASS** |
| **G3 — Under-Floor Panel Clearance** | `≥ 20.0 mm` below `-35.0 mm` (`≤ -55.0 mm`) | `CT-1` top at `-93.0 mm` → **`58.0 mm` clear** below panel underside | **PASS** |
| **G3 — Tray–Busway Separation** | `≥ 300.0 mm` on ≥ 1 axis | **`2713.0 mm`** vertical separation everywhere | **PASS** |
| **G3 — PDU 1800 mm Dedicated Space** | Zero CHW piping above PDUs | **0 violations**; min XY distance from `CHW-1` to any PDU = **`1115.9 mm`** | **PASS** |
| **G3 — No Overhead Obstruction `> 1200 mm`** | `≤ 1200 mm` without under-run heads | Max overhead service width = `168.3 mm` ≪ `1200 mm` | **PASS** |
| **G4 — Spatial & `Pset_DCM_*` Completeness** | 0 orphans, 0 missing psets | 447/447 elements contained in `Hall Floor`; 0 missing `Pset_DCM_*`; 0 non-2D profile points | **PASS** |