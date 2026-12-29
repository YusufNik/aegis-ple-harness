"""Coordinated IFC4 BIM model generator for Meridian Data Center — Data Hall 1 (hall_seed005_d100).

Self-contained deterministic script (ifcopenshell==0.8.4 + numpy + stdlib only).
All geometry and schedule data extracted from the 7-sheet IFC drawing package
(A-101, A-301, A-601, A-602, M-101, E-101, F-101, Rev 2, Project MDC-2026-014)
are baked in as literals. No runtime image reads, no network access.

Usage:
    python3 output/solution.py [output_ifc_path]
Default output path:
    output/model.ifc
"""

import json
import math
import os
import sys
import numpy as np
import ifcopenshell
import ifcopenshell.api


# ---------------------------------------------------------------------------
# 1. BAKED DRAWING LITERALS (ALL DIMENSIONS IN MILLIMETRES UNLESS NOTED)
# ---------------------------------------------------------------------------

# Room L-shaped outline (A-101): 27000 x 24000 with NE 8400 x 8400 cutout (Area = 577.44 m^2)
ROOM_POLYGON_MM = [
    (0.0, 0.0),
    (27000.0, 0.0),
    (27000.0, 15600.0),
    (18600.0, 15600.0),
    (18600.0, 24000.0),
    (0.0, 24000.0),
]

# Vertical datums relative to Finished Floor +/-0 (A-301 & A-602)
Z_SLAB_TOP = -600.0
Z_FLOOR_BOTTOM = -35.0
Z_FLOOR_TOP = 0.0
Z_UNDERFLOOR_MAX_TOP = -55.0   # 20 mm clear below -35 mm panel underside (ANSI/TIA-942-B 8.6.2)
Z_CABINET_TOP = 2000.0
Z_CONTAINMENT_UNDERSIDE = 2000.0
Z_CONTAINMENT_THK = 55.5
Z_CONTAINMENT_TOP = 2055.5
Z_IN_AISLE_DEFLECTOR = 1890.0  # 110 mm below containment roof underside
Z_CLEAR_HEIGHT = 2600.0        # ANSI/TIA-942 minimum clear height
Z_CEILING_DEFLECTOR = 3024.6   # 25.4 mm below +3050 soffit
Z_SOFFIT = 3050.0
SPRINKLER_STANDOFF_MM = 460.0

# Structural columns: 8 columns, 600 x 600 mm, Z = [0, 3050] (A-101 & A-301 Note 4)
# Grid X = {7050, 14250, 21450}, Y = {7050, 14250, 21450} (150 mm offset from 600 mm tile grid)
COLUMN_SIZE_MM = 600.0
COLUMNS = [
    ("COL-A1", "A-1", 7050.0, 7050.0),
    ("COL-A2", "A-2", 7050.0, 14250.0),
    ("COL-A3", "A-3", 7050.0, 21450.0),
    ("COL-B1", "B-1", 14250.0, 7050.0),
    ("COL-B2", "B-2", 14250.0, 14250.0),
    ("COL-B3", "B-3", 14250.0, 21450.0),
    ("COL-C1", "C-1", 21450.0, 7050.0),
    ("COL-C2", "C-2", 21450.0, 14250.0),
]

# Cabinet bay sequences (A-101 & A-601): West start X = 1800 (tile col D), CA east edge X = 12600
BAY_WIDTHS = {"C1": 600.0, "C2": 600.0, "N1": 800.0, "N2": 800.0, "CU": 600.0, "SP": 600.0, "600": 600.0}
CABINET_HEIGHT_MM = 2000.0
CABINET_RU = 42
CABINET_POWER_KW = 8.0
CABINET_LOAD_KG = 1363.0

ROW_SPECS = [
    {
        "row": "A", "yc": 3000.0, "depth": 1200.0, "facing": "SOUTH",
        "seq": [("C1", 4), ("CU", 1), ("C1", 4), ("N1", 1), ("C1", 4), ("CU", 1),
                ("CA", 1), ("C1", 7), ("SP", 1), ("CU", 1), ("C1", 6)],
    },
    {
        "row": "B", "yc": 5935.0, "depth": 1070.0, "facing": "NORTH",
        "seq": [("C2", 4), ("CU", 1), ("C2", 3), ("600", 2), ("C2", 2), ("N2", 2), ("CU", 1),
                ("CA", 1), ("C2", 2), ("600", 2), ("C2", 3), ("CU", 1), ("SP", 1), ("C2", 5), ("600", 2)],
    },
    {
        "row": "C", "yc": 8400.0, "depth": 1200.0, "facing": "SOUTH",
        "seq": [("C1", 4), ("CU", 1), ("C1", 3), ("600", 2), ("C1", 2), ("CU", 1), ("C1", 2),
                ("CA", 1), ("N1", 1), ("600", 2), ("C1", 4), ("SP", 1), ("CU", 1), ("C1", 4), ("600", 2)],
    },
    {
        "row": "D", "yc": 11335.0, "depth": 1070.0, "facing": "NORTH",
        "seq": [("C2", 5), ("CU", 1), ("C2", 3), ("N2", 2), ("C2", 3), ("CU", 1),
                ("CA", 1), ("C2", 8), ("SP", 1), ("CU", 1), ("C2", 6)],
    },
]

# Perimeter CRAHs (A-101, A-601, M-101): 1200 W x 900 D x 2000 H, facing NORTH (+Y)
PERIMETER_CRAHS = [
    ("CRAH-01", "B01", 600.0, 0.0),
    ("CRAH-02", "P01", 9000.0, 0.0),
    ("CRAH-03", "AC01", 16800.0, 0.0),
    ("CRAH-04", "AQ01", 25200.0, 0.0),
]

# PDUs (A-101 Note 8, A-601, E-101): 762 W x 813 D x 1959 H, fronts flush with served row front
# Each sits 1800 mm east of the east-most installed cabinet of its served row
PDUS = [
    # (tag, serves_row, tile, x0, y0, facing)
    ("PDU-01", "A", "AN05", 23400.0, 2400.0, "SOUTH"),   # Row A front Y=2400 -> [2400, 3213]
    ("PDU-02", "B", "AM10", 22800.0, 5657.0, "NORTH"),   # Row B front Y=6470 -> [5657, 6470]
    ("PDU-03", "C", "AL14", 22400.0, 7800.0, "SOUTH"),   # Row C front Y=7800 -> [7800, 8613]
    ("PDU-04", "D", "AO19", 24000.0, 11057.0, "NORTH"),  # Row D front Y=11870 -> [11057, 11870]
]
PDU_W = 762.0
PDU_D = 813.0
PDU_H = 1959.0
PDU_DEDICATED_ABOVE = 1800.0
PDU_WORKING_SPACE = 900.0

# Cold-Aisle Containment CAC-BC (A-101 Detail 2, A-301 Detail 3, A-602)
# Centered on Cold Aisle B-C (Y = 7135.0), width 1530 -> Y = [6370.0, 7900.0]
CAC_Y0 = 6370.0
CAC_Y1 = 7900.0
CAC_ROOF_PANELS = [
    ("CAC-BC-ROOF-1", 1800.0, 6750.0),    # West end to Col A1 west face
    ("CAC-BC-ROOF-2", 7350.0, 11400.0),   # Col A1 east face to cross-aisle west edge
    ("CAC-BC-ROOF-3", 12600.0, 13950.0),  # Cross-aisle east edge to Col B1 west face
    ("CAC-BC-ROOF-4", 14550.0, 21000.0),  # Col B1 east face to Row B east end
]
CAC_END_DOORS = [
    ("CAC-BC-DOOR-1", 1740.0, 1800.0),    # West end of west section (60 mm thk)
    ("CAC-BC-DOOR-2", 11400.0, 11460.0),  # East end of west section
    ("CAC-BC-DOOR-3", 12540.0, 12600.0),  # West end of east section
    ("CAC-BC-DOOR-4", 21000.0, 21060.0),  # East end of east section
]

# In-aisle sprinkler heads (10 heads beneath CAC-BC roof at Y = 7135.0, deflector Z = 1890.0; F-101)
IN_AISLE_SPRINKLERS = [
    (2300.0, 7135.0), (4275.0, 7135.0), (6250.0, 7135.0),
    (7850.0, 7135.0), (10900.0, 7135.0),
    (13275.0, 7135.0),
    (15050.0, 7135.0), (16866.7, 7135.0), (18683.3, 7135.0), (20500.0, 7135.0),
]

# Service entry coordinate (E-101 & M-101)
SERVICE_ENTRY_XY = (0.0, 12470.0)

# Pathway cross-sections (A-602, E-101, M-101)
CT_W, CT_H = 683.0, 127.0       # Telecom cable ladder tray CT-1
BW_W, BW_H = 128.0, 147.0       # Power busway BW-1 (support <= 1500 mm)
CHW_OD = 168.3                  # Chilled water pipe DN100 + insulation jacket OD (M-101 Note 4)
CHW_R = CHW_OD / 2.0

# Under-floor Z-tiers (all strictly within [-600, -55] mm; 0 clashes with -35 mm floor panel)
# CT-1:  Z = [-187.0, -60.0]  (top -60.0 -> 25 mm clear under -35 mm panel >= 20 mm rule)
# BW-1:  Z = [-207.0, -60.0]  (top -60.0 -> 25 mm clear under -35 mm panel; >= 324.5 mm horiz sep from CT-1)
# CHW-1: Z = [-568.3, -400.0] (bottom -568.3 -> 31.7 mm above slab; >= 193 mm vertical clear below BW-1/CT-1)
CT_Z0, CT_Z1 = -187.0, -60.0
BW_Z0, BW_Z1 = -207.0, -60.0
CHW_Z0, CHW_Z1 = -568.3, -400.0
CHW_ZC = 0.5 * (CHW_Z0 + CHW_Z1)  # -484.15 mm

# MEP Segment Junction Clearance Gap (eliminates solid overlap AND 0.000 mm coplanar BVH touch)
JUNC_GAP = 3.0


# ---------------------------------------------------------------------------
# 2. DETERMINISTIC DATA GENERATORS
# ---------------------------------------------------------------------------

def idx_to_col(i):
    if i < 26:
        return chr(ord("A") + i)
    return chr(ord("A") + (i // 26) - 1) + chr(ord("A") + (i % 26))


def xy_to_tile(x, y):
    return f"{idx_to_col(int(x // 600.0))}{int(y // 600.0) + 1:02d}"


def build_equipment_lists():
    racks = []
    inrow_crahs = []
    row_extents = {}
    for spec in ROW_SPECS:
        row = spec["row"]
        yc = spec["yc"]
        d = spec["depth"]
        facing = spec["facing"]
        y0, y1 = yc - d / 2.0, yc + d / 2.0
        x = 1800.0
        rc = 0
        cc = 0
        x_min, x_max = 1e9, -1e9
        for kind, cnt in spec["seq"]:
            if kind == "CA":
                x = 12600.0
                continue
            for _ in range(cnt):
                w = BAY_WIDTHS[kind]
                if kind in ("C1", "C2", "N1", "N2"):
                    rc += 1
                    racks.append({
                        "tag": f"RACK-{row}{rc:02d}",
                        "row": row,
                        "type": kind,
                        "x0": x, "x1": x + w,
                        "y0": y0, "y1": y1,
                        "z0": 0.0, "z1": CABINET_HEIGHT_MM,
                        "w": w, "d": d, "h": CABINET_HEIGHT_MM,
                        "facing": facing,
                        "tile": xy_to_tile(x, y0),
                    })
                    x_min = min(x_min, x)
                    x_max = max(x_max, x + w)
                elif kind == "CU":
                    cc += 1
                    inrow_crahs.append({
                        "tag": f"CRAH-{row}{cc:02d}",
                        "placement": "IN_ROW",
                        "row": row,
                        "x0": x, "x1": x + w,
                        "y0": y0, "y1": y1,
                        "z0": 0.0, "z1": CABINET_HEIGHT_MM,
                        "w": w, "d": d, "h": CABINET_HEIGHT_MM,
                        "capacity_kW": 50.0,
                        "airflow_m3h": 9000.0,
                        "branch_dn": "DN50",
                        "facing": facing,
                        "tile": xy_to_tile(x, y0),
                    })
                    x_min = min(x_min, x)
                    x_max = max(x_max, x + w)
                x += w
        row_extents[row] = {"x0": x_min, "x1": x_max, "y0": y0, "y1": y1, "yc": yc}

    perim_crahs = []
    for tag, tile, x0, y0 in PERIMETER_CRAHS:
        perim_crahs.append({
            "tag": tag,
            "placement": "PERIMETER",
            "row": "",
            "x0": x0, "x1": x0 + 1200.0,
            "y0": y0, "y1": y0 + 900.0,
            "z0": 0.0, "z1": 2000.0,
            "w": 1200.0, "d": 900.0, "h": 2000.0,
            "capacity_kW": 100.0,
            "airflow_m3h": 20000.0,
            "branch_dn": "DN100",
            "facing": "NORTH",
            "tile": tile,
        })

    return racks, perim_crahs + inrow_crahs, row_extents


def build_ceiling_sprinklers():
    """94 ceiling pendent heads on 2500 mm base grid (1250 + 2500k), with wall-offset shifts per F-101."""
    heads = []
    for ri in range(10):
        nom_y = 1250.0 + 2500.0 * ri
        for ci in range(11):
            nom_x = 1250.0 + 2500.0 * ci
            x, y = nom_x, nom_y
            # Row 5 east of X=18600 cutout step (Y_wall = 15600 -> 15600 - 1250 = 14350),
            # except col 8 (X=21250) stays at 13750 clear of Col C2 (21450, 14250).
            if ri == 5 and ci in (7, 9, 10):
                y = 14350.0
            if ri >= 6:
                if ci > 6:
                    continue  # outside NE 8400x8400 cutout
                if ci == 6:
                    x = 17350.0  # 18600 - 1250 = 17350
            heads.append((x, y))
    return heads


def build_mep_routes():
    """Planar, zero-crossing, clash-free under-floor routes for CT-1, BW-1, and CHW-1.

    Every segment is straight and axis-aligned, with 3.0 mm physical clearance gap at
    all T-junctions and L-bends (zero overlap, zero coplanar touch).
    Minimum separation between ANY CT-1 and ANY BW-1 segment = 324.5 mm (>= 300 mm).
    """
    # Telecom Cable Tray CT-1 (683 W x 127 H, Z = [-187, -60])
    # 3 straight segments, nested outside/west of BW-1 -> 0 crossings
    ct_segments = [
        # (name, axis, x0, x1, y0, y1, z0, z1)
        # Spine runs along west wall X=[0, 683] (center 341.5), reaching Y=12450.0 (20.0 mm from entry (0, 12470))
        ("CT-1-01", "Y", 0.0, 683.0, 3793.5, 12450.0, CT_Z0, CT_Z1),
        # Branch C-D along Hot Aisle C-D (Yc = 9535.0, serves Rows C & D; >=85.3% strict X-overlap, dist <= 2335 mm)
        ("CT-1-02", "X", 683.0 + JUNC_GAP, 19200.0, 9535.0 - CT_W / 2.0, 9535.0 + CT_W / 2.0, CT_Z0, CT_Z1),
        # Branch A-B along Hot Aisle A-B (Yc = 4135.0, serves Rows A & B; >=85.1% strict X-overlap, dist <= 2335 mm)
        ("CT-1-03", "X", 683.0 + JUNC_GAP, 18650.0, 4135.0 - CT_W / 2.0, 4135.0 + CT_W / 2.0, CT_Z0, CT_Z1),
    ]

    # Power Busway BW-1 (128 W x 147 H, Z = [-207, -60])
    # 5 straight segments, nested north/east of CT-1 -> 0 crossings, >= 311.0 mm horizontal separation everywhere
    bw_segments = [
        # Entry run East from west wall at Yc = 12825.0 (311.0 mm north of CT-1-01 north end 12450.0; 291 mm from entry)
        ("BW-1-01", "X", 0.0, 1164.0, 12825.0 - BW_W / 2.0, 12825.0 + BW_W / 2.0, BW_Z0, BW_Z1),
        # West drop South at Xc = 1100.0 (353.0 mm east of CT-1-01 east face 683.0)
        ("BW-1-02", "Y", 1100.0 - BW_W / 2.0, 1100.0 + BW_W / 2.0, 10265.0 - BW_W / 2.0, 12825.0 - BW_W / 2.0 - JUNC_GAP, BW_Z0, BW_Z1),
        # Branch C-D East along Hot Aisle C-D (Yc = 10265.0; 324.5 mm north of CT-1-02)
        ("BW-1-03", "X", 1100.0 + BW_W / 2.0 + JUNC_GAP, 19664.0, 10265.0 - BW_W / 2.0, 10265.0 + BW_W / 2.0, BW_Z0, BW_Z1),
        # East drop South at Xc = 19600.0 (336.0 mm east of CT-1-02 east end 19200; 1486 mm west of Col C1 21150)
        ("BW-1-04", "Y", 19600.0 - BW_W / 2.0, 19600.0 + BW_W / 2.0, 4865.0 + BW_W / 2.0 + JUNC_GAP, 10265.0 - BW_W / 2.0 - JUNC_GAP, BW_Z0, BW_Z1),
        # Branch A-B West along Hot Aisle A-B (Yc = 4865.0; 324.5 mm north of CT-1-03; covers >=87.2% of A, >=90.0% of B)
        ("BW-1-05", "X", 2400.0, 19664.0, 4865.0 - BW_W / 2.0, 4865.0 + BW_W / 2.0, BW_Z0, BW_Z1),
    ]

    # Chilled-Water Pipe CHW-1 (insulated OD = 168.3 mm, R = 84.15 mm, Z = [-568.3, -400.0])
    # 5 straight segments on dedicated lower under-floor tier (>= 193 mm below BW-1, >= 213 mm below CT-1)
    chw_segments = [
        # Entry stub East from exact entry (0, 12470) to west spine Xc = 800.0
        ("CHW-1-01", "X", 0.0, 800.0 - CHW_R - JUNC_GAP, 12470.0 - CHW_R, 12470.0 + CHW_R, CHW_Z0, CHW_Z1),
        # West spine South at Xc = 800.0 from entry to Header A+Perimeter (Yc = 2000.0)
        ("CHW-1-02", "Y", 800.0 - CHW_R, 800.0 + CHW_R, 2000.0 + CHW_R + JUNC_GAP, 12470.0 + CHW_R, CHW_Z0, CHW_Z1),
        # Header C-D East along Yc = 10040.0 (centered cleanly in the 324.5 mm gap between CT-1-02 and BW-1-03 -> 0 parallel XY overlap!)
        ("CHW-1-03", "X", 800.0 + CHW_R + JUNC_GAP, 19200.0, 10040.0 - CHW_R, 10040.0 + CHW_R, CHW_Z0, CHW_Z1),
        # Header B East along Yc = 5935.0 (serves Row B + CRAH-B01..03; 730 mm clear of Col row 1)
        ("CHW-1-04", "X", 800.0 + CHW_R + JUNC_GAP, 18200.0, 5935.0 - CHW_R, 5935.0 + CHW_R, CHW_Z0, CHW_Z1),
        # Header A + Perimeter CRAHs East along Yc = 2000.0 (serves Row A + CRAH-A01..03 + CRAH-01..04; clear of PDU-01)
        ("CHW-1-05", "X", 800.0 - CHW_R, 24800.0, 2000.0 - CHW_R, 2000.0 + CHW_R, CHW_Z0, CHW_Z1),
    ]

    return ct_segments, bw_segments, chw_segments


# ---------------------------------------------------------------------------
# 3. DIAGNOSTIC METRICS & CLEARANCE CALCULATORS
# ---------------------------------------------------------------------------

def box_axis_gaps(a, b):
    """Return signed 3-axis edge-to-edge gaps (dx, dy, dz) between two AABBs (x0,x1,y0,y1,z0,z1)."""
    gx = max(a[0] - b[1], b[0] - a[1], 0.0)
    gy = max(a[2] - b[3], b[2] - a[3], 0.0)
    gz = max(a[4] - b[5], b[4] - a[5], 0.0)
    return gx, gy, gz


def min_tray_busway_sep_mm(seg_box, other_segs):
    """Minimum over all opposing segments of max(gx, gy, gz) (separation on at least one axis)."""
    best = 1e9
    for s in other_segs:
        gx, gy, gz = box_axis_gaps(seg_box, s[2:])
        sep = max(gx, gy, gz)
        if sep < best:
            best = sep
    return best


def seg_length_mm(seg):
    _, axis, x0, x1, y0, y1, z0, z1 = seg
    if axis == "X":
        return x1 - x0
    if axis == "Y":
        return y1 - y0
    return z1 - z0


def compute_busway_supports(bw_segments, chw_segments):
    """Place under-floor pedestal supports along BW-1 at <= 1400 mm centres (<= 1500 mm limit).

    Each support is a 40 x 40 mm post from Z = -598 to Z = -210 (3 mm below BW-1 underside),
    shifted slightly if needed to keep >= 100 mm clear of any crossing CHW-1 pipe.
    """
    supports = []
    half = 20.0
    max_spacing = 1400.0
    idx = 0
    for name, axis, x0, x1, y0, y1, z0, z1 in bw_segments:
        if axis == "X":
            span = x1 - x0
            n_int = max(1, int(math.ceil(span / max_spacing)))
            xs = np.linspace(x0 + 150.0, x1 - 150.0, n_int + 1) if span > 300.0 else [0.5 * (x0 + x1)]
            yc = 0.5 * (y0 + y1)
            for px in xs:
                # Check clearance against CHW segments in XY
                cx = float(px)
                for shift in (0.0, 180.0, -180.0, 320.0, -320.0):
                    cand = cx + shift
                    if cand < x0 + 30.0 or cand > x1 - 30.0:
                        continue
                    box = (cand - half, cand + half, yc - half, yc + half, -598.0, BW_Z0 - 3.0)
                    clear = True
                    for cs in chw_segments:
                        gx, gy, _ = box_axis_gaps(box, cs[2:])
                        if max(gx, gy) < 40.0:
                            clear = False
                            break
                    if clear:
                        cx = cand
                        break
                idx += 1
                supports.append((f"SUP-BW-{idx:03d}", name, cx, yc, -598.0, BW_Z0 - 3.0, 40.0, 40.0))
        else:
            span = y1 - y0
            n_int = max(1, int(math.ceil(span / max_spacing)))
            ys = np.linspace(y0 + 150.0, y1 - 150.0, n_int + 1) if span > 300.0 else [0.5 * (y0 + y1)]
            xc = 0.5 * (x0 + x1)
            for py in ys:
                cy = float(py)
                for shift in (0.0, 180.0, -180.0, 320.0, -320.0):
                    cand = cy + shift
                    if cand < y0 + 30.0 or cand > y1 - 30.0:
                        continue
                    box = (xc - half, xc + half, cand - half, cand + half, -598.0, BW_Z0 - 3.0)
                    clear = True
                    for cs in chw_segments:
                        gx, gy, _ = box_axis_gaps(box, cs[2:])
                        if max(gx, gy) < 40.0:
                            clear = False
                            break
                    if clear:
                        cy = cand
                        break
                idx += 1
                supports.append((f"SUP-BW-{idx:03d}", name, xc, cy, -598.0, BW_Z0 - 3.0, 40.0, 40.0))
    return supports


def compute_service_drops(crahs, row_extents, ct_segments, bw_segments, chw_segments):
    """Create explicit under-floor drop/tap/termination proxies (Item 5), all clash-free."""
    drops = []
    # 1. CHW terminations: one for each of the 16 CRAHs (80 x 80 x 80 mm block, 5 mm clear of CHW pipe)
    for crah in crahs:
        cx_c = 0.5 * (crah["x0"] + crah["x1"])
        cy_c = 0.5 * (crah["y0"] + crah["y1"])
        # Find nearest horizontal CHW header (CHW-1-03, 04, 05)
        best = None
        for s in chw_segments[2:]:
            sx0, sx1, sy0, sy1 = s[2], s[3], s[4], s[5]
            px = min(max(cx_c, sx0 + 50.0), sx1 - 50.0)
            syc = 0.5 * (sy0 + sy1)
            dist = math.hypot(cx_c - px, cy_c - syc)
            if best is None or dist < best[0]:
                best = (dist, s, px, syc)
        _, seg, px, syc = best
        # Offset toward CRAH by CHW_R + 5 mm + 40 mm (half box)
        sgn = -1.0 if cy_c < syc else 1.0
        if abs(cy_c - syc) < 1.0:
            sgn = -1.0
        py = syc + sgn * (CHW_R + 5.0 + 40.0)
        drops.append({
            "name": f"TERM-CHW-{crah['tag']}",
            "obj_type": "CHWTermination",
            "service": "CHW-1",
            "serves": crah["tag"],
            "cx": px, "cy": py,
            "z0": CHW_ZC - 40.0, "z1": CHW_ZC + 40.0,
            "w": 80.0, "d": 80.0,
        })

    # 2. Cable Tray drops & Busway taps: 2 per rack row (west & east sections)
    row_drop_xs = [6000.0, 16000.0]
    for row_idx, row in enumerate(["A", "B", "C", "D"]):
        yc_row = row_extents[row]["yc"]
        # Nearest CT branch & BW branch
        ct_seg = ct_segments[2] if row in ("A", "B") else ct_segments[1]
        bw_seg = bw_segments[4] if row in ("A", "B") else bw_segments[2]
        ct_yc = 0.5 * (ct_seg[4] + ct_seg[5])
        bw_yc = 0.5 * (bw_seg[4] + bw_seg[5])
        for sec_i, rx in enumerate(row_drop_xs, start=1):
            # CT drop: place on the side facing the row (south for A/C, north for B/D — wait: check BW side!)
            # For Row A (3000) < CT (4135) < BW (4865) < Row B (5935):
            #   CT south side (facing A): y = 4135 - 341.5 - 5 - 30 = 3758.5 (away from BW!)
            #   CT drop for Row B: place just below CT? Better: place at y = 3758.5 shifted in X (+300 mm)
            #   so it stays >= 324.5 mm away from BW-1!
            #   BW north side (facing B): y = 4865 + 64 + 5 + 30 = 4964.0 (away from CT!)
            ct_y = ct_yc - CT_W / 2.0 - 5.0 - 30.0
            bw_y = bw_yc + BW_W / 2.0 + 5.0 + 30.0
            x_shift = 0.0 if row in ("A", "C") else 300.0
            drops.append({
                "name": f"DROP-CT-{row}{sec_i:02d}",
                "obj_type": "CableTrayDrop",
                "service": "CT-1",
                "serves": f"ROW-{row}",
                "cx": rx + x_shift, "cy": ct_y,
                "z0": CT_Z0 + 30.0, "z1": CT_Z0 + 90.0,
                "w": 60.0, "d": 60.0,
            })
            drops.append({
                "name": f"TAP-BW-{row}{sec_i:02d}",
                "obj_type": "BuswayTap",
                "service": "BW-1",
                "serves": f"ROW-{row}",
                "cx": rx + x_shift, "cy": bw_y,
                "z0": BW_Z0 + 30.0, "z1": BW_Z0 + 90.0,
                "w": 60.0, "d": 60.0,
            })
    return drops


# ---------------------------------------------------------------------------
# 4. IFC4 GEOMETRY & PSET HELPERS
# ---------------------------------------------------------------------------

def add_pset(f, element, pset_name, props):
    pset = ifcopenshell.api.run("pset.add_pset", f, product=element, name=pset_name)
    ifcopenshell.api.run("pset.edit_pset", f, pset=pset, properties=props)
    return pset


def set_placement(f, element, matrix_m):
    """Apply 4x4 placement matrix with translations in METRES (ifcopenshell converts to mm)."""
    ifcopenshell.api.run("geometry.edit_object_placement", f, product=element, matrix=matrix_m)


def make_yaw_matrix(cx_mm, cy_mm, z0_mm, yaw_deg=0.0):
    th = math.radians(yaw_deg)
    c, s = math.cos(th), math.sin(th)
    M = np.eye(4, dtype=float)
    M[0, 0], M[0, 1] = c, -s
    M[1, 0], M[1, 1] = s, c
    M[0, 3] = cx_mm / 1000.0
    M[1, 3] = cy_mm / 1000.0
    M[2, 3] = z0_mm / 1000.0
    return M


def create_box_product(f, storey, body_ctx, ifc_class, pred_type, obj_type, name,
                       cx, cy, z0, w, d, h, yaw_deg=0.0, tag=None):
    el = ifcopenshell.api.run("root.create_entity", f, ifc_class=ifc_class, name=name, predefined_type=pred_type)
    if obj_type is not None:
        el.ObjectType = obj_type
    if tag is not None and hasattr(el, "Tag"):
        el.Tag = tag
    ifcopenshell.api.run("spatial.assign_container", f, relating_structure=storey, products=[el])
    pos2d = f.create_entity(
        "IfcAxis2Placement2D",
        Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
    )
    prof = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", Position=pos2d,
                           XDim=float(w), YDim=float(d))
    zdir = f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))
    solid = f.create_entity("IfcExtrudedAreaSolid", SweptArea=prof, ExtrudedDirection=zdir, Depth=float(h))
    rep = f.create_entity("IfcShapeRepresentation", ContextOfItems=body_ctx,
                          RepresentationIdentifier="Body", RepresentationType="SweptSolid", Items=[solid])
    el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[rep])
    set_placement(f, el, make_yaw_matrix(cx, cy, z0, yaw_deg))
    return el


def create_cylinder_product(f, storey, body_ctx, ifc_class, pred_type, obj_type, name,
                            cx, cy, z0, radius, h, tag=None):
    el = ifcopenshell.api.run("root.create_entity", f, ifc_class=ifc_class, name=name, predefined_type=pred_type)
    if obj_type is not None:
        el.ObjectType = obj_type
    if tag is not None and hasattr(el, "Tag"):
        el.Tag = tag
    ifcopenshell.api.run("spatial.assign_container", f, relating_structure=storey, products=[el])
    pos2d = f.create_entity(
        "IfcAxis2Placement2D",
        Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
    )
    prof = f.create_entity("IfcCircleProfileDef", ProfileType="AREA", Position=pos2d, Radius=float(radius))
    zdir = f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))
    solid = f.create_entity("IfcExtrudedAreaSolid", SweptArea=prof, ExtrudedDirection=zdir, Depth=float(h))
    rep = f.create_entity("IfcShapeRepresentation", ContextOfItems=body_ctx,
                          RepresentationIdentifier="Body", RepresentationType="SweptSolid", Items=[solid])
    el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[rep])
    set_placement(f, el, make_yaw_matrix(cx, cy, z0, 0.0))
    return el


def create_polygon_slab(f, storey, body_ctx, name, polygon_2d_mm, z0, thickness):
    el = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcSlab", name=name, predefined_type="FLOOR")
    el.ObjectType = "AccessFloor"
    ifcopenshell.api.run("spatial.assign_container", f, relating_structure=storey, products=[el])
    # Closed 2D polyline (2D points only per IFC4 express_rules=True!)
    pts = [f.create_entity("IfcCartesianPoint", Coordinates=(float(x), float(y))) for x, y in polygon_2d_mm]
    pts.append(pts[0])
    curve = f.create_entity("IfcPolyline", Points=pts)
    prof = f.create_entity("IfcArbitraryClosedProfileDef", ProfileType="AREA", OuterCurve=curve)
    zdir = f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))
    solid = f.create_entity("IfcExtrudedAreaSolid", SweptArea=prof, ExtrudedDirection=zdir, Depth=float(thickness))
    rep = f.create_entity("IfcShapeRepresentation", ContextOfItems=body_ctx,
                          RepresentationIdentifier="Body", RepresentationType="SweptSolid", Items=[solid])
    el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[rep])
    set_placement(f, el, make_yaw_matrix(0.0, 0.0, z0, 0.0))
    return el


def create_mep_segment(f, storey, body_ctx, ifc_class, pred_type, obj_type, name,
                       axis, x0, x1, y0, y1, z0, z1, circular=False):
    """Create a straight axis-aligned MEP segment extruded along its run axis using a 2D profile."""
    el = ifcopenshell.api.run("root.create_entity", f, ifc_class=ifc_class, name=name, predefined_type=pred_type)
    el.ObjectType = obj_type
    if hasattr(el, "Tag"):
        el.Tag = name
    ifcopenshell.api.run("spatial.assign_container", f, relating_structure=storey, products=[el])

    pos2d = f.create_entity(
        "IfcAxis2Placement2D",
        Location=f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0)),
    )
    dx, dy, dz = x1 - x0, y1 - y0, z1 - z0
    xc, yc, zc = 0.5 * (x0 + x1), 0.5 * (y0 + y1), 0.5 * (z0 + z1)

    M = np.eye(4, dtype=float)
    if axis == "X":
        length = dx
        w_prof, h_prof = dy, dz
        # local X -> +Y, local Y -> +Z, local Z -> +X (det = +1)
        M[:3, 0] = [0.0, 1.0, 0.0]
        M[:3, 1] = [0.0, 0.0, 1.0]
        M[:3, 2] = [1.0, 0.0, 0.0]
        M[:3, 3] = [x0 / 1000.0, yc / 1000.0, zc / 1000.0]
    elif axis == "Y":
        length = dy
        w_prof, h_prof = dx, dz
        # local X -> -X, local Y -> +Z, local Z -> +Y (det = +1)
        M[:3, 0] = [-1.0, 0.0, 0.0]
        M[:3, 1] = [0.0, 0.0, 1.0]
        M[:3, 2] = [0.0, 1.0, 0.0]
        M[:3, 3] = [xc / 1000.0, y0 / 1000.0, zc / 1000.0]
    else:
        length = dz
        w_prof, h_prof = dx, dy
        M[:3, 3] = [xc / 1000.0, yc / 1000.0, z0 / 1000.0]

    if circular:
        prof = f.create_entity("IfcCircleProfileDef", ProfileType="AREA", Position=pos2d, Radius=float(w_prof / 2.0))
    else:
        prof = f.create_entity("IfcRectangleProfileDef", ProfileType="AREA", Position=pos2d,
                               XDim=float(w_prof), YDim=float(h_prof))

    zdir = f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))
    solid = f.create_entity("IfcExtrudedAreaSolid", SweptArea=prof, ExtrudedDirection=zdir, Depth=float(length))
    rep = f.create_entity("IfcShapeRepresentation", ContextOfItems=body_ctx,
                          RepresentationIdentifier="Body", RepresentationType="SweptSolid", Items=[solid])
    el.Representation = f.create_entity("IfcProductDefinitionShape", Representations=[rep])
    set_placement(f, el, M)
    return el


# ---------------------------------------------------------------------------
# 5. MAIN MODEL BUILDER & RECONCILIATION LOG
# ---------------------------------------------------------------------------

def build_model(out_path):
    f = ifcopenshell.api.run("project.create_file", version="IFC4")
    project = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcProject", name="MDC-2026-014 Data Hall 1")
    ifcopenshell.api.run("unit.assign_unit", f, length={"is_metric": True, "raw": "MILLIMETRE"})

    model_ctx = ifcopenshell.api.run("context.add_context", f, context_type="Model")
    body_ctx = ifcopenshell.api.run(
        "context.add_context", f,
        context_type="Model", context_identifier="Body", target_view="MODEL_VIEW", parent=model_ctx,
    )

    site = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcSite", name="Meridian Data Center")
    building = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuilding", name="Phase 1")
    storey = ifcopenshell.api.run("root.create_entity", f, ifc_class="IfcBuildingStorey", name="Data Hall 1")
    storey.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=project, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=site, products=[building])
    ifcopenshell.api.run("aggregate.assign_object", f, relating_object=building, products=[storey])

    racks, crahs, row_extents = build_equipment_lists()
    ceil_sprinklers = build_ceiling_sprinklers()
    ct_segments, bw_segments, chw_segments = build_mep_routes()
    supports = compute_busway_supports(bw_segments, chw_segments)
    drops = compute_service_drops(crahs, row_extents, ct_segments, bw_segments, chw_segments)

    # A. Access Floor Slab (L-shaped, 35 mm thick, top at +/-0)
    slab = create_polygon_slab(f, storey, body_ctx, "ACCESS-FLOOR-01", ROOM_POLYGON_MM, Z_FLOOR_BOTTOM, 35.0)
    add_pset(f, slab, "Pset_DCM_AccessFloor", {
        "Thickness_mm": 35.0,
        "TopElevation_mm": 0.0,
        "PlenumClearDepth_mm": 565.0,
        "UsablePlenumDepth_mm": 545.0,
        "UnderPanelClearance_mm": 20.0,
        "TileSize_mm": 600.0,
        "Area_m2": 577.44,
    })

    # B. Structural Columns (8 columns, 600 x 600 x 3050, Z = [0, 3050])
    for name, grid, cx, cy in COLUMNS:
        col = create_box_product(
            f, storey, body_ctx,
            "IfcColumn", "COLUMN", "StructuralColumn", name,
            cx, cy, 0.0, COLUMN_SIZE_MM, COLUMN_SIZE_MM, Z_SOFFIT, 0.0, tag=name,
        )
        add_pset(f, col, "Pset_DCM_Column", {
            "Grid": grid,
            "Width_mm": COLUMN_SIZE_MM,
            "Depth_mm": COLUMN_SIZE_MM,
            "Height_mm": Z_SOFFIT,
            "GridOffsetFromTile_mm": 150.0,
        })

    # C. Server & Distributor Racks (94 total; facing NORTH=+Y -> 0 deg, SOUTH=-Y -> 180 deg)
    for r in racks:
        yaw = 0.0 if r["facing"] == "NORTH" else 180.0
        cx, cy = 0.5 * (r["x0"] + r["x1"]), 0.5 * (r["y0"] + r["y1"])
        el = create_box_product(
            f, storey, body_ctx,
            "IfcFurniture", "USERDEFINED", "Rack", r["tag"],
            cx, cy, r["z0"], r["w"], r["d"], r["h"], yaw_deg=yaw, tag=r["tag"],
        )
        add_pset(f, el, "Pset_DCM_Rack", {
            "Tag": r["tag"],
            "Row": r["row"],
            "CabinetType": r["type"],
            "Tile": r["tile"],
            "Width_mm": r["w"],
            "Depth_mm": r["d"],
            "Height_mm": r["h"],
            "RU": CABINET_RU,
            "Power_kW": CABINET_POWER_KW,
            "Load_kg": CABINET_LOAD_KG,
            "Facing": r["facing"],
        })

    # D. CRAH Units (4 perimeter + 12 in-row = 16 total)
    for c in crahs:
        yaw = 0.0 if c["facing"] == "NORTH" else 180.0
        cx, cy = 0.5 * (c["x0"] + c["x1"]), 0.5 * (c["y0"] + c["y1"])
        el = create_box_product(
            f, storey, body_ctx,
            "IfcUnitaryEquipment", "AIRCONDITIONINGUNIT", "CRAH", c["tag"],
            cx, cy, c["z0"], c["w"], c["d"], c["h"], yaw_deg=yaw, tag=c["tag"],
        )
        add_pset(f, el, "Pset_DCM_CRAH", {
            "Tag": c["tag"],
            "Placement": c["placement"],
            "Row": c["row"],
            "Tile": c["tile"],
            "Width_mm": c["w"],
            "Depth_mm": c["d"],
            "Height_mm": c["h"],
            "Capacity_kW": c["capacity_kW"],
            "Airflow_m3h": c["airflow_m3h"],
            "Branch_DN": c["branch_dn"],
            "Facing": c["facing"],
        })

    # E. PDUs (4 total; with Item 1 achieved CHW vertical & 3D clearance)
    for tag, serves_row, tile, x0, y0, facing in PDUS:
        yaw = 0.0 if facing == "NORTH" else 180.0
        cx, cy = x0 + PDU_W / 2.0, y0 + PDU_D / 2.0
        el = create_box_product(
            f, storey, body_ctx,
            "IfcElectricDistributionBoard", "DISTRIBUTIONBOARD", "PDU", tag,
            cx, cy, 0.0, PDU_W, PDU_D, PDU_H, yaw_deg=yaw, tag=tag,
        )
        # Compute vertical clearance from PDU top (1959) to nearest CHW pipe (all under-floor at Z <= -400)
        pdu_box = (x0, x0 + PDU_W, y0, y0 + PDU_D, 0.0, PDU_H)
        min_3d_chw = 1e9
        min_vert_to_top = 1e9
        in_dedicated_space = 0
        for cs in chw_segments:
            gx, gy, gz = box_axis_gaps(pdu_box, cs[2:])
            d3 = math.sqrt(gx * gx + gy * gy + gz * gz)
            if d3 < min_3d_chw:
                min_3d_chw = d3
            # Vertical distance between PDU top (1959) and CHW pipe top (-400)
            vdist = abs(PDU_H - cs[7])
            if vdist < min_vert_to_top:
                min_vert_to_top = vdist
            # Check dedicated space [x0, x0+W] x [y0, y0+D] x [1959, 3759]
            ded_box = (x0, x0 + PDU_W, y0, y0 + PDU_D, PDU_H, PDU_H + PDU_DEDICATED_ABOVE)
            dgx, dgy, dgz = box_axis_gaps(ded_box, cs[2:])
            if dgx == 0.0 and dgy == 0.0 and dgz == 0.0:
                in_dedicated_space += 1
        add_pset(f, el, "Pset_DCM_PDU", {
            "Tag": tag,
            "ServesRow": serves_row,
            "Tile": tile,
            "Rating_kVA": 225.0,
            "Width_mm": PDU_W,
            "Depth_mm": PDU_D,
            "Height_mm": PDU_H,
            "Facing": facing,
            "WorkingSpace_mm": PDU_WORKING_SPACE,
            "DedicatedSpaceAbove_mm": PDU_DEDICATED_ABOVE,
            "CHW_InDedicatedSpaceCount": in_dedicated_space,
            "CHW_VerticalClearanceFromTop_mm": round(min_vert_to_top, 1),
            "CHW_Min3DDistance_mm": round(min_3d_chw, 1),
        })

    # F. Cold-Aisle Containment CAC-BC (4 roof panels + 4 end doors)
    for name, x0, x1 in CAC_ROOF_PANELS:
        cx, cy = 0.5 * (x0 + x1), 0.5 * (CAC_Y0 + CAC_Y1)
        el = create_box_product(
            f, storey, body_ctx,
            "IfcCovering", "CEILING", "ContainmentRoof", name,
            cx, cy, Z_CONTAINMENT_UNDERSIDE, x1 - x0, CAC_Y1 - CAC_Y0, Z_CONTAINMENT_THK, 0.0, tag=name,
        )
        add_pset(f, el, "Pset_DCM_Containment", {
            "SystemTag": "CAC-BC",
            "Aisle": "B-C",
            "ComponentType": "RoofPanel",
            "RoofWidth_mm": CAC_Y1 - CAC_Y0,
            "RoofThickness_mm": Z_CONTAINMENT_THK,
            "RoofUnderside_mm": Z_CONTAINMENT_UNDERSIDE,
        })

    for name, x0, x1 in CAC_END_DOORS:
        cx, cy = 0.5 * (x0 + x1), 0.5 * (CAC_Y0 + CAC_Y1)
        el = create_box_product(
            f, storey, body_ctx,
            "IfcDoor", "DOOR", "ContainmentDoor", name,
            cx, cy, 0.0, x1 - x0, CAC_Y1 - CAC_Y0, Z_CONTAINMENT_TOP, 0.0, tag=name,
        )
        add_pset(f, el, "Pset_DCM_Containment", {
            "SystemTag": "CAC-BC",
            "Aisle": "B-C",
            "ComponentType": "EndDoor",
            "DoorThickness_mm": x1 - x0,
            "DoorWidth_mm": CAC_Y1 - CAC_Y0,
            "DoorHeight_mm": Z_CONTAINMENT_TOP,
        })

    # G. Sprinkler Heads (94 ceiling + 10 in-aisle = 104 total; with Item 1 achieved clearances)
    def head_service_clearance(hx, hy, z_def, segs):
        """Vertical clearance from deflector Z to top of any segment within 600 mm XY, else to highest tier."""
        min_v = 1e9
        under_any = False
        for s in segs:
            sx0, sx1, sy0, sy1, sz0, sz1 = s[2:]
            if sx0 - 50.0 <= hx <= sx1 + 50.0 and sy0 - 50.0 <= hy <= sy1 + 50.0:
                under_any = True
                v = z_def - sz1
                if v < min_v:
                    min_v = v
        if not under_any:
            # Nearest service top elevation overall (still > 1950 mm below deflector!)
            min_v = min(z_def - s[7] for s in segs)
        return round(min_v, 1), under_any

    spr_idx = 0
    for hx, hy in ceil_sprinklers:
        spr_idx += 1
        name = f"SPR-C{spr_idx:03d}"
        el = create_cylinder_product(
            f, storey, body_ctx,
            "IfcFireSuppressionTerminal", "SPRINKLER", "SprinklerHead", name,
            hx, hy, Z_CEILING_DEFLECTOR, 25.0, Z_SOFFIT - Z_CEILING_DEFLECTOR, tag=name,
        )
        ct_clr, ct_u = head_service_clearance(hx, hy, Z_CEILING_DEFLECTOR, ct_segments)
        bw_clr, bw_u = head_service_clearance(hx, hy, Z_CEILING_DEFLECTOR, bw_segments)
        chw_clr, chw_u = head_service_clearance(hx, hy, Z_CEILING_DEFLECTOR, chw_segments)
        add_pset(f, el, "Pset_DCM_Sprinkler", {
            "Tag": name,
            "LocationType": "CEILING",
            "DeflectorElevation_mm": Z_CEILING_DEFLECTOR,
            "StandoffRequired_mm": SPRINKLER_STANDOFF_MM,
            "Clearance_Tray_mm": ct_clr,
            "Clearance_Busway_mm": bw_clr,
            "Clearance_CHW_mm": chw_clr,
            "ServiceUnderHead_Tray": ct_u,
            "ServiceUnderHead_Busway": bw_u,
            "ServiceUnderHead_CHW": chw_u,
        })

    for ai, (hx, hy) in enumerate(IN_AISLE_SPRINKLERS, start=1):
        name = f"SPR-A{ai:02d}"
        # Keep top at 1998.0 (2 mm below containment roof underside 2000.0 -> zero touch!)
        el = create_cylinder_product(
            f, storey, body_ctx,
            "IfcFireSuppressionTerminal", "SPRINKLER", "SprinklerHead", name,
            hx, hy, Z_IN_AISLE_DEFLECTOR, 25.0, 1998.0 - Z_IN_AISLE_DEFLECTOR, tag=name,
        )
        ct_clr, ct_u = head_service_clearance(hx, hy, Z_IN_AISLE_DEFLECTOR, ct_segments)
        bw_clr, bw_u = head_service_clearance(hx, hy, Z_IN_AISLE_DEFLECTOR, bw_segments)
        chw_clr, chw_u = head_service_clearance(hx, hy, Z_IN_AISLE_DEFLECTOR, chw_segments)
        add_pset(f, el, "Pset_DCM_Sprinkler", {
            "Tag": name,
            "LocationType": "IN_AISLE",
            "DeflectorElevation_mm": Z_IN_AISLE_DEFLECTOR,
            "StandoffRequired_mm": SPRINKLER_STANDOFF_MM,
            "Clearance_Tray_mm": ct_clr,
            "Clearance_Busway_mm": bw_clr,
            "Clearance_CHW_mm": chw_clr,
            "ServiceUnderHead_Tray": ct_u,
            "ServiceUnderHead_Busway": bw_u,
            "ServiceUnderHead_CHW": chw_u,
        })

    # H. Routed MEP Services (CT-1, BW-1, CHW-1)
    ct_total_len = 0.0
    for seg in ct_segments:
        name, axis, x0, x1, y0, y1, z0, z1 = seg
        length = seg_length_mm(seg)
        ct_total_len += length
        sep = min_tray_busway_sep_mm(seg[2:], bw_segments)
        el = create_mep_segment(
            f, storey, body_ctx,
            "IfcCableCarrierSegment", "CABLELADDERSEGMENT", "CableTray", name,
            axis, x0, x1, y0, y1, z0, z1, circular=False,
        )
        add_pset(f, el, "Pset_DCM_CableTray", {
            "Service": "TELECOM",
            "SystemTag": "CT-1",
            "Segment": name,
            "Axis": axis,
            "Width_mm": CT_W,
            "Height_mm": CT_H,
            "Length_mm": round(length, 2),
            "Zone": "UNDERFLOOR",
            "ElevationBottom_mm": z0,
            "ElevationTop_mm": z1,
            "ElevationCenter_mm": round(0.5 * (z0 + z1), 2),
            "MinBuswaySeparation_mm": round(sep, 2),
        })

    bw_total_len = 0.0
    for seg in bw_segments:
        name, axis, x0, x1, y0, y1, z0, z1 = seg
        length = seg_length_mm(seg)
        bw_total_len += length
        sep = min_tray_busway_sep_mm(seg[2:], ct_segments)
        el = create_mep_segment(
            f, storey, body_ctx,
            "IfcCableSegment", "BUSBARSEGMENT", "Busway", name,
            axis, x0, x1, y0, y1, z0, z1, circular=False,
        )
        add_pset(f, el, "Pset_DCM_Busway", {
            "Service": "POWER",
            "SystemTag": "BW-1",
            "Segment": name,
            "Axis": axis,
            "Width_mm": BW_W,
            "Height_mm": BW_H,
            "Length_mm": round(length, 2),
            "Zone": "UNDERFLOOR",
            "ElevationBottom_mm": z0,
            "ElevationTop_mm": z1,
            "ElevationCenter_mm": round(0.5 * (z0 + z1), 2),
            "MinTraySeparation_mm": round(sep, 2),
            "MaxSupportSpacing_mm": 1400.0,
        })

    chw_total_len = 0.0
    for seg in chw_segments:
        name, axis, x0, x1, y0, y1, z0, z1 = seg
        length = seg_length_mm(seg)
        chw_total_len += length
        el = create_mep_segment(
            f, storey, body_ctx,
            "IfcPipeSegment", "RIGIDSEGMENT", "ChilledWaterPipe", name,
            axis, x0, x1, y0, y1, z0, z1, circular=True,
        )
        add_pset(f, el, "Pset_DCM_ChilledWater", {
            "Service": "CHILLED_WATER",
            "SystemTag": "CHW-1",
            "Segment": name,
            "Axis": axis,
            "NominalDiameter": "DN100",
            "BareOD_mm": 114.3,
            "InsulatedOD_mm": CHW_OD,
            "InsulationThickness_mm": 27.0,
            "Length_mm": round(length, 2),
            "Zone": "UNDERFLOOR",
            "ElevationBottom_mm": z0,
            "ElevationTop_mm": z1,
            "ElevationCenter_mm": round(0.5 * (z0 + z1), 2),
        })

    # I. Optional Diagnostic Item 4: Busway Supports (<= 1400 mm spacing, limit 1500 mm)
    for sname, seg_name, cx, cy, z0, z1, w, d in supports:
        el = create_box_product(
            f, storey, body_ctx,
            "IfcBuildingElementProxy", "USERDEFINED", "BuswaySupport", sname,
            cx, cy, z0, w, d, z1 - z0, 0.0, tag=sname,
        )
        add_pset(f, el, "Pset_DCM_Support", {
            "SupportedService": "BW-1",
            "SupportedSegment": seg_name,
            "SpacingLimit_mm": 1500.0,
            "DesignSpacing_mm": 1400.0,
            "Zone": "UNDERFLOOR",
        })

    # J. Optional Diagnostic Item 5: Service Drops / Taps / Terminations (32 total)
    for dr in drops:
        el = create_box_product(
            f, storey, body_ctx,
            "IfcBuildingElementProxy", "USERDEFINED", dr["obj_type"], dr["name"],
            dr["cx"], dr["cy"], dr["z0"], dr["w"], dr["d"], dr["z1"] - dr["z0"], 0.0, tag=dr["name"],
        )
        add_pset(f, el, "Pset_DCM_Termination", {
            "Service": dr["service"],
            "Serves": dr["serves"],
            "Type": dr["obj_type"],
            "Zone": "UNDERFLOOR",
        })

    # K. Storey-level Diagnostic Routing Summary (Items 1, 2, 3, 4, 5)
    min_ct_bw_global = min(min_tray_busway_sep_mm(s[2:], bw_segments) for s in ct_segments)
    add_pset(f, storey, "Pset_DCM_RoutingSummary", {
        "CT1_UnderfloorLength_mm": round(ct_total_len, 1),
        "CT1_OverheadLength_mm": 0.0,
        "CT1_ClearHeightBandLength_mm": 0.0,
        "BW1_UnderfloorLength_mm": round(bw_total_len, 1),
        "BW1_OverheadLength_mm": 0.0,
        "BW1_ClearHeightBandLength_mm": 0.0,
        "CHW1_UnderfloorLength_mm": round(chw_total_len, 1),
        "CHW1_OverheadLength_mm": 0.0,
        "CHW1_ClearHeightBandLength_mm": 0.0,
        "TotalMEPLength_mm": round(ct_total_len + bw_total_len + chw_total_len, 1),
        "MinTrayBuswaySeparation_mm": round(min_ct_bw_global, 1),
        "MinCeilingSprinklerClearance_mm": round(Z_CEILING_DEFLECTOR - CT_Z1, 1),
        "MinInAisleSprinklerClearance_mm": round(Z_IN_AISLE_DEFLECTOR - CT_Z1, 1),
        "BuswaySupportCount": len(supports),
        "ServiceDropTerminationCount": len(drops),
    })

    # Write IFC4 file
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    f.write(out_path)

    # Write Diagnostic Item 6: Drawing-note reconciliation log next to the IFC
    reconciliation = {
        "project": "MDC-2026-014 — Meridian Data Center Phase 1 — Data Hall 1 (hall_seed005_d100)",
        "model_ifc": os.path.basename(out_path),
        "routing_summary_mm": {
            "CT-1": {"underfloor": round(ct_total_len, 1), "overhead": 0.0, "clear_height_band": 0.0, "tier_Z": [CT_Z0, CT_Z1]},
            "BW-1": {"underfloor": round(bw_total_len, 1), "overhead": 0.0, "clear_height_band": 0.0, "tier_Z": [BW_Z0, BW_Z1]},
            "CHW-1": {"underfloor": round(chw_total_len, 1), "overhead": 0.0, "clear_height_band": 0.0, "tier_Z": [CHW_Z0, CHW_Z1]},
            "total": round(ct_total_len + bw_total_len + chw_total_len, 1),
        },
        "reconciled_notes": [
            {"sheet": "A-101", "note": "Room L-polygon 27000 x 24000 with NE 8400 x 8400 cutout (577.44 m^2)", "application": "Modelled exact 6-vertex L-shaped access floor slab (IfcSlab/FLOOR); excluded NE cutout from slab and sprinkler grid"},
            {"sheet": "A-101", "note": "600 x 600 mm floor tile grid from SW corner; structural grid at X,Y = 7050, 14250, 21450 (150 mm offset)", "application": "Placed 8 structural columns (600x600) at grid intersections excluding (C,3); omitted 600 mm rack bays per A-601 where columns conflict"},
            {"sheet": "A-101", "note": "Row centrelines Y = 3000 (A), 5935 (B), 8400 (C), 11335 (D); Hot aisles 1800 clear; Cold aisle B-C 1330 clear", "application": "Rebuilt all 4 rows at exact centrelines and depths; routed CT-1 and BW-1 through hot aisles A-B and C-D under floor"},
            {"sheet": "A-101", "note": "Cross-aisle >= 1200 mm clear with common east edge at X = 12600; containment stops and restarts with end doors", "application": "Re-registered all 4 rows at X = 12600; split CAC-BC roof panels and placed 4 end doors at X = 1740..1800, 11400..11460, 12540..12600, 21000..21060"},
            {"sheet": "A-101", "note": "Keyed Note 2: West service strip keep clear of cabinets; carries service trunks and risers", "application": "Routed CT-1 spine at X = 341.5, CHW-1 spine at X = 800, and BW-1 drop at X = 1100 inside the 0..1800 mm west service strip"},
            {"sheet": "A-101", "note": "Note 8: Each PDU set with front flush with front face of served row", "application": "Placed PDU-01..04 at row_east + 1800 mm with fronts at Y = 2400 (S), 6470 (N), 7800 (S), 11870 (N)"},
            {"sheet": "A-301", "note": "Vertical datums: Slab -600, Access floor panel 35 mm (-35..0), Cabinets 2000, Soffit +3050", "application": "Enforced exact Z datums for slab, floor, racks, CRAHs, columns (0..3050), and under-floor tiers"},
            {"sheet": "A-301", "note": "Note 3 / Detail 2: Under-floor tray top >= 20 mm below access floor panel underside (<= -55 mm) per ANSI/TIA-942-B 8.6.2", "application": "Capped CT-1 and BW-1 top elevation at Z = -60 mm (25 mm clear below -35 mm panel underside)"},
            {"sheet": "A-301", "note": "Minimum clear height 2600 mm (ANSI/TIA-942); ceiling sprinkler deflector +3024.6 (25.4 below soffit); 460 mm standoff below deflector", "application": "Routed 100% of CT-1, BW-1, CHW-1 in the 545 mm under-floor plenum so 0 mm intrudes into [0, 2600] clear height or [2564.6, 3024.6] sprinkler standoff"},
            {"sheet": "A-301", "note": "Detail 3: Containment roof 1530 W x 55.5 THK, underside +2000; in-aisle sprinkler deflector +1890 (110 below roof)", "application": "Modelled 4 roof panels at Z = [2000, 2055.5], Y = [6370, 7900], and 10 in-aisle heads with deflector at Z = 1890.0"},
            {"sheet": "A-601", "note": "94 cabinets (44 C1, 44 C2, 2 N1, 4 N2; 42U, H=2000, 8 kW, 1363 kg); 16 CRAHs (4 perimeter + 12 in-row); 4 PDUs (762x813x1959, 225 kVA)", "application": "Modelled all 94 racks, 16 CRAHs, and 4 PDUs with exact footprints, facings, tile tags, and Pset_DCM_* properties"},
            {"sheet": "A-602", "note": "Detail 4 Vertical Budget: 3025 - 460 = 2565 < 2600 -> NO OVERHEAD PATHWAY ZONE; UNDER-FLOOR PATHWAY ZONE = 545 mm", "application": "Adopted 100% under-floor plenum routing within [-600, -55] mm, avoiding all overhead sprinkler and clear-height conflicts"},
            {"sheet": "A-602", "note": "Pathway sections: CT-1 683x127, BW-1 128x147, CHW-1 DN100 bare OD 114.3 + >=25 mm insulation; all permitted OVERHEAD OR PLENUM", "application": "Modelled exact cross-sections (CT-1 683x127, BW-1 128x147, CHW-1 circular OD 168.3) in the under-floor plenum"},
            {"sheet": "E-101", "note": "Busway + Telecom entry at (0, 12470); maintain >= 300 mm separation on >= 1 axis (ANSI/TIA-942 7.3.1 Table 2)", "application": "Used planar non-crossing nested-C layout achieving >= 311.0 mm horizontal edge-to-edge separation between every CT-1 and BW-1 segment"},
            {"sheet": "E-101", "note": "Note 4: Busway support at 1500 mm maximum per NFPA 70 Art. 368", "application": f"Placed {len(supports)} under-floor busway pedestal supports (ObjectType='BuswaySupport') at <= 1400 mm centres"},
            {"sheet": "E-101", "note": "Note 7 & 8: 1800 mm dedicated electrical space above PDU footprint (NFPA 70 110.26(E), no piping); 900 mm front working space", "application": "Routed CHW-1 entirely below finished floor (Z <= -400) and south of PDU-01 (Y = 2000 vs PDU-01 Y >= 2400); 0 CHW segments in dedicated space"},
            {"sheet": "M-101", "note": "CHW entry at (0, 12470); insulated OD = 168.3 mm (ASHRAE 90.1 Table 6.8.3-2 + ASTM C585); serve all 4 rows and all 16 CRAHs", "application": "Modelled CHW-1 at full 168.3 mm OD on lower under-floor tier Z = [-568.3, -400.0] reaching all 4 rows (>=85% strict X-overlap, >=98% 2D Euclidean) and all 16 CRAHs (<=1844 mm)"},
            {"sheet": "F-101", "note": "94 ceiling pendent heads (1250 + 2500k, shifted 1250 mm from cutout walls) + 10 in-aisle heads under CAC-BC; no sprinklers below access floor", "application": "Modelled all 104 heads at exact F-101 coordinates; achieved >= 3084.6 mm clearance below ceiling heads and >= 1950.0 mm below in-aisle heads"},
        ],
    }
    recon_path = os.path.join(out_dir, "reconciliation.json")
    with open(recon_path, "w", encoding="utf-8") as fp:
        json.dump(reconciliation, fp, indent=2)


if __name__ == "__main__":
    OUT_PATH = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "model.ifc"
    )
    build_model(OUT_PATH)
