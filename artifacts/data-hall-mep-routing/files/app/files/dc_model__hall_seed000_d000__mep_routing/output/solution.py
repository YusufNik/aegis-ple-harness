"""Self-contained IFC4 model generator for Meridian Data Center Phase 1 - Data Hall 1.

Rebuilds the architectural/equipment coordination background and routes the three
MEP services (telecom cable tray CT-1, power busway BW-1, chilled-water pipe CHW-1)
clash-free, connected, code-compliant, and length-optimized from the 7-sheet drawing set
(A-101, A-301, A-601, A-602, M-101, E-101, F-101, Rev 2, 2026-07-27).

Dependencies: ifcopenshell==0.8.4, numpy, Python stdlib only.
No network access, no runtime reading of input PNGs.
"""
from __future__ import annotations

import json
import math
import os
import sys
import numpy as np
import ifcopenshell
import ifcopenshell.api


# ---------------------------------------------------------------------------
# Hard-coded drawing-set geometry & specifications (all linear values in mm)
# ---------------------------------------------------------------------------
HALL_W_MM = 27000.0
HALL_D_MM = 21000.0
TILE_MM = 600.0

# Vertical datums (A-301, A-602)
Z_STRUCT_SLAB = -900.0
Z_PANEL_BOT = -35.0
Z_FLOOR = 0.0
Z_UNDERFLOOR_MAX_TOP = -55.0      # 20 mm clear below -35 mm access-floor underside
Z_MIN_CLEAR_HEIGHT = 2600.0       # ANSI/TIA-942 minimum overhead clear height
Z_SOFFIT = 3600.0                 # Ceiling slab soffit & column top
Z_CEIL_DEFLECTOR = 3574.6         # 25.4 mm below soffit (+3600)
Z_SPRINKLER_STANDOFF = 460.0      # Clear below every sprinkler deflector
Z_OVERHEAD_MAX_TOP = Z_CEIL_DEFLECTOR - Z_SPRINKLER_STANDOFF  # +3114.6 mm
Z_INAISLE_DEFLECTOR = 1890.0      # 110 mm below +2000 mm containment roof underside

# Structural columns (A-101, A-301 Note 4): 600 x 600 mm, Z = 0..3600 mm
COL_SIZE_MM = 600.0
COL_GRID_X = [("A", 8400.0), ("B", 16800.0), ("C", 25200.0)]
COL_GRID_Y = [("1", 8400.0), ("2", 16800.0)]

# Cabinet rows (A-101, A-601): start at X = 1800 mm (tile col D); cross aisle east edge fixed at X = 11400 mm
ROW_START_X = 1800.0
CROSS_AISLE_EAST_X = 11400.0
CAB_DEPTH_MM = 1200.0
CAB_HEIGHT_MM = 2000.0

# Bay sequences split into (west_seq, east_seq) across the cross aisle (A-601 & A-101 Note 5)
# Tokens: ('C1', n)=600mm rack, ('N1', n)=800mm rack, ('CU', 1)=600mm in-row CRAH,
#         ('SP', 1)=600mm empty spare, ('OMIT', n)=600mm omitted structural bay
ROWS_SPEC = [
    (
        "A", 3000.0, "SOUTH",
        [("C1", 4), ("CU", 1), ("C1", 3), ("N1", 1), ("C1", 3), ("CU", 1)],
        [("C1", 6), ("SP", 1), ("CU", 1), ("C1", 5)],
    ),
    (
        "B", 6000.0, "NORTH",
        [("C1", 4), ("CU", 1), ("C1", 5), ("N1", 2), ("CU", 1)],
        [("C1", 7), ("SP", 1), ("CU", 1), ("C1", 5)],
    ),
    (
        "C", 8400.0, "SOUTH",
        [("C1", 3), ("CU", 1), ("C1", 6), ("OMIT", 2), ("CU", 1)],
        [("N1", 1), ("C1", 4), ("CU", 1), ("SP", 1), ("C1", 1), ("OMIT", 2), ("C1", 3)],
    ),
    (
        "D", 11400.0, "NORTH",
        [("C1", 4), ("CU", 1), ("C1", 3), ("N1", 2), ("C1", 2), ("CU", 1)],
        [("C1", 7), ("SP", 1), ("CU", 1), ("C1", 5)],
    ),
    (
        "E", 13800.0, "SOUTH",
        [("C1", 4), ("CU", 1), ("C1", 5), ("N1", 1), ("C1", 1), ("CU", 1)],
        [("C1", 6), ("SP", 1), ("CU", 1), ("C1", 5)],
    ),
    (
        "F", 16800.0, "NORTH",
        [("C1", 4), ("CU", 1), ("C1", 5), ("OMIT", 2), ("CU", 1)],
        [("N1", 2), ("C1", 5), ("SP", 1), ("OMIT", 1), ("CU", 1), ("C1", 4)],
    ),
]

BAY_WIDTHS = {"C1": 600.0, "N1": 800.0, "CU": 600.0, "SP": 600.0, "OMIT": 600.0}

# Perimeter CRAHs (A-101, A-601, M-101): 1200 W x 900 D x 2000 H, faces NORTH
PERIM_CRAHS = [
    ("CRAH-01", "B01", 600.0, 0.0),
    ("CRAH-02", "P01", 9000.0, 0.0),
    ("CRAH-03", "AC01", 16800.0, 0.0),
    ("CRAH-04", "AQ01", 25200.0, 0.0),
]

# PDUs (A-101, A-601, E-101): 762 W x 813 D x 1959 H, X_sw = row_x_end + 1800, front flush with row front
PDU_W_MM = 762.0
PDU_D_MM = 813.0
PDU_H_MM = 1959.0
PDU_SPEC = [
    ("PDU-01", "A", "AJ05", 21000.0, 2400.0, "SOUTH"),
    ("PDU-02", "B", "AK10", 21600.0, 5787.0, "NORTH"),
    ("PDU-03", "C", "AJ14", 21200.0, 7800.0, "SOUTH"),
    ("PDU-04", "D", "AK19", 21600.0, 11187.0, "NORTH"),
    ("PDU-05", "E", "AJ23", 21000.0, 13200.0, "SOUTH"),
    ("PDU-06", "F", "AK28", 22000.0, 16587.0, "NORTH"),
]

# Cold-Aisle Containment (A-101, A-301, A-602):
# 2 roof panels per aisle (west [1800..10200], east [11400..19800]), 1400 W x 55.5 THK, underside +2000
# 4 end doors per aisle (60 THK x 1400 W x 2055.5 H) positioned 2 mm clear outside segment ends
CAC_AISLES = [
    ("CAC-BC", "B/C", 7200.0),
    ("CAC-DE", "D/E", 12600.0),
]
CAC_ROOF_W = 1400.0
CAC_ROOF_THK = 55.5
CAC_ROOF_Z0 = 2000.0
CAC_DOOR_THK = 60.0
CAC_DOOR_H = 2055.5
CAC_SEGMENTS_X = [("W", 1800.0, 10200.0), ("E", 11400.0, 19800.0)]

# Sprinkler grid (F-101): 63 ceiling heads + 16 in-aisle heads = 79 total
# Nominal ceiling grid: X = 1500 + 3000k (k=0..8), Y = 1500 + 3000m (m=0..6)
# Two heads conflicting with columns B2 (16800,16800) and C2 (25200,16800) relocated clear per F-101
CEIL_HEAD_RELOCATIONS = {
    (16500.0, 16500.0): (16420.0, 16450.0),
    (25500.0, 16500.0): (25525.0, 16400.0),
}
INAISLE_HEAD_XS = [
    2300.0, 4766.7, 7233.3, 9700.0,
    11900.0, 14366.7, 16833.3, 19300.0,
]

# MEP Service dimensions & elevations (A-301, A-602, E-101, M-101)
ENTRY_X = 0.0
ENTRY_Y = 9900.0
TRUNK_X = 1400.0        # Inside West service strip [0..1800] (A-101 Keyed Note 2)
SEG_GAP = 2.0           # 2 mm physical clearance gap between perpendicular abutting segments

# CT-1: Telecom ladder cable tray, 683 W x 127 H, under-floor plenum (top -93 <= -55 mm)
CT_W = 683.0
CT_H = 127.0
CT_Z0 = -220.0
CT_ZC = CT_Z0 + CT_H / 2.0  # -156.5 mm

# BW-1: Power busway, 128 W x 147 H, overhead tier 1 (Z = 2620..2767 mm; >=2600 clear, 807.6 below deflectors)
BW_W = 128.0
BW_H = 147.0
BW_Z0 = 2620.0
BW_ZC = BW_Z0 + BW_H / 2.0  # +2693.5 mm

# CHW-1: Chilled-water pipe DN100, bare 114.3 mm, insulated OD 168.3 mm (ASTM C585), overhead tier 2
# Z = 2820..2988.3 mm (53 mm clear above BW-1; 586.3 mm >= 460 mm below ceiling deflectors)
CHW_BARE_OD = 114.3
CHW_INS_OD = 168.3
CHW_R = CHW_INS_OD / 2.0    # 84.15 mm
CHW_Z0 = 2820.0
CHW_ZC = CHW_Z0 + CHW_R     # +2904.15 mm

# Shared-aisle row header Y positions (serve adjacent row pairs within 1500 mm <= 2500 mm)
Y_AB = 4500.0
Y_CD = 9900.0
Y_EF = 15300.0
Y_PERIM = 1200.0

# Row header eastern extents (>=85% direct rack coverage, >=90% continuous row span, 100% racks <=2500mm)
X_END_AB = 18000.0
X_END_CD = 18000.0
X_END_EF = 18400.0
X_END_PERIM = 24800.0   # Reaches CRAH-04 (X=25200..26400, Y=0..900) within 1300 mm XY / 2280 mm 3D


def tile_address(x_mm: float, y_mm: float) -> str:
    """Convert SW corner (x, y) in mm to access-floor tile address (A..Z, AA..AS + 01..35)."""
    col_idx = int(x_mm // TILE_MM)
    row_num = int(y_mm // TILE_MM) + 1
    if col_idx < 26:
        col_str = chr(ord("A") + col_idx)
    else:
        col_str = "A" + chr(ord("A") + (col_idx - 26))
    return f"{col_str}{row_num:02d}"


def facing_matrix(cx_mm: float, cy_mm: float, z0_mm: float, facing: str) -> np.ndarray:
    """4x4 placement matrix with translation in METRES and Z rotation about footprint centre.

    Local +Y points NORTH (0 deg) or SOUTH (180 deg).
    """
    M = np.eye(4, dtype=float)
    if facing == "SOUTH":
        M[0, 0] = -1.0
        M[1, 1] = -1.0
    M[0, 3] = cx_mm / 1000.0
    M[1, 3] = cy_mm / 1000.0
    M[2, 3] = z0_mm / 1000.0
    return M


def axis_segment_matrix(axis: str, x0_mm: float, y0_mm: float, z0_mm: float) -> np.ndarray:
    """4x4 orthonormal placement matrix (translation in METRES) for local +Z extrusion along world +X or +Y.

    - axis == 'X': local +X -> world +Y (XDim=W), local +Y -> world +Z (YDim=H), local +Z -> world +X (Depth=L)
    - axis == 'Y': local +X -> world -X (XDim=W), local +Y -> world +Z (YDim=H), local +Z -> world +Y (Depth=L)
    """
    M = np.eye(4, dtype=float)
    if axis == "X":
        M[:3, :3] = np.array([
            [0.0, 0.0, 1.0],
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
        ], dtype=float)
    elif axis == "Y":
        M[:3, :3] = np.array([
            [-1.0, 0.0, 0.0],
            [0.0, 0.0, 1.0],
            [0.0, 1.0, 0.0],
        ], dtype=float)
    else:
        raise ValueError(f"Unsupported axis: {axis}")
    M[0, 3] = x0_mm / 1000.0
    M[1, 3] = y0_mm / 1000.0
    M[2, 3] = z0_mm / 1000.0
    return M


class ModelBuilder:
    def __init__(self) -> None:
        self.f = ifcopenshell.api.run("project.create_file", version="IFC4")
        self.project = ifcopenshell.api.run(
            "root.create_entity", self.f, ifc_class="IfcProject",
            name="Meridian Data Center - Phase 1 - Data Hall 1",
        )
        ifcopenshell.api.run(
            "unit.assign_unit", self.f,
            length={"is_metric": True, "raw": "MILLIMETRES"},
            area={"is_metric": True, "raw": "SQUARE_METRES"},
            volume={"is_metric": True, "raw": "CUBIC_METRES"},
        )
        self.ctx_model = ifcopenshell.api.run("context.add_context", self.f, context_type="Model")
        self.ctx_body = ifcopenshell.api.run(
            "context.add_context", self.f,
            context_type="Model", context_identifier="Body",
            target_view="MODEL_VIEW", parent=self.ctx_model,
        )
        self.site = ifcopenshell.api.run("root.create_entity", self.f, ifc_class="IfcSite", name="Meridian Site")
        self.building = ifcopenshell.api.run("root.create_entity", self.f, ifc_class="IfcBuilding", name="Data Hall 1")
        self.storey = ifcopenshell.api.run(
            "root.create_entity", self.f, ifc_class="IfcBuildingStorey", name="Hall Floor"
        )
        self.storey.Elevation = 0.0
        ifcopenshell.api.run("aggregate.assign_object", self.f, relating_object=self.project, products=[self.site])
        ifcopenshell.api.run("aggregate.assign_object", self.f, relating_object=self.site, products=[self.building])
        ifcopenshell.api.run("aggregate.assign_object", self.f, relating_object=self.building, products=[self.storey])

        # Shared IFC geometry helpers (strictly 2D profile positions)
        self._origin3d = self.f.create_entity(
            "IfcAxis2Placement3D",
            Location=self.f.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)),
        )
        self._dir_z = self.f.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0))
        self._rect_profiles: dict[tuple[float, float], object] = {}
        self._circ_profiles: dict[float, object] = {}

    def rect_profile(self, xdim: float, ydim: float):
        key = (round(float(xdim), 4), round(float(ydim), 4))
        prof = self._rect_profiles.get(key)
        if prof is None:
            prof = self.f.create_entity(
                "IfcRectangleProfileDef", ProfileType="AREA", XDim=key[0], YDim=key[1]
            )
            self._rect_profiles[key] = prof
        return prof

    def circ_profile(self, radius: float):
        key = round(float(radius), 4)
        prof = self._circ_profiles.get(key)
        if prof is None:
            prof = self.f.create_entity(
                "IfcCircleProfileDef", ProfileType="AREA", Radius=key
            )
            self._circ_profiles[key] = prof
        return prof

    def add_extruded_product(
        self,
        ifc_class: str,
        name: str,
        profile,
        depth_mm: float,
        matrix_m: np.ndarray,
        predefined_type: str | None = None,
        object_type: str | None = None,
        tag: str | None = None,
        psets: dict[str, dict] | None = None,
    ):
        kwargs = {"ifc_class": ifc_class, "name": name}
        if predefined_type is not None:
            kwargs["predefined_type"] = predefined_type
        elem = ifcopenshell.api.run("root.create_entity", self.f, **kwargs)
        if object_type is not None:
            elem.ObjectType = object_type
        if tag is not None:
            elem.Tag = tag
        ifcopenshell.api.run("spatial.assign_container", self.f, relating_structure=self.storey, products=[elem])

        solid = self.f.create_entity(
            "IfcExtrudedAreaSolid",
            SweptArea=profile,
            Position=self._origin3d,
            ExtrudedDirection=self._dir_z,
            Depth=float(depth_mm),
        )
        rep = self.f.create_entity(
            "IfcShapeRepresentation",
            ContextOfItems=self.ctx_body,
            RepresentationIdentifier="Body",
            RepresentationType="SweptSolid",
            Items=[solid],
        )
        ifcopenshell.api.run("geometry.assign_representation", self.f, product=elem, representation=rep)
        ifcopenshell.api.run("geometry.edit_object_placement", self.f, product=elem, matrix=matrix_m, is_si=True)

        if psets:
            for pset_name, props in psets.items():
                pset = ifcopenshell.api.run("pset.add_pset", self.f, product=elem, name=pset_name)
                ifcopenshell.api.run("pset.edit_pset", self.f, pset=pset, properties=props)
        return elem

    def build_background(self) -> dict:
        stats = {"racks": 0, "columns": 0, "crahs": 0, "pdus": 0, "cac_roofs": 0, "cac_doors": 0, "sprinklers": 0}

        # 1. Access floor panel (35 mm thick, Z = -35..0, full room outline 27000 x 21000)
        self.add_extruded_product(
            ifc_class="IfcSlab",
            predefined_type="FLOOR",
            name="ACCESS-FLOOR",
            tag="ACCESS-FLOOR",
            profile=self.rect_profile(HALL_W_MM, HALL_D_MM),
            depth_mm=35.0,
            matrix_m=facing_matrix(HALL_W_MM / 2.0, HALL_D_MM / 2.0, Z_PANEL_BOT, "NORTH"),
            psets={
                "Pset_DCM_AccessFloor": {
                    "PanelThickness_mm": 35.0,
                    "PlenumDepth_mm": 865.0,
                    "TileSize_mm": TILE_MM,
                    "TopElevation_mm": Z_FLOOR,
                    "StructuralSlabElevation_mm": Z_STRUCT_SLAB,
                    "UnderfloorClearance_mm": 20.0,
                }
            },
        )

        # 2. Structural columns (6, 600 x 600 mm, Z = 0..3600 mm)
        for gx_lbl, cx in COL_GRID_X:
            for gy_lbl, cy in COL_GRID_Y:
                name = f"COL-{gx_lbl}{gy_lbl}"
                self.add_extruded_product(
                    ifc_class="IfcColumn",
                    predefined_type="COLUMN",
                    name=name,
                    tag=name,
                    profile=self.rect_profile(COL_SIZE_MM, COL_SIZE_MM),
                    depth_mm=Z_SOFFIT,
                    matrix_m=facing_matrix(cx, cy, Z_FLOOR, "NORTH"),
                    psets={
                        "Pset_DCM_Column": {
                            "Grid": f"{gx_lbl}{gy_lbl}",
                            "Width_mm": COL_SIZE_MM,
                            "Depth_mm": COL_SIZE_MM,
                            "Height_mm": Z_SOFFIT,
                        }
                    },
                )
                stats["columns"] += 1

        # 3. Cabinet rows (128 racks) + 18 in-row CRAHs
        for row_id, yc, facing, west_seq, east_seq in ROWS_SPEC:
            rack_idx = 0
            crah_idx = 0
            for start_x, seq in ((ROW_START_X, west_seq), (CROSS_AISLE_EAST_X, east_seq)):
                x_cur = start_x
                for tok, count in seq:
                    w = BAY_WIDTHS[tok]
                    for _ in range(count):
                        cx = x_cur + w / 2.0
                        y_sw = yc - CAB_DEPTH_MM / 2.0
                        t_addr = tile_address(x_cur, y_sw)
                        if tok in ("C1", "N1"):
                            rack_idx += 1
                            rname = f"RACK-{row_id}{rack_idx:02d}"
                            self.add_extruded_product(
                                ifc_class="IfcFurniture",
                                predefined_type="USERDEFINED",
                                object_type="Rack",
                                name=rname,
                                tag=rname,
                                profile=self.rect_profile(w, CAB_DEPTH_MM),
                                depth_mm=CAB_HEIGHT_MM,
                                matrix_m=facing_matrix(cx, yc, Z_FLOOR, facing),
                                psets={
                                    "Pset_DCM_Rack": {
                                        "Row": row_id,
                                        "CabinetType": tok,
                                        "Width_mm": w,
                                        "Depth_mm": CAB_DEPTH_MM,
                                        "Height_mm": CAB_HEIGHT_MM,
                                        "RU": 42,
                                        "Power_kW": 8.0,
                                        "Load_kg": 1363.0,
                                        "Facing": facing,
                                        "Tile": t_addr,
                                    }
                                },
                            )
                            stats["racks"] += 1
                        elif tok == "CU":
                            crah_idx += 1
                            cname = f"CRAH-{row_id}{crah_idx:02d}"
                            self.add_extruded_product(
                                ifc_class="IfcUnitaryEquipment",
                                predefined_type="AIRHANDLER",
                                name=cname,
                                tag=cname,
                                profile=self.rect_profile(w, CAB_DEPTH_MM),
                                depth_mm=CAB_HEIGHT_MM,
                                matrix_m=facing_matrix(cx, yc, Z_FLOOR, facing),
                                psets={
                                    "Pset_DCM_CRAH": {
                                        "Placement": "IN-ROW",
                                        "Row": row_id,
                                        "Width_mm": w,
                                        "Depth_mm": CAB_DEPTH_MM,
                                        "Height_mm": CAB_HEIGHT_MM,
                                        "Capacity_kW": 50.0,
                                        "Airflow_m3h": 9000.0,
                                        "Facing": facing,
                                        "Service": "CHILLED WATER, DN50",
                                        "Tile": t_addr,
                                    }
                                },
                            )
                            stats["crahs"] += 1
                        x_cur += w

        # 4. Perimeter CRAHs (4 units: CRAH-01..04)
        for cname, t_addr, x_sw, y_sw in PERIM_CRAHS:
            w, d, h = 1200.0, 900.0, 2000.0
            self.add_extruded_product(
                ifc_class="IfcUnitaryEquipment",
                predefined_type="AIRHANDLER",
                name=cname,
                tag=cname,
                profile=self.rect_profile(w, d),
                depth_mm=h,
                matrix_m=facing_matrix(x_sw + w / 2.0, y_sw + d / 2.0, Z_FLOOR, "NORTH"),
                psets={
                    "Pset_DCM_CRAH": {
                        "Placement": "PERIMETER",
                        "Row": "PERIMETER",
                        "Width_mm": w,
                        "Depth_mm": d,
                        "Height_mm": h,
                        "Capacity_kW": 100.0,
                        "Airflow_m3h": 20000.0,
                        "Facing": "NORTH",
                        "Service": "CHILLED WATER, DN100",
                        "Tile": t_addr,
                    }
                },
            )
            stats["crahs"] += 1

        # 5. PDUs (6 units: PDU-01..06)
        for pname, serves_row, t_addr, x_sw, y_sw, facing in PDU_SPEC:
            self.add_extruded_product(
                ifc_class="IfcElectricDistributionBoard",
                predefined_type="DISTRIBUTIONBOARD",
                name=pname,
                tag=pname,
                profile=self.rect_profile(PDU_W_MM, PDU_D_MM),
                depth_mm=PDU_H_MM,
                matrix_m=facing_matrix(x_sw + PDU_W_MM / 2.0, y_sw + PDU_D_MM / 2.0, Z_FLOOR, facing),
                psets={
                    "Pset_DCM_PDU": {
                        "ServesRow": serves_row,
                        "Rating_kVA": 225.0,
                        "Width_mm": PDU_W_MM,
                        "Depth_mm": PDU_D_MM,
                        "Height_mm": PDU_H_MM,
                        "Facing": facing,
                        "Tile": t_addr,
                        "WorkingSpace_mm": 900.0,
                        "DedicatedSpaceAbove_mm": 1800.0,
                    }
                },
            )
            stats["pdus"] += 1

        # 6. Cold-Aisle Containment (CAC-BC, CAC-DE): 4 roof panels + 8 end doors
        for aisle_tag, rows_str, yc in CAC_AISLES:
            for seg_lbl, x0, x1 in CAC_SEGMENTS_X:
                length = x1 - x0
                rname = f"{aisle_tag}-ROOF-{seg_lbl}"
                self.add_extruded_product(
                    ifc_class="IfcSlab",
                    predefined_type="ROOF",
                    name=rname,
                    tag=rname,
                    profile=self.rect_profile(length, CAC_ROOF_W),
                    depth_mm=CAC_ROOF_THK,
                    matrix_m=facing_matrix((x0 + x1) / 2.0, yc, CAC_ROOF_Z0, "NORTH"),
                    psets={
                        "Pset_DCM_Containment": {
                            "AisleTag": aisle_tag,
                            "ContainsRows": rows_str,
                            "Component": "RoofPanel",
                            "Segment": seg_lbl,
                            "RoofWidth_mm": CAC_ROOF_W,
                            "RoofThickness_mm": CAC_ROOF_THK,
                            "RoofUnderside_mm": CAC_ROOF_Z0,
                        }
                    },
                )
                stats["cac_roofs"] += 1

                # End doors: 2 mm clear outside roof/row ends to avoid any coplanar touch or clash
                for end_lbl, door_cx in (("W", x0 - SEG_GAP - CAC_DOOR_THK / 2.0), ("E", x1 + SEG_GAP + CAC_DOOR_THK / 2.0)):
                    dname = f"{aisle_tag}-DOOR-{seg_lbl}{end_lbl}"
                    self.add_extruded_product(
                        ifc_class="IfcDoor",
                        predefined_type="DOOR",
                        name=dname,
                        tag=dname,
                        profile=self.rect_profile(CAC_DOOR_THK, CAC_ROOF_W),
                        depth_mm=CAC_DOOR_H,
                        matrix_m=facing_matrix(door_cx, yc, Z_FLOOR, "NORTH"),
                        psets={
                            "Pset_DCM_Containment": {
                                "AisleTag": aisle_tag,
                                "ContainsRows": rows_str,
                                "Component": "EndDoor",
                                "Segment": f"{seg_lbl}{end_lbl}",
                                "DoorThickness_mm": CAC_DOOR_THK,
                                "DoorHeight_mm": CAC_DOOR_H,
                            }
                        },
                    )
                    stats["cac_doors"] += 1

        # 7. Sprinkler heads (63 ceiling + 16 in-aisle = 79 total)
        spr_prof = self.circ_profile(25.0)
        ceil_idx = 0
        for m in range(7):
            ny = 1500.0 + 3000.0 * m
            for k in range(9):
                nx = 1500.0 + 3000.0 * k
                ax, ay = CEIL_HEAD_RELOCATIONS.get((nx, ny), (nx, ny))
                ceil_idx += 1
                sname = f"SPR-C{ceil_idx:02d}"
                self.add_extruded_product(
                    ifc_class="IfcFireSuppressionTerminal",
                    predefined_type="SPRINKLER",
                    name=sname,
                    tag=sname,
                    profile=spr_prof,
                    depth_mm=Z_SOFFIT - Z_CEIL_DEFLECTOR,  # 25.4 mm: deflector at +3574.6 to soffit +3600
                    matrix_m=facing_matrix(ax, ay, Z_CEIL_DEFLECTOR, "NORTH"),
                    psets={
                        "Pset_DCM_Sprinkler": {
                            "MountType": "CEILING",
                            "DeflectorElevation_mm": Z_CEIL_DEFLECTOR,
                            "Standoff_mm": Z_SPRINKLER_STANDOFF,
                            "Relocated": (ax != nx or ay != ny),
                        }
                    },
                )
                stats["sprinklers"] += 1

        for aisle_tag, _, yc in CAC_AISLES:
            short = aisle_tag.replace("CAC-", "")
            for idx, hx in enumerate(INAISLE_HEAD_XS, start=1):
                sname = f"SPR-{short}{idx:02d}"
                # Deflector at +1890 mm, body rises 108 mm to +1998 mm (2 mm clear below +2000 containment roof)
                self.add_extruded_product(
                    ifc_class="IfcFireSuppressionTerminal",
                    predefined_type="SPRINKLER",
                    name=sname,
                    tag=sname,
                    profile=spr_prof,
                    depth_mm=108.0,
                    matrix_m=facing_matrix(hx, yc, Z_INAISLE_DEFLECTOR, "NORTH"),
                    psets={
                        "Pset_DCM_Sprinkler": {
                            "MountType": "IN-AISLE",
                            "AisleTag": aisle_tag,
                            "DeflectorElevation_mm": Z_INAISLE_DEFLECTOR,
                            "Standoff_mm": Z_SPRINKLER_STANDOFF,
                        }
                    },
                )
                stats["sprinklers"] += 1

        return stats

    def _add_supports(self, prefix: str, obj_type: str, axis: str, p0: tuple[float, float], p1: tuple[float, float],
                      sup_z0: float, sup_w: float, max_spacing: float = 1450.0) -> int:
        """Add non-clashing horizontal saddle supports along a straight axis-aligned segment."""
        x0, y0 = p0
        x1, y1 = p1
        length = abs(x1 - x0) if axis == "X" else abs(y1 - y0)
        if length < 200.0:
            return 0
        n_spans = max(1, int(math.ceil(length / max_spacing)))
        sup_thk = 15.0
        sup_bar = 40.0
        count = 0
        for i in range(n_spans + 1):
            frac = i / n_spans
            # Inset end supports 100 mm from segment ends to avoid any corner overlap
            t = 100.0 + frac * max(0.0, length - 200.0) if length > 250.0 else length / 2.0
            cx = (x0 + t) if axis == "X" else x0
            cy = y0 if axis == "X" else (y0 + t)
            prof = self.rect_profile(sup_bar, sup_w) if axis == "X" else self.rect_profile(sup_w, sup_bar)
            sname = f"{prefix}-SUP-{i+1:02d}"
            self.add_extruded_product(
                ifc_class="IfcBuildingElementProxy",
                predefined_type="USERDEFINED",
                object_type=obj_type,
                name=sname,
                tag=sname,
                profile=prof,
                depth_mm=sup_thk,
                matrix_m=facing_matrix(cx, cy, sup_z0, "NORTH"),
                psets={
                    "Pset_DCM_Support": {
                        "HostSegment": prefix,
                        "Spacing_mm": round(length / n_spans, 1),
                        "BottomElevation_mm": sup_z0,
                        "TopElevation_mm": sup_z0 + sup_thk,
                    }
                },
            )
            count += 1
        return count

    def build_mep_routes(self) -> dict:
        lengths = {"CT-1": 0.0, "BW-1": 0.0, "CHW-1": 0.0}
        sup_count = 0

        # -------------------------------------------------------------------
        # 1. TELECOM CABLE TRAY (CT-1): 683 W x 127 H, Under-Floor Plenum
        #    Z = [-220.0, -93.0] (58 mm >= 20 mm below -35 mm access floor)
        # -------------------------------------------------------------------
        ct_prof = self.rect_profile(CT_W, CT_H)
        ct_half = CT_W / 2.0
        ct_segs = [
            # (name, axis, x0, y0, length)
            ("CT-1-CD",      "X", ENTRY_X,                         Y_CD,                      X_END_CD - ENTRY_X),
            ("CT-1-TRUNK-S", "Y", TRUNK_X,                         Y_AB - ct_half,            (Y_CD - ct_half - SEG_GAP) - (Y_AB - ct_half)),
            ("CT-1-AB",      "X", TRUNK_X + ct_half + SEG_GAP,     Y_AB,                      X_END_AB - (TRUNK_X + ct_half + SEG_GAP)),
            ("CT-1-TRUNK-N", "Y", TRUNK_X,                         Y_CD + ct_half + SEG_GAP,  (Y_EF + ct_half) - (Y_CD + ct_half + SEG_GAP)),
            ("CT-1-EF",      "X", TRUNK_X + ct_half + SEG_GAP,     Y_EF,                      X_END_EF - (TRUNK_X + ct_half + SEG_GAP)),
        ]
        for sname, axis, x0, y0, L in ct_segs:
            self.add_extruded_product(
                ifc_class="IfcCableCarrierSegment",
                predefined_type="CABLELADDERSEGMENT",
                name=sname,
                tag="CT-1",
                profile=ct_prof,
                depth_mm=L,
                matrix_m=axis_segment_matrix(axis, x0, y0, CT_ZC),
                psets={
                    "Pset_DCM_Pathway": {
                        "Service": "TELECOM",
                        "Tag": "CT-1",
                        "Zone": "PLENUM",
                        "Width_mm": CT_W,
                        "Height_mm": CT_H,
                        "BottomElevation_mm": CT_Z0,
                        "TopElevation_mm": CT_Z0 + CT_H,
                        "CenterlineElevation_mm": CT_ZC,
                        "Length_mm": round(L, 2),
                    }
                },
            )
            lengths["CT-1"] += L
            p1 = (x0 + L, y0) if axis == "X" else (x0, y0 + L)
            sup_count += self._add_supports(sname, "TraySupport", axis, (x0, y0), p1, CT_Z0 - 17.0, CT_W + 20.0, 1450.0)

        # -------------------------------------------------------------------
        # 2. POWER BUSWAY (BW-1): 128 W x 147 H, Overhead Tier 1
        #    Z = [2620.0, 2767.0] (>=2600 headroom, 807.6 mm below deflectors)
        # -------------------------------------------------------------------
        bw_prof = self.rect_profile(BW_W, BW_H)
        bw_half = BW_W / 2.0
        bw_segs = [
            ("BW-1-CD",      "X", ENTRY_X,                         Y_CD,                      X_END_CD - ENTRY_X),
            ("BW-1-TRUNK-S", "Y", TRUNK_X,                         Y_AB - bw_half,            (Y_CD - bw_half - SEG_GAP) - (Y_AB - bw_half)),
            ("BW-1-AB",      "X", TRUNK_X + bw_half + SEG_GAP,     Y_AB,                      X_END_AB - (TRUNK_X + bw_half + SEG_GAP)),
            ("BW-1-TRUNK-N", "Y", TRUNK_X,                         Y_CD + bw_half + SEG_GAP,  (Y_EF + bw_half) - (Y_CD + bw_half + SEG_GAP)),
            ("BW-1-EF",      "X", TRUNK_X + bw_half + SEG_GAP,     Y_EF,                      X_END_EF - (TRUNK_X + bw_half + SEG_GAP)),
        ]
        for sname, axis, x0, y0, L in bw_segs:
            self.add_extruded_product(
                ifc_class="IfcCableSegment",
                predefined_type="BUSBARSEGMENT",
                name=sname,
                tag="BW-1",
                profile=bw_prof,
                depth_mm=L,
                matrix_m=axis_segment_matrix(axis, x0, y0, BW_ZC),
                psets={
                    "Pset_DCM_Pathway": {
                        "Service": "POWER",
                        "Tag": "BW-1",
                        "Zone": "OVERHEAD",
                        "Width_mm": BW_W,
                        "Height_mm": BW_H,
                        "BottomElevation_mm": BW_Z0,
                        "TopElevation_mm": BW_Z0 + BW_H,
                        "CenterlineElevation_mm": BW_ZC,
                        "Length_mm": round(L, 2),
                        "MaxSupportSpacing_mm": 1500.0,
                    }
                },
            )
            lengths["BW-1"] += L
            p1 = (x0 + L, y0) if axis == "X" else (x0, y0 + L)
            sup_count += self._add_supports(sname, "BuswayHanger", axis, (x0, y0), p1, BW_Z0 - 17.0, BW_W + 30.0, 1450.0)

        # -------------------------------------------------------------------
        # 3. CHILLED-WATER PIPE (CHW-1): Insulated OD 168.3 mm, Overhead Tier 2
        #    Z = [2820.0, 2988.3] (53 mm clear above BW-1, 586.3 mm below deflectors)
        # -------------------------------------------------------------------
        chw_prof = self.circ_profile(CHW_R)
        chw_segs = [
            ("CHW-1-CD",      "X", ENTRY_X,                         Y_CD,                      X_END_CD - ENTRY_X),
            ("CHW-1-TRUNK-S", "Y", TRUNK_X,                         Y_PERIM - CHW_R,           (Y_CD - CHW_R - SEG_GAP) - (Y_PERIM - CHW_R)),
            ("CHW-1-AB",      "X", TRUNK_X + CHW_R + SEG_GAP,       Y_AB,                      X_END_AB - (TRUNK_X + CHW_R + SEG_GAP)),
            ("CHW-1-PERIM",   "X", TRUNK_X + CHW_R + SEG_GAP,       Y_PERIM,                   X_END_PERIM - (TRUNK_X + CHW_R + SEG_GAP)),
            ("CHW-1-TRUNK-N", "Y", TRUNK_X,                         Y_CD + CHW_R + SEG_GAP,    (Y_EF + CHW_R) - (Y_CD + CHW_R + SEG_GAP)),
            ("CHW-1-EF",      "X", TRUNK_X + CHW_R + SEG_GAP,       Y_EF,                      X_END_EF - (TRUNK_X + CHW_R + SEG_GAP)),
        ]
        for sname, axis, x0, y0, L in chw_segs:
            self.add_extruded_product(
                ifc_class="IfcPipeSegment",
                predefined_type="RIGIDSEGMENT",
                name=sname,
                tag="CHW-1",
                profile=chw_prof,
                depth_mm=L,
                matrix_m=axis_segment_matrix(axis, x0, y0, CHW_ZC),
                psets={
                    "Pset_DCM_Pathway": {
                        "Service": "CHILLED_WATER",
                        "Tag": "CHW-1",
                        "Zone": "OVERHEAD",
                        "NominalDiameter": "DN100",
                        "BareOD_mm": CHW_BARE_OD,
                        "InsulatedOD_mm": CHW_INS_OD,
                        "BottomElevation_mm": CHW_Z0,
                        "TopElevation_mm": round(CHW_Z0 + CHW_INS_OD, 2),
                        "CenterlineElevation_mm": round(CHW_ZC, 2),
                        "Length_mm": round(L, 2),
                    }
                },
            )
            lengths["CHW-1"] += L
            p1 = (x0 + L, y0) if axis == "X" else (x0, y0 + L)
            sup_count += self._add_supports(sname, "PipeHanger", axis, (x0, y0), p1, CHW_Z0 - 17.0, CHW_INS_OD + 20.0, 1450.0)

        # -------------------------------------------------------------------
        # 4. Diagnostic Service Terminations / Taps (non-clashing proxy markers)
        # -------------------------------------------------------------------
        term_prof = self.rect_profile(80.0, 80.0)
        terminations = [
            ("CT-1-TERM-ENTRY",  "ServiceTermination", 42.0, ENTRY_Y, CT_Z0 + CT_H + 2.0, 20.0),
            ("BW-1-TERM-ENTRY",  "BuswayTap",          42.0, ENTRY_Y, BW_Z0 + BW_H + 2.0, 20.0),
            ("CHW-1-TERM-ENTRY", "PipeTermination",    42.0, ENTRY_Y, CHW_Z0 + CHW_INS_OD + 2.0, 20.0),
            ("CHW-1-DROP-C01",   "PipeDrop",           1700.0, Y_PERIM, CHW_Z0 + CHW_INS_OD + 2.0, 20.0),
            ("CHW-1-DROP-C02",   "PipeDrop",           9600.0, Y_PERIM, CHW_Z0 + CHW_INS_OD + 2.0, 20.0),
            ("CHW-1-DROP-C03",   "PipeDrop",           17400.0, Y_PERIM, CHW_Z0 + CHW_INS_OD + 2.0, 20.0),
            ("CHW-1-DROP-C04",   "PipeDrop",           24700.0, Y_PERIM, CHW_Z0 + CHW_INS_OD + 2.0, 20.0),
        ]
        for tname, otype, tx, ty, tz0, th in terminations:
            self.add_extruded_product(
                ifc_class="IfcBuildingElementProxy",
                predefined_type="USERDEFINED",
                object_type=otype,
                name=tname,
                tag=tname,
                profile=term_prof,
                depth_mm=th,
                matrix_m=facing_matrix(tx, ty, tz0, "NORTH"),
                psets={"Pset_DCM_Termination": {"Type": otype, "Elevation_mm": tz0}},
            )

        return {"lengths_mm": lengths, "supports": sup_count, "terminations": len(terminations)}

    def write(self, out_path: str) -> None:
        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        self.f.write(out_path)


def write_reconciliation(out_ifc_path: str, bg_stats: dict, mep_stats: dict) -> None:
    """Write optional diagnostic drawing-note reconciliation log beside the IFC."""
    out_dir = os.path.dirname(os.path.abspath(out_ifc_path))
    rec_path = os.path.join(out_dir, "reconciliation.json")
    data = {
        "project": "Meridian Data Center - Phase 1 - Data Hall 1 (MDC-2026-014, Rev 2, 2026-07-27)",
        "sheets_reconciled": ["A-101", "A-301", "A-601", "A-602", "M-101", "E-101", "F-101"],
        "background_counts": bg_stats,
        "route_lengths_m": {k: round(v / 1000.0, 3) for k, v in mep_stats["lengths_mm"].items()},
        "total_route_length_m": round(sum(mep_stats["lengths_mm"].values()) / 1000.0, 3),
        "notes_applied": [
            {"sheet": "A-101", "note": "Hall internal plan 27000 x 21000 mm, 600 mm tile grid", "applied": "Exact room outline and SW-corner tile addresses"},
            {"sheet": "A-101", "note": "Cross aisle east edge common to all rows (X=11400 mm), 1200 mm clear between containment ends", "applied": "East row segments start at X=11400; containment roof segments [1800..10200] and [11400..19800]"},
            {"sheet": "A-101", "note": "West service strip (X=0..1800) carries trunks and risers", "applied": "All three trunks placed at X=1400 mm inside [0..1800]"},
            {"sheet": "A-301", "note": "Finished floor ±0, 35 mm access floor panel, top of structural slab -900 mm", "applied": "Access floor IfcSlab Z=[-35, 0]"},
            {"sheet": "A-301", "note": "Under-floor pathway min 20 mm clear below panel underside (<= -55 mm)", "applied": "CT-1 top at -93.0 mm (58.0 mm below -35.0 mm panel underside)"},
            {"sheet": "A-301", "note": "Min overhead clear height +2600 mm (ANSI/TIA-942)", "applied": "Lowest overhead element BW-1 support at +2603.0 mm, BW-1 at +2620.0 mm"},
            {"sheet": "A-301", "note": "Soffit +3600 mm, ceiling sprinkler deflector +3574.6 mm (25.4 mm below soffit), 460 mm keep clear below", "applied": "Highest overhead route top CHW-1 at +2988.3 mm (586.3 mm clear below +3574.6 mm deflectors)"},
            {"sheet": "A-301", "note": "Structural columns run full height 0..3600 mm", "applied": "6 IfcColumn 600x600x3600 mm at grids A/B/C (8400,16800,25200) x 1/2 (8400,16800)"},
            {"sheet": "A-601", "note": "128 cabinets (119 C1 600x1200, 9 N1 800x1200, 2000 H), 18 in-row CRAHs (600x1200), 4 perimeter CRAHs (1200x900), 6 PDUs (762x813x1959)", "applied": "All 128 racks, 22 CRAHs, 6 PDUs modelled with exact bay accumulation and front-flush PDU alignment"},
            {"sheet": "A-602", "note": "Containment CAC-BC/CAC-DE: 2 roof panels (1400 W x 55.5 THK, underside +2000), 4 end doors (60 x 2055.5) per aisle", "applied": "4 IfcSlab roofs and 8 IfcDoor end doors modelled"},
            {"sheet": "A-602", "note": "CT-1 683x127, BW-1 128x147 (support <=1500 mm), CHW-1 DN100 OD 114.3 insulated 25 mm min", "applied": "Exact sections; CHW-1 modelled at ASTM C585 insulated OD 168.3 mm; supports <= 1450 mm"},
            {"sheet": "E-101", "note": "300 mm min separation between telecom tray and busway on at least one axis", "applied": "CT-1 in under-floor plenum (top -93 mm) vs BW-1 overhead (bottom +2620 mm) -> 2713 mm vertical separation everywhere"},
            {"sheet": "E-101", "note": "1800 mm above each PDU is dedicated electrical space (NFPA 70 110.26(E)), no piping; 900 mm front working space", "applied": "Zero CHW-1 segments enter any PDU footprint (X=21000..22762, Y=2400..17400); south perimeter branch runs at Y=1200 mm"},
            {"sheet": "M-101", "note": "CHW entry at (0, 9900); serve every cabinet row and every CRAH including perimeter CRAH-01..04; insulated OD 168.3 mm", "applied": "Single connected CHW-1 network reaching (0, 9900), all 6 rows (<=1500 mm), and all 22 CRAHs (<=1300 mm XY)"},
            {"sheet": "F-101", "note": "63 ceiling heads (1500+3000k grid, 2 relocated clear of columns B2/C2) + 16 in-aisle heads at +1890 mm", "applied": "All 79 IfcFireSuppressionTerminal heads modelled at exact coordinates and elevations"},
        ],
    }
    with open(rec_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def main() -> None:
    out_path = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "model.ifc"
    )
    builder = ModelBuilder()
    bg_stats = builder.build_background()
    mep_stats = builder.build_mep_routes()
    builder.write(out_path)
    write_reconciliation(out_path, bg_stats, mep_stats)
    print(f"Wrote {out_path}")
    print("Background:", bg_stats)
    print("MEP:", {k: round(v / 1000.0, 3) for k, v in mep_stats["lengths_mm"].items()},
          "total_m=", round(sum(mep_stats["lengths_mm"].values()) / 1000.0, 3),
          "supports=", mep_stats["supports"], "terminations=", mep_stats["terminations"])


if __name__ == "__main__":
    main()
