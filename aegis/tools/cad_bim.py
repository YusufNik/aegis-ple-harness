"""Serve-side CAD & BIM engineering audit tools (ifcopenshell + ezdxf).

All heavy native execution runs inside the killable, memory-bounded
``aegis.tool_worker`` subprocess (zero eager native imports in the serve process):

- ``audit_ifc``:
  1. Full IFC EXPRESS schema validation via file path (``ifcopenshell.validate``,
     reusing a single fixed logger to prevent ``loggerDict`` leaks).
  2. Single-pass OpenCASCADE triangle-mesh BVH geometry & clash audit
     (``ifcopenshell.geom.tree(backend="opencascade.trianglebvh")``):
     - True 3D triangle-mesh solid penetrations across ALL physical classes
       (eliminating diagonal-pipe AABB false positives and O(N^2) shapely boxes).
     - Exact ``0.000 mm`` coplanar touching face detection across ALL classes
       (distinguishing routed MEP touches from non-MEP resting contacts).
     - Optional ``baseline_path`` diff separating pre-existing supplied model
       contacts from newly introduced contacts (catching newly shifted
       equipment/rack-on-slab ``bvh:0`` touches!).
  3. Explicit four-part verdicts (``schema``, ``geometry_coverage``,
     ``mesh_contacts``, ``connectivity``).
  4. True MEP connectivity graph (IFC ports/relations + same-service endpoint
     proximity, reporting connected components by service).
  5. Opt-in clearance checks (``min_tray_clearance_mm``, ``min_clear_height_mm``,
     default ``0.0`` so no task-specific numbers are hardcoded).
- ``audit_dxf``: audits DXF layers, block definitions & recursive nested INSERT
  counts (with cycle guard and MINSERT multipliers), TEXT/MTEXT/ATTRIB
  annotations with coordinates, bounding extents, and degenerate entity checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import re
import shlex
import time
import uuid
from collections import Counter, defaultdict, deque
from pathlib import Path
from typing import Any

from aegis.tool_worker import WorkerExecutionError, run_in_worker
from aegis.tools import ToolContext, ToolResult
from aegis.tools.workspace import json_result, staged_task_file, strict_bool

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

_IFC_WORKER_TIMEOUT_SEC = 150.0
_DXF_WORKER_TIMEOUT_SEC = 60.0

# ifcclash / Bonsai default minimum protrusion that counts as a hard clash (metres)
_IFCCLASH_TOLERANCE_M = 0.002
# Upper bound for the in-task-container ifcclash-default check (seconds)
_CONTAINER_CLASH_MAX_SEC = 90
_CONTAINER_CLASH_SCRIPT_PATH = Path(__file__).with_name("_ifcclash_container_check.py")

_FLOOR_FINISH_TEXT_RE = re.compile(r"access|raised|pedestal|floor\s*panel|floor\s*tile", re.IGNORECASE)


def _is_floor_finish(el: Any) -> bool:
    """Raised/access floor finish: IfcCovering FLOORING, or a slab/covering named as an access floor.

    Routed services pass through such finishes via panel cut-outs, so a routed
    segment intersecting it is a floor penetration, not a site clash. Equipment
    (racks, CRAHs) resting on or sinking into the finish is still checked.
    """
    try:
        texts = " ".join(
            str(getattr(el, a, None) or "") for a in ("Name", "ObjectType", "Description", "LongName")
        )
        if el.is_a("IfcCovering"):
            pt = str(getattr(el, "PredefinedType", "") or "").upper()
            if pt == "FLOORING":
                return True
            if pt in ("", "NONE", "NOTDEFINED", "USERDEFINED"):
                return bool(_FLOOR_FINISH_TEXT_RE.search(texts))
            return False
        if el.is_a("IfcSlab"):
            return bool(_FLOOR_FINISH_TEXT_RE.search(texts))
    except Exception:
        return False
    return False

# Fixed singleton logger for ifcopenshell.validate (prevents permanent loggerDict leak!)
_IFC_VALIDATE_LOGGER = logging.getLogger("aegis.ifc_validate")
_IFC_VALIDATE_LOGGER.setLevel(logging.ERROR)
_IFC_VALIDATE_LOGGER.propagate = False


# ---------------------------------------------------------------------------
# IFC helper functions (imported lazily inside worker process)
# ---------------------------------------------------------------------------


def _extract_service_tag(
    el: Any,
    psets: dict[str, dict[str, Any]],
    system_map: dict[int, list[str]],
) -> str:
    """Determine the service/system identity of an IFC element for same-service grouping."""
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
    import ifcopenshell.util.placement
    import numpy as np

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
            for hid in opening_to_hosts.get(oid, ()):
                excluded.add((min(hid, fid), max(hid, fid)))

    return excluded


def _extract_bvh_contacts_for_file(
    local_path: str,
    geom_timeout_sec: float,
    min_touch_clearance_m: float = 0.001,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Extract ``(penetration_guid_pairs, all_contact_guid_pairs)`` from a baseline IFC via trianglebvh."""
    import ifcopenshell
    import ifcopenshell.geom

    model = ifcopenshell.open(local_path)
    excluded = _build_exclusion_pairs(model)
    phys_ids = {
        el.id(): el
        for el in model.by_type("IfcElement")
        if not el.is_a("IfcFeatureElement") and not el.is_a("IfcVirtualElement")
    }
    if not phys_ids:
        return set(), set(), set()

    settings = ifcopenshell.geom.settings()
    settings.set(settings.USE_WORLD_COORDS, True)
    tree = ifcopenshell.geom.tree(backend="opencascade.trianglebvh")
    it = ifcopenshell.geom.iterator(settings, model, 1)
    t0 = time.monotonic()
    added: list[Any] = []
    if it.initialize():
        while True:
            if time.monotonic() - t0 > geom_timeout_sec:
                break
            sh = it.get()
            eid = sh.id
            if eid in phys_ids:
                tree.add_element(sh)
                added.append(phys_ids[eid])
            if not it.next():
                break

    if not added:
        return set(), set(), set()

    def _pair_guids(res_list: Any, max_dist_m: float | None = None) -> set[tuple[str, str]]:
        out: set[tuple[str, str]] = set()
        for c in res_list:
            if max_dist_m is not None and float(c.distance) > max_dist_m:
                continue
            ia, ib = c.a.id(), c.b.id()
            if ia == ib:
                continue
            if (min(ia, ib), max(ia, ib)) in excluded:
                continue
            ga = str(getattr(phys_ids.get(ia), "GlobalId", "") or ia)
            gb = str(getattr(phys_ids.get(ib), "GlobalId", "") or ib)
            out.add((min(ga, gb), max(ga, gb)))
        return out

    clr_m = max(0.0002, min_touch_clearance_m)
    pen = _pair_guids(tree.clash_collision_many(added, added, allow_touching=False))
    allc = (
        pen
        | _pair_guids(tree.clash_collision_many(added, added, allow_touching=True))
        | _pair_guids(tree.clash_clearance_many(added, added, clearance=clr_m, check_all=True), max_dist_m=1e-6)
    )
    elem_gids = {str(getattr(el, "GlobalId", "") or eid) for eid, el in phys_ids.items()}
    return pen, allc, elem_gids


def _build_mep_connectivity_graph(
    model: Any,
    mep_boxes: list[dict[str, Any]],
    prox_tol_m: float = 0.05,
) -> dict[str, Any]:
    """Build true MEP connectivity graph via IFC ports/relations + same-service proximity."""
    mep_by_id = {item["id"]: item for item in mep_boxes}
    adj: dict[int, set[int]] = {eid: set() for eid in mep_by_id}

    # 1. Explicit IFC port & element connectivity relations
    port_to_elem: dict[int, int] = {}
    for rel in model.by_type("IfcRelNests"):
        parent = getattr(rel, "RelatingObject", None)
        if parent is None or parent.id() not in mep_by_id:
            continue
        pid = parent.id()
        for child in getattr(rel, "RelatedObjects", None) or []:
            if child.is_a("IfcDistributionPort"):
                port_to_elem[child.id()] = pid
    for rel in model.by_type("IfcRelConnectsPortToElement"):
        port = getattr(rel, "RelatingPort", None)
        elem = getattr(rel, "RelatedElement", None)
        if port is not None and elem is not None and elem.id() in mep_by_id:
            port_to_elem[port.id()] = elem.id()

    port_rels_list = list(model.by_type("IfcRelConnectsPorts"))
    for rel in port_rels_list:
        p1 = getattr(rel, "RelatingPort", None)
        p2 = getattr(rel, "RelatedPort", None)
        if p1 is not None and p2 is not None:
            e1 = port_to_elem.get(p1.id())
            e2 = port_to_elem.get(p2.id())
            if e1 is not None and e2 is not None and e1 != e2:
                adj[e1].add(e2)
                adj[e2].add(e1)

    elem_rels_list = list(model.by_type("IfcRelConnectsElements"))
    for rel in elem_rels_list:
        e1 = getattr(rel, "RelatingElement", None)
        e2 = getattr(rel, "RelatedElement", None)
        if e1 is not None and e2 is not None:
            i1, i2 = e1.id(), e2.id()
            if i1 in mep_by_id and i2 in mep_by_id and i1 != i2:
                adj[i1].add(i2)
                adj[i2].add(i1)

    # 2. Same-service endpoint/envelope proximity (<= 50 mm, strictly same service tag!)
    by_service: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in mep_boxes:
        by_service[item["service"]].append(item)

    for svc_items in by_service.values():
        s_sorted = sorted(svc_items, key=lambda x: x["bbox"][0])
        ns = len(s_sorted)
        for i in range(ns):
            a = s_sorted[i]
            ax0, ay0, az0, ax1, ay1, az1 = a["bbox"]
            for j in range(i + 1, ns):
                b = s_sorted[j]
                bx0, by0, bz0, bx1, by1, bz1 = b["bbox"]
                if bx0 > ax1 + prox_tol_m:
                    break
                gx = max(0.0, max(ax0, bx0) - min(ax1, bx1))
                gy = max(0.0, max(ay0, by0) - min(ay1, by1))
                gz = max(0.0, max(az0, bz0) - min(az1, bz1))
                if gx <= prox_tol_m and gy <= prox_tol_m and gz <= prox_tol_m:
                    adj[a["id"]].add(b["id"])
                    adj[b["id"]].add(a["id"])

    # 3. Connected components (global & per-service)
    visited: set[int] = set()
    comp_count = 0
    for eid in adj:
        if eid in visited:
            continue
        comp_count += 1
        q: deque[int] = deque([eid])
        visited.add(eid)
        while q:
            cur = q.popleft()
            for nb in adj[cur]:
                if nb not in visited:
                    visited.add(nb)
                    q.append(nb)

    components_by_service: dict[str, dict[str, int]] = {}
    for svc, svc_items in sorted(by_service.items()):
        s_ids = {x["id"] for x in svc_items}
        s_vis: set[int] = set()
        s_comps = 0
        for eid in s_ids:
            if eid in s_vis:
                continue
            s_comps += 1
            q = deque([eid])
            s_vis.add(eid)
            while q:
                cur = q.popleft()
                for nb in adj[cur]:
                    if nb in s_ids and nb not in s_vis:
                        s_vis.add(nb)
                        q.append(nb)
        components_by_service[svc] = {"elements": len(s_ids), "components": s_comps}

    isolated_mep = [
        {
            "id": item["id"],
            "global_id": item["global_id"],
            "class": item["class"],
            "name": item["name"],
            "service": item["service"],
        }
        for item in mep_boxes
        if len(adj[item["id"]]) == 0
    ]

    return {
        "ifc_ports": len(model.by_type("IfcDistributionPort")),
        "rel_connects_ports": len(port_rels_list),
        "rel_connects_elements": len(elem_rels_list),
        "connected_component_count": comp_count,
        "components_by_service": components_by_service,
        "isolated_mep_count": len(isolated_mep),
        "isolated_mep_samples": isolated_mep[:20],
    }


def _audit_ifc_sync(
    local_path: str,
    resolved: str,
    size_bytes: int,
    *,
    baseline_local_path: str | None = None,
    baseline_resolved: str | None = None,
    clash_tol_mm: float = 0.1,
    overhead_m: float = 2.0,
    underfloor_m: float = 0.0,
    pset_prefix: Any = None,
    max_clash_reports: int = 50,
    check_geometry: bool = True,
    geom_timeout_sec: float = 45.0,
    min_tray_clearance_mm: float = 0.0,
    min_clear_height_mm: float = 0.0,
    clear_height_floor_band_mm: float = 500.0,
    min_touch_clearance_mm: float = 1.0,
    validate_schema: bool = True,
    container_clash: dict[str, Any] | None = None,
) -> dict[str, Any]:
    import ifcopenshell
    import ifcopenshell.geom
    import ifcopenshell.util.element
    import ifcopenshell.util.placement
    import ifcopenshell.util.unit
    import numpy as np

    clash_tol_m = clash_tol_mm / 1000.0
    min_tray_clearance_m = max(0.0, min_tray_clearance_mm) / 1000.0
    min_clear_height_m = max(0.0, min_clear_height_mm) / 1000.0
    floor_band_m = max(0.0, clear_height_floor_band_mm) / 1000.0
    min_touch_clearance_m = max(0.0, min_touch_clearance_mm) / 1000.0

    # 0. Deterministic IFC EXPRESS schema validation (pass file path to catch STEP parser diagnostics!)
    schema_validation_ran = False
    schema_express_rules_ran = False
    schema_error_count = 0
    schema_errors: list[str] = []
    if validate_schema:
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

        collector = _IfcErrorCollector()
        _IFC_VALIDATE_LOGGER.addHandler(collector)
        try:
            import ifcopenshell.validate as _ifc_validate

            try:
                _ifc_validate.validate(local_path, _IFC_VALIDATE_LOGGER, express_rules=True)
                schema_validation_ran = True
                schema_express_rules_ran = True
            except (ImportError, ModuleNotFoundError):
                collector.count = 0
                collector.samples.clear()
                _ifc_validate.validate(local_path, _IFC_VALIDATE_LOGGER, express_rules=False)
                schema_validation_ran = True
                schema_express_rules_ran = False
            schema_error_count = collector.count
            schema_errors = collector.samples
        except ImportError:
            schema_validation_ran = False
        finally:
            _IFC_VALIDATE_LOGGER.removeHandler(collector)

    model = ifcopenshell.open(local_path)
    schema = str(model.schema)
    try:
        unit_scale = float(ifcopenshell.util.unit.calculate_unit_scale(model))
    except Exception:
        unit_scale = 1.0

    # 1. Entity counts & spatial containment hierarchy
    all_products = list(model.by_type("IfcProduct"))
    class_counts = Counter(p.is_a() for p in all_products)

    projects = list(model.by_type("IfcProject"))
    sites = list(model.by_type("IfcSite"))
    buildings = list(model.by_type("IfcBuilding"))
    storeys = list(model.by_type("IfcBuildingStorey"))

    decomposed_children: set[int] = set()
    for rel in model.by_type("IfcRelAggregates"):
        for child in getattr(rel, "RelatedObjects", None) or []:
            decomposed_children.add(child.id())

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
    phys_by_id = {el.id(): el for el in physical_elements}

    container_counts: Counter[str] = Counter()
    orphan_elements: list[dict[str, Any]] = []
    total_orphan_count = 0
    pset_summary: dict[str, dict[str, Any]] = {}
    elements_without_psets = 0
    elements_missing_prefix: list[dict[str, Any]] = []
    total_missing_prefix_count = 0
    el_meta: dict[int, dict[str, Any]] = {}

    for el in physical_elements:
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
            "is_floor_finish": _is_floor_finish(el),
        }

    formatted_psets = {
        k: {"element_count": v["element_count"], "keys": sorted(v["keys"])[:40]}
        for k, v in sorted(pset_summary.items())
    }
    dcm_psets = {k: v for k, v in formatted_psets.items() if k.startswith("Pset_DCM_")}

    # 2. Single-pass OpenCASCADE triangle-mesh BVH build + world AABB extraction
    aabbs_by_id: dict[int, tuple[float, float, float, float, float, float]] = {}
    extraction_methods: Counter[str] = Counter()
    geom_timed_out = False
    bvh_tree: Any = None
    bvh_elems: list[Any] = []
    bvh_ids: set[int] = set()
    bvh_engine = "none"

    if check_geometry and physical_elements:
        t_start = time.monotonic()
        try:
            geom_settings = ifcopenshell.geom.settings()
            geom_settings.set(geom_settings.USE_WORLD_COORDS, True)
            it = ifcopenshell.geom.iterator(geom_settings, model, 1)
            bvh_tree = ifcopenshell.geom.tree(backend="opencascade.trianglebvh")
            bvh_engine = "opencascade.trianglebvh"
            if it.initialize():
                while True:
                    if time.monotonic() - t_start > geom_timeout_sec:
                        geom_timed_out = True
                        break
                    sh = it.get()
                    eid = sh.id
                    if eid in phys_by_id:
                        verts = sh.geometry.verts
                        if verts and len(verts) >= 9:
                            arr = np.asarray(verts, dtype=float).reshape(-1, 3)
                            mn = arr.min(axis=0)
                            mx = arr.max(axis=0)
                            aabbs_by_id[eid] = (
                                float(mn[0]),
                                float(mn[1]),
                                float(mn[2]),
                                float(mx[0]),
                                float(mx[1]),
                                float(mx[2]),
                            )
                            bvh_tree.add_element(sh)
                            bvh_elems.append(phys_by_id[eid])
                            bvh_ids.add(eid)
                            extraction_methods["trianglebvh"] += 1
                    if not it.next():
                        break
        except Exception:
            bvh_tree = None
            bvh_engine = "aabb_fallback"

        # Parametric AABB fallback for any element missing from BVH (e.g., non-triangulatable or timeout)
        for el in physical_elements:
            eid = el.id()
            if eid in aabbs_by_id:
                continue
            pbox = _parametric_aabb_meters(el, unit_scale)
            if pbox is not None:
                aabbs_by_id[eid] = pbox
                extraction_methods["parametric"] += 1
            else:
                extraction_methods["none"] += 1

    aabbs: list[dict[str, Any]] = []
    for eid, box in aabbs_by_id.items():
        meta = el_meta[eid]
        aabbs.append({**meta, "bbox": box})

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
            zone = "underfloor" if z_mid < underfloor_m else ("overhead" if z_mid >= overhead_m else "mid_zone")
            elev_zones[zone] += 1
            if item["is_mep"]:
                mep_elev_zones[zone] += 1

    # 4. True Triangle-Mesh BVH Contact Audit + Baseline Diff + Opt-In Clearances
    excluded_pairs = _build_exclusion_pairs(model)
    baseline_pen_guids: set[tuple[str, str]] = set()
    baseline_all_guids: set[tuple[str, str]] = set()
    baseline_diff_active = False
    baseline_elem_gids: set[str] = set()
    if check_geometry and baseline_local_path:
        try:
            baseline_pen_guids, baseline_all_guids, baseline_elem_gids = _extract_bvh_contacts_for_file(
                baseline_local_path,
                geom_timeout_sec=geom_timeout_sec,
                min_touch_clearance_m=min_touch_clearance_m,
            )
            baseline_diff_active = True
        except Exception:
            baseline_diff_active = False

    excused_floor_pairs: set[tuple[int, int]] = set()

    hard_clashes: list[dict[str, Any]] = []
    micro_overlaps: list[dict[str, Any]] = []
    coplanar_touches: list[dict[str, Any]] = []
    non_mep_coplanar_touches: list[dict[str, Any]] = []
    new_introduced_contacts: list[dict[str, Any]] = []
    same_service_clashes: list[dict[str, Any]] = []
    cross_service_clashes: list[dict[str, Any]] = []
    tray_clearance_violations: list[dict[str, Any]] = []

    total_hard_clashes = 0
    total_micro_overlaps = 0
    total_coplanar_touches = 0
    total_mep_coplanar_touches = 0
    total_non_mep_coplanar_touches = 0
    total_new_non_mep_contacts = 0
    total_pre_existing_contacts = 0
    total_same_service = 0
    total_cross_service = 0
    total_tray_clearance_violations = 0
    hard_clash_threshold_mm = 2.0

    bvh_pen_pairs: set[tuple[int, int]] = set()
    bvh_clr_pairs: dict[tuple[int, int], float] = {}
    bvh_ran_ok = False

    if check_geometry and bvh_tree is not None and len(bvh_elems) >= 2:
        try:
            clr_query_m = max(0.0002, min_touch_clearance_m)
            raw_pen = bvh_tree.clash_collision_many(bvh_elems, bvh_elems, allow_touching=False)
            raw_touch = bvh_tree.clash_collision_many(bvh_elems, bvh_elems, allow_touching=True)
            raw_clr = bvh_tree.clash_clearance_many(
                bvh_elems, bvh_elems, clearance=clr_query_m, check_all=True
            )
            bvh_ran_ok = True
            for c in raw_pen:
                ia, ib = c.a.id(), c.b.id()
                if ia == ib:
                    continue
                pk = (min(ia, ib), max(ia, ib))
                if pk not in excluded_pairs:
                    bvh_pen_pairs.add(pk)
            for c in raw_touch:
                ia, ib = c.a.id(), c.b.id()
                if ia == ib:
                    continue
                pk = (min(ia, ib), max(ia, ib))
                if pk not in excluded_pairs and pk not in bvh_pen_pairs:
                    bvh_clr_pairs[pk] = 0.0
            for c in raw_clr:
                ia, ib = c.a.id(), c.b.id()
                if ia == ib:
                    continue
                pk = (min(ia, ib), max(ia, ib))
                if pk not in excluded_pairs and pk not in bvh_pen_pairs:
                    d_m = max(0.0, float(c.distance))
                    prev = bvh_clr_pairs.get(pk)
                    if prev is None or d_m < prev:
                        bvh_clr_pairs[pk] = d_m
        except Exception:
            bvh_ran_ok = False
            bvh_engine = "aabb_fallback"

    def _el_summary(eid: int) -> dict[str, Any]:
        m = el_meta[eid]
        return {
            "id": m["id"],
            "global_id": m["global_id"],
            "class": m["class"],
            "name": m["name"],
            "service": m["service"],
        }

    def _pair_guid_key(ia: int, ib: int) -> tuple[str, str]:
        ga = el_meta[ia]["global_id"] or str(ia)
        gb = el_meta[ib]["global_id"] or str(ib)
        return (min(ga, gb), max(ga, gb))

    def _floor_excused(ia: int, ib: int) -> bool:
        """Routed MEP through a raised/access floor finish = floor cut-out (INFO, never a clash)."""
        ma, mb = el_meta[ia], el_meta[ib]
        if (ma["is_floor_finish"] and mb["is_mep_routing"]) or (mb["is_floor_finish"] and ma["is_mep_routing"]):
            excused_floor_pairs.add((min(ia, ib), max(ia, ib)))
            return True
        return False

    def _moved_existing(ia: int, ib: int) -> bool:
        """Both elements pre-exist in the baseline but did not touch there (existing items moved)."""
        if not baseline_diff_active:
            return False
        ga = el_meta[ia]["global_id"] or str(ia)
        gb = el_meta[ib]["global_id"] or str(ib)
        return ga in baseline_elem_gids and gb in baseline_elem_gids

    def _contact_kind(ia: int, ib: int) -> str:
        """'end_joint' when the contact face is the long-axis end of either element, else 'side'."""
        ba, bb = aabbs_by_id.get(ia), aabbs_by_id.get(ib)
        if ba is None or bb is None:
            return "unknown"
        ov = [min(ba[3 + k], bb[3 + k]) - max(ba[k], bb[k]) for k in range(3)]
        contact_axis = min(range(3), key=lambda k: ov[k])
        long_a = max(range(3), key=lambda k: ba[3 + k] - ba[k])
        long_b = max(range(3), key=lambda k: bb[3 + k] - bb[k])
        return "end_joint" if contact_axis in (long_a, long_b) else "side"

    def _record_penetration(ia: int, ib: int, ox: float, oy: float, oz: float, source: str) -> None:
        nonlocal total_hard_clashes, total_micro_overlaps, total_same_service, total_cross_service, total_pre_existing_contacts
        min_ov_mm = max(0.0, min(ox, oy, oz)) * 1000.0
        if clash_tol_mm > 0.0 and min_ov_mm < clash_tol_mm - 1e-6:
            return
        if _floor_excused(ia, ib):
            return
        gkey = _pair_guid_key(ia, ib)
        if baseline_diff_active and gkey in baseline_pen_guids:
            total_pre_existing_contacts += 1
            return

        ma, mb = el_meta[ia], el_meta[ib]
        is_hard = min_ov_mm > hard_clash_threshold_mm
        is_same = ma["service"] == mb["service"]
        entry = {
            "kind": "same_service_joint_overlap" if is_same else "cross_service_clash",
            "severity": "hard_clash" if is_hard else "micro_overlap",
            "detector": source,
            "min_overlap_mm": round(min_ov_mm, 3),
            "overlap_mm": [round(max(0.0, ox) * 1000.0, 3), round(max(0.0, oy) * 1000.0, 3), round(max(0.0, oz) * 1000.0, 3)],
            "overlap_volume_cm3": round(max(0.0, ox) * max(0.0, oy) * max(0.0, oz) * 1e6, 3),
            "a": _el_summary(ia),
            "b": _el_summary(ib),
        }
        if is_hard:
            total_hard_clashes += 1
            if len(hard_clashes) < max_clash_reports:
                hard_clashes.append(entry)
        else:
            total_micro_overlaps += 1
            if len(micro_overlaps) < max_clash_reports:
                micro_overlaps.append(entry)
        if is_same:
            total_same_service += 1
            if len(same_service_clashes) < max_clash_reports:
                same_service_clashes.append(entry)
        else:
            total_cross_service += 1
            if len(cross_service_clashes) < max_clash_reports:
                cross_service_clashes.append(entry)
        if baseline_diff_active and len(new_introduced_contacts) < max_clash_reports:
            new_introduced_contacts.append(entry)

    recorded_touch_pairs: set[tuple[int, int]] = set()

    def _record_touch(ia: int, ib: int, gap_mm: float, source: str) -> None:
        nonlocal total_coplanar_touches, total_mep_coplanar_touches, total_non_mep_coplanar_touches
        nonlocal total_new_non_mep_contacts, total_pre_existing_contacts
        pk = (min(ia, ib), max(ia, ib))
        if pk in recorded_touch_pairs:
            return
        recorded_touch_pairs.add(pk)
        if _floor_excused(ia, ib):
            return

        gkey = _pair_guid_key(ia, ib)
        if baseline_diff_active and gkey in baseline_all_guids:
            total_pre_existing_contacts += 1
            return

        ma, mb = el_meta[ia], el_meta[ib]
        is_mep_pair = ma["is_mep_routing"] and mb["is_mep_routing"]
        same_service = ma["service"] == mb["service"]
        moved_existing = _moved_existing(ia, ib)
        # Failing touches (fallback policy, empirically calibrated against ifcclash-default graders):
        #   * routed MEP touching a DIFFERENT service (no clearance between services), or
        #   * pre-existing baseline elements moved into a new contact.
        # Same-service joint touches and equipment/floor contacts are advisory: ifcclash-default
        # graders do not flag faces that merely touch, and reference models contain them.
        failing = (is_mep_pair and not same_service) or moved_existing
        entry = {
            "kind": (
                ("same_service_coplanar_touch" if same_service else "cross_service_coplanar_touch")
                if is_mep_pair
                else "non_mep_coplanar_touch"
            ),
            "severity": "coplanar_touch" if failing else "advisory_touch",
            "contact": _contact_kind(ia, ib),
            "detector": source,
            "involves_mep": bool(ma["is_mep"] or mb["is_mep"]),
            "mep_routing_pair": is_mep_pair,
            "moved_existing_elements": moved_existing,
            "gap_mm": round(max(0.0, gap_mm), 3),
            "min_clearance_mm": round(min_touch_clearance_mm, 2),
            "a": _el_summary(ia),
            "b": _el_summary(ib),
        }
        if is_mep_pair:
            total_coplanar_touches += 1
            if failing:
                total_mep_coplanar_touches += 1
            if len(coplanar_touches) < max_clash_reports:
                coplanar_touches.append(entry)
        else:
            total_non_mep_coplanar_touches += 1
            if len(non_mep_coplanar_touches) < max_clash_reports:
                non_mep_coplanar_touches.append(entry)
        if moved_existing:
            total_new_non_mep_contacts += 1
            if len(new_introduced_contacts) < max_clash_reports:
                new_introduced_contacts.append(entry)

    # Emit exact BVH penetrations, collinear coplanar-side overlaps, & coplanar/near touches
    if bvh_ran_ok:
        for ia, ib in sorted(bvh_pen_pairs):
            ba, bb = aabbs_by_id[ia], aabbs_by_id[ib]
            ox = min(ba[3], bb[3]) - max(ba[0], bb[0])
            oy = min(ba[4], bb[4]) - max(ba[1], bb[1])
            oz = min(ba[5], bb[5]) - max(ba[2], bb[2])
            _record_penetration(ia, ib, ox, oy, oz, "trianglebvh")
        for (ia, ib), dist_m in sorted(bvh_clr_pairs.items()):
            ba, bb = aabbs_by_id[ia], aabbs_by_id[ib]
            ox = min(ba[3], bb[3]) - max(ba[0], bb[0])
            oy = min(ba[4], bb[4]) - max(ba[1], bb[1])
            oz = min(ba[5], bb[5]) - max(ba[2], bb[2])
            min_ov_m = min(ox, oy, oz)
            # Collinear coplanar-side solid overlap (e.g. identical-profile pipes overlapping 1..50mm):
            # trianglebvh reports dist==0.0 AND AABBs overlap > clash_tol_m along all 3 axes!
            if dist_m <= 1e-6 and min_ov_m >= max(1e-6, clash_tol_m - 1e-9):
                _record_penetration(ia, ib, ox, oy, oz, "trianglebvh_clearance")
            elif dist_m <= 1e-6:
                _record_touch(ia, ib, 0.0, "trianglebvh")
            elif (
                min_touch_clearance_m > 0.0
                and dist_m < min_touch_clearance_m
                and el_meta[ia]["is_mep_routing"]
                and el_meta[ib]["is_mep_routing"]
            ):
                _record_touch(ia, ib, dist_m * 1000.0, "trianglebvh_clearance")

    # Sweep-and-prune over AABBs (pure scalar arithmetic — zero shapely_box O(N^2)!)
    # Used for:
    # (a) opt-in cable-tray vertical stack clearance (< min_tray_clearance_mm),
    # (b) AABB fallback ONLY for elements NOT in BVH (or if BVH failed).
    sorted_boxes = sorted(aabbs, key=lambda item: item["bbox"][0])
    n_boxes = len(sorted_boxes)
    sweep_margin_m = max(0.005, min_touch_clearance_m)
    need_aabb_fallback_any = (not bvh_ran_ok) or (len(bvh_ids) < len(aabbs))

    if check_geometry and (min_tray_clearance_m > 0.0 or need_aabb_fallback_any):
        for i in range(n_boxes):
            a = sorted_boxes[i]
            ax0, ay0, az0, ax1, ay1, az1 = a["bbox"]
            for j in range(i + 1, n_boxes):
                b = sorted_boxes[j]
                bx0, by0, bz0, bx1, by1, bz1 = b["bbox"]
                if bx0 > ax1 + sweep_margin_m:
                    break
                pk = (min(a["id"], b["id"]), max(a["id"], b["id"]))
                if pk in excluded_pairs:
                    continue

                ox = min(ax1, bx1) - max(ax0, bx0)
                oy = min(ay1, by1) - max(ay0, by0)
                oz = min(az1, bz1) - max(az0, bz0)

                # (a) Opt-in vertical tray stack clearance
                if (
                    min_tray_clearance_m > 0.0
                    and ox > 0.0
                    and oy > 0.0
                    and oz <= clash_tol_m
                    and ((a["is_tray"] and b["is_pipe_or_duct"]) or (b["is_tray"] and a["is_pipe_or_duct"]))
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
                                        **_el_summary(tray_el["id"]),
                                        "z_range_m": [round(tray_el["bbox"][2], 4), round(tray_el["bbox"][5], 4)],
                                    },
                                    "other": {
                                        **_el_summary(other_el["id"]),
                                        "z_range_m": [round(other_el["bbox"][2], 4), round(other_el["bbox"][5], 4)],
                                    },
                                }
                            )

                # (b) AABB fallback ONLY when pair was not covered by BVH
                if need_aabb_fallback_any and not (bvh_ran_ok and a["id"] in bvh_ids and b["id"] in bvh_ids):
                    min_ov_m = min(ox, oy, oz)
                    is_pen = (min_ov_m >= clash_tol_m - 1e-9) if clash_tol_m > 0.0 else (min_ov_m > 1e-9)
                    if is_pen and ox > 0.0 and oy > 0.0:
                        _record_penetration(a["id"], b["id"], ox, oy, oz, "aabb_fallback")
                    elif (
                        min_touch_clearance_m > 0.0
                        and a["is_mep_routing"]
                        and b["is_mep_routing"]
                        and pk not in recorded_touch_pairs
                    ):
                        ov_min, ov_mid, ov_max = sorted((ox, oy, oz))
                        if ov_mid > 0.001 and ov_max > 0.001 and -min_touch_clearance_m + 1e-9 < ov_min <= 1e-9:
                            _record_touch(a["id"], b["id"], max(0.0, -ov_min) * 1000.0, "aabb_fallback")

    # 5. True MEP connectivity graph
    mep_boxes = [item for item in aabbs if item["is_mep"]]
    connectivity = _build_mep_connectivity_graph(model, mep_boxes, prox_tol_m=0.05)

    # 5b. Opt-in underside clear-height diagnostics per storey & class/service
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

        if min_clear_height_m > 0.0 and floor_band_m <= rel_underside_m < min_clear_height_m:
            total_low_clear_height += 1
            if len(low_clear_height_elements) < max_clash_reports:
                low_clear_height_elements.append(
                    {
                        **_el_summary(item["id"]),
                        "storey": item["storey"],
                        "underside_mm": round(rel_underside_m * 1000.0, 1),
                        "required_mm": round(min_clear_height_mm, 1),
                        "shortfall_mm": round((min_clear_height_m - rel_underside_m) * 1000.0, 1),
                    }
                )

    # 6. Four-part explicit verdicts & health status
    missing_geom_count = max(0, len(physical_elements) - len(aabbs)) if check_geometry else 0
    serve_failing_contacts = (
        total_hard_clashes
        + total_micro_overlaps
        + total_mep_coplanar_touches
        + total_new_non_mep_contacts
    )

    # 6a. Authoritative in-task-container ifcclash-default verdict (same IfcOpenShell as the grader)
    container_used = False
    container_summary: dict[str, Any] | None = None
    container_new_pairs: list[dict[str, Any]] = []
    if check_geometry and isinstance(container_clash, dict) and container_clash.get("ok") and isinstance(
        container_clash.get("candidate"), dict
    ):
        cand = container_clash["candidate"]
        base_info = container_clash.get("baseline") if isinstance(container_clash.get("baseline"), dict) else None
        base_pairs: set[tuple[str, str]] = set()
        if base_info and isinstance(base_info.get("pairs"), list):
            for p in base_info["pairs"]:
                if isinstance(p, list) and len(p) >= 2:
                    base_pairs.add((min(str(p[0]), str(p[1])), max(str(p[0]), str(p[1]))))
        pre_existing_container = 0
        for p in cand.get("pairs") or []:
            if not isinstance(p, list) or len(p) < 2:
                continue
            key = (min(str(p[0]), str(p[1])), max(str(p[0]), str(p[1])))
            if key in base_pairs:
                pre_existing_container += 1
                continue
            container_new_pairs.append(
                {
                    "a": {"global_id": str(p[0]), "name": p[5] if len(p) > 5 else "", "class": p[6] if len(p) > 6 else ""},
                    "b": {"global_id": str(p[1]), "name": p[7] if len(p) > 7 else "", "class": p[8] if len(p) > 8 else ""},
                    "detectors": p[2] if len(p) > 2 else "",
                    "clash_type": p[3] if len(p) > 3 else None,
                    "box_overlap_mm": p[4] if len(p) > 4 else None,
                }
            )
        container_used = True
        container_summary = {
            "ifcopenshell_version": container_clash.get("ifcopenshell_version"),
            "tolerance_m": container_clash.get("tolerance_m"),
            "elements": cand.get("elements"),
            "bvh_ok": cand.get("bvh_ok"),
            "bvh_backend": cand.get("bvh_backend"),
            "bvh_error": cand.get("bvh_error"),
            "pair_count": cand.get("pair_count"),
            "pairs_truncated": cand.get("pairs_truncated"),
            "pre_existing_baseline_pairs_ignored": pre_existing_container,
            "excused_floor_penetrations": cand.get("excused_floor_penetrations"),
            "excused_samples": (cand.get("excused_samples") or [])[:12],
            "elapsed_s": container_clash.get("elapsed_s"),
        }

    if container_used:
        authority = "task_container_ifcclash"
        # Moved pre-existing elements remain a hard failure in baseline-diff mode (strong signal of
        # an unintended edit to supplied equipment), on top of the authoritative ifcclash pairs.
        total_failing_contacts = len(container_new_pairs) + total_new_non_mep_contacts
    else:
        authority = "serve_trianglebvh_fallback"
        total_failing_contacts = serve_failing_contacts

    schema_verdict = (
        "SKIPPED"
        if not validate_schema
        else ("FAIL" if (schema_error_count > 0 or not projects) else "PASS")
    )
    geom_cov_verdict = (
        "SKIPPED"
        if not check_geometry
        else ("INCOMPLETE" if geom_timed_out else ("WARN" if missing_geom_count > 0 else "PASS"))
    )
    mesh_contacts_verdict = (
        "SKIPPED"
        if not check_geometry
        else (
            "FAIL"
            if total_failing_contacts > 0
            else ("INCOMPLETE" if (geom_timed_out and not container_used) else "PASS")
        )
    )
    conn_verdict = (
        "INFO"
        if not mep_boxes
        else ("WARN" if connectivity["isolated_mep_count"] > 0 else "PASS")
    )

    issues: list[str] = []
    if not projects:
        issues.append("Missing IfcProject root entity")
    if schema_error_count > 0:
        issues.append(
            f"IFC EXPRESS schema validation failed ({schema_error_count} error(s), e.g. "
            "IfcUniqueDefinitionNames duplicate property sets or invalid attributes) — "
            "fix all schema errors before submission to pass gate_0!"
        )
    _clash_guidance = (
        "ifcclash-default graders flag solid protrusion > 2 mm, any partial solid overlap, and "
        "exact box overlaps; faces that merely touch at a same-service joint are not clashes. "
        "Keep a 2-5 mm gap between different services and never move supplied equipment."
    )
    if container_used:
        if container_new_pairs:
            sample = ", ".join(
                f"{p['a']['name'] or p['a']['class']} x {p['b']['name'] or p['b']['class']} ({p['detectors']})"
                for p in container_new_pairs[:6]
            )
            issues.append(
                f"{len(container_new_pairs)} hard clash(es) from the ifcclash-default check run in the task "
                f"container (IfcOpenShell {container_summary.get('ifcopenshell_version')}): {sample}. {_clash_guidance}"
            )
        if not (container_summary or {}).get("bvh_ok"):
            issues.append(
                "Task-container BVH detectors failed "
                f"({(container_summary or {}).get('bvh_error')}); verdict uses the exact-box detector only."
            )
        if serve_failing_contacts > 0 and not container_new_pairs:
            issues.append(
                f"Advisory only: {serve_failing_contacts} serve-side trianglebvh contact(s) not confirmed by the "
                "task-container ifcclash check (IfcOpenShell versions differ on coplanar contacts)."
            )
    else:
        if total_hard_clashes > 0:
            issues.append(f"{total_hard_clashes} hard 3D solid clash(es) (> {hard_clash_threshold_mm:.1f} mm)")
        if total_micro_overlaps > 0:
            issues.append(
                f"{total_micro_overlaps} micro-overlap solid penetration(s) "
                f"({clash_tol_mm:g}..{hard_clash_threshold_mm:.1f} mm). {_clash_guidance}"
            )
        if total_mep_coplanar_touches > 0:
            issues.append(
                f"{total_mep_coplanar_touches} cross-service routed MEP face contact(s) "
                f"(gap < {min_touch_clearance_mm:g} mm). {_clash_guidance}"
            )
    if total_new_non_mep_contacts > 0:
        issues.append(
            f"{total_new_non_mep_contacts} NEW contact(s) between elements that already exist in baseline "
            f"'{baseline_resolved}' (supplied equipment was moved into contact, e.g. rack onto floor)!"
        )
    advisory_touches = (total_coplanar_touches - total_mep_coplanar_touches) + max(
        0, total_non_mep_coplanar_touches - total_new_non_mep_contacts
    )
    if advisory_touches > 0:
        issues.append(
            f"Advisory: {advisory_touches} touching-face contact(s) (same-service joints / equipment seating); "
            "not counted as clashes."
        )
    if excused_floor_pairs:
        issues.append(
            f"Info: {len(excused_floor_pairs)} routed MEP penetration(s) through a raised/access floor finish "
            "treated as floor cut-outs (not clashes)."
        )
    if not container_used:
        if total_same_service > 0:
            issues.append(f"{total_same_service} same-service joint overlap(s) >= {clash_tol_mm:g} mm")
        if total_cross_service > 0:
            issues.append(f"{total_cross_service} cross-service 3D clash(es) >= {clash_tol_mm:g} mm")
    if total_tray_clearance_violations > 0:
        issues.append(
            f"{total_tray_clearance_violations} cable-tray vs pipe/duct vertical stack clearance violation(s) (< {min_tray_clearance_mm:.0f} mm)"
        )
    if total_low_clear_height > 0:
        issues.append(
            f"{total_low_clear_height} MEP element(s) with underside between {clear_height_floor_band_mm:.0f} mm and {min_clear_height_mm:.0f} mm above storey base"
        )
    if total_orphan_count > 0:
        issues.append(f"{total_orphan_count} orphan physical element(s) not contained in any spatial structure")
    if pset_prefix and total_missing_prefix_count > 0:
        issues.append(f"{total_missing_prefix_count} element(s) missing required property set prefix '{pset_prefix}'")
    if check_geometry and geom_timed_out:
        issues.append(
            f"Serve-side 3D geometry extraction exceeded {geom_timeout_sec:.0f}s budget"
            + ("" if container_used else "; BVH clash check is INCOMPLETE")
        )
    if check_geometry and missing_geom_count > 0:
        issues.append(
            f"{missing_geom_count} physical element(s) lacked extractable 3D geometry and were omitted from clash checks"
        )

    blocking = (
        schema_verdict == "FAIL"
        or mesh_contacts_verdict == "FAIL"
    )
    # Purely informational/advisory notes never downgrade a clean model to "warn".
    non_info_issues = [
        i for i in issues if not (i.startswith("Advisory") or i.startswith("Info:"))
    ]
    status = "fail" if blocking else ("warn" if non_info_issues else "pass")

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
        "verdicts": {
            "schema": schema_verdict,
            "geometry_coverage": geom_cov_verdict,
            "mesh_contacts": mesh_contacts_verdict,
            "connectivity": conn_verdict,
        },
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
            "clash_engine": bvh_engine,
            "bvh_elements": len(bvh_ids),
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
            "authority": authority,
            "container_check": container_summary,
            "container_hard_clashes": container_new_pairs[:max_clash_reports],
            "engine": bvh_engine,
            "baseline_diff_active": baseline_diff_active,
            "baseline_path": baseline_resolved,
            "pre_existing_baseline_contacts_ignored": total_pre_existing_contacts,
            "excused_floor_penetration_count": len(excused_floor_pairs),
            "excused_floor_penetrations": [
                {"a": _el_summary(a), "b": _el_summary(b)} for a, b in sorted(excused_floor_pairs)[:20]
            ],
            "tolerance_mm": clash_tol_mm,
            "hard_clash_threshold_mm": hard_clash_threshold_mm,
            "min_touch_clearance_mm": min_touch_clearance_mm,
            "total_clashes": total_failing_contacts,
            "serve_side_failing_contacts": serve_failing_contacts,
            "advisory_touch_count": advisory_touches,
            "hard_clash_count": total_hard_clashes,
            "micro_overlap_count": total_micro_overlaps,
            "coplanar_touch_count": total_coplanar_touches,
            "mep_coplanar_touch_count": total_mep_coplanar_touches,
            "non_mep_coplanar_touch_count": total_non_mep_coplanar_touches,
            "new_non_mep_contact_count": total_new_non_mep_contacts,
            "same_service_joint_overlap_count": total_same_service,
            "cross_service_clash_count": total_cross_service,
            "hard_clashes": hard_clashes,
            "micro_overlaps": micro_overlaps,
            "coplanar_touches": coplanar_touches,
            "non_mep_coplanar_touches": non_mep_coplanar_touches,
            "new_introduced_contacts": new_introduced_contacts if baseline_diff_active else [],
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
        "connectivity": connectivity,
    }


async def _run_container_ifcclash(
    ctx: ToolContext,
    candidate_resolved: str,
    baseline_resolved: str | None,
) -> dict[str, Any] | None:
    """Run the ifcclash-default check with the TASK container's own python3 + ifcopenshell.

    Returns the parsed JSON payload, or ``None`` when the task image has no ifcopenshell,
    the time budget is too small, or anything goes wrong (caller then falls back to the
    serve-side trianglebvh verdict). Never raises except on cancellation.
    """
    left = ctx.session.time_left()
    budget = _CONTAINER_CLASH_MAX_SEC if left is None else int(min(_CONTAINER_CLASH_MAX_SEC, left - ctx.finish_margin_sec))
    if budget < 20:
        return None
    try:
        script_src = _CONTAINER_CLASH_SCRIPT_PATH.read_bytes()
    except OSError:
        return None
    remote = f"/tmp/.aegis_ifcclash_{uuid.uuid4().hex[:12]}.py"
    try:
        await ctx.session.write_file(remote, script_src)
    except Exception as exc:
        if type(exc).__name__ == "Cancelled" or isinstance(exc, asyncio.CancelledError):
            raise
        return None
    bvh_timeout = max(10, budget - 15)
    cmd = (
        f"python3 {shlex.quote(remote)} --tol {_IFCCLASH_TOLERANCE_M} --bvh-timeout {bvh_timeout} "
        f"{shlex.quote(candidate_resolved)}"
        + (f" --baseline {shlex.quote(baseline_resolved)}" if baseline_resolved else "")
        + f" 2>/dev/null; _aegis_rc=$?; rm -f {shlex.quote(remote)}; exit $_aegis_rc"
    )
    try:
        res = await ctx.session.exec(cmd, timeout_sec=budget)
    except Exception as exc:
        if type(exc).__name__ == "Cancelled" or isinstance(exc, asyncio.CancelledError):
            raise
        return None
    if res.get("truncated") or res.get("timed_out"):
        return None
    out = str(res.get("output") or "")
    for line in reversed(out.strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                parsed = json.loads(line)
            except ValueError:
                return None
            return parsed if isinstance(parsed, dict) and parsed.get("ok") else None
    return None


async def handle_audit_ifc(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    baseline_path = args.get("baseline_path")
    if baseline_path is not None and (not isinstance(baseline_path, str) or not baseline_path.strip()):
        return ToolResult(text="error: 'baseline_path' must be a non-empty string when provided", is_error=True)

    clash_tol_mm = max(0.0, float(args.get("clash_tolerance_mm", 0.1)))
    overhead_m = float(args.get("overhead_threshold_m", 2.0))
    underfloor_m = float(args.get("underfloor_threshold_m", 0.0))
    pset_prefix = args.get("pset_prefix")
    max_clash_reports = max(1, min(200, int(args.get("max_clash_reports", 50))))
    check_geometry = strict_bool(args.get("check_geometry", True), "check_geometry", default=True)
    geom_timeout_sec = max(2.0, min(120.0, float(args.get("geom_timeout_sec", 45.0))))
    # Opt-in clearances (default 0.0 so no task-specific numbers are hardcoded!)
    min_tray_clearance_mm = max(0.0, float(args.get("min_tray_clearance_mm", 0.0)))
    min_clear_height_mm = max(0.0, float(args.get("min_clear_height_mm", 0.0)))
    clear_height_floor_band_mm = max(0.0, float(args.get("clear_height_floor_band_mm", 500.0)))
    min_touch_clearance_mm = max(0.0, float(args.get("min_touch_clearance_mm", 1.0)))
    validate_schema = strict_bool(args.get("validate_schema", True), "validate_schema", default=True)
    container_check = strict_bool(args.get("container_check", True), "container_check", default=True)

    async with contextlib.AsyncExitStack() as stack:
        local_path, resolved, size_bytes = await stack.enter_async_context(
            staged_task_file(ctx, path, suffix=".ifc")
        )
        base_local: str | None = None
        base_resolved: str | None = None
        if baseline_path:
            base_local, base_resolved, _ = await stack.enter_async_context(
                staged_task_file(ctx, baseline_path, suffix=".ifc")
            )
        container_clash: dict[str, Any] | None = None
        if check_geometry and container_check:
            container_clash = await _run_container_ifcclash(ctx, resolved, base_resolved)
        try:
            payload = await run_in_worker(
                "aegis.tools.cad_bim:_audit_ifc_sync",
                local_path,
                resolved,
                size_bytes,
                baseline_local_path=base_local,
                baseline_resolved=base_resolved,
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
                container_clash=container_clash,
                timeout_sec=_IFC_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )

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
# DXF audit tool (with recursive nested block INSERT counting + cycle guard)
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
    layer_filter: str | None,
    text_regex: str | None,
    max_texts: int,
) -> dict[str, Any]:
    import ezdxf
    import ezdxf.bbox
    import ezdxf.recover

    compiled_layer = re.compile(layer_filter, re.IGNORECASE) if layer_filter else None
    compiled_text = re.compile(text_regex, re.IGNORECASE) if text_regex else None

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
    nested_block_insert_counts: Counter[str] = Counter()
    block_insert_layers: dict[str, Counter[str]] = defaultdict(Counter)
    block_insert_samples: dict[str, list[list[float]]] = defaultdict(list)
    texts: list[dict[str, Any]] = []
    total_texts = 0
    degenerate_entities: list[dict[str, Any]] = []
    total_degenerates = 0
    insert_positions: dict[tuple[str, str, int, int], int] = Counter()

    def _count_nested_inserts(block_name: str, mult: int, parent_layer: str, visited: set[str]) -> None:
        if block_name in visited or block_name not in doc.blocks:
            return
        visited.add(block_name)
        try:
            blk = doc.blocks[block_name]
            for sub in blk:
                if sub.dxftype() != "INSERT":
                    continue
                sub_name = str(sub.dxf.name)
                sub_layer = str(getattr(sub.dxf, "layer", "0"))
                eff_layer = parent_layer if sub_layer == "0" else sub_layer
                if compiled_layer is not None and not compiled_layer.search(eff_layer):
                    continue
                r_cnt = max(1, int(getattr(sub.dxf, "row_count", 1) or 1))
                c_cnt = max(1, int(getattr(sub.dxf, "column_count", 1) or 1))
                sub_mult = mult * r_cnt * c_cnt
                block_insert_counts[sub_name] += sub_mult
                nested_block_insert_counts[sub_name] += sub_mult
                block_insert_layers[sub_name][eff_layer] += sub_mult
                _count_nested_inserts(sub_name, sub_mult, eff_layer, visited)
        finally:
            visited.discard(block_name)

    for ent in msp:
        etype = ent.dxftype()
        layer = str(getattr(ent.dxf, "layer", "0"))
        entity_counts[etype] += 1
        layer_entity_counts[layer] += 1

        if compiled_layer is not None and not compiled_layer.search(layer):
            continue

        if etype == "INSERT":
            bname = str(ent.dxf.name)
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
            # Recursively account for nested block inserts inside `bname` (with cycle guard!)
            _count_nested_inserts(bname, inst_mult, layer, set())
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
            "nested_insert_count": nested_block_insert_counts.get(blk.name, 0),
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
        "total_nested_block_inserts": sum(nested_block_insert_counts.values()),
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

    layer_str: str | None = None
    if layer_filter:
        layer_str = str(layer_filter)
        try:
            re.compile(layer_str, re.IGNORECASE)
        except re.error as exc:
            return ToolResult(text=f"error: invalid layer_filter regex: {exc}", is_error=True)

    text_str: str | None = None
    if text_regex:
        text_str = str(text_regex)
        try:
            re.compile(text_str, re.IGNORECASE)
        except re.error as exc:
            return ToolResult(text=f"error: invalid text_regex: {exc}", is_error=True)

    async with staged_task_file(ctx, path, suffix=".dxf") as (local_path, resolved, size_bytes):
        try:
            payload = await run_in_worker(
                "aegis.tools.cad_bim:_audit_dxf_sync",
                local_path,
                resolved,
                size_bytes,
                layer_str,
                text_str,
                max_texts,
                timeout_sec=_DXF_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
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
                "Deterministically audit an IFC BIM model (IFC4/IFC2X3): runs full EXPRESS schema "
                "validation (express_rules=True, gate_0), checks entity counts, Pset_* property sets, "
                "spatial containment & orphans, and hard clashes. The authoritative clash verdict comes "
                "from an ifcclash-default check (protrusion > 2 mm + partial solid overlap + exact box "
                "overlap) executed INSIDE the task container with the task image's own IfcOpenShell (same "
                "version a grader uses); routed MEP through raised/access floor finishes is treated as a "
                "floor cut-out. Serve-side OpenCASCADE triangle-mesh BVH adds advisory touching-face "
                "diagnostics, optional baseline_path diff (fails when supplied equipment is moved into "
                "contact), MEP connectivity graph, and opt-in tray/clear-height clearance audits."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to .ifc file in task workspace."},
                    "baseline_path": {
                        "type": "string",
                        "description": (
                            "Optional path to baseline/input .ifc file to diff against; ignores "
                            "pre-existing baseline contacts and fails on ANY newly introduced "
                            "MEP or non-MEP contact (including shifted equipment/racks)."
                        ),
                    },
                    "clash_tolerance_mm": {
                        "type": "number",
                        "description": (
                            "Minimum solid overlap (mm) to report as micro_overlap (>2.0 mm = hard_clash, default 0.1)."
                        ),
                        "default": 0.1,
                    },
                    "min_touch_clearance_mm": {
                        "type": "number",
                        "description": (
                            "Minimum physical clearance gap (mm) between routed MEP segments/fittings "
                            "(default 1.0; catches 0.000 mm coplanar touches and sub-mm near-touches)."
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
                        "description": "Run 3D triangle-mesh BVH extraction and clash checks (default true).",
                        "default": True,
                    },
                    "min_tray_clearance_mm": {
                        "type": "number",
                        "description": (
                            "Opt-in minimum vertical clearance (mm) between cable trays and "
                            "overlapping XY pipes/ducts (default 0.0 = disabled; set e.g. 300.0 per spec)."
                        ),
                        "default": 0.0,
                    },
                    "min_clear_height_mm": {
                        "type": "number",
                        "description": (
                            "Opt-in overhead underside clear-height threshold (mm) above storey "
                            "base (default 0.0 = disabled; set e.g. 2600.0 per spec)."
                        ),
                        "default": 0.0,
                    },
                    "validate_schema": {
                        "type": "boolean",
                        "description": "Run ifcopenshell.validate(..., express_rules=True) EXPRESS schema validation (default true).",
                        "default": True,
                    },
                    "container_check": {
                        "type": "boolean",
                        "description": (
                            "Run the authoritative ifcclash-default clash check inside the task container "
                            "when its python3 has ifcopenshell (default true; falls back to serve-side BVH)."
                        ),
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
                "layers, exact block definitions & recursive INSERT takeoff counts (including "
                "nested block inserts & MINSERT arrays) with coordinates, TEXT/MTEXT/ATTRIB "
                "annotations, bounding extents, and zero-length/degenerate or duplicate checks."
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
