"""Serve-side CAD & BIM engineering audit tools (ifcopenshell + ezdxf + shapely).

Provides:
- ``audit_ifc``: validates IFC4/IFC2X3 schema, entity counts, ``Pset_*`` property
  sets (highlighting ``Pset_DCM_*`` or custom prefix), spatial containment &
  orphan detection, 3D world-space AABB clash & same-service joint overlap
  detector (>2 mm default tolerance), elevation zone breakdown (underfloor vs
  mid vs overhead), and MEP connectivity checks.
- ``audit_dxf``: audits DXF layers, block definitions & exact INSERT counts,
  TEXT/MTEXT/ATTRIB annotations with coordinates, bounding extents, and
  degenerate/zero-length/duplicate entity checks.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import threading
import time
from collections import Counter, defaultdict
from typing import Any

import ezdxf
import ezdxf.bbox
import ezdxf.recover
import ifcopenshell
import ifcopenshell.geom
import ifcopenshell.util.element
import ifcopenshell.util.placement
import ifcopenshell.util.unit
import numpy as np
from shapely.geometry import box as shapely_box

from aegis.tools import ToolContext, ToolResult
from aegis.tools.workspace import json_result, staged_task_file

_MEP_CLASSES = (
    "IfcFlowSegment",
    "IfcFlowFitting",
    "IfcFlowTerminal",
    "IfcFlowController",
    "IfcFlowMovingDevice",
    "IfcFlowStorageDevice",
    "IfcFlowTreatmentDevice",
    "IfcEnergyConversionDevice",
    "IfcDistributionElement",
    "IfcPipeSegment",
    "IfcPipeFitting",
    "IfcDuctSegment",
    "IfcDuctFitting",
    "IfcCableCarrierSegment",
    "IfcCableCarrierFitting",
    "IfcCableSegment",
    "IfcCableFitting",
)

_MEP_ROUTING_CLASSES = (
    "IfcFlowSegment",
    "IfcFlowFitting",
)

_TRAY_CLASSES = (
    "IfcCableCarrierSegment",
    "IfcCableCarrierFitting",
)

_PIPE_DUCT_CLASSES = (
    "IfcPipeSegment",
    "IfcPipeFitting",
    "IfcDuctSegment",
    "IfcDuctFitting",
)

_INSUNITS_MAP = {
    0: "Unitless",
    1: "Inches",
    2: "Feet",
    3: "Miles",
    4: "Millimeters",
    5: "Centimeters",
    6: "Meters",
    7: "Kilometers",
    8: "Microinches",
    9: "Mils",
    10: "Yards",
    14: "Decimeters",
}


# ---------------------------------------------------------------------------
# IFC helper functions
# ---------------------------------------------------------------------------


def _extract_service_tag(
    el: Any,
    psets: dict[str, dict[str, Any]],
    system_map: dict[int, list[str]],
) -> str:
    """Determine the service/system identity of an IFC element for same-service clash grouping."""
    systems = system_map.get(el.id())
    if systems:
        return systems[0]
    for pset_name, props in psets.items():
        if not isinstance(props, dict):
            continue
        for key in ("Service", "System", "SystemType", "ServiceType", "Discipline", "FluidType"):
            val = props.get(key)
            if val is not None and str(val).strip():
                return f"{pset_name}:{val}"
    obj_type = getattr(el, "ObjectType", None)
    if obj_type and str(obj_type).strip():
        return str(obj_type).strip()
    predefined = getattr(el, "PredefinedType", None)
    if predefined and str(predefined) not in ("NOTDEFINED", "USERDEFINED", "None"):
        return f"{el.is_a()}:{predefined}"
    return el.is_a()


def _parametric_aabb_meters(el: Any, unit_scale: float) -> tuple[float, float, float, float, float, float] | None:
    """Fallback world-space AABB extraction from ObjectPlacement + solid representations."""
    rep = getattr(el, "Representation", None)
    if rep is None or not getattr(rep, "Representations", None):
        return None

    try:
        mat = ifcopenshell.util.placement.get_local_placement(getattr(el, "ObjectPlacement", None))
        mat = np.asarray(mat, dtype=float)
    except Exception:
        mat = np.eye(4, dtype=float)

    pts_local: list[tuple[float, float, float]] = []

    def _transform_and_add(local_pts: list[tuple[float, float, float]], pos_entity: Any) -> None:
        if pos_entity is not None:
            try:
                pmat = np.asarray(ifcopenshell.util.placement.get_axis2placement(pos_entity), dtype=float)
            except Exception:
                pmat = np.eye(4, dtype=float)
        else:
            pmat = np.eye(4, dtype=float)
        for px, py, pz in local_pts:
            v = pmat @ np.array([px, py, pz, 1.0], dtype=float)
            pts_local.append((float(v[0]), float(v[1]), float(v[2])))

    for shape_rep in rep.Representations:
        for item in getattr(shape_rep, "Items", None) or []:
            kind = item.is_a()
            if kind == "IfcBoundingBox":
                corner = item.Corner.Coordinates
                x0, y0, z0 = float(corner[0]), float(corner[1]), float(corner[2])
                dx, dy, dz = float(item.XDim), float(item.YDim), float(item.ZDim)
                pts_local.extend(
                    [
                        (x0, y0, z0),
                        (x0 + dx, y0, z0),
                        (x0, y0 + dy, z0),
                        (x0, y0, z0 + dz),
                        (x0 + dx, y0 + dy, z0 + dz),
                    ]
                )
            elif kind == "IfcExtrudedAreaSolid":
                depth = float(getattr(item, "Depth", 0.0) or 0.0)
                ed = getattr(item, "ExtrudedDirection", None)
                dx, dy, dz = (
                    (float(ed.DirectionRatios[0]), float(ed.DirectionRatios[1]), float(ed.DirectionRatios[2]))
                    if ed is not None and len(ed.DirectionRatios) >= 3
                    else (0.0, 0.0, 1.0)
                )
                norm = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
                ex, ey, ez = dx / norm * depth, dy / norm * depth, dz / norm * depth

                prof = getattr(item, "SweptArea", None)
                prof_2d: list[tuple[float, float]] = []
                if prof is not None:
                    pk = prof.is_a()
                    if pk == "IfcRectangleProfileDef":
                        hx = float(prof.XDim) * 0.5
                        hy = float(prof.YDim) * 0.5
                        prof_2d = [(-hx, -hy), (hx, -hy), (hx, hy), (-hx, hy)]
                    elif pk in ("IfcCircleProfileDef", "IfcCircleHollowProfileDef"):
                        r = float(prof.Radius)
                        prof_2d = [(-r, -r), (r, -r), (r, r), (-r, r)]
                    elif pk == "IfcArbitraryClosedProfileDef":
                        curve = getattr(prof, "OuterCurve", None)
                        if curve is not None and curve.is_a("IfcPolyline"):
                            for p in curve.Points:
                                c = p.Coordinates
                                prof_2d.append((float(c[0]), float(c[1])))
                    # Apply optional 2D profile position
                    ppos = getattr(prof, "Position", None)
                    if ppos is not None and prof_2d:
                        try:
                            loc = ppos.Location.Coordinates
                            lx, ly = float(loc[0]), float(loc[1])
                            prof_2d = [(u + lx, v + ly) for u, v in prof_2d]
                        except Exception:
                            pass
                if prof_2d:
                    solid_pts = [(u, v, 0.0) for u, v in prof_2d] + [
                        (u + ex, v + ey, ez) for u, v in prof_2d
                    ]
                    _transform_and_add(solid_pts, getattr(item, "Position", None))
            elif kind == "IfcSweptDiskSolid":
                r = float(getattr(item, "Radius", 0.0) or 0.0)
                directrix = getattr(item, "Directrix", None)
                cpts: list[tuple[float, float, float]] = []
                if directrix is not None and directrix.is_a("IfcPolyline"):
                    for p in directrix.Points:
                        c = p.Coordinates
                        cpts.append(
                            (float(c[0]), float(c[1]), float(c[2]) if len(c) > 2 else 0.0)
                        )
                elif directrix is not None and directrix.is_a("IfcIndexedPolyCurve"):
                    plist = getattr(directrix, "Points", None)
                    if plist is not None and getattr(plist, "CoordList", None):
                        for c in plist.CoordList:
                            cpts.append(
                                (float(c[0]), float(c[1]), float(c[2]) if len(c) > 2 else 0.0)
                            )
                for cx, cy, cz in cpts:
                    pts_local.append((cx - r, cy - r, cz - r))
                    pts_local.append((cx + r, cy + r, cz + r))

    if not pts_local:
        return None

    arr = np.array([[x, y, z, 1.0] for x, y, z in pts_local], dtype=float)
    world = (mat @ arr.T).T[:, :3] * unit_scale
    mn = world.min(axis=0)
    mx = world.max(axis=0)
    return (float(mn[0]), float(mn[1]), float(mn[2]), float(mx[0]), float(mx[1]), float(mx[2]))


def _extract_element_aabb_meters(
    el: Any,
    geom_settings: Any,
    unit_scale: float,
    use_geom: bool,
) -> tuple[tuple[float, float, float, float, float, float] | None, str]:
    """Extract world-space AABB in meters using ifcopenshell.geom with parametric fallback."""
    if use_geom and getattr(el, "Representation", None) is not None:
        try:
            shape = ifcopenshell.geom.create_shape(geom_settings, el)
            verts = shape.geometry.verts
            if verts and len(verts) >= 9:
                arr = np.asarray(verts, dtype=float).reshape(-1, 3)
                mn = arr.min(axis=0)
                mx = arr.max(axis=0)
                return (
                    (float(mn[0]), float(mn[1]), float(mn[2]), float(mx[0]), float(mx[1]), float(mx[2])),
                    "geom",
                )
        except Exception:
            pass

    aabb = _parametric_aabb_meters(el, unit_scale)
    if aabb is not None:
        return aabb, "parametric"
    return None, "none"


def _build_exclusion_pairs(model: Any) -> set[tuple[int, int]]:
    """Collect pairs of element IDs that legitimately overlap (aggregates, voids, fills, host-filler)."""
    excluded: set[tuple[int, int]] = set()
    for rel in model.by_type("IfcRelAggregates"):
        parent = getattr(rel, "RelatingObject", None)
        if parent is None:
            continue
        pid = parent.id()
        for child in getattr(rel, "RelatedObjects", None) or []:
            cid = child.id()
            excluded.add((min(pid, cid), max(pid, cid)))

    opening_to_hosts: dict[int, set[int]] = defaultdict(set)
    for rel in model.by_type("IfcRelVoidsElement"):
        host = getattr(rel, "RelatingBuildingElement", None)
        opening = getattr(rel, "RelatedOpeningElement", None)
        if host is not None and opening is not None:
            hid, oid = host.id(), opening.id()
            excluded.add((min(hid, oid), max(hid, oid)))
            opening_to_hosts[oid].add(hid)

    for rel in model.by_type("IfcRelFillsElement"):
        opening = getattr(rel, "RelatingOpeningElement", None)
        filler = getattr(rel, "RelatedBuildingElement", None)
        if opening is not None and filler is not None:
            oid, fid = opening.id(), filler.id()
            excluded.add((min(oid, fid), max(oid, fid)))
            # Exclude host-filler pairs (e.g., wall-door, wall-window, slab-skylight)
            for hid in opening_to_hosts.get(oid, ()):
                excluded.add((min(hid, fid), max(hid, fid)))

    return excluded


def _audit_ifc_sync(
    local_path: str,
    resolved: str,
    size_bytes: int,
    *,
    clash_tol_mm: float,
    overhead_m: float,
    underfloor_m: float,
    pset_prefix: Any,
    max_clash_reports: int,
    check_geometry: bool,
    geom_timeout_sec: float,
    min_tray_clearance_mm: float,
    min_clear_height_mm: float,
    clear_height_floor_band_mm: float,
    min_touch_clearance_mm: float,
    validate_schema: bool,
    cancel_event: threading.Event,
) -> dict[str, Any]:
    clash_tol_m = clash_tol_mm / 1000.0
    min_tray_clearance_m = max(0.0, min_tray_clearance_mm) / 1000.0
    min_clear_height_m = max(0.0, min_clear_height_mm) / 1000.0
    floor_band_m = max(0.0, clear_height_floor_band_mm) / 1000.0
    min_touch_clearance_m = max(0.0, min_touch_clearance_mm) / 1000.0
    model = ifcopenshell.open(local_path)
    schema = str(model.schema)
    try:
        unit_scale = float(ifcopenshell.util.unit.calculate_unit_scale(model))
    except Exception:
        unit_scale = 1.0

    # 0. Deterministic IFC EXPRESS schema validation (gate_0)
    schema_validation_ran = False
    schema_express_rules_ran = False
    schema_error_count = 0
    schema_errors: list[str] = []
    if validate_schema and not cancel_event.is_set():
        class _IfcErrorCollector(logging.Handler):
            def __init__(self) -> None:
                super().__init__(level=logging.ERROR)
                self.count = 0
                self.samples: list[str] = []

            def emit(self, record: logging.LogRecord) -> None:
                self.count += 1
                if len(self.samples) < 25:
                    msg = " ".join(self.format(record).split())
                    self.samples.append(msg[:400])

        val_logger = logging.getLogger(
            f"aegis.ifc_validate.{id(model)}.{time.monotonic_ns()}"
        )
        val_logger.setLevel(logging.ERROR)
        val_logger.propagate = False
        collector = _IfcErrorCollector()
        val_logger.addHandler(collector)
        try:
            import ifcopenshell.validate as _ifc_validate

            try:
                _ifc_validate.validate(model, val_logger, express_rules=True)
                schema_validation_ran = True
                schema_express_rules_ran = True
            except (ImportError, ModuleNotFoundError):
                collector.count = 0
                collector.samples.clear()
                _ifc_validate.validate(model, val_logger, express_rules=False)
                schema_validation_ran = True
                schema_express_rules_ran = False
            schema_error_count = collector.count
            schema_errors = collector.samples
        except ImportError:
            schema_validation_ran = False
        finally:
            val_logger.removeHandler(collector)

    # 1. Entity counts & spatial containment hierarchy
    all_products = list(model.by_type("IfcProduct"))
    class_counts = Counter(p.is_a() for p in all_products)

    projects = list(model.by_type("IfcProject"))
    sites = list(model.by_type("IfcSite"))
    buildings = list(model.by_type("IfcBuilding"))
    storeys = list(model.by_type("IfcBuildingStorey"))

    # Track elements decomposed under a parent so sub-parts aren't falsely marked orphan
    decomposed_children: set[int] = set()
    for rel in model.by_type("IfcRelAggregates"):
        for child in getattr(rel, "RelatedObjects", None) or []:
            decomposed_children.add(child.id())

    # Track IfcSystem assignments
    system_map: dict[int, list[str]] = defaultdict(list)
    for rel in model.by_type("IfcRelAssignsToGroup"):
        grp = getattr(rel, "RelatingGroup", None)
        if grp is not None and grp.is_a("IfcSystem"):
            gname = str(getattr(grp, "Name", None) or grp.is_a())
            for obj in getattr(rel, "RelatedObjects", None) or []:
                system_map[obj.id()].append(gname)

    physical_elements = [
        el for el in model.by_type("IfcElement")
        if not el.is_a("IfcFeatureElement") and not el.is_a("IfcVirtualElement")
    ]

    container_counts: Counter[str] = Counter()
    orphan_elements: list[dict[str, Any]] = []
    total_orphan_count = 0
    pset_summary: dict[str, dict[str, Any]] = {}
    elements_without_psets = 0
    elements_missing_prefix: list[dict[str, Any]] = []
    total_missing_prefix_count = 0
    el_meta: dict[int, dict[str, Any]] = {}

    for el in physical_elements:
        if cancel_event.is_set():
            return {"cancelled": True}
        eid = el.id()
        container = ifcopenshell.util.element.get_container(el)
        storey_name = ""
        storey_elev_m = 0.0
        if container is not None:
            cname = f"{container.is_a()}:{getattr(container, 'Name', '') or container.GlobalId}"
            container_counts[cname] += 1
            storey_name = str(getattr(container, "Name", None) or cname)
            if container.is_a("IfcBuildingStorey"):
                raw_elev = getattr(container, "Elevation", None)
                if isinstance(raw_elev, (int, float)):
                    storey_elev_m = float(raw_elev) * unit_scale
                else:
                    try:
                        smat = ifcopenshell.util.placement.get_local_placement(
                            getattr(container, "ObjectPlacement", None)
                        )
                        storey_elev_m = float(smat[2, 3]) * unit_scale
                    except Exception:
                        storey_elev_m = 0.0
        elif eid not in decomposed_children:
            total_orphan_count += 1
            if len(orphan_elements) < 50:
                orphan_elements.append(
                    {
                        "id": eid,
                        "global_id": getattr(el, "GlobalId", ""),
                        "class": el.is_a(),
                        "name": getattr(el, "Name", None),
                    }
                )

        try:
            psets = ifcopenshell.util.element.get_psets(el) or {}
        except Exception:
            psets = {}

        if not psets:
            elements_without_psets += 1
        if pset_prefix:
            has_pref = any(k.startswith(str(pset_prefix)) for k in psets)
            if not has_pref:
                total_missing_prefix_count += 1
                if len(elements_missing_prefix) < 50:
                    elements_missing_prefix.append(
                        {
                            "id": eid,
                            "global_id": getattr(el, "GlobalId", ""),
                            "class": el.is_a(),
                            "name": getattr(el, "Name", None),
                        }
                    )

        for pname, props in psets.items():
            entry = pset_summary.setdefault(pname, {"element_count": 0, "keys": set()})
            entry["element_count"] += 1
            if isinstance(props, dict):
                for k in props:
                    if k != "id":
                        entry["keys"].add(str(k))

        service_tag = _extract_service_tag(el, psets, system_map)
        el_meta[eid] = {
            "el": el,
            "id": eid,
            "global_id": str(getattr(el, "GlobalId", "")),
            "class": el.is_a(),
            "name": str(getattr(el, "Name", None) or ""),
            "service": service_tag,
            "storey": storey_name,
            "storey_elev_m": storey_elev_m,
            "is_mep": any(el.is_a(cls) for cls in _MEP_CLASSES),
            "is_mep_routing": any(el.is_a(cls) for cls in _MEP_ROUTING_CLASSES),
            "is_tray": any(el.is_a(cls) for cls in _TRAY_CLASSES),
            "is_pipe_or_duct": any(el.is_a(cls) for cls in _PIPE_DUCT_CLASSES),
        }

    formatted_psets = {
        k: {"element_count": v["element_count"], "keys": sorted(v["keys"])[:40]}
        for k, v in sorted(pset_summary.items())
    }
    dcm_psets = {k: v for k, v in formatted_psets.items() if k.startswith("Pset_DCM_")}

    # 2. 3D World-Space AABB extraction (bounded time budget + cooperative cancel)
    aabbs: list[dict[str, Any]] = []
    extraction_methods: Counter[str] = Counter()
    geom_timed_out = False

    if check_geometry and physical_elements:
        geom_settings = ifcopenshell.geom.settings()
        geom_settings.set(geom_settings.USE_WORLD_COORDS, True)
        t_start = time.monotonic()

        for el in physical_elements:
            if cancel_event.is_set():
                return {"cancelled": True}
            elapsed = time.monotonic() - t_start
            use_geom = elapsed < geom_timeout_sec
            if not use_geom:
                geom_timed_out = True
            box, method = _extract_element_aabb_meters(el, geom_settings, unit_scale, use_geom)
            extraction_methods[method] += 1
            if box is not None:
                meta = el_meta[el.id()]
                aabbs.append(
                    {
                        "id": meta["id"],
                        "global_id": meta["global_id"],
                        "class": meta["class"],
                        "name": meta["name"],
                        "service": meta["service"],
                        "storey": meta["storey"],
                        "storey_elev_m": meta["storey_elev_m"],
                        "is_mep": meta["is_mep"],
                        "is_mep_routing": meta["is_mep_routing"],
                        "is_tray": meta["is_tray"],
                        "is_pipe_or_duct": meta["is_pipe_or_duct"],
                        "bbox": box,  # (x0, y0, z0, x1, y1, z1) in meters
                    }
                )

    # 3. Elevation zone breakdown & overall model bounds
    elev_zones = {"underfloor": 0, "mid_zone": 0, "overhead": 0}
    mep_elev_zones = {"underfloor": 0, "mid_zone": 0, "overhead": 0}
    global_bbox: list[float] | None = None
    if aabbs:
        gx0 = min(item["bbox"][0] for item in aabbs)
        gy0 = min(item["bbox"][1] for item in aabbs)
        gz0 = min(item["bbox"][2] for item in aabbs)
        gx1 = max(item["bbox"][3] for item in aabbs)
        gy1 = max(item["bbox"][4] for item in aabbs)
        gz1 = max(item["bbox"][5] for item in aabbs)
        global_bbox = [round(v, 4) for v in (gx0, gy0, gz0, gx1, gy1, gz1)]

        for item in aabbs:
            z_mid = 0.5 * (item["bbox"][2] + item["bbox"][5])
            if z_mid < underfloor_m:
                zone = "underfloor"
            elif z_mid >= overhead_m:
                zone = "overhead"
            else:
                zone = "mid_zone"
            elev_zones[zone] += 1
            if item["is_mep"]:
                mep_elev_zones[zone] += 1

    # 4. Sweep-and-prune 3D clash, micro-overlap, coplanar touch & vertical tray-stack clearance
    excluded_pairs = _build_exclusion_pairs(model)
    sorted_boxes = sorted(aabbs, key=lambda item: item["bbox"][0])
    hard_clashes: list[dict[str, Any]] = []
    micro_overlaps: list[dict[str, Any]] = []
    coplanar_touches: list[dict[str, Any]] = []
    same_service_clashes: list[dict[str, Any]] = []
    cross_service_clashes: list[dict[str, Any]] = []
    tray_clearance_violations: list[dict[str, Any]] = []
    total_hard_clashes = 0
    total_micro_overlaps = 0
    total_coplanar_touches = 0
    total_mep_coplanar_touches = 0
    total_same_service = 0
    total_cross_service = 0
    total_tray_clearance_violations = 0
    hard_clash_threshold_mm = 2.0
    mep_neighbor_count: Counter[int] = Counter()
    prox_tol_m = max(0.05, min_touch_clearance_m + 0.005)

    n_boxes = len(sorted_boxes)
    for i in range(n_boxes):
        if cancel_event.is_set():
            return {"cancelled": True}
        a = sorted_boxes[i]
        ax0, ay0, az0, ax1, ay1, az1 = a["bbox"]
        for j in range(i + 1, n_boxes):
            b = sorted_boxes[j]
            bx0, by0, bz0, bx1, by1, bz1 = b["bbox"]
            if bx0 > ax1 + prox_tol_m:
                break
            pair_key = (min(a["id"], b["id"]), max(a["id"], b["id"]))
            if pair_key in excluded_pairs:
                continue

            if a["is_mep"] and b["is_mep"]:
                gap_x = max(0.0, max(ax0, bx0) - min(ax1, bx1))
                gap_y = max(0.0, max(ay0, by0) - min(ay1, by1))
                gap_z = max(0.0, max(az0, bz0) - min(az1, bz1))
                if gap_x <= prox_tol_m and gap_y <= prox_tol_m and gap_z <= prox_tol_m:
                    mep_neighbor_count[a["id"]] += 1
                    mep_neighbor_count[b["id"]] += 1

            ox = min(ax1, bx1) - max(ax0, bx0)
            oy = min(ay1, by1) - max(ay0, by0)
            oz = min(az1, bz1) - max(az0, bz0)

            # Vertical stack clearance check: cable tray vs overlapping XY pipe/duct
            if (
                min_tray_clearance_m > 0.0
                and ox > 0.0
                and oy > 0.0
                and oz <= clash_tol_m
                and (
                    (a["is_tray"] and b["is_pipe_or_duct"])
                    or (b["is_tray"] and a["is_pipe_or_duct"])
                )
            ):
                vz_gap = max(0.0, max(az0, bz0) - min(az1, bz1))
                if vz_gap < min_tray_clearance_m:
                    tray_el, other_el = (a, b) if a["is_tray"] else (b, a)
                    tray_z_mid = 0.5 * (tray_el["bbox"][2] + tray_el["bbox"][5])
                    other_z_mid = 0.5 * (other_el["bbox"][2] + other_el["bbox"][5])
                    total_tray_clearance_violations += 1
                    if len(tray_clearance_violations) < max_clash_reports:
                        tray_clearance_violations.append(
                            {
                                "gap_mm": round(vz_gap * 1000.0, 2),
                                "required_mm": round(min_tray_clearance_mm, 1),
                                "shortfall_mm": round((min_tray_clearance_m - vz_gap) * 1000.0, 2),
                                "relative_position": (
                                    "other_below_tray" if other_z_mid < tray_z_mid else "other_above_tray"
                                ),
                                "xy_overlap_m2": round(ox * oy, 4),
                                "tray": {
                                    "id": tray_el["id"],
                                    "global_id": tray_el["global_id"],
                                    "class": tray_el["class"],
                                    "name": tray_el["name"],
                                    "service": tray_el["service"],
                                    "z_range_m": [round(tray_el["bbox"][2], 4), round(tray_el["bbox"][5], 4)],
                                },
                                "other": {
                                    "id": other_el["id"],
                                    "global_id": other_el["global_id"],
                                    "class": other_el["class"],
                                    "name": other_el["name"],
                                    "service": other_el["service"],
                                    "z_range_m": [round(other_el["bbox"][2], 4), round(other_el["bbox"][5], 4)],
                                },
                            }
                        )

            min_ov_m = min(ox, oy, oz)
            is_penetration = (
                (min_ov_m >= clash_tol_m - 1e-9) if clash_tol_m > 0.0 else (min_ov_m > 1e-9)
            )
            if not is_penetration:
                # Detect exact 0.000 mm coplanar touching faces or sub-clearance gaps
                # (< min_touch_clearance_mm) strictly between routed MEP segments/fittings
                # (IfcFlowSegment / IfcFlowFitting) overlapping > 1.0 mm on the other 2 axes.
                # Restricting to routed MEP pairs avoids false positives from equipment/racks
                # resting on floor slabs or hangers/supports touching pipes, while catching
                # segment-to-segment bvh:0 coplanar triangle touches cleanly!
                if (
                    min_touch_clearance_m > 0.0
                    and a["is_mep_routing"]
                    and b["is_mep_routing"]
                ):
                    ov_min, ov_mid, ov_max = sorted((ox, oy, oz))
                    if ov_mid > 0.001 and ov_max > 0.001 and ov_min > -min_touch_clearance_m + 1e-9:
                        gap_mm = round(max(0.0, -ov_min) * 1000.0, 3)
                        total_coplanar_touches += 1
                        total_mep_coplanar_touches += 1
                        if len(coplanar_touches) < max_clash_reports:
                            coplanar_touches.append(
                                {
                                    "kind": (
                                        "same_service_coplanar_touch"
                                        if a["service"] == b["service"]
                                        else "cross_service_coplanar_touch"
                                    ),
                                    "severity": "coplanar_touch",
                                    "involves_mep": True,
                                    "gap_mm": gap_mm,
                                    "min_clearance_mm": round(min_touch_clearance_mm, 2),
                                    "a": {
                                        "id": a["id"],
                                        "global_id": a["global_id"],
                                        "class": a["class"],
                                        "name": a["name"],
                                        "service": a["service"],
                                    },
                                    "b": {
                                        "id": b["id"],
                                        "global_id": b["global_id"],
                                        "class": b["class"],
                                        "name": b["name"],
                                        "service": b["service"],
                                    },
                                }
                            )
                continue

            xy_area = shapely_box(ax0, ay0, ax1, ay1).intersection(
                shapely_box(bx0, by0, bx1, by1)
            ).area
            if xy_area <= 0.0:
                continue

            min_ov_mm = min_ov_m * 1000.0
            is_hard_clash = min_ov_mm > hard_clash_threshold_mm
            is_same_service = a["service"] == b["service"]
            clash_entry = {
                "kind": "same_service_joint_overlap" if is_same_service else "cross_service_clash",
                "severity": "hard_clash" if is_hard_clash else "micro_overlap",
                "min_overlap_mm": round(min_ov_mm, 3),
                "overlap_mm": [round(ox * 1000.0, 3), round(oy * 1000.0, 3), round(oz * 1000.0, 3)],
                "overlap_volume_cm3": round(ox * oy * oz * 1e6, 3),
                "a": {
                    "id": a["id"],
                    "global_id": a["global_id"],
                    "class": a["class"],
                    "name": a["name"],
                    "service": a["service"],
                },
                "b": {
                    "id": b["id"],
                    "global_id": b["global_id"],
                    "class": b["class"],
                    "name": b["name"],
                    "service": b["service"],
                },
            }
            if is_hard_clash:
                total_hard_clashes += 1
                if len(hard_clashes) < max_clash_reports:
                    hard_clashes.append(clash_entry)
            else:
                total_micro_overlaps += 1
                if len(micro_overlaps) < max_clash_reports:
                    micro_overlaps.append(clash_entry)
            if is_same_service:
                total_same_service += 1
                if len(same_service_clashes) < max_clash_reports:
                    same_service_clashes.append(clash_entry)
            else:
                total_cross_service += 1
                if len(cross_service_clashes) < max_clash_reports:
                    cross_service_clashes.append(clash_entry)

    # 5. Explicit IFC connectivity + isolated MEP elements
    port_rels = len(model.by_type("IfcRelConnectsPorts"))
    elem_rels = len(model.by_type("IfcRelConnectsElements"))
    ports_count = len(model.by_type("IfcDistributionPort"))

    mep_boxes = [item for item in aabbs if item["is_mep"]]
    isolated_mep = [
        {
            "id": item["id"],
            "global_id": item["global_id"],
            "class": item["class"],
            "name": item["name"],
            "service": item["service"],
        }
        for item in mep_boxes
        if mep_neighbor_count[item["id"]] == 0
    ]

    # 5b. Generalizable underside clear-height diagnostics per storey & class/service
    min_underside_by_group: dict[str, dict[str, Any]] = {}
    low_clear_height_elements: list[dict[str, Any]] = []
    total_low_clear_height = 0
    for item in mep_boxes:
        rel_underside_m = item["bbox"][2] - item["storey_elev_m"]
        grp_key = f"{item['class']}|{item['service']}"
        cur = min_underside_by_group.get(grp_key)
        if cur is None or rel_underside_m < cur["min_underside_m"]:
            min_underside_by_group[grp_key] = {
                "class": item["class"],
                "service": item["service"],
                "storey": item["storey"],
                "min_underside_m": round(rel_underside_m, 4),
                "min_underside_mm": round(rel_underside_m * 1000.0, 1),
                "lowest_element": item["name"] or item["global_id"],
                "count": (cur["count"] + 1) if cur else 1,
            }
        else:
            cur["count"] += 1

        if floor_band_m <= rel_underside_m < min_clear_height_m:
            total_low_clear_height += 1
            if len(low_clear_height_elements) < max_clash_reports:
                low_clear_height_elements.append(
                    {
                        "id": item["id"],
                        "global_id": item["global_id"],
                        "class": item["class"],
                        "name": item["name"],
                        "service": item["service"],
                        "storey": item["storey"],
                        "underside_mm": round(rel_underside_m * 1000.0, 1),
                        "required_mm": round(min_clear_height_mm, 1),
                        "shortfall_mm": round((min_clear_height_m - rel_underside_m) * 1000.0, 1),
                    }
                )

    # 6. Health verdict
    missing_geom_count = max(0, len(physical_elements) - len(aabbs)) if check_geometry else 0
    issues: list[str] = []
    if not projects:
        issues.append("Missing IfcProject root entity")
    if schema_error_count > 0:
        issues.append(
            f"IFC EXPRESS schema validation failed ({schema_error_count} error(s), e.g. "
            "IfcUniqueDefinitionNames duplicate property sets or invalid attributes) — "
            "fix all schema errors before submission to pass gate_0!"
        )
    _bvh_guidance = (
        "Triangle-mesh BVH clash checkers (bvh:0) flag BOTH >0 mm solid penetrations "
        "AND 0.000 mm exact coplanar touching faces as hard clashes! Leave a 2-5 mm "
        "physical clearance gap between adjacent pipe/duct/tray segments (well within "
        "connectivity tolerances) or connect via non-overlapping fittings."
    )
    if total_hard_clashes > 0:
        issues.append(
            f"{total_hard_clashes} hard 3D solid clash(es) (> {hard_clash_threshold_mm:.1f} mm)"
        )
    if total_micro_overlaps > 0:
        issues.append(
            f"{total_micro_overlaps} micro-overlap solid penetration(s) "
            f"({clash_tol_mm:g}..{hard_clash_threshold_mm:.1f} mm). {_bvh_guidance}"
        )
    if total_coplanar_touches > 0:
        issues.append(
            f"{total_coplanar_touches} coplanar/near-touching face pair(s) "
            f"(gap < {min_touch_clearance_mm:g} mm, {total_mep_coplanar_touches} involving MEP). "
            f"{_bvh_guidance}"
        )
    if total_same_service > 0:
        issues.append(
            f"{total_same_service} same-service joint overlap(s) >= {clash_tol_mm:g} mm"
        )
    if total_cross_service > 0:
        issues.append(
            f"{total_cross_service} cross-service 3D clash(es) >= {clash_tol_mm:g} mm"
        )
    if total_tray_clearance_violations > 0:
        issues.append(
            f"{total_tray_clearance_violations} cable-tray vs pipe/duct vertical stack clearance violation(s) (< {min_tray_clearance_mm:.0f} mm)"
        )
    if total_low_clear_height > 0:
        issues.append(
            f"{total_low_clear_height} MEP element(s) with underside between {clear_height_floor_band_mm:.0f} mm and {min_clear_height_mm:.0f} mm above storey base"
        )
    if total_orphan_count > 0:
        issues.append(
            f"{total_orphan_count} orphan physical element(s) not contained in any spatial structure"
        )
    if pset_prefix and total_missing_prefix_count > 0:
        issues.append(
            f"{total_missing_prefix_count} element(s) missing required property set prefix '{pset_prefix}'"
        )
    if check_geometry and geom_timed_out:
        issues.append(
            f"3D geometry extraction exceeded {geom_timeout_sec:.0f}s budget; fell back to parametric AABBs for remaining elements"
        )
    if check_geometry and missing_geom_count > 0:
        issues.append(
            f"{missing_geom_count} physical element(s) lacked extractable 3D geometry and were omitted from clash checks"
        )

    status = (
        "fail"
        if (
            schema_error_count > 0
            or total_hard_clashes > 0
            or total_micro_overlaps > 0
            or total_mep_coplanar_touches > 0
            or not projects
        )
        else ("warn" if issues else "pass")
    )

    return {
        "path": resolved,
        "bytes": size_bytes,
        "schema": schema,
        "schema_validation_ran": schema_validation_ran,
        "schema_express_rules_ran": schema_express_rules_ran,
        "schema_error_count": schema_error_count,
        "schema_errors": schema_errors,
        "unit_scale_to_m": unit_scale,
        "status": status,
        "issues": issues,
        "counts": {
            "total_products": len(all_products),
            "physical_elements": len(physical_elements),
            "projects": len(projects),
            "sites": len(sites),
            "buildings": len(buildings),
            "storeys": len(storeys),
            "mep_elements_with_bbox": len(mep_boxes),
            "by_class": dict(class_counts.most_common(40)),
        },
        "spatial_containment": {
            "containers": dict(container_counts),
            "orphan_count": total_orphan_count,
            "orphan_samples": orphan_elements[:20],
        },
        "property_sets": {
            "all_psets": formatted_psets,
            "dcm_psets": dcm_psets,
            "elements_without_psets": elements_without_psets,
            "missing_prefix_count": total_missing_prefix_count if pset_prefix else None,
            "missing_prefix_samples": elements_missing_prefix[:20] if pset_prefix else None,
        },
        "geometry": {
            "elements_with_aabb": len(aabbs),
            "elements_without_aabb": missing_geom_count,
            "extraction_methods": dict(extraction_methods),
            "geom_timed_out": geom_timed_out,
            "model_bbox_m": global_bbox,
            "elevation_thresholds_m": {
                "underfloor_lt": underfloor_m,
                "overhead_ge": overhead_m,
            },
            "elevation_zones_all": elev_zones,
            "elevation_zones_mep": mep_elev_zones,
        },
        "clashes": {
            "tolerance_mm": clash_tol_mm,
            "hard_clash_threshold_mm": hard_clash_threshold_mm,
            "min_touch_clearance_mm": min_touch_clearance_mm,
            "total_clashes": total_hard_clashes + total_micro_overlaps,
            "hard_clash_count": total_hard_clashes,
            "micro_overlap_count": total_micro_overlaps,
            "coplanar_touch_count": total_coplanar_touches,
            "mep_coplanar_touch_count": total_mep_coplanar_touches,
            "same_service_joint_overlap_count": total_same_service,
            "cross_service_clash_count": total_cross_service,
            "hard_clashes": hard_clashes,
            "micro_overlaps": micro_overlaps,
            "coplanar_touches": coplanar_touches,
            "same_service_joint_overlaps": same_service_clashes,
            "cross_service_clashes": cross_service_clashes,
        },
        "clearance_audit": {
            "min_tray_clearance_mm": min_tray_clearance_mm,
            "tray_clearance_violation_count": total_tray_clearance_violations,
            "tray_clearance_violations": tray_clearance_violations,
            "clear_height_band_mm": [clear_height_floor_band_mm, min_clear_height_mm],
            "low_clear_height_count": total_low_clear_height,
            "low_clear_height_elements": low_clear_height_elements,
            "min_underside_by_class_service": sorted(
                min_underside_by_group.values(),
                key=lambda x: x["min_underside_m"],
            )[:40],
        },
        "connectivity": {
            "ifc_ports": ports_count,
            "rel_connects_ports": port_rels,
            "rel_connects_elements": elem_rels,
            "isolated_mep_count": len(isolated_mep),
            "isolated_mep_samples": isolated_mep[:20],
        },
    }


async def handle_audit_ifc(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    clash_tol_mm = max(0.0, float(args.get("clash_tolerance_mm", 0.1)))
    overhead_m = float(args.get("overhead_threshold_m", 2.0))
    underfloor_m = float(args.get("underfloor_threshold_m", 0.0))
    pset_prefix = args.get("pset_prefix")
    max_clash_reports = max(1, min(200, int(args.get("max_clash_reports", 50))))
    check_geometry = bool(args.get("check_geometry", True))
    geom_timeout_sec = max(2.0, min(60.0, float(args.get("geom_timeout_sec", 20.0))))
    min_tray_clearance_mm = max(0.0, float(args.get("min_tray_clearance_mm", 300.0)))
    min_clear_height_mm = max(0.0, float(args.get("min_clear_height_mm", 2600.0)))
    clear_height_floor_band_mm = max(0.0, float(args.get("clear_height_floor_band_mm", 500.0)))
    min_touch_clearance_mm = max(0.0, float(args.get("min_touch_clearance_mm", 1.0)))
    validate_schema = bool(args.get("validate_schema", True))

    cancel_event = threading.Event()
    async with staged_task_file(ctx, path, suffix=".ifc") as (local_path, resolved, size_bytes):
        try:
            payload = await asyncio.to_thread(
                _audit_ifc_sync,
                local_path,
                resolved,
                size_bytes,
                clash_tol_mm=clash_tol_mm,
                overhead_m=overhead_m,
                underfloor_m=underfloor_m,
                pset_prefix=pset_prefix,
                max_clash_reports=max_clash_reports,
                check_geometry=check_geometry,
                geom_timeout_sec=geom_timeout_sec,
                min_tray_clearance_mm=min_tray_clearance_mm,
                min_clear_height_mm=min_clear_height_mm,
                clear_height_floor_band_mm=clear_height_floor_band_mm,
                min_touch_clearance_mm=min_touch_clearance_mm,
                validate_schema=validate_schema,
                cancel_event=cancel_event,
            )
        except BaseException:
            cancel_event.set()
            raise

    return json_result(
        payload,
        metadata={
            "path": resolved,
            "schema": payload["schema"],
            "status": payload["status"],
            "total_clashes": payload["clashes"]["total_clashes"],
        },
    )


# ---------------------------------------------------------------------------
# DXF audit tool
# ---------------------------------------------------------------------------


def _dxf_text_content(entity: Any) -> tuple[str, tuple[float, float] | None]:
    kind = entity.dxftype()
    if kind == "TEXT":
        txt = str(entity.dxf.text or "").strip()
        ins = entity.dxf.insert
        return txt, (round(float(ins.x), 4), round(float(ins.y), 4))
    if kind == "MTEXT":
        try:
            txt = str(entity.plain_text() or "").strip()
        except Exception:
            txt = str(entity.text or "").strip()
        ins = entity.dxf.insert
        return txt, (round(float(ins.x), 4), round(float(ins.y), 4))
    if kind == "ATTRIB":
        txt = f"{entity.dxf.tag}={entity.dxf.text}".strip()
        ins = entity.dxf.insert
        return txt, (round(float(ins.x), 4), round(float(ins.y), 4))
    return "", None


def _audit_dxf_sync(
    local_path: str,
    resolved: str,
    size_bytes: int,
    compiled_layer: re.Pattern[str] | None,
    compiled_text: re.Pattern[str] | None,
    max_texts: int,
) -> dict[str, Any]:
    recovery_errors: list[str] = []
    try:
        doc = ezdxf.readfile(local_path)
    except Exception:
        doc, auditor = ezdxf.recover.readfile(local_path)
        recovery_errors = [str(e) for e in auditor.errors[:20]]

    msp = doc.modelspace()
    dxf_version = str(doc.dxfversion)
    insunits_code = int(doc.header.get("$INSUNITS", 0))
    insunits_name = _INSUNITS_MAP.get(insunits_code, f"Unknown({insunits_code})")

    entity_counts: Counter[str] = Counter()
    layer_entity_counts: Counter[str] = Counter()
    block_insert_counts: Counter[str] = Counter()
    block_insert_layers: dict[str, Counter[str]] = defaultdict(Counter)
    block_insert_samples: dict[str, list[list[float]]] = defaultdict(list)
    texts: list[dict[str, Any]] = []
    total_texts = 0
    degenerate_entities: list[dict[str, Any]] = []
    total_degenerates = 0
    insert_positions: dict[tuple[str, str, int, int], int] = Counter()

    for ent in msp:
        etype = ent.dxftype()
        layer = str(getattr(ent.dxf, "layer", "0"))
        entity_counts[etype] += 1
        layer_entity_counts[layer] += 1

        if compiled_layer is not None and not compiled_layer.search(layer):
            continue

        if etype == "INSERT":
            bname = str(ent.dxf.name)
            # Account for MINSERT rectangular arrays (row_count x column_count)
            row_cnt = max(1, int(getattr(ent.dxf, "row_count", 1) or 1))
            col_cnt = max(1, int(getattr(ent.dxf, "column_count", 1) or 1))
            inst_mult = row_cnt * col_cnt
            block_insert_counts[bname] += inst_mult
            block_insert_layers[bname][layer] += inst_mult
            ins = ent.dxf.insert
            ix, iy = round(float(ins.x), 4), round(float(ins.y), 4)
            if len(block_insert_samples[bname]) < 10:
                block_insert_samples[bname].append([ix, iy])
            key = (bname, layer, int(round(ix * 1000)), int(round(iy * 1000)))
            insert_positions[key] += 1
            for attrib in getattr(ent, "attribs", []):
                atxt, apos = _dxf_text_content(attrib)
                if atxt and (compiled_text is None or compiled_text.search(atxt)):
                    total_texts += 1
                    if len(texts) < max_texts:
                        texts.append(
                            {
                                "type": "ATTRIB",
                                "block": bname,
                                "layer": layer,
                                "text": atxt,
                                "xy": list(apos) if apos else None,
                            }
                        )
        elif etype in ("TEXT", "MTEXT"):
            txt, pos = _dxf_text_content(ent)
            if txt and (compiled_text is None or compiled_text.search(txt)):
                total_texts += 1
                if len(texts) < max_texts:
                    texts.append(
                        {
                            "type": etype,
                            "layer": layer,
                            "text": txt,
                            "xy": list(pos) if pos else None,
                        }
                    )
        elif etype == "LINE":
            s = ent.dxf.start
            e = ent.dxf.end
            length = math.dist((float(s.x), float(s.y), float(s.z)), (float(e.x), float(e.y), float(e.z)))
            if length <= 1e-9:
                total_degenerates += 1
                if len(degenerate_entities) < 50:
                    degenerate_entities.append(
                        {
                            "type": "LINE",
                            "layer": layer,
                            "reason": "zero_length",
                            "point": [round(float(s.x), 4), round(float(s.y), 4)],
                        }
                    )
        elif etype in ("CIRCLE", "ARC"):
            rad = float(getattr(ent.dxf, "radius", 0.0))
            if rad <= 1e-9:
                total_degenerates += 1
                if len(degenerate_entities) < 50:
                    degenerate_entities.append(
                        {"type": etype, "layer": layer, "reason": "zero_radius"}
                    )
        elif etype == "LWPOLYLINE":
            if len(ent) < 2:
                total_degenerates += 1
                if len(degenerate_entities) < 50:
                    degenerate_entities.append(
                        {"type": "LWPOLYLINE", "layer": layer, "reason": f"only_{len(ent)}_vertices"}
                    )

    duplicate_inserts = [
        {"block": k[0], "layer": k[1], "xy": [k[2] / 1000.0, k[3] / 1000.0], "count": cnt}
        for k, cnt in insert_positions.items()
        if cnt > 1
    ][:30]

    layers_info: list[dict[str, Any]] = []
    for lyr in doc.layers:
        lname = str(lyr.dxf.name)
        layers_info.append(
            {
                "name": lname,
                "entity_count": layer_entity_counts.get(lname, 0),
                "color": int(lyr.color),
                "is_on": bool(lyr.is_on()),
                "is_frozen": bool(lyr.is_frozen()),
            }
        )
    layers_info.sort(key=lambda x: (-x["entity_count"], x["name"]))

    block_defs = [
        {
            "name": blk.name,
            "definition_entity_count": len(blk),
            "insert_count": block_insert_counts.get(blk.name, 0),
            "insert_layers": dict(block_insert_layers.get(blk.name, {})),
            "sample_insert_xy": block_insert_samples.get(blk.name, []),
        }
        for blk in doc.blocks
        if not blk.name.startswith("*")
    ]
    block_defs.sort(key=lambda b: (-b["insert_count"], b["name"]))

    extents_out: dict[str, Any] | None = None
    try:
        bbox = ezdxf.bbox.extents(msp, fast=True)
        if bbox.has_data:
            extents_out = {
                "min_xy": [round(float(bbox.extmin.x), 4), round(float(bbox.extmin.y), 4)],
                "max_xy": [round(float(bbox.extmax.x), 4), round(float(bbox.extmax.y), 4)],
                "size_xy": [round(float(bbox.size.x), 4), round(float(bbox.size.y), 4)],
            }
    except Exception:
        extents_out = None

    return {
        "path": resolved,
        "bytes": size_bytes,
        "dxf_version": dxf_version,
        "insunits": {"code": insunits_code, "name": insunits_name},
        "recovery_errors": recovery_errors,
        "total_modelspace_entities": sum(entity_counts.values()),
        "entity_counts": dict(entity_counts.most_common()),
        "extents": extents_out,
        "layer_count": len(layers_info),
        "layers": layers_info[:100],
        "block_definition_count": len(block_defs),
        "total_block_inserts": sum(block_insert_counts.values()),
        "blocks": block_defs[:100],
        "text_annotations_count": total_texts,
        "text_annotations_truncated": total_texts > len(texts),
        "text_annotations": texts,
        "degenerate_entity_count": total_degenerates,
        "degenerate_entities_truncated": total_degenerates > len(degenerate_entities),
        "degenerate_entities": degenerate_entities,
        "duplicate_coincident_inserts": duplicate_inserts,
    }


async def handle_audit_dxf(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    layer_filter = args.get("layer_filter")
    text_regex = args.get("text_regex")
    max_texts = max(10, min(1000, int(args.get("max_texts", 200))))

    compiled_layer: re.Pattern[str] | None = None
    if layer_filter:
        try:
            compiled_layer = re.compile(str(layer_filter), re.IGNORECASE)
        except re.error as exc:
            return ToolResult(text=f"error: invalid layer_filter regex: {exc}", is_error=True)

    compiled_text: re.Pattern[str] | None = None
    if text_regex:
        try:
            compiled_text = re.compile(str(text_regex), re.IGNORECASE)
        except re.error as exc:
            return ToolResult(text=f"error: invalid text_regex: {exc}", is_error=True)

    async with staged_task_file(ctx, path, suffix=".dxf") as (local_path, resolved, size_bytes):
        payload = await asyncio.to_thread(
            _audit_dxf_sync,
            local_path,
            resolved,
            size_bytes,
            compiled_layer,
            compiled_text,
            max_texts,
        )

    return json_result(
        payload,
        metadata={
            "path": resolved,
            "total_entities": payload["total_modelspace_entities"],
            "total_block_inserts": payload["total_block_inserts"],
        },
    )


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "audit_ifc",
            "description": (
                "Deterministically audit an IFC BIM model (IFC4/IFC2X3): runs full EXPRESS "
                "schema validation (ifcopenshell.validate express_rules=True, catching gate_0 "
                "errors like IfcUniqueDefinitionNames duplicate property sets), checks entity "
                "counts, Pset_* property sets (including Pset_DCM_*), spatial containment & "
                "orphan elements, 3D bounding-box clash, micro-overlap (0.1..2.0 mm), and "
                "coplanar face touch (<1.0 mm gap) detection — triangle-mesh BVH clash checkers "
                "(bvh:0) flag BOTH >0 mm solid penetrations AND 0.000 mm exact coplanar touching "
                "faces as hard clashes! Leave a 2-5 mm physical clearance gap between adjacent "
                "pipe/duct/tray segments (well within connectivity tolerances) or connect via "
                "non-overlapping fittings — plus cable-tray vs pipe/duct vertical stack clearance "
                "(default >=300 mm), low-underside clear-height headroom diagnostics "
                "(default 500..2600 mm above storey base), elevation zones, and MEP connectivity."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to .ifc file in task workspace."},
                    "clash_tolerance_mm": {
                        "type": "number",
                        "description": (
                            "Minimum 3D overlap along all axes (in mm) to flag as a micro-overlap "
                            "or hard clash (default 0.1; >2.0 mm classified as hard_clash, "
                            "0.1..2.0 mm as micro_overlap)."
                        ),
                        "default": 0.1,
                    },
                    "min_touch_clearance_mm": {
                        "type": "number",
                        "description": (
                            "Minimum physical gap (in mm) required between adjacent routed MEP "
                            "segments/fittings (IfcFlowSegment/IfcFlowFitting) overlapping >1 mm "
                            "on the other 2 axes; gaps < this threshold (including 0.000 mm "
                            "coplanar touching faces) are flagged as coplanar_touches (default 1.0)."
                        ),
                        "default": 1.0,
                    },
                    "overhead_threshold_m": {
                        "type": "number",
                        "description": "Z-elevation (m) at or above which elements are classified as overhead (default 2.0).",
                        "default": 2.0,
                    },
                    "underfloor_threshold_m": {
                        "type": "number",
                        "description": "Z-elevation (m) below which elements are classified as underfloor (default 0.0).",
                        "default": 0.0,
                    },
                    "pset_prefix": {
                        "type": "string",
                        "description": "Optional required property set prefix to check (e.g. 'Pset_DCM_').",
                    },
                    "max_clash_reports": {
                        "type": "integer",
                        "description": "Max clash records per category to include (default 50).",
                        "default": 50,
                    },
                    "check_geometry": {
                        "type": "boolean",
                        "description": "Run 3D geometry AABB extraction and clash checks (default true).",
                        "default": True,
                    },
                    "min_tray_clearance_mm": {
                        "type": "number",
                        "description": "Minimum vertical clearance (mm) between cable trays and overlapping XY pipes/ducts (default 300.0).",
                        "default": 300.0,
                    },
                    "min_clear_height_mm": {
                        "type": "number",
                        "description": "Overhead underside clear-height threshold (mm) above storey base (default 2600.0).",
                        "default": 2600.0,
                    },
                    "validate_schema": {
                        "type": "boolean",
                        "description": "Run ifcopenshell.validate(..., express_rules=True) EXPRESS schema validation (default true).",
                        "default": True,
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_dxf",
            "description": (
                "Deterministically audit a DXF CAD drawing: reports DXF version, drawing units, "
                "layers, exact block definitions & INSERT takeoff counts with coordinates, "
                "TEXT/MTEXT/ATTRIB annotations, bounding extents, and zero-length/degenerate "
                "or duplicate entity checks."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to .dxf file in task workspace."},
                    "layer_filter": {
                        "type": "string",
                        "description": "Optional regex to filter blocks/texts/degenerates by layer name.",
                    },
                    "text_regex": {
                        "type": "string",
                        "description": "Optional regex to filter extracted TEXT/MTEXT/ATTRIB strings.",
                    },
                    "max_texts": {
                        "type": "integer",
                        "description": "Max text annotations to return (default 200).",
                        "default": 200,
                    },
                },
                "required": ["path"],
            },
        },
    },
]

TOOL_HANDLERS = {
    "audit_ifc": handle_audit_ifc,
    "audit_dxf": handle_audit_dxf,
}
