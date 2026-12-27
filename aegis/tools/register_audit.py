"""AEGIS-PLE v3.0 Prototype: Deterministic Document-to-Register Coverage Auditor.

Provides ``audit_constraint_register`` — a 100% generalizable serve-side tool that:
1. Parses any engineering constraint/requirement/compliance register (``.xlsx`` or
   ``.csv``, standalone or inside a ``.zip`` archive).
2. Discovers all governing input documents in ``workdir`` while separating:
   - Active project governing documents (criteria, specs, addenda, AHJ letters,
     BOD, transmittals, schedules, reports, drawings, models),
   - Background reference library documents (``library/``, ``standards/``,
     ``references/``, ``regional/``, ``logs/``), and
   - Superseded / cancelled / archived / preliminary documents.
3. Cross-checks document IDs, designator codes, filenames, and distinctive title
   tokens against the register's source/citation columns to surface:
   - ``uncovered_governing_docs`` (active project documents with 0 cited rows),
   - ``superseded_doc_citations`` (rows inadvertently citing superseded/cancelled docs),
   - ``row_cap`` violations (when ``max_rows`` is supplied),
   - ``packed_multi_limit_rows`` (rows packing >=3 distinct numeric limits),
   - ``prose_only_rows`` (rows with 0 numeric/boolean/code values in limit/value cols),
   - ``duplicate_rows`` and ``missing_source_rows``.
"""

from __future__ import annotations

import asyncio
import contextlib
import csv
import io
import os
import posixpath
import re
import shlex
import tempfile
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

from aegis.tool_worker import WorkerExecutionError, run_in_worker
from aegis.tools import ToolContext, ToolResult
from aegis.tools._clause_scan import SCANNABLE_EXTS, clause_level_audit
from aegis.tools.office_audit import _detect_packed_multi_limit, _stream_ooxml_workbook_meta
from aegis.tools.workspace import json_result, staged_task_file

# Extensions considered engineering governing/reference documents
_DOC_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".docx",
        ".doc",
        ".xlsx",
        ".xls",
        ".xlsm",
        ".dxf",
        ".ifc",
        ".csv",
        ".md",
        ".txt",
        ".json",
        ".xml",
        ".png",
    }
)

# Directories skipped completely when discovering input documents
_SKIP_DIRS = frozenset(
    {
        ".git",
        "__pycache__",
        "node_modules",
        ".venv",
        ".pytest_cache",
        "output",
        "deliverables",
        "templates",
        "template",
    }
)

# Directory/filename tokens denoting superseded, archived, or non-governing inputs
_SUPERSEDED_RE = re.compile(
    r"(?:^|[/_.\-\s(])(superseded|cancelled|canceled|obsolete|withdrawn|archive|archived|old|preliminary|draft)(?:$|[/_.\-\s)])",
    re.IGNORECASE,
)

# Directory names denoting background reference libraries (tracked separately from active project docs)
_REFERENCE_DIR_RE = re.compile(
    r"(?:^|/)(library|standards|references|reference|regional|logs|borings|boring_logs)(?:/|$)",
    re.IGNORECASE,
)

# Non-document meta/harness filenames inside task workspaces
_META_FILENAMES = frozenset(
    {
        "task.md",
        "readme.md",
        "readme.txt",
        "sha256sums",
        "requirements.txt",
        "extract_world.py",
        ".keep",
    }
)

# Filename tokens indicating template files even outside templates/
_TEMPLATE_RE = re.compile(r"(?:^|[_\-\s])template(?:$|[_\-.\s])", re.IGNORECASE)

# Register sheet/file name heuristics
_REGISTER_NAME_RE = re.compile(r"register|constraint|requirement|compliance", re.IGNORECASE)
_INSTRUCTION_SHEET_RE = re.compile(r"instruction|readme|notes|legend|help|guide", re.IGNORECASE)

# Column role classification patterns
_SOURCE_COL_RE = re.compile(r"^(?:document|doc|source|source_doc|reference|ref|standard|spec|code|citation)$|document|source", re.IGNORECASE)
_CLAUSE_COL_RE = re.compile(r"clause|section|sec|table|article|paragraph|ref|citation", re.IGNORECASE)
_VALUE_COL_RE = re.compile(r"value|limit|requirement|criteria|threshold|rule|parameter|description|spec|target|constraint", re.IGNORECASE)
_ID_COL_RE = re.compile(r"^(?:req_id|id|family|item_id|code|key|tag|no|num|#)$|_id$", re.IGNORECASE)

# Packed multi-limit detection is shared from aegis.tools.office_audit._detect_packed_multi_limit
# (comparator-based & never matching bare preposition "in" as unit inches).

# Quantitative or explicit boolean/categorical constraint signal (for prose-only check)
_HAS_QUANT_OR_BOOL_RE = re.compile(
    r"\d"
    r"|\b(?:yes|no|true|false|prohibited|required|mandatory|permitted|forbidden|"
    r"not\s+allowed|not\s+permitted|excluded|superseded|none|pass|fail|"
    r"semi-?rigid|rigid|flexible|asd|lrfd|spread|improved_spread|deep|pile|"
    r"rc\s*[i1v]+|risk\s+category\s*[i1v]+|class\s*[a-f]|type\s*[a-z0-9]+|"
    r"must\s+not|shall\s+not|more\s+restrictive)\b",
    re.IGNORECASE,
)

# Words indicating a row intentionally documents exclusion of a superseded doc
_EXCLUSION_INTENT_RE = re.compile(
    r"\b(?:superseded|cancelled|canceled|withdrawn|excluded|do\s+not\s+use|not\s+used|"
    r"obsolete|replaced\s+by|ignored|archived|non-?governing|record-?only)\b",
    re.IGNORECASE,
)

# Leading structured document designator code (e.g., EOR-DC-RD-01, LAT-2026-003, UFC 3-301-01, EP 1110-1-8, Spec 01 33 00)
_DESIGNATOR_RE = re.compile(
    r"\b(?:UFC|UFS|UFGS|EM|EP|FHWA|ASCE|ACI|AISC|NFPA|NEC|IBC|IEEE|ASHRAE|ANSI|TIA|OSHA|CFR|SPEC)"
    r"[\s_-]*\d+(?:[\s._-]+(?:\d+[A-Z]?|[A-Z]\d+)){0,3}\b"
    r"|\b\d+\s*CFR\s*(?:Part\s*)?\d+\b"
    r"|\b[A-Z]{2}\d{6,10}[\s_-]*Mod[\s_-]*\d+\b"
    r"|\b[A-Z]{1,5}-\d{2,4}(?:-[A-Z0-9]{1,6}){0,3}\b"
    r"|\b[A-Z]{2,6}-[A-Z0-9]{1,6}(?:-[A-Z0-9]{1,6}){1,3}\b"
    r"|\b[A-Z]{2,5}-[A-Z]{2,4}\b",
    re.IGNORECASE,
)

# Trailing edition/year/change suffixes stripped to yield canonical base standard designator
# (e.g., "ufc 3 301 01 2023 c5" -> "ufc 3 301 01", "ep 1110 1 8 2021" -> "ep 1110 1 8")
_STD_TRAILING_EDITION_RE = re.compile(r"(?:\s+(?:19|20)\d{2}|\s+c\d+)+$", re.IGNORECASE)

# 6-digit CSI MasterFormat specification section number (e.g., 01 33 00, 26_05_33, 31-00-00)
_CSI_SECTION_RE = re.compile(r"(?<!\d)\d{2}[\s_-]\d{2}[\s_-]\d{2}(?!\d)")

# Standard engineering document abbreviation equivalents (100% generalizable across disciplines)
_ENGINEERING_ACRONYMS: list[tuple[str, str]] = [
    ("basis of design", "bod"),
    ("owners basis of design", "obd"),
    ("owner s basis of design", "obd"),
    ("geotechnical data report", "gdr"),
    ("geotechnical engineering report", "ger"),
    ("owner project requirements", "opr"),
    ("owners project requirements", "opr"),
]

# Revision / edition markers distinguishing superseded vs active siblings
_REV_MARKER_RE = re.compile(
    r"\b(?:rev[\s_-]*[0-9a-z]+|asce[\s_-]*7[\s_-]*\d{2}|addendum[\s_-]*\d+|"
    r"ufc[\s_-]*\d+[\s_-]*\d+[\s_-]*\d+[a-z]|(?:19|20)\d{2}|preliminary|"
    r"superseded|cancelled|canceled|obsolete|withdrawn)\b",
    re.IGNORECASE,
)

# Stopwords excluded from distinctive title-keyword matching
_TITLE_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "from", "rev", "rev0", "rev1", "rev2", "rev3",
        "reva", "revb", "revc", "pdf", "docx", "xlsx", "dxf", "ifc", "csv", "txt",
        "json", "xml", "png", "md", "doc", "xls", "plan", "plans", "report", "data",
        "file", "note", "notes", "excerpt", "extract", "general", "design", "study",
        "schedule", "manual", "standard", "criteria", "model", "roof", "site",
        "structural", "architectural", "mechanical", "electrical", "civil", "building",
        "project", "owners", "owner", "basis", "change", "vol", "part", "sheet",
    }
)


def _norm_text(s: str) -> str:
    """Normalize punctuation/whitespace, revision/mod spacing ('Rev 3'=='Rev3', 'Mod 5'=='Mod5'), and CFR refs."""
    out = re.sub(r"[\s_\-/()]+", " ", s.lower()).strip()
    out = re.sub(r"\b(rev|mod|amd)\s+([0-9a-z]+)\b", r"\1\2", out)
    out = re.sub(r"\b(\d+)\s*cfr\s*(?:part\s*)?(\d+)\b", r"\1 cfr \2", out)
    return out


def _extract_doc_match_tokens(rel_path: str) -> dict[str, Any]:
    """Extract generalizable document IDs, designator codes, and distinctive title tokens."""
    fname = posixpath.basename(rel_path)
    stem, ext = posixpath.splitext(fname)
    norm_fname = _norm_text(fname)
    norm_stem = _norm_text(stem)

    # Extract formal designator codes from filename stem (e.g., EOR-DC-RD-01, LAT-2026-003, E-001, UFC 3-301-01)
    codes: list[str] = []
    # Also check leading short code before first underscore (e.g., T-118_..., A-201_..., ADD-02_..., OPR)
    first_seg = stem.split("_")[0].strip()
    if re.match(r"^[A-Z]{1,6}(?:-[A-Z0-9]{1,8}){1,4}$", first_seg, re.IGNORECASE):
        codes.append(first_seg)
    elif re.match(r"^[A-Z]{3,6}$", first_seg) and first_seg.lower() not in _TITLE_STOPWORDS:
        codes.append(first_seg)
    elif re.match(r"^\d{2}$", first_seg):
        # CSI MasterFormat section like 26_05_33_raceways_and_boxes -> "26 05 33"
        csi_m = re.match(r"^(\d{2}[_\s-]\d{2}[_\s-]\d{2})", stem)
        if csi_m:
            codes.append(csi_m.group(1))

    for m in _DESIGNATOR_RE.finditer(stem.replace("_", " ")):
        tok = m.group(0).strip()
        if len(tok) >= 4 and tok not in codes:
            codes.append(tok)

    for m in _CSI_SECTION_RE.finditer(stem):
        tok = m.group(0).strip()
        if tok not in codes:
            codes.append(tok)

    # Normalize codes for matching (including base standard code stripped of trailing year/change)
    norm_codes: list[str] = []
    for c in codes:
        nc = _norm_text(c)
        if nc and nc not in norm_codes:
            norm_codes.append(nc)
        base_nc = _STD_TRAILING_EDITION_RE.sub("", nc).strip()
        if base_nc and len(base_nc) >= 5 and base_nc != nc and base_nc not in norm_codes:
            norm_codes.append(base_nc)

    # Distinctive title words (excluding generic stopwords & pure short digits)
    raw_words = re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", stem.replace("_", " "))
    title_words: list[str] = []
    for w in raw_words:
        wl = w.lower()
        if wl not in _TITLE_STOPWORDS and not re.match(r"^rev[a-z0-9]*$", wl):
            if wl not in title_words:
                title_words.append(wl)

    # Compute priority tier for sorting uncovered docs (criteria/addenda/BOD/AHJ highest)
    low_rel = rel_path.lower()
    if any(k in low_rel for k in ("criteria", "addend", "ahj", "transmittal", "bod", "obd", "opr", "spec", "rfi", "amendment")):
        priority = 1
    elif any(k in low_rel for k in ("report", "study", "memo", "schedule", "cost", "stock", "price", "catalog", "catalogue", "geotech", "wind", "snow", "lateral", "survey", "grading", "bid", "lab")):
        priority = 2
    elif ext.lower() in (".dxf", ".ifc", ".png"):
        priority = 3
    else:
        priority = 4

    # Extract revision/edition markers to prevent active Rev2/Rev3/ASCE7-22 from
    # colliding with archived Rev0/Rev1/ASCE7-16 siblings.
    rev_markers = sorted({_norm_text(m.group(0)) for m in _REV_MARKER_RE.finditer(stem.replace("_", " "))})

    # Add generalizable engineering acronym aliases when full phrase appears in filename
    acronyms: list[str] = []
    for full_phrase, acr in _ENGINEERING_ACRONYMS:
        if full_phrase in norm_stem and acr not in acronyms:
            acronyms.append(acr)

    return {
        "rel_path": rel_path,
        "filename": fname,
        "ext": ext.lower(),
        "norm_fname": norm_fname,
        "norm_stem": norm_stem,
        "norm_codes": norm_codes,
        "rev_markers": rev_markers,
        "acronyms": acronyms,
        "title_words": title_words,
        "priority": priority,
    }


def _classify_workspace_paths(rel_paths: list[str]) -> dict[str, list[dict[str, Any]]]:
    """Classify relative workspace paths into active governing, reference library, and superseded docs."""
    governing: list[dict[str, Any]] = []
    reference: list[dict[str, Any]] = []
    superseded: list[dict[str, Any]] = []

    for raw_rel in sorted(set(rel_paths)):
        rel = raw_rel.strip().lstrip("./").replace("\\", "/")
        if not rel or rel.endswith("/"):
            continue
        parts = [p for p in rel.split("/") if p]
        if not parts:
            continue
        if any(p.lower() in _SKIP_DIRS for p in parts[:-1]):
            continue
        fn = parts[-1]
        if fn.lower() in _META_FILENAMES or fn.startswith("."):
            continue
        ext = posixpath.splitext(fn)[1].lower()
        if ext not in _DOC_EXTENSIONS:
            continue
        if _TEMPLATE_RE.search(fn):
            continue

        info = _extract_doc_match_tokens(rel)
        if _SUPERSEDED_RE.search(rel):
            superseded.append(info)
        elif _REFERENCE_DIR_RE.search(rel):
            reference.append(info)
        else:
            governing.append(info)

    governing.sort(key=lambda d: (d["priority"], d["rel_path"]))
    reference.sort(key=lambda d: d["rel_path"])
    superseded.sort(key=lambda d: d["rel_path"])
    return {"governing": governing, "reference": reference, "superseded": superseded}


def _discover_workspace_documents(
    workdir: str | None = None,
    *,
    workspace_files: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Scan ``workdir`` (or a pre-listed ``workspace_files`` inventory from the task container)."""
    if workspace_files is not None:
        return _classify_workspace_paths(workspace_files)

    if not workdir:
        return {"governing": [], "reference": [], "superseded": []}

    root = Path(workdir)
    if not root.is_dir():
        return {"governing": [], "reference": [], "superseded": []}

    rel_paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in _SKIP_DIRS)
        for fn in sorted(filenames):
            full = Path(dirpath) / fn
            rel_paths.append(full.relative_to(root).as_posix())
    return _classify_workspace_paths(rel_paths)


def _row_matches_doc(
    doc_info: dict[str, Any],
    norm_doc_col: str,
    norm_full_row: str,
    *,
    strict_source_only: bool = False,
) -> bool:
    """Determine if a register row cites ``doc_info`` using deterministic token matching."""
    haystack = norm_doc_col if strict_source_only else norm_full_row
    if not haystack:
        return False

    # 1. Exact filename or full normalized stem match
    if doc_info["norm_fname"] in haystack or (
        len(doc_info["norm_stem"]) >= 8 and doc_info["norm_stem"] in haystack
    ):
        return True

    # 2. Formal designator code match with word boundaries (e.g., "eor dc rd 01", "t 118", "e 001", "ufc 3 301 01")
    for nc in doc_info["norm_codes"]:
        if len(nc) < 3:
            continue
        # Match either space-separated ("eor dc rd 01") or compact ("eordcrd01")
        pat = r"(?<![a-z0-9])" + re.escape(nc) + r"(?![a-z0-9])"
        if re.search(pat, haystack):
            return True
        # Also allow prefix match without project suffix if code has >= 2 hyphen parts (e.g., "av cr 2604" alone is too broad!
        # Only match the full code — avoid matching project-wide prefix alone when multiple files share it!)

    # 3. Distinctive title-word overlap (requires >= 2 distinctive words in the source column,
    #    or >= 3 across the full row if the filename has no unique designator code).
    twords = doc_info["title_words"]
    if len(twords) >= 2 and norm_doc_col:
        hits_src = sum(
            1
            for w in twords
            if re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", norm_doc_col)
        )
        req = 2 if len(twords) <= 4 else max(2, (len(twords) + 1) // 2)
        if hits_src >= req:
            return True

    # Special case: single-word distinctive stem (e.g. "OPR.md", "NORDECK") in source column
    if len(twords) == 1 and len(twords[0]) >= 5 and norm_doc_col:
        if re.search(r"(?<![a-z0-9])" + re.escape(twords[0]) + r"(?![a-z0-9])", norm_doc_col):
            return True

    # 4. Generalizable engineering acronym match (e.g. "bod rev 3" -> Basis_of_Design_..._Rev3)
    for acr in doc_info.get("acronyms", ()):
        if re.search(r"(?<![a-z0-9])" + re.escape(acr) + r"(?![a-z0-9])", haystack):
            # If the file has revision markers, verify no conflicting revision in haystack
            revs = [r for r in doc_info.get("rev_markers", ()) if r.startswith("rev")]
            if not revs or any(r in haystack for r in revs):
                return True

    return False


def _row_cites_superseded_doc(
    sup_doc: dict[str, Any],
    norm_src: str,
    matched_active_docs: list[dict[str, Any]],
) -> bool:
    """Return True only when ``norm_src`` genuinely cites ``sup_doc`` (not an active newer sibling)."""
    if not norm_src:
        return False
    # Exact filename match always counts
    if sup_doc["norm_fname"] in norm_src:
        return True

    # Identify superseded-specific revision/edition tokens (tokens on sup_doc NOT shared by matched active docs)
    active_revs = {r for ad in matched_active_docs for r in ad.get("rev_markers", ())}
    sup_only_revs = [r for r in sup_doc.get("rev_markers", ()) if r not in active_revs]

    # If the row already matched an active governing document, only flag as citing the
    # superseded sibling if it ALSO explicitly names a superseded-only marker (e.g. Rev0/Rev1/2005/ASCE7-16).
    if matched_active_docs:
        if not sup_only_revs:
            return False
        has_sup_marker = any(
            re.search(r"(?<![a-z0-9])" + re.escape(rm) + r"(?![a-z0-9])", norm_src)
            for rm in sup_only_revs
        )
        if not has_sup_marker:
            return False
        return _row_matches_doc(sup_doc, norm_src, norm_src, strict_source_only=True)

    # If no active doc matched, check direct match AND ensure if sup_doc has a revision marker
    # that no HIGHER/DIFFERENT rev marker is explicitly stated in norm_src
    if not _row_matches_doc(sup_doc, norm_src, norm_src, strict_source_only=True):
        return False
    src_revs = {_norm_text(m.group(0)) for m in _REV_MARKER_RE.finditer(norm_src)}
    if src_revs and sup_doc.get("rev_markers"):
        if not (src_revs & set(sup_doc["rev_markers"])):
            return False
    return True


def _load_register_rows(
    local_path: str,
    *,
    sheet_name: str | None = None,
) -> tuple[str, list[str], list[tuple[int, list[str]]]]:
    """Load register header and 1-indexed data rows from ``.xlsx`` or ``.csv``."""
    ext = Path(local_path).suffix.lower()
    if ext == ".csv":
        raw = Path(local_path).read_text(encoding="utf-8-sig", errors="replace")
        all_rows = list(csv.reader(io.StringIO(raw)))
        header_idx = 0
        for i, r in enumerate(all_rows):
            if sum(1 for c in r if c.strip()) >= 2:
                header_idx = i
                break
        headers = [c.strip() for c in all_rows[header_idx]] if all_rows else []
        data_rows: list[tuple[int, list[str]]] = []
        for rnum, r in enumerate(all_rows[header_idx + 1 :], start=header_idx + 2):
            if any(c.strip() for c in r):
                padded = [c.strip() for c in r] + [""] * max(0, len(headers) - len(r))
                data_rows.append((rnum, padded[: len(headers)]))
        return "csv", headers, data_rows

    # Streaming read_only=True OOXML read (O(1) RAM, handles chartsheets cleanly!)
    import openpyxl

    wb_v = openpyxl.load_workbook(local_path, data_only=True, read_only=True)
    try:
        ws_names = [
            n
            for n in wb_v.sheetnames
            if hasattr(wb_v[n], "iter_rows")
        ]
        if not ws_names:
            raise ValueError("workbook contains no worksheet tabs")
        if sheet_name:
            if sheet_name not in ws_names:
                raise ValueError(f"sheet '{sheet_name}' not found; available: {ws_names}")
            chosen = sheet_name
        else:
            candidates = [n for n in ws_names if not _INSTRUCTION_SHEET_RE.search(n)] or ws_names
            reg_matches = [n for n in candidates if _REGISTER_NAME_RE.search(n)]
            pool = reg_matches or candidates
            if len(pool) == 1:
                chosen = pool[0]
            else:
                # Pick sheet with the most non-empty rows (bounded streaming probe)
                def _probe_rows(name: str) -> int:
                    cnt = 0
                    for row in wb_v[name].iter_rows(values_only=True):
                        if any(c is not None and str(c).strip() != "" for c in row):
                            cnt += 1
                        if cnt >= 5000:
                            break
                    return cnt

                chosen = max(pool, key=_probe_rows)

        ws = wb_v[chosen]
        headers: list[str] = []
        data_rows: list[tuple[int, list[str]]] = []
        header_found = False
        max_col = 0
        raw_stream_rows: list[tuple[int, list[str]]] = []

        for rnum, row in enumerate(ws.iter_rows(values_only=True), start=1):
            vals = ["" if c is None else str(c).strip() for c in row]
            if not any(vals):
                continue
            # Trim trailing blank cells
            while vals and vals[-1] == "":
                vals.pop()
            if not header_found:
                if sum(1 for v in vals if v) >= 2:
                    headers = [v or f"col_{i + 1}" for i, v in enumerate(vals)]
                    max_col = len(headers)
                    header_found = True
                    continue
                continue
            if len(vals) > max_col:
                max_col = len(vals)
            raw_stream_rows.append((rnum, vals))
            if len(raw_stream_rows) >= 50_000:
                break

        if not header_found:
            return chosen, [], []
        if len(headers) < max_col:
            headers.extend(f"col_{i + 1}" for i in range(len(headers), max_col))
        for rnum, vals in raw_stream_rows:
            if len(vals) < max_col:
                vals = vals + [""] * (max_col - len(vals))
            data_rows.append((rnum, vals[:max_col]))
        return chosen, headers, data_rows
    finally:
        wb_v.close()


_MAX_REGISTER_ZIP_MEMBER_BYTES = 50 * 1024 * 1024


def _read_register_member_bounded(zf: zipfile.ZipFile, name: str) -> bytes:
    """Read a ZIP member strictly capped at ``_MAX_REGISTER_ZIP_MEMBER_BYTES``."""
    chunks: list[bytes] = []
    total = 0
    with zf.open(name, "r") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_REGISTER_ZIP_MEMBER_BYTES:
                raise ValueError(
                    f"register ZIP member '{name}' exceeded {_MAX_REGISTER_ZIP_MEMBER_BYTES:,} byte safety limit"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _resolve_register_source(
    register_path: str,
    scratch_dir: str,
) -> tuple[str, str, bool]:
    """Return ``(local_file_path, display_name, should_unlink)``.

    Supports direct ``.xlsx``/``.csv``, ``archive.zip:inner_path``, or passing a ``.zip``
    directly (auto-locating the register ``.xlsx``/``.csv`` inside the archive).
    """
    if "::" in register_path or (".zip:" in register_path.lower() and not os.path.exists(register_path)):
        sep = "::" if "::" in register_path else ":"
        idx = register_path.lower().find(".zip" + sep)
        if idx != -1:
            zip_part = register_path[: idx + 4]
            inner_part = register_path[idx + 4 + len(sep) :]
            with zipfile.ZipFile(zip_part, "r") as zf:
                raw = _read_register_member_bounded(zf, inner_part)
            ext = posixpath.splitext(inner_part)[1] or ".xlsx"
            fd, tmp = tempfile.mkstemp(prefix="aegis_reg_", suffix=ext, dir=scratch_dir)
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
            return tmp, f"{zip_part}:{inner_part}", True

    if register_path.lower().endswith(".zip"):
        with zipfile.ZipFile(register_path, "r") as zf:
            cands = [
                n
                for n in zf.namelist()
                if not n.endswith("/")
                and posixpath.splitext(n)[1].lower() in (".xlsx", ".csv")
                and _REGISTER_NAME_RE.search(posixpath.basename(n))
            ]
            inner: str | None = None
            if cands:
                inner = sorted(cands, key=lambda n: (0 if n.endswith(".xlsx") else 1, len(n)))[0]
            else:
                # Fallback: inspect multi-sheet .xlsx workbooks inside the zip for a Register/Constraints tab
                for n in sorted(zf.namelist()):
                    if n.endswith("/") or posixpath.splitext(n)[1].lower() not in (".xlsx", ".xlsm"):
                        continue
                    try:
                        raw_meta = _read_register_member_bounded(zf, n)
                        with zipfile.ZipFile(io.BytesIO(raw_meta), "r") as inner_zf:
                            _, sheet_meta = _stream_ooxml_workbook_meta(inner_zf)
                        if any(_REGISTER_NAME_RE.search(sn) for sn, _, st in sheet_meta if st == "worksheet"):
                            inner = n
                            break
                    except Exception:
                        continue
            if not inner:
                raise ValueError(f"no register .xlsx/.csv or register worksheet found inside '{register_path}'")
            raw = _read_register_member_bounded(zf, inner)
        ext = posixpath.splitext(inner)[1] or ".xlsx"
        fd, tmp = tempfile.mkstemp(prefix="aegis_reg_", suffix=ext, dir=scratch_dir)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        return tmp, f"{register_path}:{inner}", True

    return register_path, register_path, False


def audit_constraint_register_local(
    register_path: str,
    workdir: str | None = None,
    *,
    workspace_files: list[str] | None = None,
    exclude_rel_path: str | None = None,
    max_rows: int | None = None,
    sheet_name: str | None = None,
    scratch_dir: str = "/tmp",
    doc_files: dict[str, str] | None = None,
    clause_scan: bool = True,
    max_uncited: int = 15,
) -> dict[str, Any]:
    """Deterministically audit a constraint register against governing input documents in ``workdir``.

    Document-level coverage plus clause / table / IFC-Pset / schedule-level requirement
    coverage and citation verification (``clause_scan=True``). Document text comes from
    ``doc_files`` (workspace rel_path -> local path) or, in local mode, from ``workdir``.
    """
    os.makedirs(scratch_dir, exist_ok=True)
    local_file, display_name, should_unlink = _resolve_register_source(register_path, scratch_dir)
    try:
        chosen_sheet, headers, data_rows = _load_register_rows(local_file, sheet_name=sheet_name)
    finally:
        if should_unlink:
            with contextlib.suppress(OSError):
                os.unlink(local_file)

    # Classify semantic columns
    source_idxs = [i for i, h in enumerate(headers) if _SOURCE_COL_RE.search(h)]
    clause_idxs = [i for i, h in enumerate(headers) if _CLAUSE_COL_RE.search(h) and i not in source_idxs]
    value_idxs = [i for i, h in enumerate(headers) if _VALUE_COL_RE.search(h) and i not in source_idxs]
    if not source_idxs and headers:
        source_idxs = [0]
    if not value_idxs:
        value_idxs = [i for i in range(len(headers)) if i not in source_idxs and not _ID_COL_RE.search(headers[i])]

    # Never count the audited register file itself as an "uncovered governing input document"!
    excl_norm = exclude_rel_path.strip().lstrip("./").replace("\\", "/") if exclude_rel_path else None
    if excl_norm is None and workdir:
        with contextlib.suppress(Exception):
            rel_self = Path(register_path).resolve().relative_to(Path(workdir).resolve()).as_posix()
            excl_norm = rel_self
    filtered_ws_files = (
        [f for f in workspace_files if f.strip().lstrip("./").replace("\\", "/") != excl_norm]
        if (workspace_files is not None and excl_norm)
        else workspace_files
    )
    docs_by_bucket = _discover_workspace_documents(workdir, workspace_files=filtered_ws_files)
    if excl_norm:
        docs_by_bucket["governing"] = [
            d for d in docs_by_bucket["governing"] if d["rel_path"] != excl_norm
        ]
    governing_docs = docs_by_bucket["governing"]
    reference_docs = docs_by_bucket["reference"]
    superseded_docs = docs_by_bucket["superseded"]

    # Track per-document citations and per-row hygiene
    gov_counts: Counter[str] = Counter()
    ref_counts: Counter[str] = Counter()
    superseded_citations: list[dict[str, Any]] = []
    packed_rows: list[dict[str, Any]] = []
    prose_only_rows: list[dict[str, Any]] = []
    missing_source_rows: list[int] = []
    duplicate_rows: list[dict[str, Any]] = []
    seen_row_sigs: dict[tuple[str, str, str], int] = {}

    total_packed = 0
    total_prose_only = 0
    total_duplicates = 0
    total_superseded_cites = 0
    clause_rows: list[dict[str, Any]] = []

    # Filter out project-wide prefixes shared by >= 3 active governing documents (e.g., "av cr 2604"
    # shared by 6 distinct project files), while keeping unique codes AND 2-file companion study
    # codes (e.g., PDF + companion CSV table) intact, and never letting superseded archives strip
    # the active governing revision's code!
    active_code_freq: Counter[str] = Counter()
    for d in governing_docs:
        for nc in d["norm_codes"]:
            active_code_freq[nc] += 1
    for d in governing_docs + reference_docs + superseded_docs:
        d["norm_codes"] = [nc for nc in d["norm_codes"] if active_code_freq[nc] <= 2]

    for rnum, vals in data_rows:
        src_text = " ".join(vals[i] for i in source_idxs if i < len(vals) and vals[i]).strip()
        cls_text = " ".join(vals[i] for i in clause_idxs if i < len(vals) and vals[i]).strip()
        val_text = " ".join(vals[i] for i in value_idxs if i < len(vals) and vals[i]).strip()
        full_text = " ".join(v for v in vals if v).strip()

        src_set_idxs = set(source_idxs)
        non_src_text = " ".join(vals[i] for i in range(len(vals)) if i not in src_set_idxs and vals[i]).strip()
        if not src_text:
            missing_source_rows.append(rnum)
        clause_rows.append(
            {
                "row": rnum,
                "src": src_text,
                "clause": cls_text,
                "value": val_text,
                "non_src": non_src_text,
                "full": full_text,
            }
        )

        norm_src = _norm_text(src_text)
        norm_full = _norm_text(full_text)

        # Duplicate detection on normalized (source, clause, value)
        sig = (norm_src, _norm_text(cls_text), _norm_text(val_text))
        if sig in seen_row_sigs:
            total_duplicates += 1
            if len(duplicate_rows) < 25:
                duplicate_rows.append(
                    {
                        "row": rnum,
                        "duplicate_of_row": seen_row_sigs[sig],
                        "source": src_text[:80],
                        "clause": cls_text[:50],
                        "excerpt": val_text[:100],
                    }
                )
        else:
            seen_row_sigs[sig] = rnum

        # Packed multi-limit check across value/requirement cells
        for idx in value_idxs:
            if idx < len(vals):
                pnums = _detect_packed_multi_limit(vals[idx])
                if pnums:
                    total_packed += 1
                    if len(packed_rows) < 25:
                        packed_rows.append(
                            {
                                "row": rnum,
                                "column": headers[idx],
                                "distinct_limits": pnums[:10],
                                "excerpt": vals[idx][:160],
                            }
                        )
                    break

        # Prose-only check (zero numeric digits AND zero explicit boolean/code tokens in value/limit cols)
        if val_text and not _HAS_QUANT_OR_BOOL_RE.search(val_text):
            total_prose_only += 1
            if len(prose_only_rows) < 25:
                prose_only_rows.append(
                    {
                        "row": rnum,
                        "source": src_text[:80],
                        "clause": cls_text[:50],
                        "excerpt": val_text[:160],
                    }
                )

        # Match against governing docs
        matched_active: list[dict[str, Any]] = []
        for d in governing_docs:
            if _row_matches_doc(d, norm_src, norm_full):
                gov_counts[d["rel_path"]] += 1
                matched_active.append(d)

        # Match against background reference library docs
        for d in reference_docs:
            if _row_matches_doc(d, norm_src, norm_full):
                ref_counts[d["rel_path"]] += 1
                matched_active.append(d)

        # Check accidental citation of superseded/cancelled/archived docs (source column only,
        # ignoring rows that explicitly document supersession/exclusion AND avoiding false hits
        # when norm_src cites the active newer revision!)
        if norm_src and not _EXCLUSION_INTENT_RE.search(full_text):
            for d in superseded_docs:
                if _row_cites_superseded_doc(d, norm_src, matched_active):
                    total_superseded_cites += 1
                    if len(superseded_citations) < 25:
                        superseded_citations.append(
                            {
                                "row": rnum,
                                "cited_source": src_text[:100],
                                "matched_superseded_file": d["rel_path"],
                            }
                        )
                    break

    uncovered_gov = [
        {"path": d["rel_path"], "priority": d["priority"], "ext": d["ext"]}
        for d in governing_docs
        if gov_counts[d["rel_path"]] == 0
    ]
    covered_gov = {
        d["rel_path"]: gov_counts[d["rel_path"]]
        for d in governing_docs
        if gov_counts[d["rel_path"]] > 0
    }
    covered_ref = {
        d["rel_path"]: ref_counts[d["rel_path"]]
        for d in reference_docs
        if ref_counts[d["rel_path"]] > 0
    }
    uncovered_ref = [d["rel_path"] for d in reference_docs if ref_counts[d["rel_path"]] == 0]

    data_row_count = len(data_rows)
    exceeds_max_rows = (max_rows is not None) and (data_row_count > max_rows)

    issues: list[str] = []
    if data_row_count == 0:
        issues.append("Register contains 0 data rows!")
    if exceeds_max_rows:
        issues.append(
            f"Register has {data_row_count} data rows, exceeding max_rows={max_rows} — "
            "triage/prune low-priority rows to stay within the hard row cap!"
        )
    if total_superseded_cites > 0:
        issues.append(
            f"{total_superseded_cites} row(s) cite superseded/cancelled/archived documents without noting exclusion."
        )
    if uncovered_gov:
        top_uncovered = [u["path"] for u in uncovered_gov[:8]]
        issues.append(
            f"{len(uncovered_gov)}/{len(governing_docs)} active governing input document(s) have 0 cited rows "
            f"in the register (top: {top_uncovered})."
        )
    if total_packed > 0:
        issues.append(
            f"{total_packed} packed multi-limit row(s) found — split into one atomic numeric constraint per row!"
        )
    if total_prose_only > 0:
        issues.append(
            f"{total_prose_only} prose-only row(s) contain zero numeric values or explicit boolean/code tokens — "
            "cite exact printed code coefficients / numeric thresholds verbatim."
        )
    if missing_source_rows:
        issues.append(f"{len(missing_source_rows)} data row(s) have an empty source/document column.")
    if total_duplicates > 0:
        issues.append(f"{total_duplicates} duplicate register row(s) detected.")

    # Clause / table / IFC-Pset / schedule-level coverage + citation verification
    clause_cov: dict[str, Any] | None = None
    if clause_scan:
        files_map: dict[str, str] = dict(doc_files or {})
        if not files_map and workdir:
            for d in governing_docs + reference_docs:
                files_map[d["rel_path"]] = os.path.join(workdir, d["rel_path"])
        if files_map:
            clause_cov = clause_level_audit(
                governing_docs=governing_docs,
                reference_docs=reference_docs,
                doc_files=files_map,
                register_rows=clause_rows,
                row_matches_doc=_row_matches_doc,
                norm_text=_norm_text,
                max_uncited=max_uncited,
            )
            if clause_cov["uncovered_ifc_pset_count"]:
                top_ifc = [
                    f"{posixpath.basename(c['source'])} {c['section']}: {', '.join(c['values'][:3])}".strip()
                    for c in clause_cov["uncovered_ifc_psets"][:6]
                ]
                issues.append(
                    f"{clause_cov['uncovered_ifc_pset_count']} high-signal IFC Pset_* dimensional/rating "
                    f"property value(s) have no register row carrying their value, e.g. {top_ifc}. "
                    "Verify whether each governs the design and cite the IFC file + Pset_* directly."
                )
            if clause_cov["high_precision_mismatch_count"]:
                issues.append(
                    f"{clause_cov['high_precision_mismatch_count']} high-precision citation mismatch(es) found "
                    f"({clause_cov['citation_section_not_found_count']} section/table not found; "
                    f"{clause_cov['citation_secondary_cross_ref_count']} secondary_cross_ref to another workspace doc; "
                    f"{clause_cov['citation_value_other_doc_count']} governing value(s) attributed to a different doc) "
                    "— verify primary source attribution and citations."
                )

    high_priority_uncovered = [u for u in uncovered_gov if u["priority"] <= 2]
    clause_gap = bool(
        clause_cov
        and (
            clause_cov.get("uncovered_ifc_pset_count", 0) > 0
            or clause_cov.get("high_precision_mismatch_count", 0) > 0
        )
    )
    status = (
        "fail"
        if (data_row_count == 0 or exceeds_max_rows or total_superseded_cites > 0)
        else (
            "warn"
            if (
                high_priority_uncovered
                or total_packed > 0
                or total_prose_only > 0
                or missing_source_rows
                or total_duplicates > 0
                or clause_gap
            )
            else "pass"
        )
    )

    cov_pct = round(100.0 * len(covered_gov) / len(governing_docs), 1) if governing_docs else 100.0
    return {
        "register": display_name,
        "sheet": chosen_sheet,
        "status": status,
        "issues": issues,
        "schema": {
            "headers": headers,
            "source_columns": [headers[i] for i in source_idxs if i < len(headers)],
            "clause_columns": [headers[i] for i in clause_idxs if i < len(headers)],
            "value_columns": [headers[i] for i in value_idxs if i < len(headers)],
        },
        "row_summary": {
            "data_row_count": data_row_count,
            "max_rows": max_rows,
            "exceeds_max_rows": exceeds_max_rows,
            "missing_source_row_count": len(missing_source_rows),
            "missing_source_rows": missing_source_rows[:25],
            "duplicate_row_count": total_duplicates,
            "duplicate_rows": duplicate_rows,
            "packed_multi_limit_row_count": total_packed,
            "packed_multi_limit_rows": packed_rows,
            "prose_only_row_count": total_prose_only,
            "prose_only_rows": prose_only_rows,
        },
        "document_coverage": {
            "governing_docs_total": len(governing_docs),
            "governing_docs_covered": len(covered_gov),
            "governing_docs_coverage_pct": cov_pct,
            "high_priority_uncovered_count": len(high_priority_uncovered),
            "uncovered_governing_docs": uncovered_gov,
            "covered_governing_docs": covered_gov,
            "reference_docs_total": len(reference_docs),
            "reference_docs_covered": len(covered_ref),
            "covered_reference_docs": covered_ref,
            "uncovered_reference_docs_sample": uncovered_ref[:20],
            "superseded_docs_detected": [d["rel_path"] for d in superseded_docs],
            "superseded_citation_count": total_superseded_cites,
            "superseded_citations": superseded_citations,
        },
        "clause_coverage": clause_cov,
    }


TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "audit_constraint_register",
        "description": (
            "Deterministically audit an engineering constraint/requirement/compliance register "
            "(.xlsx, .csv, or inside a submission .zip) against all non-superseded governing "
            "input documents in workdir: document-level coverage, high-precision IFC Pset_* "
            "dimensional/rating coverage (uncovered_ifc_psets), citation verification "
            "(citation_mismatches: section_not_found, secondary_cross_ref to another workspace doc, "
            "value_cited_to_other_doc, value_unverified), selective advisory_uncited_candidates "
            "checklist (non-blocking), superseded/cancelled citations, max_rows cap, packed "
            "multi-limit rows, prose-only rows, and duplicates."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to register (.xlsx/.csv) or submission .zip containing the register.",
                },
                "max_rows": {
                    "type": "integer",
                    "description": "Optional hard maximum data-row cap specified by the task.",
                },
                "sheet_name": {
                    "type": "string",
                    "description": "Optional explicit worksheet name for .xlsx registers.",
                },
                "clause_scan": {
                    "type": "boolean",
                    "description": "Run clause/table/IFC-Pset/schedule-level coverage + citation checks (default true).",
                    "default": True,
                },
                "max_uncited": {
                    "type": "integer",
                    "description": "Max advisory_uncited_candidates returned, highest signal first (default 15).",
                    "default": 15,
                },
            },
            "required": ["path"],
        },
    },
}


_MAX_DOC_FETCH_BYTES = 40 * 1024 * 1024
_MAX_GOV_FETCH_TOTAL = 150 * 1024 * 1024
_MAX_REF_FETCH_TOTAL = 60 * 1024 * 1024
_MAX_FETCH_COUNT = 90


async def _list_task_container_files(ctx: ToolContext) -> list[tuple[str, int]]:
    """Fetch ``(relative path, size)`` for workspace files from the task container over WebSocket.

    In AEGIS-PLE's two-container architecture, ``ctx.workdir`` lives inside the task
    container (not the serve container), so we list filenames via ``ctx.session.exec``
    without transferring input file bytes. Size is ``-1`` when ``find -printf`` is unavailable.
    """
    prune = (
        r"\( -name .git -o -name __pycache__ -o -name node_modules -o -name .venv -o -name output "
        r"-o -name deliverables \) -prune"
    )
    cmd = (
        f"cd {shlex.quote(ctx.workdir)} && "
        f"(find . -maxdepth 6 {prune} -o -type f -printf '%s\\t%P\\n' 2>/dev/null "
        f"|| find . -maxdepth 6 {prune} -o -type f -print 2>/dev/null | sed 's|^\\./||') | LC_ALL=C sort -k2"
    )
    time_left = ctx.session.time_left() if hasattr(ctx.session, "time_left") else None
    timeout_sec = 20 if time_left is None else min(20, max(5, int(time_left)))
    res = await ctx.session.exec(cmd, timeout_sec=timeout_sec)
    if isinstance(res, dict):
        stdout = str(res.get("output") or res.get("stdout") or "")
    else:
        stdout = str(getattr(res, "output", None) or getattr(res, "stdout", "") or "")
    out: list[tuple[str, int]] = []
    for line in stdout.splitlines():
        line = line.rstrip("\n")
        if not line.strip():
            continue
        if "\t" in line:
            size_s, rel = line.split("\t", 1)
            try:
                out.append((rel.strip(), int(size_s)))
                continue
            except ValueError:
                pass
        out.append((line.strip(), -1))
    return out


def _select_docs_to_fetch(files: list[tuple[str, int]]) -> list[str]:
    """Governing docs first (candidate extraction), then reference docs (citation checks), bounded."""
    sizes = dict(files)
    buckets = _classify_workspace_paths([p for p, _ in files])
    chosen: list[str] = []
    for bucket, cap in ((buckets["governing"], _MAX_GOV_FETCH_TOTAL), (buckets["reference"], _MAX_REF_FETCH_TOTAL)):
        total = 0
        for d in bucket:
            rel = d["rel_path"]
            if d["ext"] not in SCANNABLE_EXTS:
                continue
            sz = sizes.get(rel, -1)
            if sz > _MAX_DOC_FETCH_BYTES or (sz > 0 and total + sz > cap):
                continue
            total += max(sz, 0)
            chosen.append(rel)
            if len(chosen) >= _MAX_FETCH_COUNT:
                return chosen
    return chosen


async def handle_audit_constraint_register(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Async AEGIS-PLE ToolContext handler executing in the isolated killable worker."""
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)
    max_rows = int(args["max_rows"]) if args.get("max_rows") is not None else None
    sheet_name = str(args["sheet_name"]) if args.get("sheet_name") else None
    clause_scan = args.get("clause_scan", True)
    if not isinstance(clause_scan, bool):
        return ToolResult(text="error: 'clause_scan' must be a boolean (true/false)", is_error=True)
    max_uncited = max(5, min(60, int(args.get("max_uncited", 15))))

    listed = await _list_task_container_files(ctx)
    workspace_files = [p for p, _ in listed]
    async with contextlib.AsyncExitStack() as stack:
        local_path, resolved, _ = await stack.enter_async_context(staged_task_file(ctx, path))
        excl_rel: str | None = None
        if ctx.workdir and resolved.startswith(posixpath.normpath(ctx.workdir).rstrip("/") + "/"):
            excl_rel = posixpath.relpath(resolved, posixpath.normpath(ctx.workdir))
        doc_files: dict[str, str] = {}
        if clause_scan:
            for rel in _select_docs_to_fetch(listed):
                if rel == excl_rel:
                    continue
                try:
                    lp, _, _ = await stack.enter_async_context(
                        staged_task_file(ctx, posixpath.join(ctx.workdir, rel), suffix=posixpath.splitext(rel)[1])
                    )
                    doc_files[rel] = lp
                except Exception as exc:
                    if type(exc).__name__ == "Cancelled" or isinstance(exc, asyncio.CancelledError):
                        raise
                    continue
        try:
            payload = await run_in_worker(
                "aegis.tools.register_audit:audit_constraint_register_local",
                local_path,
                None,
                workspace_files=workspace_files,
                exclude_rel_path=excl_rel,
                max_rows=max_rows,
                sheet_name=sheet_name,
                scratch_dir=ctx.scratch_dir,
                doc_files=doc_files,
                clause_scan=clause_scan,
                max_uncited=max_uncited,
                timeout_sec=60.0,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"register": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )
    payload["register"] = resolved
    cc = payload.get("clause_coverage") or {}
    return json_result(
        payload,
        metadata={
            "path": resolved,
            "status": payload["status"],
            "uncovered_governing_docs": len(payload["document_coverage"]["uncovered_governing_docs"]),
            "uncovered_ifc_psets": cc.get("uncovered_ifc_pset_count", 0),
            "advisory_uncited_candidates": len(cc.get("advisory_uncited_candidates") or ()),
            "citation_mismatches": cc.get("citation_mismatch_count", 0),
            "secondary_cross_refs": cc.get("citation_secondary_cross_ref_count", 0),
        },
    )


TOOL_SCHEMAS: list[dict[str, Any]] = [TOOL_SCHEMA]

TOOL_HANDLERS = {
    "audit_constraint_register": handle_audit_constraint_register,
}
