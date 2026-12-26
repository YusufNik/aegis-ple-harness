"""Serve-side Office, ZIP archive, and dimensional math audit tools.

All heavy native execution runs inside the killable, memory-bounded
``aegis.tool_worker`` subprocess (zero eager native imports in the serve process):

- ``audit_xlsx``: single-pass streaming OOXML ``iterparse`` auditor (reads both
  formulas ``<f>`` and cached values ``<v>`` simultaneously at O(1) RAM, handles
  Chartsheets cleanly, detects Excel errors, uncached formulas, packed multi-limit
  register rows, and structured table previews).
- ``audit_docx``: document-order XML body traversal (headings followed directly
  by tables credit table words to the section), header/footer placeholder scan,
  and table summaries.
- ``audit_zip``: bounded-memory ZIP auditor (cumulative 100 MiB uncompressed cap
  enforced BEFORE reading/CRC, inline streaming CRC verification with zero
  unconditional ``testzip()``, streaming CSV reader, strict JSON NaN/Infinity
  rejection, empty-ZIP fail, vector-only PDF pass, recursive inner audit).
- ``verify_units_math``: deterministic AST-whitelisted ``pint`` + ``sympy``
  engineering calculator & solver (flags empty solution systems as ``fail``).
"""

from __future__ import annotations

import ast
import contextlib
import csv
import fnmatch
import io
import json
import math
import os
import posixpath
import re
import stat
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from typing import Any

from aegis.tool_worker import WorkerExecutionError, run_in_worker
from aegis.tools import ToolContext, ToolResult
from aegis.tools.workspace import json_result, staged_task_file, strict_bool

_EXCEL_ERRORS = frozenset(
    {
        "#REF!",
        "#DIV/0!",
        "#VALUE!",
        "#NAME?",
        "#N/A",
        "#NUM!",
        "#NULL!",
        "#SPILL!",
        "#CALC!",
    }
)
_PLACEHOLDER_RE = re.compile(r"\b(TBD|TODO|FIXME|XXX)\b|\[INSERT\b", re.IGNORECASE)
_REGISTER_NAME_RE = re.compile(r"register|constraint|requirement|compliance", re.IGNORECASE)
_CLAUSE_OR_DATE_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b"
    r"|\b(?:clause|section|table|fig(?:ure)?|spec|item|ref|sec)\.?\s*\d+(?:\.\d+)*\b"
    r"|\b\d+\.\d+\.\d+(?:\.\d+)*\b",
    re.IGNORECASE,
)
_THOUSANDS_COMMA_RE = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")
# Note: bare preposition "in" is NEVER matched as inches; only numeric-adjacent "in" or "inch(es)"!
_COMPARATOR_LIMIT_RE = re.compile(
    r"(?:<=|>=|≤|≥|=|\b(?:max(?:imum)?|min(?:imum)?|at\s+most|at\s+least|not\s+to\s+exceed)\b)"
    r"\s*[-+]?\d+(?:\.\d+)?",
    re.IGNORECASE,
)
_QUANT_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])\d+(?:\.\d+)?\s*"
    r"(?:%|ft|inch(?:es)?|in\b|psf|plf|klf|kip|kips|ksi|psi|mm|cm|m\b|kw|kva|"
    r"gpm|cfm|amp|amps|deg|zones?|patterns?|gages?|gauges?|rectangles?|circuits?|"
    r"steps?|rows?|panels?|bays?|sheets?|members?|runs?|segments?|units?|items?|"
    r"levels?|floors?)\b",
    re.IGNORECASE,
)
_LIMIT_KEYWORD_RE = re.compile(
    r"<=|>=|≤|≥|\b(?:max(?:imum)?|min(?:imum)?|at\s+most|at\s+least|not\s+to\s+exceed|limit(?:ed)?)\b",
    re.IGNORECASE,
)
_NUMERIC_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])\d+(?:\.\d+)?(?![A-Za-z0-9_.-])")
_PACKED_ROW_ADVICE = (
    "Split packed multi-limit register rows into one atomic numeric constraint per row "
    "to avoid automated contradiction/recall failures."
)
_MAX_ZIP_EXTRACT_BYTES = 100 * 1024 * 1024
_MAX_ZIP_MEMBER_BYTES = 50 * 1024 * 1024
_MAX_CSV_STREAM_ROWS = 200_000
_OFFICE_WORKER_TIMEOUT_SEC = 60.0
_MATH_WORKER_TIMEOUT_SEC = 15.0

_CELL_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def _detect_packed_multi_limit(text: Any) -> list[str]:
    """Return distinct numeric limit tokens if a register cell packs >= 3 distinct limits.

    Uses comparator/assignment pairs and numeric-adjacent engineering units (never
    matching the English preposition ``in``) so single-constraint descriptions like
    ``"Deck 20 gage, span 6.25 ft, D/240 = 0.31 in"`` are NOT false-flagged, while
    genuinely packed rows like ``"Max 2 gages, 3 patterns, 12 zones, 14 rectangles"``
    or ``"pg = 63 psf, Ce = 0.90, Ct = 1.00, Is = 1.10"`` are reliably caught.
    """
    if not isinstance(text, str):
        return []
    s = text.strip()
    if len(s) < 12 or s.startswith("="):
        return []
    cleaned = _CLAUSE_OR_DATE_RE.sub(" ", s)
    cleaned = _THOUSANDS_COMMA_RE.sub("", cleaned)

    comp_hits = _COMPARATOR_LIMIT_RE.findall(cleaned)
    unit_hits = _QUANT_UNIT_RE.findall(cleaned)
    has_limit_kw = bool(_LIMIT_KEYWORD_RE.search(cleaned))
    has_sep = "," in cleaned or ";" in cleaned

    # Require either:
    # (a) >= 3 explicit comparator/assignment limits (e.g. "pg = 63, Ce = 0.90, Ct = 1.00"), OR
    # (b) >= 2 explicit comparator/limit clauses AND >= 3 distinct numeric tokens, OR
    # (c) explicit max/min/limit keyword + list separator + >= 3 numeric-unit pairs (e.g. "Max 2 gages, 3 patterns, 12 zones, 14 rectangles")
    qualifies = (
        len(comp_hits) >= 3
        or (len(comp_hits) >= 2 and has_sep)
        or (has_limit_kw and has_sep and len(unit_hits) >= 3)
    )
    if not qualifies:
        return []

    seen: list[str] = []
    for m in _NUMERIC_TOKEN_RE.finditer(cleaned):
        tok = m.group(0)
        if tok not in seen:
            seen.append(tok)
    if len(seen) < 3:
        return []
    return seen


def _col_letters_to_idx(letters: str) -> int:
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - 64)
    return idx


def _idx_to_col_letters(idx: int) -> str:
    out: list[str] = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        out.append(chr(65 + rem))
    return "".join(reversed(out))


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def _parse_ooxml_value(raw_v: str | None, cell_type: str | None, shared_strings: list[str]) -> Any:
    if raw_v is None:
        return None
    if cell_type == "s":
        try:
            idx = int(raw_v)
            return shared_strings[idx] if 0 <= idx < len(shared_strings) else ""
        except (ValueError, IndexError):
            return ""
    if cell_type == "b":
        return raw_v == "1"
    if cell_type in ("str", "e", "inlineStr"):
        return raw_v
    # Numeric (default when cell_type is None or "n")
    try:
        fv = float(raw_v)
        if fv.is_integer() and "." not in raw_v and "e" not in raw_v.lower():
            return int(fv)
        return fv
    except ValueError:
        return raw_v


def _stream_ooxml_workbook_meta(zf: zipfile.ZipFile) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Read shared strings and ordered ``(sheet_name, target_zip_path, sheet_type)`` via streaming XML."""
    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in zf.namelist():
        with zf.open("xl/sharedStrings.xml") as ss_fh:
            for _, elem in ET.iterparse(ss_fh, events=("end",)):
                if _local_tag(elem.tag) == "si":
                    parts = [
                        t_el.text or ""
                        for t_el in elem.iter()
                        if _local_tag(t_el.tag) == "t"
                    ]
                    shared_strings.append("".join(parts))
                    elem.clear()

    rels_map: dict[str, tuple[str, str]] = {}
    if "xl/_rels/workbook.xml.rels" in zf.namelist():
        with zf.open("xl/_rels/workbook.xml.rels") as rf:
            root = ET.parse(rf).getroot()
        for rel in root:
            if _local_tag(rel.tag) != "Relationship":
                continue
            rid = rel.attrib.get("Id", "")
            target = rel.attrib.get("Target", "")
            rtype = rel.attrib.get("Type", "")
            if not rid or not target:
                continue
            norm_target = target.lstrip("/")
            if not norm_target.startswith("xl/"):
                norm_target = posixpath.normpath(posixpath.join("xl", norm_target))
            stype = "chartsheet" if ("chartsheet" in rtype.lower() or "chartsheets/" in norm_target.lower()) else "worksheet"
            rels_map[rid] = (norm_target, stype)

    sheets: list[tuple[str, str, str]] = []
    if "xl/workbook.xml" in zf.namelist():
        with zf.open("xl/workbook.xml") as wf:
            wb_root = ET.parse(wf).getroot()
        for elem in wb_root.iter():
            if _local_tag(elem.tag) == "sheet":
                sname = elem.attrib.get("name", "")
                rid = ""
                for k, v in elem.attrib.items():
                    if _local_tag(k) == "id":
                        rid = v
                        break
                target, stype = rels_map.get(rid, ("", "worksheet"))
                sheets.append((sname, target, stype))
    return shared_strings, sheets


def _summarize_xlsx_streaming(
    local_path: str,
    *,
    sheets_filter: list[str] | None = None,
    max_preview_rows: int = 25,
    max_preview_cols: int = 15,
    include_preview: bool = True,
    source_name: str = "",
) -> dict[str, Any]:
    """Single-pass O(1)-RAM OOXML streaming audit reading both ``<f>`` and ``<v>`` together."""
    with zipfile.ZipFile(local_path, "r") as zf:
        shared_strings, all_sheets = _stream_ooxml_workbook_meta(zf)
        all_sheet_names = [s[0] for s in all_sheets]
        if not all_sheet_names:
            raise ValueError("workbook contains no worksheets")

        if sheets_filter:
            missing = [s for s in sheets_filter if s not in all_sheet_names]
            if missing:
                raise ValueError(f"sheet(s) not found: {missing}. Available: {all_sheet_names}")
            target_set = set(sheets_filter)
            target_sheets = [s for s in all_sheets if s[0] in target_set]
        else:
            target_sheets = all_sheets

        file_is_register = bool(_REGISTER_NAME_RE.search(source_name or local_path))
        sheets_out: list[dict[str, Any]] = []
        total_errors = 0
        total_formulas = 0
        total_uncached_formulas = 0
        total_packed_rows = 0
        namelist_set = set(zf.namelist())

        for sname, target_path, stype in target_sheets:
            if stype == "chartsheet" or not target_path or target_path not in namelist_set:
                sheets_out.append(
                    {
                        "name": sname,
                        "sheet_type": "chartsheet" if stype == "chartsheet" else "empty",
                        "max_row": 0,
                        "max_col": 0,
                        "non_empty_cells": 0,
                        "formula_cells": 0,
                        "hardcoded_numeric_cells": 0,
                        "hardcoded_text_cells": 0,
                        "uncached_formula_count": 0,
                        "uncached_formula_samples": [],
                        "excel_error_count": 0,
                        "excel_errors": [],
                    }
                )
                continue

            check_atomic_rows = file_is_register or bool(_REGISTER_NAME_RE.search(sname))
            max_row = 0
            max_col = 0
            non_empty = 0
            formula_count = 0
            hardcoded_num = 0
            hardcoded_str = 0
            uncached_count = 0
            uncached_samples: list[str] = []
            excel_error_count = 0
            excel_errors: list[dict[str, Any]] = []
            packed_rows: list[dict[str, Any]] = []
            packed_row_nums: set[int] = set()
            preview_grid: dict[int, dict[int, Any]] = {}

            cur_row_num = 0
            cur_col_idx = 0

            with zf.open(target_path) as sfh:
                for event, elem in ET.iterparse(sfh, events=("start", "end")):
                    tag = _local_tag(elem.tag)
                    if event == "start" and tag == "row":
                        r_attr = elem.attrib.get("r")
                        cur_row_num = int(r_attr) if r_attr and r_attr.isdigit() else (cur_row_num + 1)
                        cur_col_idx = 0
                    elif event == "end" and tag == "c":
                        ref = elem.attrib.get("r", "")
                        if ref:
                            m_ref = _CELL_REF_RE.match(ref)
                            if m_ref:
                                c = _col_letters_to_idx(m_ref.group(1))
                                r = int(m_ref.group(2))
                                cur_col_idx = c
                            else:
                                cur_col_idx += 1
                                r, c = cur_row_num, cur_col_idx
                        else:
                            cur_col_idx += 1
                            r, c = cur_row_num, cur_col_idx
                            ref = f"{_idx_to_col_letters(c)}{r}"

                        cell_type = elem.attrib.get("t")
                        f_elem = None
                        v_elem = None
                        is_elem = None
                        for child in elem:
                            ctag = _local_tag(child.tag)
                            if ctag == "f":
                                f_elem = child
                            elif ctag == "v":
                                v_elem = child
                            elif ctag == "is":
                                is_elem = child

                        is_formula = f_elem is not None
                        fval: Any = None
                        if is_formula:
                            ftxt = (f_elem.text or "").strip()
                            if ftxt:
                                fval = ftxt if ftxt.startswith("=") else f"={ftxt}"
                            else:
                                # Shared formula follower (<f t="shared" si="0"/>)
                                fval = "=SHARED_FORMULA"

                        vval: Any = None
                        if is_elem is not None:
                            vval = "".join(
                                t_el.text or ""
                                for t_el in is_elem.iter()
                                if _local_tag(t_el.tag) == "t"
                            )
                        elif v_elem is not None and v_elem.text is not None:
                            vval = _parse_ooxml_value(v_elem.text, cell_type, shared_strings)

                        elem.clear()

                        if not is_formula and vval is None:
                            continue

                        non_empty += 1
                        if r > max_row:
                            max_row = r
                        if c > max_col:
                            max_col = c

                        if is_formula:
                            formula_count += 1
                            if vval is None:
                                uncached_count += 1
                                if len(uncached_samples) < 25:
                                    uncached_samples.append(ref)
                        elif isinstance(vval, (int, float)) and not isinstance(vval, bool):
                            hardcoded_num += 1
                        elif isinstance(vval, str):
                            hardcoded_str += 1

                        if check_atomic_rows and r > 1 and r not in packed_row_nums:
                            cand = vval if isinstance(vval, str) else None
                            packed_nums = _detect_packed_multi_limit(cand)
                            if packed_nums:
                                packed_row_nums.add(r)
                                if len(packed_rows) < 25:
                                    packed_rows.append(
                                        {
                                            "cell": f"{sname}!{ref}",
                                            "row": r,
                                            "distinct_limits": packed_nums[:10],
                                            "excerpt": str(cand).strip()[:160],
                                        }
                                    )

                        # Excel error check (both cached value and formula string)
                        v_tok = vval.strip().upper() if isinstance(vval, str) else ""
                        f_tok = fval.strip().upper() if isinstance(fval, str) else ""
                        matched_err: str | None = None
                        if cell_type == "e" and v_tok:
                            matched_err = v_tok
                        elif v_tok in _EXCEL_ERRORS:
                            matched_err = v_tok
                        elif f_tok in _EXCEL_ERRORS:
                            matched_err = f_tok
                        elif is_formula:
                            for tok in _EXCEL_ERRORS:
                                if tok in f_tok:
                                    matched_err = tok
                                    break
                        if matched_err is not None:
                            excel_error_count += 1
                            if len(excel_errors) < 50:
                                excel_errors.append(
                                    {
                                        "cell": f"{sname}!{ref}",
                                        "error": matched_err,
                                        "formula": fval if is_formula else None,
                                        "cached_value": vval,
                                    }
                                )

                        if include_preview and 1 <= r <= max_preview_rows and 1 <= c <= max_preview_cols:
                            if vval is not None:
                                preview_grid.setdefault(r, {})[c] = vval
                            elif is_formula:
                                preview_grid.setdefault(r, {})[c] = f"[UNCACHED {fval}]"
                    elif event == "end" and tag == "row":
                        elem.clear()

            total_errors += excel_error_count
            total_formulas += formula_count
            total_uncached_formulas += uncached_count
            total_packed_rows += len(packed_row_nums)

            sheet_entry: dict[str, Any] = {
                "name": sname,
                "sheet_type": "worksheet",
                "max_row": max_row,
                "max_col": max_col,
                "non_empty_cells": non_empty,
                "formula_cells": formula_count,
                "hardcoded_numeric_cells": hardcoded_num,
                "hardcoded_text_cells": hardcoded_str,
                "uncached_formula_count": uncached_count,
                "uncached_formula_samples": uncached_samples,
                "excel_error_count": excel_error_count,
                "excel_errors": excel_errors,
            }
            if check_atomic_rows:
                sheet_entry["packed_multi_limit_row_count"] = len(packed_row_nums)
                if packed_rows:
                    sheet_entry["packed_multi_limit_rows"] = packed_rows

            if include_preview and preview_grid:
                p_cols = min(max_col, max_preview_cols)
                preview_rows: list[list[Any]] = []
                for r in sorted(preview_grid.keys()):
                    rmap = preview_grid[r]
                    row_vals = [rmap.get(c) for c in range(1, p_cols + 1)]
                    if any(x is not None for x in row_vals):
                        preview_rows.append(row_vals)
                sheet_entry["preview"] = preview_rows

            sheets_out.append(sheet_entry)

    status = (
        "fail"
        if total_errors > 0
        else ("warn" if (total_uncached_formulas > 0 or total_packed_rows > 0) else "pass")
    )
    out: dict[str, Any] = {
        "status": status,
        "sheet_count": len(all_sheet_names),
        "sheet_names": all_sheet_names,
        "total_formula_cells": total_formulas,
        "total_uncached_formulas": total_uncached_formulas,
        "total_excel_errors": total_errors,
        "total_packed_multi_limit_rows": total_packed_rows,
        "sheets": sheets_out,
    }
    if total_packed_rows > 0:
        out["packed_multi_limit_warning"] = _PACKED_ROW_ADVICE
    return out


def _summarize_xlsx_file(
    local_path: str,
    *,
    sheets_filter: list[str] | None = None,
    max_preview_rows: int = 25,
    max_preview_cols: int = 15,
    include_preview: bool = True,
    source_name: str = "",
) -> dict[str, Any]:
    return _summarize_xlsx_streaming(
        local_path,
        sheets_filter=sheets_filter,
        max_preview_rows=max_preview_rows,
        max_preview_cols=max_preview_cols,
        include_preview=include_preview,
        source_name=source_name,
    )


def _heading_level(style_name: str) -> int | None:
    if style_name == "Title":
        return 0
    m = re.match(r"Heading\s+(\d+)", style_name)
    return int(m.group(1)) if m else None


def _summarize_docx_file(
    local_path: str,
    *,
    max_paragraphs: int = 100,
    max_tables: int = 20,
    include_samples: bool = True,
) -> dict[str, Any]:
    import docx
    from docx.table import Table as DocxTable
    from docx.text.paragraph import Paragraph as DocxParagraph

    doc = docx.Document(local_path)

    headings: list[dict[str, Any]] = []
    paragraphs_sample: list[dict[str, Any]] = []
    placeholder_hits: list[dict[str, Any]] = []
    tables_out: list[dict[str, Any]] = []
    total_words = 0
    table_word_count = 0
    non_empty_paras = 0
    p_idx = 0
    t_idx = 0
    current_section: dict[str, Any] | None = None

    # Traverse body elements in TRUE document order so a Heading followed directly by a Table
    # credits the table's content to that section (no false empty-section warnings!).
    for child in doc.element.body.iterchildren():
        ctag = _local_tag(child.tag)
        if ctag == "p":
            p = DocxParagraph(child, doc)
            text = p.text.strip()
            style_name = str(p.style.name) if p.style and p.style.name else ""
            is_heading = style_name.startswith("Heading") or style_name in ("Title", "Subtitle")
            words = len(text.split()) if text else 0

            if text:
                non_empty_paras += 1
                total_words += words
                if _PLACEHOLDER_RE.search(text) and len(placeholder_hits) < 30:
                    placeholder_hits.append({"paragraph_index": p_idx, "excerpt": text[:160]})

            if is_heading and text:
                current_section = {
                    "heading": text,
                    "style": style_name,
                    "paragraph_index": p_idx,
                    "body_paragraphs": 0,
                    "body_tables": 0,
                    "body_words": 0,
                }
                headings.append(current_section)
            elif text and current_section is not None:
                current_section["body_paragraphs"] += 1
                current_section["body_words"] += words

            if include_samples and text and len(paragraphs_sample) < max_paragraphs:
                paragraphs_sample.append({"index": p_idx, "style": style_name, "text": text[:300]})
            p_idx += 1
        elif ctag == "tbl":
            tbl = DocxTable(child, doc)
            nrows = len(tbl.rows)
            ncols = len(tbl.columns) if nrows > 0 else 0
            empty_cells = 0
            total_cells = 0
            this_tbl_words = 0
            preview_rows: list[list[str]] = []
            for ridx, row in enumerate(tbl.rows):
                row_texts: list[str] = []
                for cell in row.cells:
                    ctext = " ".join(cell.text.split())
                    total_cells += 1
                    if not ctext:
                        empty_cells += 1
                    else:
                        wcnt = len(ctext.split())
                        this_tbl_words += wcnt
                        table_word_count += wcnt
                        if _PLACEHOLDER_RE.search(ctext) and len(placeholder_hits) < 30:
                            placeholder_hits.append(
                                {"table_index": t_idx, "row": ridx, "excerpt": ctext[:160]}
                            )
                    row_texts.append(ctext[:120])
                if include_samples and ridx < 6:
                    preview_rows.append(row_texts[:12])
            if current_section is not None and this_tbl_words > 0:
                current_section["body_tables"] += 1
                current_section["body_words"] += this_tbl_words
            if t_idx < max_tables:
                tables_out.append(
                    {
                        "table_index": t_idx,
                        "rows": nrows,
                        "cols": ncols,
                        "empty_cells": empty_cells,
                        "total_cells": total_cells,
                        "preview_rows": preview_rows if include_samples else [],
                    }
                )
            t_idx += 1

    # Headers / footers (also scan for TBD/TODO/[INSERT placeholders!)
    header_texts: list[str] = []
    footer_texts: list[str] = []
    for sidx, sec in enumerate(doc.sections):
        h_parts = [p.text.strip() for p in sec.header.paragraphs if p.text.strip()]
        for htbl in sec.header.tables:
            for row in htbl.rows:
                for cell in row.cells:
                    ct = " ".join(cell.text.split())
                    if ct:
                        h_parts.append(ct)
        f_parts = [p.text.strip() for p in sec.footer.paragraphs if p.text.strip()]
        for ftbl in sec.footer.tables:
            for row in ftbl.rows:
                for cell in row.cells:
                    ct = " ".join(cell.text.split())
                    if ct:
                        f_parts.append(ct)

        ht = " ".join(h_parts)
        ft = " ".join(f_parts)
        if ht:
            if ht not in header_texts:
                header_texts.append(ht[:200])
            if _PLACEHOLDER_RE.search(ht) and len(placeholder_hits) < 30:
                placeholder_hits.append({"location": f"section_{sidx}_header", "excerpt": ht[:160]})
        if ft:
            if ft not in footer_texts:
                footer_texts.append(ft[:200])
            if _PLACEHOLDER_RE.search(ft) and len(placeholder_hits) < 30:
                placeholder_hits.append({"location": f"section_{sidx}_footer", "excerpt": ft[:160]})

    empty_sections: list[dict[str, Any]] = []
    for i, sec in enumerate(headings):
        if sec["body_words"] > 0:
            continue
        is_parent_wrapper = False
        if i + 1 < len(headings):
            cur_lvl = _heading_level(sec["style"])
            nxt_lvl = _heading_level(headings[i + 1]["style"])
            if cur_lvl is not None and nxt_lvl is not None and nxt_lvl > cur_lvl:
                is_parent_wrapper = True
        if not is_parent_wrapper:
            empty_sections.append(sec)

    image_count = len(doc.inline_shapes)
    status = (
        "fail"
        if (total_words + table_word_count == 0)
        else ("warn" if (empty_sections or placeholder_hits) else "pass")
    )

    out: dict[str, Any] = {
        "status": status,
        "paragraph_count": p_idx,
        "non_empty_paragraphs": non_empty_paras,
        "paragraph_word_count": total_words,
        "table_word_count": table_word_count,
        "total_words": total_words + table_word_count,
        "table_count": t_idx,
        "inline_image_count": image_count,
        "headers": header_texts,
        "footers": footer_texts,
        "heading_count": len(headings),
        "headings": headings[:80],
        "empty_section_count": len(empty_sections),
        "empty_sections": empty_sections[:30],
        "placeholder_count": len(placeholder_hits),
        "placeholders": placeholder_hits,
        "tables": tables_out,
    }
    if include_samples:
        out["paragraphs_preview"] = paragraphs_sample
    return out


# ---------------------------------------------------------------------------
# Tool handlers: audit_xlsx, audit_docx, audit_zip
# ---------------------------------------------------------------------------


async def handle_audit_xlsx(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    sheets = args.get("sheets")
    if sheets is not None and not isinstance(sheets, list):
        return ToolResult(text="error: 'sheets' must be a list of sheet names", is_error=True)
    max_preview_rows = max(1, min(100, int(args.get("max_preview_rows", 25))))
    max_preview_cols = max(1, min(40, int(args.get("max_preview_cols", 15))))

    async with staged_task_file(ctx, path, suffix=".xlsx") as (local_path, resolved, size_bytes):
        try:
            summary = await run_in_worker(
                "aegis.tools.office_audit:_summarize_xlsx_file",
                local_path,
                sheets_filter=[str(s) for s in sheets] if sheets else None,
                max_preview_rows=max_preview_rows,
                max_preview_cols=max_preview_cols,
                include_preview=True,
                source_name=resolved,
                timeout_sec=_OFFICE_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )

    return json_result(
        {"path": resolved, "bytes": size_bytes, **summary},
        metadata={
            "path": resolved,
            "status": summary["status"],
            "total_excel_errors": summary["total_excel_errors"],
        },
    )


async def handle_audit_docx(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    max_paragraphs = max(1, min(400, int(args.get("max_paragraphs", 100))))
    max_tables = max(1, min(50, int(args.get("max_tables", 20))))

    async with staged_task_file(ctx, path, suffix=".docx") as (local_path, resolved, size_bytes):
        try:
            summary = await run_in_worker(
                "aegis.tools.office_audit:_summarize_docx_file",
                local_path,
                max_paragraphs=max_paragraphs,
                max_tables=max_tables,
                include_samples=True,
                timeout_sec=_OFFICE_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )

    return json_result(
        {"path": resolved, "bytes": size_bytes, **summary},
        metadata={
            "path": resolved,
            "status": summary["status"],
            "total_words": summary["total_words"],
        },
    )


def _reject_json_nonfinite(tok: str) -> Any:
    raise ValueError(f"non-standard JSON numeric literal '{tok}' is invalid in strict JSON")


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, max_bytes: int) -> bytes:
    """Read a ZIP member strictly capped at ``max_bytes`` (guards zip bombs with fake headers!)."""
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"member '{info.filename}' decompressed beyond {max_bytes:,} byte safety limit"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _stream_zip_csv_audit(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    max_bytes: int,
) -> tuple[dict[str, Any], int]:
    """Stream CSV rows directly from ZipExtFile (O(1) RAM, never ``list(csv.reader)``!)."""
    bytes_read = 0
    row_count = 0
    header: list[str] = []
    col_counts: Counter[int] = Counter()
    err_cells = 0
    packed_csv_rows: list[dict[str, Any]] = []
    packed_csv_count = 0
    is_reg = bool(_REGISTER_NAME_RE.search(info.filename))
    rows_capped = False

    class _BoundedStream(io.RawIOBase):
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.nbytes = 0

        def readable(self) -> bool:
            return True

        def readinto(self, b: Any) -> int:
            data = self._inner.read(min(len(b), 65536))
            if not data:
                return 0
            self.nbytes += len(data)
            if self.nbytes > max_bytes:
                raise ValueError(
                    f"CSV member '{info.filename}' exceeded {max_bytes:,} byte streaming limit"
                )
            n = len(data)
            b[:n] = data
            return n

    with zf.open(info, "r") as raw_fp:
        bstream = _BoundedStream(raw_fp)
        text_fp = io.TextIOWrapper(io.BufferedReader(bstream), encoding="utf-8-sig", errors="replace", newline="")
        reader = csv.reader(text_fp)
        for row in reader:
            row_count += 1
            if row_count == 1:
                header = row[:20]
            if any(c.strip() for c in row):
                col_counts[len(row)] += 1
            for cidx, cell in enumerate(row):
                cs = cell.strip()
                if cs.upper() in _EXCEL_ERRORS or cs.lower() == "nan":
                    err_cells += 1
                if is_reg and row_count > 1:
                    pnums = _detect_packed_multi_limit(cell)
                    if pnums:
                        packed_csv_count += 1
                        if len(packed_csv_rows) < 15:
                            packed_csv_rows.append(
                                {
                                    "row": row_count,
                                    "col": cidx + 1,
                                    "distinct_limits": pnums[:10],
                                    "excerpt": cs[:160],
                                }
                            )
                        break
            if row_count >= _MAX_CSV_STREAM_ROWS:
                rows_capped = True
                break
        bytes_read = bstream.nbytes

    status = (
        "fail"
        if (row_count == 0 or err_cells > 0)
        else ("warn" if (len(col_counts) > 1 or packed_csv_count > 0 or rows_capped) else "pass")
    )
    csv_res: dict[str, Any] = {
        "kind": "csv",
        "status": status,
        "row_count": row_count,
        "rows_capped": rows_capped,
        "header": header,
        "column_count_distribution": {str(k): v for k, v in col_counts.items()},
        "error_or_nan_cells": err_cells,
    }
    if packed_csv_count > 0:
        csv_res["packed_multi_limit_row_count"] = packed_csv_count
        csv_res["packed_multi_limit_rows"] = packed_csv_rows
        csv_res["packed_multi_limit_warning"] = _PACKED_ROW_ADVICE
    return csv_res, bytes_read


def _audit_zip_inner_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    scratch_dir: str,
    remaining_budget: int,
) -> tuple[dict[str, Any], int, str | None]:
    """Bounded deterministic health check of one ZIP member (inline CRC verification!).

    Returns ``(audit_dict, actual_decompressed_bytes, bad_crc_filename_or_none)``.
    """
    ext = posixpath.splitext(info.filename)[1].lower()
    cap = min(remaining_budget, _MAX_ZIP_MEMBER_BYTES)

    if ext == ".csv":
        try:
            res, nbytes = _stream_zip_csv_audit(zf, info, cap)
            return res, nbytes, None
        except zipfile.BadZipFile as exc:
            return {"kind": "csv", "status": "fail", "error": f"CRC/ZIP error: {exc}"}, 0, info.filename
        except Exception as exc:
            return {"kind": "csv", "status": "fail", "error": str(exc)}, 0, None

    try:
        raw = _read_zip_member_bounded(zf, info, cap)
    except zipfile.BadZipFile as exc:
        return {"kind": ext.lstrip(".") or "binary", "status": "fail", "error": f"CRC/ZIP error: {exc}"}, 0, info.filename
    except Exception as exc:
        return {"kind": ext.lstrip(".") or "binary", "status": "fail", "error": f"read failed: {exc}"}, 0, None

    nbytes = len(raw)

    if ext == ".json":
        try:
            obj = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_nonfinite)
            kind = type(obj).__name__
            top_keys = list(obj.keys())[:25] if isinstance(obj, dict) else None
            return (
                {
                    "kind": "json",
                    "status": "pass",
                    "root_type": kind,
                    "length": len(obj) if isinstance(obj, (dict, list)) else None,
                    "top_keys": top_keys,
                },
                nbytes,
                None,
            )
        except Exception as exc:
            return {"kind": "json", "status": "fail", "error": str(exc)}, nbytes, None

    if ext == ".pdf":
        try:
            import pymupdf
            from aegis.tools.pdf_vision import _silence_mupdf

            _silence_mupdf(pymupdf)
            doc = pymupdf.open(stream=raw, filetype="pdf")
            try:
                page_count = doc.page_count
                total_chars = 0
                non_empty_pages = 0
                image_count = 0
                vector_pages = 0
                for idx in range(min(page_count, 50)):
                    pg = doc[idx]
                    txt = (pg.get_text("text") or "").strip()
                    imgs = pg.get_images(full=False)
                    has_vec = bool(pg.get_contents())
                    total_chars += len(txt)
                    image_count += len(imgs)
                    if has_vec:
                        vector_pages += 1
                    if txt or imgs or has_vec:
                        non_empty_pages += 1
            finally:
                doc.close()
            status = "fail" if (page_count == 0 or non_empty_pages == 0) else "pass"
            return (
                {
                    "kind": "pdf",
                    "status": status,
                    "page_count": page_count,
                    "non_empty_pages_checked": non_empty_pages,
                    "vector_pages_checked": vector_pages,
                    "total_text_chars_checked": total_chars,
                    "embedded_images_checked": image_count,
                },
                nbytes,
                None,
            )
        except Exception as exc:
            return {"kind": "pdf", "status": "fail", "error": str(exc)}, nbytes, None

    if ext in (".md", ".txt"):
        text = raw.decode("utf-8", errors="replace")
        placeholders = len(_PLACEHOLDER_RE.findall(text))
        words = len(text.split())
        return (
            {
                "kind": "text",
                "status": "fail" if words == 0 else ("warn" if placeholders > 0 else "pass"),
                "lines": len(text.splitlines()),
                "words": words,
                "placeholder_matches": placeholders,
            },
            nbytes,
            None,
        )

    if ext in (".xlsx", ".xlsm", ".docx", ".dxf", ".ifc"):
        fd, tmp_path = tempfile.mkstemp(prefix="aegis_zip_", suffix=ext, dir=scratch_dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            if ext in (".xlsx", ".xlsm"):
                s = _summarize_xlsx_file(tmp_path, include_preview=False, source_name=info.filename)
                xlsx_res: dict[str, Any] = {
                    "kind": "xlsx",
                    "status": s["status"],
                    "sheets": s["sheet_names"],
                    "formula_cells": s["total_formula_cells"],
                    "uncached_formulas": s["total_uncached_formulas"],
                    "excel_errors": s["total_excel_errors"],
                    "packed_multi_limit_row_count": s["total_packed_multi_limit_rows"],
                }
                if s["total_packed_multi_limit_rows"] > 0:
                    xlsx_res["packed_multi_limit_rows"] = [
                        row
                        for sh in s["sheets"]
                        for row in sh.get("packed_multi_limit_rows", [])
                    ][:15]
                    xlsx_res["packed_multi_limit_warning"] = _PACKED_ROW_ADVICE
                return xlsx_res, nbytes, None
            if ext == ".docx":
                s = _summarize_docx_file(tmp_path, include_samples=False)
                return (
                    {
                        "kind": "docx",
                        "status": s["status"],
                        "total_words": s["total_words"],
                        "headings": s["heading_count"],
                        "tables": s["table_count"],
                        "empty_sections": s["empty_section_count"],
                        "placeholders": s["placeholder_count"],
                    },
                    nbytes,
                    None,
                )
            if ext == ".dxf":
                import ezdxf

                doc = ezdxf.readfile(tmp_path)
                msp = doc.modelspace()
                inserts = sum(1 for e in msp if e.dxftype() == "INSERT")
                total_ents = len(msp)
                return (
                    {
                        "kind": "dxf",
                        "status": "fail" if total_ents == 0 else "pass",
                        "dxf_version": str(doc.dxfversion),
                        "modelspace_entities": total_ents,
                        "layer_count": len(doc.layers),
                        "block_inserts": inserts,
                    },
                    nbytes,
                    None,
                )
            if ext == ".ifc":
                import ifcopenshell

                model = ifcopenshell.open(tmp_path)
                n_prod = len(model.by_type("IfcProduct"))
                n_proj = len(model.by_type("IfcProject"))
                return (
                    {
                        "kind": "ifc",
                        "status": "fail" if (n_proj == 0 or n_prod == 0) else "pass",
                        "schema": str(model.schema),
                        "projects": n_proj,
                        "products": n_prod,
                    },
                    nbytes,
                    None,
                )
        except Exception as exc:
            return {"kind": ext.lstrip("."), "status": "fail", "error": str(exc)}, nbytes, None
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    return {"kind": ext.lstrip(".") or "binary", "status": "ok"}, nbytes, None


def _audit_zip_sync(
    local_path: str,
    resolved: str,
    size_bytes: int,
    required_paths: list[Any] | None,
    deep_audit: bool,
    scratch_dir: str,
) -> dict[str, Any]:
    with zipfile.ZipFile(local_path, "r") as zf:
        infos = zf.infolist()
        name_counts = Counter(info.filename for info in infos)
        duplicates = sorted(name for name, cnt in name_counts.items() if cnt > 1)

        symlinks: list[str] = []
        traversal_paths: list[str] = []
        zero_byte_files: list[str] = []
        members: list[dict[str, Any]] = []
        file_paths: list[str] = []
        inner_audits: dict[str, Any] = {}
        skipped_over_budget: list[str] = []
        extracted_budget = 0
        bad_crc: str | None = None
        crc_checked_all = True

        deep_exts = {
            ".pdf",
            ".xlsx",
            ".xlsm",
            ".csv",
            ".json",
            ".docx",
            ".dxf",
            ".ifc",
            ".md",
            ".txt",
        }

        for info in infos:
            fname = info.filename
            is_dir = info.is_dir() or fname.endswith("/")
            unix_mode = info.external_attr >> 16
            is_symlink = stat.S_ISLNK(unix_mode)

            norm_parts = posixpath.normpath(fname).split("/")
            if fname.startswith("/") or ".." in fname.split("/") or norm_parts[0] == "..":
                traversal_paths.append(fname)
            if is_symlink:
                symlinks.append(fname)

            if not is_dir:
                file_paths.append(fname)
                if info.file_size == 0:
                    zero_byte_files.append(fname)

            members.append(
                {
                    "path": fname,
                    "is_dir": is_dir,
                    "size": info.file_size,
                    "compressed_size": info.compress_size,
                    "is_symlink": is_symlink,
                }
            )

            if is_dir or is_symlink or info.file_size <= 0:
                continue

            ext = posixpath.splitext(fname)[1].lower()
            remaining = _MAX_ZIP_EXTRACT_BYTES - extracted_budget
            if info.file_size > remaining or info.file_size > _MAX_ZIP_MEMBER_BYTES:
                skipped_over_budget.append(fname)
                crc_checked_all = False
                continue

            if deep_audit and ext in deep_exts:
                res_m, actual_bytes, member_bad_crc = _audit_zip_inner_member(
                    zf, info, scratch_dir, remaining
                )
                extracted_budget += max(actual_bytes, info.file_size)
                inner_audits[fname] = res_m
                if member_bad_crc and bad_crc is None:
                    bad_crc = member_bad_crc
            else:
                # Bounded inline CRC check (reads in 64 KiB chunks without materializing in RAM!)
                try:
                    nread = 0
                    with zf.open(info, "r") as fp:
                        while True:
                            chunk = fp.read(65536)
                            if not chunk:
                                break
                            nread += len(chunk)
                            if nread > min(remaining, _MAX_ZIP_MEMBER_BYTES):
                                skipped_over_budget.append(fname)
                                crc_checked_all = False
                                break
                    extracted_budget += nread
                except zipfile.BadZipFile:
                    if bad_crc is None:
                        bad_crc = fname
                except Exception as exc:
                    if bad_crc is None:
                        bad_crc = f"{fname}: {exc}"

        missing_required: list[str] = []
        matched_required: dict[str, list[str]] = {}
        wrong_location_required: dict[str, list[str]] = {}
        if required_paths:
            for req in [str(r) for r in required_paths]:
                req_clean = req.removeprefix("./")
                is_glob = any(ch in req_clean for ch in ("*", "?", "["))
                if is_glob:
                    exact_hits = [
                        fp for fp in file_paths if fnmatch.fnmatch(fp.removeprefix("./"), req_clean)
                    ]
                else:
                    exact_hits = [
                        fp for fp in file_paths if fp == req_clean or fp.removeprefix("./") == req_clean
                    ]
                if exact_hits:
                    matched_required[req] = exact_hits
                else:
                    missing_required.append(req)
                    if not is_glob:
                        suffix_hits = [
                            fp for fp in file_paths if fp.removeprefix("./").endswith("/" + req_clean)
                        ]
                        if suffix_hits:
                            wrong_location_required[req] = suffix_hits

    issues: list[str] = []
    if len(file_paths) == 0:
        issues.append("ZIP archive contains 0 files!")
    if bad_crc is not None:
        issues.append(f"Corrupt ZIP CRC on member: {bad_crc}")
    if symlinks:
        issues.append(f"Forbidden symlink(s) inside ZIP: {symlinks}")
    if traversal_paths:
        issues.append(f"Unsafe path traversal entries: {traversal_paths}")
    if duplicates:
        issues.append(f"Duplicate ZIP entries: {duplicates}")
    if zero_byte_files:
        issues.append(f"Zero-byte file(s) inside ZIP: {zero_byte_files}")
    if missing_required:
        issues.append(f"Missing required path(s): {missing_required}")
    if wrong_location_required:
        issues.append(f"Required file(s) found only at wrong path(s): {wrong_location_required}")
    if skipped_over_budget:
        issues.append(
            f"{len(skipped_over_budget)} member(s) skipped over "
            f"{_MAX_ZIP_EXTRACT_BYTES // (1024 * 1024)} MiB budget: {skipped_over_budget[:10]}"
        )

    inner_failures = [
        fn for fn, res in inner_audits.items() if res.get("status") == "fail"
    ]
    if inner_failures:
        issues.append(f"Inner deliverable audit failure(s): {inner_failures}")

    packed_register_members = [
        fn
        for fn, res in inner_audits.items()
        if int(res.get("packed_multi_limit_row_count", 0) or 0) > 0
    ]
    if packed_register_members:
        issues.append(
            f"Packed multi-limit register rows detected in {packed_register_members}. "
            + _PACKED_ROW_ADVICE
        )

    status = (
        "fail"
        if (
            len(file_paths) == 0
            or bad_crc is not None
            or symlinks
            or traversal_paths
            or missing_required
            or inner_failures
            or zero_byte_files
        )
        else ("warn" if (duplicates or skipped_over_budget or packed_register_members) else "pass")
    )

    return {
        "path": resolved,
        "bytes": size_bytes,
        "status": status,
        "issues": issues,
        "crc_ok": bad_crc is None,
        "crc_checked_all": crc_checked_all,
        "file_count": len(file_paths),
        "total_uncompressed_bytes": sum(m["size"] for m in members if not m["is_dir"]),
        "symlinks": symlinks,
        "traversal_paths": traversal_paths,
        "duplicate_entries": duplicates,
        "zero_byte_files": zero_byte_files,
        "missing_required_paths": missing_required,
        "wrong_location_paths": wrong_location_required,
        "matched_required_paths": matched_required,
        "skipped_over_budget_files": skipped_over_budget,
        "members": members[:200],
        "inner_audits": inner_audits,
    }


async def handle_audit_zip(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    required_paths = args.get("required_paths")
    if required_paths is not None and not isinstance(required_paths, list):
        return ToolResult(text="error: 'required_paths' must be a list of path strings", is_error=True)
    deep_audit = strict_bool(args.get("deep_audit", True), "deep_audit", default=True)

    async with staged_task_file(ctx, path, suffix=".zip") as (local_path, resolved, size_bytes):
        try:
            payload = await run_in_worker(
                "aegis.tools.office_audit:_audit_zip_sync",
                local_path,
                resolved,
                size_bytes,
                required_paths,
                deep_audit,
                ctx.scratch_dir,
                timeout_sec=_OFFICE_WORKER_TIMEOUT_SEC,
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
            "status": payload["status"],
            "file_count": payload["file_count"],
        },
    )


# ---------------------------------------------------------------------------
# Deterministic Pint + SymPy engineering math & unit verifier (lazy loaded in worker)
# ---------------------------------------------------------------------------

_MAX_SAFE_EXPONENT = 1000.0
_UREG_SINGLETON: Any = None


def _get_ureg() -> Any:
    global _UREG_SINGLETON
    if _UREG_SINGLETON is None:
        import pint

        ureg = pint.UnitRegistry()
        ureg.define("psf = lbf / foot ** 2")
        ureg.define("plf = lbf / foot")
        ureg.define("klf = kip / foot")
        ureg.define("pcf = lbf / foot ** 3")
        ureg.define("TR = 12000 * BTU / hour = RT = ton_refrigeration")
        ureg.define("cfm = foot ** 3 / minute = CFM")
        ureg.define("gpm = gallon / minute = GPM")
        _UREG_SINGLETON = ureg
    return _UREG_SINGLETON


def _verify_units_math_sync(args: dict[str, Any]) -> ToolResult:
    import pint
    import sympy

    ureg = _get_ureg()

    def _dimensionless_float(x: Any) -> float:
        if isinstance(x, pint.Quantity):
            return float(x.to("dimensionless").magnitude)
        return float(x)

    safe_math_funcs: dict[str, Any] = {
        "sqrt": lambda x: x ** 0.5,
        "abs": abs,
        "min": min,
        "max": max,
        "round": round,
        "ceil": lambda x: math.ceil(_dimensionless_float(x)),
        "floor": lambda x: math.floor(_dimensionless_float(x)),
        "sin": lambda x: math.sin(x.to("rad").magnitude) if isinstance(x, pint.Quantity) else math.sin(x),
        "cos": lambda x: math.cos(x.to("rad").magnitude) if isinstance(x, pint.Quantity) else math.cos(x),
        "tan": lambda x: math.tan(x.to("rad").magnitude) if isinstance(x, pint.Quantity) else math.tan(x),
        "asin": lambda x: math.asin(_dimensionless_float(x)),
        "acos": lambda x: math.acos(_dimensionless_float(x)),
        "atan": lambda x: math.atan(_dimensionless_float(x)),
        "atan2": lambda y, x: math.atan2(_dimensionless_float(y), _dimensionless_float(x)),
        "log": lambda x, *rest: math.log(_dimensionless_float(x), *[_dimensionless_float(r) for r in rest]),
        "log10": lambda x: math.log10(_dimensionless_float(x)),
        "exp": lambda x: math.exp(_dimensionless_float(x)),
    }
    safe_sympy_funcs: dict[str, Any] = {
        "sqrt": sympy.sqrt,
        "abs": sympy.Abs,
        "Abs": sympy.Abs,
        "sin": sympy.sin,
        "cos": sympy.cos,
        "tan": sympy.tan,
        "asin": sympy.asin,
        "acos": sympy.acos,
        "atan": sympy.atan,
        "exp": sympy.exp,
        "log": sympy.log,
        "log10": lambda x: sympy.log(x, 10),
    }
    safe_constants: dict[str, Any] = {
        "pi": math.pi,
        "e": math.e,
        "g": ureg.Quantity(9.80665, "m / s**2"),
        "g_imp": ureg.Quantity(32.17405, "ft / s**2"),
    }

    def _eval_ast_pint(node: ast.AST, env: dict[str, Any]) -> Any:
        if isinstance(node, ast.Expression):
            return _eval_ast_pint(node.body, env)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            raise ValueError(f"unsupported literal type: {type(node.value).__name__}")
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id in safe_constants:
                return safe_constants[node.id]
            raise ValueError(f"unknown variable or constant '{node.id}'")
        if isinstance(node, ast.UnaryOp):
            val = _eval_ast_pint(node.operand, env)
            if isinstance(node.op, ast.UAdd):
                return +val
            if isinstance(node.op, ast.USub):
                return -val
            raise ValueError(f"unsupported unary op: {type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            left = _eval_ast_pint(node.left, env)
            right = _eval_ast_pint(node.right, env)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                return left % right
            if isinstance(node.op, ast.Pow):
                exp = _dimensionless_float(right)
                if abs(exp) > _MAX_SAFE_EXPONENT:
                    raise ValueError(f"exponent magnitude {abs(exp)} exceeds safe limit {_MAX_SAFE_EXPONENT}")
                return left ** exp
            raise ValueError(f"unsupported binary op: {type(node.op).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise ValueError("only direct positional math function calls are allowed")
            fn = safe_math_funcs.get(node.func.id)
            if fn is None:
                raise ValueError(f"unsupported function '{node.func.id}'")
            return fn(*[_eval_ast_pint(a, env) for a in node.args])
        raise ValueError(f"unsupported AST expression element: {type(node).__name__}")

    def _ast_node_to_sympy(node: ast.AST, sym_cache: dict[str, Any]) -> Any:
        if isinstance(node, ast.Expression):
            return _ast_node_to_sympy(node.body, sym_cache)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, int) and not isinstance(node.value, bool):
                return sympy.Integer(node.value)
            if isinstance(node.value, float):
                return sympy.Float(node.value)
            raise ValueError(f"unsupported literal type in symbolic expression: {type(node.value).__name__}")
        if isinstance(node, ast.Name):
            name = node.id
            if name == "pi":
                return sympy.pi
            if name not in sym_cache:
                sym_cache[name] = sympy.Symbol(name)
            return sym_cache[name]
        if isinstance(node, ast.UnaryOp):
            val = _ast_node_to_sympy(node.operand, sym_cache)
            if isinstance(node.op, ast.UAdd):
                return +val
            if isinstance(node.op, ast.USub):
                return -val
            raise ValueError(f"unsupported unary op: {type(node.op).__name__}")
        if isinstance(node, ast.BinOp):
            left = _ast_node_to_sympy(node.left, sym_cache)
            right = _ast_node_to_sympy(node.right, sym_cache)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Pow):
                if right.is_number:
                    try:
                        if abs(float(right.evalf())) > _MAX_SAFE_EXPONENT:
                            raise ValueError(f"symbolic exponent exceeds safe limit {_MAX_SAFE_EXPONENT}")
                    except ValueError:
                        raise
                    except Exception:
                        pass
                return left ** right
            raise ValueError(f"unsupported binary op in symbolic expression: {type(node.op).__name__}")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise ValueError("only direct positional symbolic math function calls are allowed")
            fn = safe_sympy_funcs.get(node.func.id)
            if fn is None:
                raise ValueError(f"unsupported symbolic function '{node.func.id}'")
            return fn(*[_ast_node_to_sympy(a, sym_cache) for a in node.args])
        raise ValueError(f"unsupported syntax in symbolic expression: {type(node).__name__}")

    def _safe_parse_sympy(expr_str: str, sym_cache: dict[str, Any]) -> Any:
        text = str(expr_str).strip().replace("^", "**")
        if not text:
            raise ValueError("empty symbolic expression")
        return _ast_node_to_sympy(ast.parse(text, mode="eval"), sym_cache)

    def _parse_quantity(val: Any) -> Any:
        if isinstance(val, (int, float)):
            return float(val)
        text = str(val).strip()
        if not text:
            raise ValueError("empty quantity string")
        return ureg.Quantity(text)

    def _format_quantity(q: Any, target_unit: str | None = None) -> dict[str, Any]:
        if not isinstance(q, pint.Quantity):
            val = float(q)
            if target_unit:
                q = ureg.Quantity(val, "dimensionless").to(target_unit)
            else:
                return {
                    "magnitude": val,
                    "units": "dimensionless",
                    "dimensionality": "dimensionless",
                    "formatted": f"{val:.10g}",
                }
        if target_unit:
            q = q.to(target_unit)
        base = q.to_base_units()
        return {
            "magnitude": float(q.magnitude),
            "units": str(q.units),
            "dimensionality": str(q.dimensionality),
            "formatted": f"{q.magnitude:.10g} {q.units}",
            "si_base": f"{base.magnitude:.10g} {base.units}",
        }

    expression = args.get("expression")
    variables = args.get("variables")
    target_unit = args.get("target_unit")
    equations = args.get("equations")
    check_equiv = args.get("check_equivalence")

    if not expression and not equations and not check_equiv:
        return ToolResult(
            text="error: provide at least one of 'expression', 'equations', or 'check_equivalence'",
            is_error=True,
        )

    out: dict[str, Any] = {"status": "pass"}

    if expression:
        env: dict[str, Any] = {}
        parsed_vars: dict[str, str] = {}
        if variables:
            if not isinstance(variables, dict):
                return ToolResult(
                    text="error: 'variables' must be a dict mapping name -> quantity string",
                    is_error=True,
                )
            for k, v in variables.items():
                q = _parse_quantity(v)
                env[str(k)] = q
                parsed_vars[str(k)] = str(q)

        try:
            tree = ast.parse(str(expression).strip(), mode="eval")
            result = _eval_ast_pint(tree, env)
            formatted = _format_quantity(result, target_unit=str(target_unit) if target_unit else None)
            out["evaluation"] = {
                "expression": str(expression),
                "variables": parsed_vars,
                "dimensionally_consistent": True,
                "result": formatted,
            }
        except pint.DimensionalityError as exc:
            out["status"] = "fail"
            out["evaluation"] = {
                "expression": str(expression),
                "variables": parsed_vars,
                "dimensionally_consistent": False,
                "error": f"DimensionalityError: {exc}",
            }
        except Exception as exc:
            out["status"] = "fail"
            out["evaluation"] = {
                "expression": str(expression),
                "error": f"{type(exc).__name__}: {exc}",
            }

    if equations:
        if not isinstance(equations, list):
            return ToolResult(text="error: 'equations' must be a list of equation strings", is_error=True)
        sym_cache: dict[str, Any] = {}
        sympy_eqs: list[Any] = []
        all_syms: set[Any] = set()
        for eq_str in equations:
            s = str(eq_str).strip()
            if "=" in s:
                lhs_s, rhs_s = s.split("=", 1)
                eq = sympy.Eq(_safe_parse_sympy(lhs_s, sym_cache), _safe_parse_sympy(rhs_s, sym_cache))
            else:
                eq = sympy.Eq(_safe_parse_sympy(s, sym_cache), 0)
            sympy_eqs.append(eq)
            all_syms.update(eq.free_symbols)

        solve_vars = args.get("solve_for")
        if solve_vars:
            target_syms = [sym_cache.get(str(v), sympy.Symbol(str(v))) for v in solve_vars]
        else:
            target_syms = sorted(all_syms, key=lambda x: x.name)

        sol = sympy.solve(sympy_eqs, target_syms, dict=True)
        formatted_sols: list[dict[str, Any]] = []
        for item in sol[:20]:
            entry: dict[str, Any] = {}
            for sym, expr in item.items():
                val_dict: dict[str, Any] = {"exact": str(expr)}
                with contextlib.suppress(Exception):
                    if expr.is_number:
                        val_dict["numeric"] = complex(expr.evalf()) if not expr.is_real else float(expr.evalf())
                entry[str(sym)] = val_dict
            formatted_sols.append(entry)

        solve_payload: dict[str, Any] = {
            "equations": [str(e) for e in equations],
            "variables": [str(s) for s in target_syms],
            "solution_count": len(sol),
            "solutions": formatted_sols,
        }
        if len(sol) == 0:
            out["status"] = "fail"
            solve_payload["error"] = "no solution found (inconsistent or unsolvable equation system)"
        out["symbolic_solve"] = solve_payload

    if check_equiv:
        if not isinstance(check_equiv, list) or len(check_equiv) != 2:
            return ToolResult(
                text="error: 'check_equivalence' must be a 2-element list [lhs, rhs]",
                is_error=True,
            )
        lhs_raw, rhs_raw = str(check_equiv[0]), str(check_equiv[1])
        try:
            ql = _parse_quantity(lhs_raw)
            qr = _parse_quantity(rhs_raw)
            if isinstance(ql, pint.Quantity) or isinstance(qr, pint.Quantity):
                ql_q = ql if isinstance(ql, pint.Quantity) else ureg.Quantity(ql)
                qr_q = qr if isinstance(qr, pint.Quantity) else ureg.Quantity(qr)
                if ql_q.dimensionality != qr_q.dimensionality:
                    out["equivalence"] = {
                        "equivalent": False,
                        "mode": "pint",
                        "reason": (
                            f"dimensionality mismatch: {ql_q.dimensionality} vs {qr_q.dimensionality}"
                        ),
                    }
                    out["status"] = "fail"
                else:
                    qr_conv = qr_q.to(ql_q.units)
                    rel_diff = abs(ql_q.magnitude - qr_conv.magnitude) / max(
                        1e-12, abs(ql_q.magnitude), abs(qr_conv.magnitude)
                    )
                    eq_ok = rel_diff <= 1e-6
                    out["equivalence"] = {
                        "equivalent": eq_ok,
                        "mode": "pint",
                        "lhs": f"{ql_q.magnitude:.10g} {ql_q.units}",
                        "rhs_converted": f"{qr_conv.magnitude:.10g} {qr_conv.units}",
                        "relative_diff": rel_diff,
                    }
                    if not eq_ok:
                        out["status"] = "fail"
            else:
                raise ValueError("not quantities")
        except Exception:
            sym_cache_eq: dict[str, Any] = {}
            sl = _safe_parse_sympy(lhs_raw, sym_cache_eq)
            sr = _safe_parse_sympy(rhs_raw, sym_cache_eq)
            diff = sympy.simplify(sl - sr)
            eq_ok = diff == 0
            out["equivalence"] = {
                "equivalent": eq_ok,
                "mode": "sympy",
                "simplified_difference": str(diff),
            }
            if not eq_ok:
                out["status"] = "fail"

    return json_result(out, metadata={"status": out["status"]})


async def handle_verify_units_math(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    del ctx
    try:
        return await run_in_worker(
            "aegis.tools.office_audit:_verify_units_math_sync",
            args,
            timeout_sec=_MATH_WORKER_TIMEOUT_SEC,
        )
    except WorkerExecutionError as exc:
        return json_result(
            {"status": "incomplete", "error": str(exc), "kind": exc.kind},
            is_error=True,
            metadata={"incomplete": True, "kind": exc.kind},
        )


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "audit_xlsx",
            "description": (
                "Deterministically audit an Excel (.xlsx) workbook using streaming O(1)-RAM OOXML: "
                "inspects every sheet (including chartsheets), dimensions, formula cells vs hardcoded "
                "cells, Excel error tokens (#REF!, #DIV/0!, #VALUE!, #NAME?, #N/A, #NUM!), uncached "
                "formulas, packed multi-limit register rows, and structured table previews."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to .xlsx file in task workspace."},
                    "sheets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of sheet names to inspect (default all sheets).",
                    },
                    "max_preview_rows": {
                        "type": "integer",
                        "description": "Max rows per sheet preview (default 25).",
                        "default": 25,
                    },
                    "max_preview_cols": {
                        "type": "integer",
                        "description": "Max columns per sheet preview (default 15).",
                        "default": 15,
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_docx",
            "description": (
                "Deterministically audit a Word (.docx) document in true body order: inspects heading "
                "outline, section word counts (crediting tables immediately under headings), flags "
                "empty sections and TBD/TODO placeholders (including headers/footers), and summarizes tables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to .docx file in task workspace."},
                    "max_paragraphs": {
                        "type": "integer",
                        "description": "Max preview paragraphs (default 100).",
                        "default": 100,
                    },
                    "max_tables": {
                        "type": "integer",
                        "description": "Max table summaries (default 20).",
                        "default": 20,
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "audit_zip",
            "description": (
                "Deterministically audit a deliverable .zip archive with bounded-memory streaming: "
                "checks inline CRC integrity, non-empty contents, required paths, zero-byte files, "
                "forbidden symlinks, path traversal, duplicates, and recursively audits inner "
                "PDF/XLSX/CSV/DXF/IFC/DOCX/JSON/MD deliverables."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to .zip file in task workspace."},
                    "required_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of expected file paths or glob patterns inside the archive.",
                    },
                    "deep_audit": {
                        "type": "boolean",
                        "description": "Recursively inspect inner XLSX/CSV/JSON/DOCX/DXF/IFC/MD deliverables (default true).",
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
            "name": "verify_units_math",
            "description": (
                "Deterministic Pint + SymPy engineering calculator and dimensional verifier. "
                "Evaluates unit-bearing expressions with strict dimensionality checks (supporting "
                "kW, kVA, TR, BTU/hr, cfm, gpm, psi, ksi, psf, plf, kip, MPa, degF, etc.), "
                "solves algebraic equations symbolically, and checks unit/algebraic equivalence."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Arithmetic expression using variable names (e.g. 'P / (sqrt(3) * V * pf)').",
                    },
                    "variables": {
                        "type": "object",
                        "additionalProperties": {"type": "string"},
                        "description": "Mapping of variable names to unit-bearing values (e.g. {'P': '150 kW', 'V': '480 V', 'pf': '0.85'}).",
                    },
                    "target_unit": {
                        "type": "string",
                        "description": "Optional target unit to convert the expression result into (e.g. 'A', 'kips', 'TR').",
                    },
                    "equations": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of algebraic equations to solve with SymPy (e.g. ['x + y = 10', '2*x - y = 2']).",
                    },
                    "solve_for": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional list of symbol names to solve for in 'equations'.",
                    },
                    "check_equivalence": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 2,
                        "maxItems": 2,
                        "description": "Optional [lhs, rhs] pair to test dimensional or symbolic equivalence (e.g. ['100 TR', '1200000 BTU/hour']).",
                    },
                },
                "required": [],
            },
        },
    },
]

TOOL_HANDLERS = {
    "audit_xlsx": handle_audit_xlsx,
    "audit_docx": handle_audit_docx,
    "audit_zip": handle_audit_zip,
    "verify_units_math": handle_verify_units_math,
}
