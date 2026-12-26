"""AEGIS-PLE v3.0 Prototype: Deterministic Cross-File Engineering Table Reconciler.

Provides ``audit_tables_reconcile`` — a 100% generalizable serve-side tool that
automatically reconciles tabular deliverables (``.csv`` and ``.xlsx`` sheets,
either inside a ``submission.zip`` or supplied as a file list):

1. **Intra-Table Arithmetic & Summary Checks**:
   - Line-extension consistency: verifies ``qty * unit_price == extended_price``
     (within currency/float tolerance) whenever quantity, unit-rate, and
     extended/total columns coexist.
   - Summary/total row verification: checks trailing ``TOTAL`` / ``GRAND TOTAL`` /
     ``SUBTOTAL`` rows against the sum of detail rows above them.
   - Orphaned/blank key row detection.
2. **Cross-Table Key-Set & Aggregate Quantity Reconciliation**:
   - Automatically discovers shared single and composite key columns across
     tables (exact normalized match, stripped ``for_``/``ref_`` FK prefix match,
     or high value-set overlap).
   - Flags exact **set differences** (missing/orphan IDs across paired schedules,
     e.g., ``Zones`` vs ``CalcSummary`` or ``locations`` vs ``bom``).
   - Flags **1-to-N sum mismatches** (e.g., ``takeoff.quantity`` vs
     ``sum(locations.count)`` per mark).
   - Flags **BOM/component expansion mismatches** when a multi-line component
     table expands parent ``(key1, key2)`` instances into assemblies: checks that
     every active parent key pair appears in the BOM, that the base assembly
     quantity ``N`` anchors the component quantities (catching e.g. doubled
     quantities where every BOM line for ``R2|DRY-STUD`` had ``12`` instead of
     anchoring boxes/rings at ``6``!), and that sentinel ``(PURCHASE)``/``(STOCK)``
     roll-ups cover allocated component demand!
"""

from __future__ import annotations

import contextlib
import csv
import io
import os
import posixpath
import re
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aegis.tool_worker import WorkerExecutionError, run_in_worker
from aegis.tools import ToolContext, ToolResult
from aegis.tools.workspace import json_result, staged_task_file

# Tables/sheets skipped from cross-table quantity/key joins (registers, instructions, meta)
_SKIP_TABLE_RE = re.compile(
    r"(?:^|[/_.\-\s])(register|constraint|requirement|compliance|instruction|instructions|readme|notes|legend|designbasis|convergence)(?:$|[/_.\-\s])",
    re.IGNORECASE,
)

# Column role patterns (100% generalizable across Civil/Structural/Mech/Elec schedules & BOMs)
_QTY_COL_RE = re.compile(
    r"^(?:quantity|qty|count|num|number|total_qty|total_count|device_count|instances)$",
    re.IGNORECASE,
)
_UNIT_PRICE_COL_RE = re.compile(
    r"^(?:unit_price|unit_cost|unit_rate|price_per_unit|cost_per_unit|rate_usd|unit_cost_usd|unit_price_usd)$",
    re.IGNORECASE,
)
_EXT_PRICE_COL_RE = re.compile(
    r"^(?:extended_price|extended_cost|ext_price|ext_cost|total_price|total_cost|total_usd|cost_usd|line_total|amount|subtotal_usd)$",
    re.IGNORECASE,
)
_COMPONENT_COL_RE = re.compile(
    r"^(?:line_item|item_code|part_number|part_no|part|sku|component|material_code|catalog_no|catalog_id|stock_code)$",
    re.IGNORECASE,
)
_SENTINEL_KEY_RE = re.compile(
    r"^\(.*\)$|^(?:total|grand\s*total|subtotal|sub-?total|sum|summary|purchase|stock|allowance|contingency|misc|n/a|-)$",
    re.IGNORECASE,
)
_TOTAL_ROW_RE = re.compile(r"^(?:grand\s*)?(?:sub-?)?total\b|^sum\b", re.IGNORECASE)
_DESC_COL_RE = re.compile(
    r"desc|note|comment|remark|basis|how_|resolution|justification|narrative|text",
    re.IGNORECASE,
)
_NON_KEY_MEASURE_RE = re.compile(
    r"(?:_ft|_in|_mm|_m|_sf|_sy|_cy|_psf|_plf|_klf|_kip|_kips|_ksi|_psi|_kw|_kva|_usd|_pct|_ratio|price|cost|area|length|width|height|depth|thickness|weight|load|shear|moment|deflection|drift|capacity|demand|pressure|flow|voltage|current|amp|qty|quantity|count|unit)$",
    re.IGNORECASE,
)


@dataclass
class _Table:
    name: str
    headers: list[str]
    norm_headers: list[str]
    rows: list[tuple[int, dict[str, str]]]  # (1-indexed row_num, {header: str_val})
    detail_rows: list[tuple[int, dict[str, str]]]
    total_rows: list[tuple[int, dict[str, str]]]
    qty_col: str | None
    unit_price_col: str | None
    ext_price_col: str | None
    component_col: str | None
    key_cols: list[str]
    is_unique_on: dict[str, bool]


def _norm_col(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    # Strip common foreign-key prefixes ("for_type_mark" -> "type_mark")
    for pref in ("for_", "ref_", "target_", "parent_", "fk_"):
        if s.startswith(pref) and len(s) > len(pref) + 1:
            s = s[len(pref) :]
            break
    return s


def _to_float(val: str) -> float | None:
    s = val.strip()
    if not s:
        return None
    s_clean = s.replace(",", "").replace("$", "").replace("%", "").strip()
    try:
        return float(s_clean)
    except ValueError:
        return None


def _is_sentinel_key(val: str) -> bool:
    return not val.strip() or bool(_SENTINEL_KEY_RE.match(val.strip()))


def _classify_table(name: str, headers: list[str], raw_rows: list[tuple[int, list[str]]]) -> _Table | None:
    if not headers or not raw_rows:
        return None

    # Deduplicate blank/repeated header names safely
    clean_headers: list[str] = []
    seen_h: Counter[str] = Counter()
    for i, h in enumerate(headers):
        base = h.strip() or f"col_{i + 1}"
        seen_h[base] += 1
        clean_headers.append(base if seen_h[base] == 1 else f"{base}_{seen_h[base]}")

    row_dicts: list[tuple[int, dict[str, str]]] = []
    detail_rows: list[tuple[int, dict[str, str]]] = []
    total_rows: list[tuple[int, dict[str, str]]] = []

    for rnum, vals in raw_rows:
        d = {clean_headers[i]: (vals[i].strip() if i < len(vals) else "") for i in range(len(clean_headers))}
        if not any(d.values()):
            continue
        row_dicts.append((rnum, d))
        first_non_empty = next((v for v in d.values() if v), "")
        if _TOTAL_ROW_RE.match(first_non_empty):
            total_rows.append((rnum, d))
        else:
            detail_rows.append((rnum, d))

    if not detail_rows:
        return None

    norm_headers = [_norm_col(h) for h in clean_headers]

    qty_col = next((h for h in clean_headers if _QTY_COL_RE.match(h.strip())), None)
    unit_price_col = next((h for h in clean_headers if _UNIT_PRICE_COL_RE.match(h.strip())), None)
    ext_price_col = next((h for h in clean_headers if _EXT_PRICE_COL_RE.match(h.strip())), None)
    component_col = next((h for h in clean_headers if _COMPONENT_COL_RE.match(h.strip())), None)

    # Identify candidate categorical/identifier key columns (non-numeric, non-description, non-measure)
    key_cols: list[str] = []
    is_unique_on: dict[str, bool] = {}
    for h in clean_headers:
        if h in (qty_col, unit_price_col, ext_price_col, component_col):
            continue
        if _DESC_COL_RE.search(h) or _NON_KEY_MEASURE_RE.search(h):
            continue
        vals = [d[h] for _, d in detail_rows if d[h] and not _is_sentinel_key(d[h])]
        if not vals:
            continue
        # Reject purely numeric continuous columns (allow short IDs like "1", "2" only if header says id/tag/mark/zone/pad)
        num_frac = sum(1 for v in vals if _to_float(v) is not None) / len(vals)
        if num_frac > 0.7 and not re.search(r"(?:id|tag|mark|zone|pad|circuit|panel|line|bay|sheet|code)$", h, re.IGNORECASE):
            continue
        # Reject long prose columns (avg length > 40 chars)
        avg_len = sum(len(v) for v in vals) / len(vals)
        if avg_len > 40:
            continue
        key_cols.append(h)
        is_unique_on[h] = len(vals) == len(set(vals))

    return _Table(
        name=name,
        headers=clean_headers,
        norm_headers=norm_headers,
        rows=row_dicts,
        detail_rows=detail_rows,
        total_rows=total_rows,
        qty_col=qty_col,
        unit_price_col=unit_price_col,
        ext_price_col=ext_price_col,
        component_col=component_col,
        key_cols=key_cols,
        is_unique_on=is_unique_on,
    )


def _load_tables_from_bytes(name: str, raw: bytes) -> list[_Table]:
    ext = posixpath.splitext(name)[1].lower()
    tables: list[_Table] = []
    if ext == ".csv":
        if _SKIP_TABLE_RE.search(posixpath.basename(name)):
            return []
        text = raw.decode("utf-8-sig", errors="replace")
        all_rows = list(csv.reader(io.StringIO(text)))
        if len(all_rows) < 2:
            return []
        h_idx = 0
        for i, r in enumerate(all_rows):
            if sum(1 for c in r if c.strip()) >= 2:
                h_idx = i
                break
        headers = [c.strip() for c in all_rows[h_idx]]
        data = [(i, r) for i, r in enumerate(all_rows[h_idx + 1 :], start=h_idx + 2)]
        tbl = _classify_table(name, headers, data)
        if tbl is not None:
            tables.append(tbl)
        return tables

    if ext in (".xlsx", ".xlsm"):
        if _SKIP_TABLE_RE.search(posixpath.basename(name)):
            return []
        import openpyxl

        wb_v = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        try:
            for sname in wb_v.sheetnames:
                if _SKIP_TABLE_RE.search(sname):
                    continue
                ws = wb_v[sname]
                if not hasattr(ws, "iter_rows"):
                    continue  # Skip chartsheets cleanly
                headers: list[str] = []
                header_found = False
                max_col = 0
                raw_data: list[tuple[int, list[str]]] = []
                for rn, row in enumerate(ws.iter_rows(values_only=True), start=1):
                    vals = ["" if c is None else str(c).strip() for c in row]
                    if not any(vals):
                        continue
                    while vals and vals[-1] == "":
                        vals.pop()
                    if not header_found:
                        if sum(1 for v in vals if v) >= 2:
                            headers = [v or f"col_{i + 1}" for i, v in enumerate(vals)]
                            max_col = len(headers)
                            header_found = True
                        continue
                    if len(vals) > max_col:
                        max_col = len(vals)
                    raw_data.append((rn, vals))
                    if len(raw_data) >= 50_000:
                        break
                if not header_found or not raw_data:
                    continue
                if len(headers) < max_col:
                    headers.extend(f"col_{i + 1}" for i in range(len(headers), max_col))
                data = [
                    (rn, vals + [""] * max(0, max_col - len(vals)))
                    for rn, vals in raw_data
                ]
                tbl = _classify_table(f"{name}[{sname}]", headers, data)
                if tbl is not None:
                    tables.append(tbl)
        finally:
            wb_v.close()
    return tables


def _audit_intra_table(tbl: _Table) -> dict[str, Any]:
    """Verify row-level line-extension arithmetic, total rows, and blank key cells."""
    line_arith_errors: list[dict[str, Any]] = []
    total_row_errors: list[dict[str, Any]] = []
    blank_key_rows: list[int] = []

    # 1. Line-extension check: qty * unit_price == extended_price
    if tbl.qty_col and tbl.unit_price_col and tbl.ext_price_col:
        for rnum, d in tbl.detail_rows:
            q = _to_float(d[tbl.qty_col])
            up = _to_float(d[tbl.unit_price_col])
            ext = _to_float(d[tbl.ext_price_col])
            if q is not None and up is not None and ext is not None:
                expected = q * up
                tol = max(0.02, 1e-4 * abs(expected))
                if abs(expected - ext) > tol:
                    line_arith_errors.append(
                        {
                            "table": tbl.name,
                            "row": rnum,
                            "qty": q,
                            "unit_price": up,
                            "expected_extended": round(expected, 4),
                            "reported_extended": ext,
                            "diff": round(ext - expected, 4),
                        }
                    )

    # 2. Summary / total row check against sum of detail rows
    if tbl.total_rows:
        # Detect heterogeneous units (e.g. ft, set-end, %, LS in the same cost ledger)
        # so we never add dimensionally incompatible quantity cells!
        unit_col = next(
            (h for h in tbl.headers if re.match(r"^(?:unit|units|uom)$", _norm_col(h))),
            None,
        )
        distinct_units: set[str] = set()
        if unit_col:
            distinct_units = {
                d.get(unit_col, "").strip().lower()
                for _, d in tbl.detail_rows
                if d.get(unit_col, "").strip()
            }
        has_heterogeneous_units = len(distinct_units) > 1

        # Identify additive columns (extended/cost/currency columns + homogeneous qty columns)
        sum_cols = [
            h
            for h in tbl.headers
            if h != tbl.unit_price_col
            and not (has_heterogeneous_units and h == tbl.qty_col)
            and (
                h == tbl.ext_price_col
                or (h == tbl.qty_col and not has_heterogeneous_units)
                or re.search(
                    r"(?:total|cost|price|amount|usd|area_sf|length_ft)$",
                    _norm_col(h),
                    re.IGNORECASE,
                )
            )
        ]
        # Check the last GRAND TOTAL / TOTAL row (avoid double-counting subtotals)
        # If there is a single total row, sum all detail rows
        if len(tbl.total_rows) == 1:
            t_rnum, t_dict = tbl.total_rows[0]
            for col in sum_cols:
                t_val = _to_float(t_dict.get(col, ""))
                if t_val is None:
                    continue
                detail_nums = [_to_float(d.get(col, "")) for _, d in tbl.detail_rows]
                valid_nums = [x for x in detail_nums if x is not None]
                if not valid_nums:
                    continue
                calc_sum = sum(valid_nums)
                tol = max(0.05, 1e-4 * max(abs(calc_sum), abs(t_val)))
                if abs(calc_sum - t_val) > tol:
                    total_row_errors.append(
                        {
                            "table": tbl.name,
                            "row": t_rnum,
                            "column": col,
                            "calculated_sum": round(calc_sum, 4),
                            "reported_total": t_val,
                            "diff": round(t_val - calc_sum, 4),
                        }
                    )

    # 3. Blank primary key check when numeric fields exist on the same row
    if tbl.key_cols:
        pk = tbl.key_cols[0]
        for rnum, d in tbl.detail_rows:
            if not d.get(pk):
                has_num = any(_to_float(v) is not None for v in d.values())
                if has_num:
                    blank_key_rows.append(rnum)

    # 4. BOM allocated-vs-purchase/stock sentinel roll-up check (when same table contains
    #    both normal allocated rows AND sentinel `(PURCHASE)`/`(STOCK)` rows for `component_col`)
    purchase_shortfalls: list[dict[str, Any]] = []
    if tbl.component_col and tbl.qty_col and tbl.key_cols:
        alloc_by_item: Counter[str] = Counter()
        purch_by_item: Counter[str] = Counter()
        for _, d in tbl.detail_rows:
            item = d.get(tbl.component_col, "")
            q = _to_float(d.get(tbl.qty_col, ""))
            if not item or q is None:
                continue
            is_purch_row = any(_is_sentinel_key(d.get(k, "")) for k in tbl.key_cols)
            if is_purch_row:
                purch_by_item[item] += q
            else:
                alloc_by_item[item] += q
        if purch_by_item and alloc_by_item:
            for item, req_qty in sorted(alloc_by_item.items()):
                got_qty = purch_by_item.get(item, 0.0)
                if got_qty + 1e-6 < req_qty:
                    purchase_shortfalls.append(
                        {
                            "table": tbl.name,
                            "item": item,
                            "allocated_qty": round(req_qty, 4),
                            "purchased_qty": round(got_qty, 4),
                            "shortfall": round(req_qty - got_qty, 4),
                        }
                    )

    return {
        "line_arithmetic_errors": line_arith_errors,
        "total_row_errors": total_row_errors,
        "blank_key_rows": blank_key_rows,
        "purchase_shortfalls": purchase_shortfalls,
    }


def _find_shared_key_pairs(t_a: _Table, t_b: _Table) -> list[tuple[str, str, str]]:
    """Find matching key columns ``(col_a, col_b, norm_name)`` between two tables."""
    norm_b: dict[str, list[str]] = defaultdict(list)
    for hb in t_b.key_cols:
        norm_b[_norm_col(hb)].append(hb)

    matches: list[tuple[str, str, str]] = []
    used_b: set[str] = set()
    for ha in t_a.key_cols:
        na = _norm_col(ha)
        if na in norm_b:
            for hb in norm_b[na]:
                if hb not in used_b:
                    # Verify non-trivial value overlap so unrelated generic columns (like "unit" or "status") don't falsely join
                    vals_a = {d[ha] for _, d in t_a.detail_rows if not _is_sentinel_key(d[ha])}
                    vals_b = {d[hb] for _, d in t_b.detail_rows if not _is_sentinel_key(d[hb])}
                    if not vals_a or not vals_b:
                        continue
                    overlap = len(vals_a & vals_b)
                    min_sz = min(len(vals_a), len(vals_b))
                    if overlap >= 1 and (overlap / max(1, min_sz)) >= 0.5:
                        matches.append((ha, hb, na))
                        used_b.add(hb)
                        break
    return matches


def _reconcile_table_pair(t_a: _Table, t_b: _Table) -> dict[str, Any] | None:
    """Reconcile shared single/composite keys and quantities between ``t_a`` and ``t_b``."""
    shared = _find_shared_key_pairs(t_a, t_b)
    if not shared:
        return None

    key_set_mismatches: list[dict[str, Any]] = []
    qty_mismatches: list[dict[str, Any]] = []
    bom_anchor_mismatches: list[dict[str, Any]] = []

    # 1. Single-key reconciliation for each shared key column
    for col_a, col_b, norm_k in shared:
        # Active keys (excluding zero-quantity entries in summary tables and sentinel keys)
        def _active_keys(tbl: _Table, col: str) -> tuple[set[str], set[str], dict[str, float]]:
            all_k: set[str] = set()
            active_k: set[str] = set()
            qty_sum: dict[str, float] = defaultdict(float)
            for _, d in tbl.detail_rows:
                kv = d.get(col, "")
                if _is_sentinel_key(kv):
                    continue
                all_k.add(kv)
                if tbl.qty_col:
                    q = _to_float(d.get(tbl.qty_col, ""))
                    if q is not None:
                        qty_sum[kv] += q
                        if abs(q) > 1e-9:
                            active_k.add(kv)
                    else:
                        active_k.add(kv)
                else:
                    active_k.add(kv)
            return all_k, active_k, qty_sum

        all_a, act_a, sum_a = _active_keys(t_a, col_a)
        all_b, act_b, sum_b = _active_keys(t_b, col_b)

        # Skip low-cardinality attribute-only joins (e.g. a 2-value "direction" column {"X","Y"} or
        # standalone "condition" when a composite key with the primary mark/zone exists)
        is_primary_like = (
            t_a.is_unique_on.get(col_a, False)
            or t_b.is_unique_on.get(col_b, False)
            or len(all_a | all_b) >= 3
        )
        if not is_primary_like:
            continue

        # Key set diff (using active non-zero keys when checking missing coverage!)
        # Relational subset guard: if ONE table is a strict foreign-key subset of the other
        # (e.g., duct_assignment ⊂ wire_schedule or Structures ⊂ Items) AND at least one table
        # is NOT a quantity/takeoff table, that's a valid specialized child schedule (0 orphans).
        # Conversely, when BOTH tables have quantity/count columns (takeoff <-> locations <-> BOM),
        # OR when BOTH sides have orphan keys not present in the other, report a hard mismatch!
        missing_in_b = sorted(act_a - all_b)
        missing_in_a = sorted(act_b - all_a)
        is_valid_subset = (bool(missing_in_b) != bool(missing_in_a)) and not (t_a.qty_col and t_b.qty_col)
        if (missing_in_b or missing_in_a) and not is_valid_subset:
            key_set_mismatches.append(
                {
                    "key": norm_k,
                    "table_a": f"{t_a.name}.{col_a}",
                    "table_b": f"{t_b.name}.{col_b}",
                    "missing_in_b": missing_in_b[:30],
                    "missing_in_a": missing_in_a[:30],
                }
            )

        # Exact 1-to-N aggregate quantity check (ONLY when neither table is a multi-component BOM expansion!)
        if (
            t_a.qty_col
            and t_b.qty_col
            and t_a.component_col is None
            and t_b.component_col is None
            and (t_a.is_unique_on.get(col_a, False) or t_b.is_unique_on.get(col_b, False))
        ):
            for k in sorted(act_a | act_b):
                qa = sum_a.get(k, 0.0)
                qb = sum_b.get(k, 0.0)
                tol = max(1e-3, 1e-4 * max(abs(qa), abs(qb)))
                if abs(qa - qb) > tol:
                    qty_mismatches.append(
                        {
                            "key": norm_k,
                            "key_value": k,
                            "table_a": f"{t_a.name}.{t_a.qty_col}",
                            "qty_a": round(qa, 4),
                            "table_b": f"{t_b.name}.{t_b.qty_col}",
                            "qty_b": round(qb, 4),
                            "diff": round(qb - qa, 4),
                        }
                    )

    # 2. Composite-key reconciliation when >= 2 key columns are shared across quantity/takeoff/BOM
    #    tables (e.g., (type_mark, condition) between locations.csv and bom.csv!)
    if len(shared) >= 2 and t_a.qty_col and t_b.qty_col:
        cols_a = [c[0] for c in shared]
        cols_b = [c[1] for c in shared]
        norm_ks = [c[2] for c in shared]

        def _group_composite(tbl: _Table, cols: list[str]) -> dict[tuple[str, ...], list[float]]:
            groups: dict[tuple[str, ...], list[float]] = defaultdict(list)
            for _, d in tbl.detail_rows:
                tup = tuple(d.get(c, "") for c in cols)
                if any(_is_sentinel_key(v) for v in tup):
                    continue
                q = _to_float(d.get(tbl.qty_col, "")) if tbl.qty_col else 1.0
                if q is not None:
                    groups[tup].append(q)
            return groups

        grp_a = _group_composite(t_a, cols_a)
        grp_b = _group_composite(t_b, cols_b)
        act_a_comp = {k for k, qs in grp_a.items() if sum(qs) > 1e-9}
        act_b_comp = {k for k, qs in grp_b.items() if sum(qs) > 1e-9}

        miss_b = sorted(act_a_comp - set(grp_b.keys()))
        miss_a = sorted(act_b_comp - set(grp_a.keys()))
        if miss_b or miss_a:
            key_set_mismatches.append(
                {
                    "key": "+".join(norm_ks),
                    "composite": True,
                    "table_a": t_a.name,
                    "table_b": t_b.name,
                    "missing_in_b": ["|".join(k) for k in miss_b[:30]],
                    "missing_in_a": ["|".join(k) for k in miss_a[:30]],
                }
            )

        # Determine whether one table is an instance/detail table and the other is a component/BOM expansion
        if t_a.qty_col and t_b.qty_col:
            parent_tbl, parent_grp, bom_tbl, bom_grp = (None, None, None, None)
            if t_a.component_col is None and t_b.component_col is not None:
                parent_tbl, parent_grp, bom_tbl, bom_grp = t_a, grp_a, t_b, grp_b
            elif t_b.component_col is None and t_a.component_col is not None:
                parent_tbl, parent_grp, bom_tbl, bom_grp = t_b, grp_b, t_a, grp_a

            if parent_tbl is not None and bom_tbl is not None and parent_grp is not None and bom_grp is not None:
                # For every shared active composite key (e.g., R2|DRY-STUD), parent_qty = sum(parent_grp[k]).
                # In a valid assembly BOM expansion, each component row scales linearly with parent_qty,
                # and at least one primary/enclosure component row is 1-per-assembly (qty == parent_qty).
                # Flag any key where parent_qty does NOT appear among the BOM component quantities!
                for k in sorted(set(parent_grp.keys()) & set(bom_grp.keys())):
                    p_qty = sum(parent_grp[k])
                    if p_qty <= 1e-9:
                        continue
                    b_qtys = sorted({round(q, 4) for q in bom_grp[k]})
                    has_exact_anchor = any(abs(q - p_qty) <= max(1e-3, 1e-4 * abs(p_qty)) for q in b_qtys)
                    if not has_exact_anchor:
                        bom_anchor_mismatches.append(
                            {
                                "key": "+".join(norm_ks),
                                "key_value": "|".join(k),
                                "parent_table": parent_tbl.name,
                                "parent_qty": round(p_qty, 4),
                                "bom_table": bom_tbl.name,
                                "bom_component_qtys": b_qtys,
                                "note": (
                                    f"Parent count is {p_qty:g} but NO BOM component row for "
                                    f"'{'|'.join(k)}' has quantity {p_qty:g} (found {b_qtys}) — "
                                    "check for double-counted enclosure/accessory quantities!"
                                ),
                            }
                        )
            elif t_a.component_col is None and t_b.component_col is None:
                # Non-BOM composite pair: check exact sum equality
                for k in sorted(act_a_comp | act_b_comp):
                    qa = sum(grp_a.get(k, []))
                    qb = sum(grp_b.get(k, []))
                    tol = max(1e-3, 1e-4 * max(abs(qa), abs(qb)))
                    if abs(qa - qb) > tol:
                        qty_mismatches.append(
                            {
                                "key": "+".join(norm_ks),
                                "key_value": "|".join(k),
                                "table_a": t_a.name,
                                "qty_a": round(qa, 4),
                                "table_b": t_b.name,
                                "qty_b": round(qb, 4),
                                "diff": round(qb - qa, 4),
                            }
                        )

    if not (key_set_mismatches or qty_mismatches or bom_anchor_mismatches):
        return None
    return {
        "table_a": t_a.name,
        "table_b": t_b.name,
        "shared_keys": [c[2] for c in shared],
        "key_set_mismatches": key_set_mismatches,
        "quantity_mismatches": qty_mismatches,
        "bom_anchor_mismatches": bom_anchor_mismatches,
    }


_MAX_RECONCILE_MEMBER_BYTES = 50 * 1024 * 1024
_MAX_RECONCILE_TOTAL_BYTES = 100 * 1024 * 1024


def _read_zip_member_capped(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    max_bytes: int,
) -> bytes | None:
    """Read ZIP member strictly up to ``max_bytes`` (guards spoofed headers / zip bombs)."""
    if max_bytes <= 0:
        return None
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
    return b"".join(chunks)


def audit_tables_reconcile_local(
    paths: list[str] | str,
    *,
    display_names: list[str] | None = None,
) -> dict[str, Any]:
    """Reconcile all CSV/XLSX tables inside a ``.zip`` archive or list of file paths."""
    path_list = [paths] if isinstance(paths, str) else list(paths)
    if not path_list:
        raise ValueError("provide a .zip path or non-empty list of .csv/.xlsx paths")

    tables: list[_Table] = []
    sources_loaded: list[str] = []
    skipped_over_budget: list[str] = []
    extracted_budget = 0

    for idx, p in enumerate(path_list):
        dname = (
            display_names[idx]
            if (display_names is not None and idx < len(display_names))
            else os.path.basename(p)
        )
        if p.lower().endswith(".zip") or dname.lower().endswith(".zip"):
            with zipfile.ZipFile(p, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.file_size == 0:
                        continue
                    ext = posixpath.splitext(info.filename)[1].lower()
                    if ext in (".csv", ".xlsx", ".xlsm"):
                        remaining = _MAX_RECONCILE_TOTAL_BYTES - extracted_budget
                        cap = min(_MAX_RECONCILE_MEMBER_BYTES, remaining)
                        if info.file_size > cap:
                            skipped_over_budget.append(info.filename)
                            continue
                        raw = _read_zip_member_capped(zf, info, cap)
                        if raw is None:
                            skipped_over_budget.append(info.filename)
                            continue
                        extracted_budget += len(raw)
                        loaded = _load_tables_from_bytes(info.filename, raw)
                        tables.extend(loaded)
                        if loaded:
                            sources_loaded.append(info.filename)
        else:
            fsize = os.path.getsize(p)
            remaining = _MAX_RECONCILE_TOTAL_BYTES - extracted_budget
            cap = min(_MAX_RECONCILE_MEMBER_BYTES, remaining)
            bname = posixpath.basename(dname)
            if fsize > cap:
                skipped_over_budget.append(bname)
                continue
            raw = Path(p).read_bytes()
            extracted_budget += len(raw)
            loaded = _load_tables_from_bytes(bname, raw)
            tables.extend(loaded)
            if loaded:
                sources_loaded.append(bname)

    # 1. Intra-table checks
    all_line_arith: list[dict[str, Any]] = []
    all_total_errs: list[dict[str, Any]] = []
    all_blank_keys: dict[str, list[int]] = {}
    all_purch_shortfalls: list[dict[str, Any]] = []
    table_summaries: list[dict[str, Any]] = []

    for tbl in tables:
        intra = _audit_intra_table(tbl)
        all_line_arith.extend(intra["line_arithmetic_errors"])
        all_total_errs.extend(intra["total_row_errors"])
        if intra["blank_key_rows"]:
            all_blank_keys[tbl.name] = intra["blank_key_rows"][:25]
        all_purch_shortfalls.extend(intra["purchase_shortfalls"])
        table_summaries.append(
            {
                "name": tbl.name,
                "detail_rows": len(tbl.detail_rows),
                "total_rows": len(tbl.total_rows),
                "key_columns": tbl.key_cols,
                "qty_column": tbl.qty_col,
                "component_column": tbl.component_col,
                "has_pricing": bool(tbl.unit_price_col and tbl.ext_price_col),
            }
        )

    # 2. Pairwise cross-table reconciliation
    pair_findings: list[dict[str, Any]] = []
    total_key_mismatches = 0
    total_qty_mismatches = 0
    total_bom_mismatches = 0

    for i in range(len(tables)):
        for j in range(i + 1, len(tables)):
            res = _reconcile_table_pair(tables[i], tables[j])
            if res is not None:
                pair_findings.append(res)
                total_key_mismatches += len(res["key_set_mismatches"])
                total_qty_mismatches += len(res["quantity_mismatches"])
                total_bom_mismatches += len(res["bom_anchor_mismatches"])

    issues: list[str] = []
    if all_line_arith:
        issues.append(f"{len(all_line_arith)} row line-extension arithmetic error(s) (qty * unit_price != extended_price).")
    if all_total_errs:
        issues.append(f"{len(all_total_errs)} summary/total row sum mismatch(es).")
    if all_purch_shortfalls:
        issues.append(f"{len(all_purch_shortfalls)} BOM purchase/stock quantity shortfall(s) below allocated assembly demand.")
    if total_key_mismatches:
        issues.append(f"{total_key_mismatches} cross-table missing/orphan key mismatch(es).")
    if total_qty_mismatches:
        issues.append(f"{total_qty_mismatches} cross-table aggregate quantity mismatch(es).")
    if total_bom_mismatches:
        issues.append(f"{total_bom_mismatches} cross-table BOM assembly quantity anchor mismatch(es).")
    if all_blank_keys:
        issues.append(f"Blank primary key cell(s) with populated numeric values in {list(all_blank_keys.keys())}.")
    if skipped_over_budget:
        issues.append(
            f"{len(skipped_over_budget)} table file(s) skipped over "
            f"{_MAX_RECONCILE_MEMBER_BYTES // (1024 * 1024)} MiB member / "
            f"{_MAX_RECONCILE_TOTAL_BYTES // (1024 * 1024)} MiB total safety cap (reconciliation incomplete): "
            f"{skipped_over_budget[:10]}"
        )

    has_hard_fail = bool(
        all_line_arith
        or all_total_errs
        or all_purch_shortfalls
        or total_qty_mismatches
        or total_bom_mismatches
        or total_key_mismatches
    )
    status = "fail" if has_hard_fail else ("warn" if (all_blank_keys or skipped_over_budget) else "pass")

    return {
        "sources": sources_loaded,
        "skipped_over_budget_files": skipped_over_budget,
        "tables_audited": len(tables),
        "status": status,
        "issues": issues,
        "tables": table_summaries,
        "intra_table": {
            "line_arithmetic_error_count": len(all_line_arith),
            "line_arithmetic_errors": all_line_arith[:30],
            "total_row_error_count": len(all_total_errs),
            "total_row_errors": all_total_errs[:20],
            "purchase_shortfall_count": len(all_purch_shortfalls),
            "purchase_shortfalls": all_purch_shortfalls[:25],
            "blank_key_rows": all_blank_keys,
        },
        "cross_table": {
            "key_set_mismatch_count": total_key_mismatches,
            "quantity_mismatch_count": total_qty_mismatches,
            "bom_anchor_mismatch_count": total_bom_mismatches,
            "pair_findings": pair_findings,
        },
    }


TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "audit_tables_reconcile",
        "description": (
            "Deterministically reconcile tabular engineering deliverables (.csv and .xlsx "
            "sheets inside a submission .zip or file list): verifies row line-extension "
            "arithmetic (qty * unit_price == extended_price), total/subtotal rows, BOM "
            "purchase vs allocated shortfalls, cross-table key set differences (missing/orphan "
            "IDs), 1-to-N aggregate quantity sums, and BOM assembly quantity anchors."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "One .zip archive path or a list of .csv/.xlsx deliverable paths to reconcile.",
                },
            },
            "required": ["paths"],
        },
    },
}


async def handle_audit_tables_reconcile(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Async AEGIS-PLE ToolContext handler executing in the isolated killable worker."""
    raw_paths = args.get("paths")
    if isinstance(raw_paths, str):
        raw_paths = [raw_paths]
    if not isinstance(raw_paths, list) or not raw_paths:
        return ToolResult(text="error: 'paths' must be a non-empty list of file paths", is_error=True)

    staged_locals: list[str] = []
    staged_names: list[str] = []
    async with contextlib.AsyncExitStack() as stack:
        for p in raw_paths:
            local_path, resolved, _ = await stack.enter_async_context(staged_task_file(ctx, str(p)))
            staged_locals.append(local_path)
            staged_names.append(posixpath.basename(resolved))
        try:
            payload = await run_in_worker(
                "aegis.tools.reconcile_audit:audit_tables_reconcile_local",
                staged_locals,
                display_names=staged_names,
                timeout_sec=60.0,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"sources": staged_names, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"incomplete": True, "kind": exc.kind},
            )

    return json_result(
        payload,
        metadata={
            "status": payload["status"],
            "tables_audited": payload["tables_audited"],
            "issues": len(payload["issues"]),
        },
    )


TOOL_SCHEMAS: list[dict[str, Any]] = [TOOL_SCHEMA]

TOOL_HANDLERS = {
    "audit_tables_reconcile": handle_audit_tables_reconcile,
}
