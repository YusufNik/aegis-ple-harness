"""Self-contained ifcclash-default clash check executed INSIDE the task container.

This file is never imported by the serve process. ``aegis.tools.cad_bim`` reads
its source, writes it to the task container's ``/tmp`` and runs it with the task
image's own ``python3`` / ``ifcopenshell``. The checker's IfcOpenShell version
then matches the one an in-container grader uses. BVH results differ between
IfcOpenShell releases (0.8.x and 0.9.x disagree on coplanar contacts), so a
serve-side check alone cannot reproduce the grader's verdict.

It uses the standard ifcclash / Bonsai defaults:

* elements = every ``IfcElement`` except ``IfcFeatureElement`` (openings and
  recesses are removed volume, not matter);
* ``tree.clash_intersection_many(tolerance=0.002, check_all=False)``, the
  protrusion test that ifcclash runs;
* ``tree.clash_collision_many(allow_touching=False)``, which catches partial
  overlaps at the same elevation that the protrusion test scores as zero;
* an exact AABB test (> tolerance on every axis) between meshes that fill their
  own bounding box, where AABB overlap is exactly solid interpenetration.

Pairs that legitimately overlap are excluded: aggregate parent/child, opening
host, host/filler, and routed MEP passing through a raised or access floor
finish (floor cut-outs).

Usage::

    python3 _ifcclash_container_check.py [--tol 0.002] [--bvh-timeout 60]
        CANDIDATE.ifc [--baseline BASELINE.ifc]

It always prints exactly one JSON line as the last line of stdout and exits 0.
Python >= 3.6 compatible, with no dependencies beyond ifcopenshell (numpy is
optional).
"""

import json
import os
import re
import sys
import tempfile
import time

MAX_PAIRS = 300
MAX_BASELINE_PAIRS = 800
MAX_EXCUSED = 60

ROUTED_CLASSES = ("IfcFlowSegment", "IfcFlowFitting")
FLOOR_TEXT_RE = re.compile(r"access|raised|pedestal|floor\s*panel|floor\s*tile", re.IGNORECASE)


def _emit(obj):
    sys.stdout.write("\n" + json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stdout.flush()


try:
    import ifcopenshell
    import ifcopenshell.geom
except Exception as _exc:  # pragma: no cover - depends on task image
    _emit({"ok": False, "reason": "ifcopenshell unavailable: %s" % (_exc,)})
    sys.exit(0)

try:
    import numpy as _np
except Exception:  # pragma: no cover - numpy ships with ifcopenshell wheels
    _np = None


def _texts(el):
    parts = []
    for attr in ("Name", "ObjectType", "Description", "LongName"):
        try:
            v = getattr(el, attr, None)
        except Exception:
            v = None
        if v:
            parts.append(str(v))
    return " ".join(parts)


def _is_floor_finish(el):
    """Raised/access floor finish (IfcCovering FLOORING or a named access-floor slab)."""
    try:
        if el.is_a("IfcCovering"):
            pt = str(getattr(el, "PredefinedType", "") or "").upper()
            if pt == "FLOORING":
                return True
            if pt in ("", "NONE", "NOTDEFINED", "USERDEFINED"):
                return bool(FLOOR_TEXT_RE.search(_texts(el)))
            return False
        if el.is_a("IfcSlab"):
            return bool(FLOOR_TEXT_RE.search(_texts(el)))
    except Exception:
        return False
    return False


def _is_routed(el):
    try:
        return any(el.is_a(c) for c in ROUTED_CLASSES)
    except Exception:
        return False


def _excluded_pairs(model):
    out = set()

    def _add(a, b):
        if a is None or b is None:
            return
        ia, ib = a.id(), b.id()
        out.add((min(ia, ib), max(ia, ib)))

    for rel in model.by_type("IfcRelAggregates"):
        parent = getattr(rel, "RelatingObject", None)
        for child in getattr(rel, "RelatedObjects", None) or []:
            _add(parent, child)
    opening_hosts = {}
    for rel in model.by_type("IfcRelVoidsElement"):
        host = getattr(rel, "RelatingBuildingElement", None)
        opening = getattr(rel, "RelatedOpeningElement", None)
        _add(host, opening)
        if host is not None and opening is not None:
            opening_hosts.setdefault(opening.id(), []).append(host)
    for rel in model.by_type("IfcRelFillsElement"):
        opening = getattr(rel, "RelatingOpeningElement", None)
        filler = getattr(rel, "RelatedBuildingElement", None)
        _add(opening, filler)
        if opening is not None:
            for host in opening_hosts.get(opening.id(), []):
                _add(host, filler)
    return out


def _solid_elements(model):
    return [e for e in model.by_type("IfcElement") if not e.is_a("IfcFeatureElement")]


def _make_iterator(settings, model, elements):
    try:
        return ifcopenshell.geom.iterator(settings, model, 1, include=elements)
    except TypeError:
        return ifcopenshell.geom.iterator(settings, model, 1)


def _world_settings():
    s = ifcopenshell.geom.settings()
    try:
        s.set("use-world-coords", True)
    except Exception:
        s.set(s.USE_WORLD_COORDS, True)
    return s


def _mesh_volume(verts, faces):
    if _np is not None:
        v = _np.asarray(verts, dtype=float).reshape(-1, 3)
        f = _np.asarray(faces, dtype=_np.int64).reshape(-1, 3)
        if f.size == 0:
            return 0.0
        tri = v[f]
        return float(abs(_np.einsum("ij,ij->i", tri[:, 0], _np.cross(tri[:, 1], tri[:, 2])).sum()) / 6.0)
    total = 0.0
    for k in range(0, len(faces), 3):
        a, b, c = faces[k], faces[k + 1], faces[k + 2]
        ax, ay, az = verts[3 * a], verts[3 * a + 1], verts[3 * a + 2]
        bx, by, bz = verts[3 * b], verts[3 * b + 1], verts[3 * b + 2]
        cx, cy, cz = verts[3 * c], verts[3 * c + 1], verts[3 * c + 2]
        total += ax * (by * cz - bz * cy) - ay * (bx * cz - bz * cx) + az * (bx * cy - by * cx)
    return abs(total) / 6.0


def _box_clashes(model, elements, tol_m):
    """Exact interpenetration between meshes that fill their own world AABB."""
    wanted = set(e.id() for e in elements)
    it = _make_iterator(_world_settings(), model, elements)
    boxes = []
    if not it.initialize():
        return [], {}
    bounds = {}
    while True:
        sh = it.get()
        sid = getattr(sh, "id", None)
        if sid in wanted:
            verts = list(sh.geometry.verts)
            if len(verts) >= 9:
                xs, ys, zs = verts[0::3], verts[1::3], verts[2::3]
                lo = (min(xs), min(ys), min(zs))
                hi = (max(xs), max(ys), max(zs))
                bounds[sid] = (lo, hi)
                ext = (hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2])
                box_vol = ext[0] * ext[1] * ext[2]
                if box_vol > 0.0:
                    ratio = _mesh_volume(verts, list(sh.geometry.faces)) / box_vol
                    if ratio > 1.0 - 1.0e-3:
                        boxes.append((sid, lo, hi))
        if not it.next():
            break
    boxes.sort(key=lambda b: b[1][0])
    out = []
    n = len(boxes)
    for i in range(n):
        ia, alo, ahi = boxes[i]
        for j in range(i + 1, n):
            ib, blo, bhi = boxes[j]
            if blo[0] >= ahi[0]:
                break
            ov = [min(ahi[k], bhi[k]) - max(alo[k], blo[k]) for k in range(3)]
            if min(ov) <= tol_m:
                continue
            out.append((ia, ib, "box", -1, round(min(ov) * 1000.0, 2)))
    return out, bounds


def _bvh_child(path, tol_m, out_path):
    """Forked child: build default ifcclash tree from LOCAL geometry, run both BVH detectors."""
    try:
        model = ifcopenshell.open(path)
        elements = _solid_elements(model)
        backend = "default"
        pairs = []
        if elements:
            def _build(backend_name):
                tree = (
                    ifcopenshell.geom.tree()
                    if backend_name == "default"
                    else ifcopenshell.geom.tree(backend=backend_name)
                )
                it = _make_iterator(ifcopenshell.geom.settings(), model, elements)
                if it.initialize():
                    while True:
                        tree.add_element(it.get())
                        if not it.next():
                            break
                return tree

            try:
                tree = _build("default")
            except Exception:
                # IfcOpenShell >= 0.9 default 'opencascade.brep' backend needs native brep elements
                backend = "opencascade.trianglebvh"
                tree = _build(backend)
            for det, results in (
                ("bvh_intersection", tree.clash_intersection_many(elements, elements, tolerance=tol_m, check_all=False)),
                ("bvh_collision", tree.clash_collision_many(elements, elements, allow_touching=False)),
            ):
                for c in results:
                    try:
                        ia, ib = c.a.id(), c.b.id()
                    except Exception:
                        continue
                    if ia == ib:
                        continue
                    pairs.append([ia, ib, det, int(getattr(c, "clash_type", -1))])
        with open(out_path, "w") as fh:
            json.dump({"ok": True, "backend": backend, "pairs": pairs}, fh)
    except Exception as exc:
        with open(out_path, "w") as fh:
            json.dump({"ok": False, "error": str(exc)[:300]}, fh)


def _run_bvh(path, tol_m, timeout_s):
    fd, out_path = tempfile.mkstemp(prefix="aegis_bvh_", suffix=".json")
    os.close(fd)
    try:
        if not hasattr(os, "fork"):
            _bvh_child(path, tol_m, out_path)
        else:
            pid = os.fork()
            if pid == 0:  # child
                try:
                    _bvh_child(path, tol_m, out_path)
                finally:
                    os._exit(0)
            deadline = time.time() + timeout_s
            status = None
            while time.time() < deadline:
                done_pid, st = os.waitpid(pid, os.WNOHANG)
                if done_pid == pid:
                    status = st
                    break
                time.sleep(0.05)
            if status is None:
                try:
                    os.kill(pid, 9)
                    os.waitpid(pid, 0)
                except Exception:
                    pass
                return {"ok": False, "error": "bvh timeout after %ss" % timeout_s}
            if os.WIFSIGNALED(status):
                return {"ok": False, "error": "bvh native crash (signal %d)" % os.WTERMSIG(status)}
        with open(out_path) as fh:
            raw = fh.read()
        return json.loads(raw) if raw.strip() else {"ok": False, "error": "bvh produced no output"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300]}
    finally:
        try:
            os.unlink(out_path)
        except Exception:
            pass


def _check_file(path, tol_m, bvh_timeout_s, full):
    model = ifcopenshell.open(path)
    elements = _solid_elements(model)
    by_id = dict((e.id(), e) for e in elements)
    excluded = _excluded_pairs(model)

    bvh = _run_bvh(path, tol_m, bvh_timeout_s)
    box_pairs, _bounds = _box_clashes(model, elements, tol_m)

    found = {}
    raw = []
    if bvh.get("ok"):
        raw.extend((p[0], p[1], p[2], p[3], None) for p in bvh.get("pairs", []))
    raw.extend(box_pairs)
    excused = []
    for ia, ib, det, ctype, depth in raw:
        if ia not in by_id or ib not in by_id:
            continue
        key = (min(ia, ib), max(ia, ib))
        if key in excluded:
            continue
        ea, eb = by_id[ia], by_id[ib]
        if (_is_floor_finish(ea) and _is_routed(eb)) or (_is_floor_finish(eb) and _is_routed(ea)):
            excused.append(key)
            continue
        entry = found.setdefault(key, {"dets": [], "ctype": ctype, "depth": depth})
        if det not in entry["dets"]:
            entry["dets"].append(det)
        if depth is not None:
            entry["depth"] = depth

    def gid(e):
        return str(getattr(e, "GlobalId", "") or e.id())

    pairs_out = []
    for (ia, ib), info in sorted(found.items()):
        ea, eb = by_id[ia], by_id[ib]
        if full:
            pairs_out.append(
                [gid(ea), gid(eb), "+".join(info["dets"]), info["ctype"], info["depth"],
                 str(getattr(ea, "Name", "") or "")[:60], ea.is_a(),
                 str(getattr(eb, "Name", "") or "")[:60], eb.is_a()]
            )
        else:
            pairs_out.append([gid(ea), gid(eb)])
    cap = MAX_PAIRS if full else MAX_BASELINE_PAIRS
    excused_uniq = sorted(set(excused))
    res = {
        "pair_count": len(pairs_out),
        "pairs": pairs_out[:cap],
        "pairs_truncated": len(pairs_out) > cap,
        "bvh_ok": bool(bvh.get("ok")),
        "bvh_backend": bvh.get("backend"),
        "bvh_error": bvh.get("error"),
        "elements": len(elements),
        "excused_floor_penetrations": len(excused_uniq),
    }
    if full:
        res["excused_samples"] = [
            [str(getattr(by_id[a], "Name", "") or by_id[a].is_a())[:50],
             str(getattr(by_id[b], "Name", "") or by_id[b].is_a())[:50]]
            for a, b in excused_uniq[:MAX_EXCUSED]
        ]
    return res


def main(argv):
    tol_m = 0.002
    bvh_timeout_s = 60.0
    baseline = None
    positional = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--tol":
            tol_m = float(argv[i + 1])
            i += 2
        elif a == "--bvh-timeout":
            bvh_timeout_s = float(argv[i + 1])
            i += 2
        elif a == "--baseline":
            baseline = argv[i + 1]
            i += 2
        else:
            positional.append(a)
            i += 1
    if not positional:
        _emit({"ok": False, "reason": "no IFC path given"})
        return
    t0 = time.time()
    out = {
        "ok": True,
        "ifcopenshell_version": str(getattr(ifcopenshell, "version", "unknown")),
        "tolerance_m": tol_m,
        "candidate": _check_file(positional[0], tol_m, bvh_timeout_s, True),
    }
    if baseline:
        try:
            out["baseline"] = _check_file(baseline, tol_m, bvh_timeout_s, False)
        except Exception as exc:
            out["baseline"] = {"error": str(exc)[:300]}
    out["elapsed_s"] = round(time.time() - t0, 2)
    _emit(out)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as exc:
        _emit({"ok": False, "reason": "%s: %s" % (type(exc).__name__, str(exc)[:300])})
    sys.exit(0)
