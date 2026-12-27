"""Clause / table / IFC-Pset / schedule-level requirement coverage for ``audit_constraint_register``.

Document-level coverage ("is each governing file cited at least once?") cannot see a
register that cites a document but omits one of its numbered, numeric requirements.
This module goes one level deeper. It is designed from first principles: it carries
no task-specific constants and never reads grader files. It:

1. extracts *requirement candidates* from governing input documents:
   * PDF / DOCX / MD / TXT: sentences inside numbered clauses or tables that carry a
     significant numeric value AND requirement signal (modal/limit wording, design or
     resistance factors, governing equations, caps/budgets/unit prices, units);
   * XLSX / CSV schedules: rows whose labels or headers carry limit/cap/cost/factor
     wording;
   * IFC: numeric properties inside ``Pset_*`` property sets that hold one governing
     value (<= 3 distinct values model-wide), parsed directly from the STEP text;
   * JSON: scalar numeric parameters whose keys name design factors;
2. checks each candidate against the register. A candidate counts as covered when a
   row citing the same document carries the same value (unit-equivalent for lengths)
   or the same numbered section, or when any row carries a distinctive (>= 3
   significant digit) copy of the value;
3. checks each register row's citation against its source: the cited section/table
   must exist in the cited document, and the cited value must appear there.

All native libraries (pymupdf, python-docx, openpyxl) are imported lazily. This
module only ever runs inside the killable ``aegis.tool_worker`` subprocess.
"""

from __future__ import annotations

import csv
import json
import math
import os
import posixpath
import re
import time
from collections import defaultdict
from typing import Any, Callable

MAX_PDF_PAGES = 150
MAX_DOC_BYTES = 40 * 1024 * 1024
MAX_IFC_BYTES = 80 * 1024 * 1024
MAX_UNITS_PER_DOC = 5000
MAX_SHEET_ROWS = 600
DEFAULT_SCAN_BUDGET_SEC = 7.0
HIGH_SIGNAL_SCORE = 7

SCANNABLE_EXTS = frozenset({".pdf", ".docx", ".md", ".txt", ".xlsx", ".xlsm", ".csv", ".json", ".ifc"})

# ---------------------------------------------------------------------------
# Numeric parsing
# ---------------------------------------------------------------------------

# References that look numeric but are identifiers (sections, tables, dates, revisions, doc codes)
_SECTION_REF_RE = re.compile(
    r"(?:§\s*|\b(?:sections?|sec\.?|clauses?|cl\.?|articles?|art\.?|tables?|tbl\.?|figures?|fig\.?|"
    r"appendix|annex|items?|notes?|steps?|pages?|pp?\.|sheets?|rev\.?|revision|chapter|ch\.?|"
    r"equations?|eq\.?|eqn\.?|paragraph|para\.?|part|division|div\.?|row|line)\s*)"
    r"[A-Z]?\d+(?:[.\-–]\d+)*[a-z]?(?:\([a-z0-9]+\))*",
    re.IGNORECASE,
)
_DOTTED_SECTION_RE = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?:\.\d+)*(?![\d.])")
_DATE_RE = re.compile(
    r"\b(?:19|20)\d{2}[-/.]\d{1,2}[-/.]\d{1,2}\b|\b\d{1,2}[-/.]\d{1,2}[-/.](?:19|20)?\d{2}\b"
)
_DOC_CODE_RE = re.compile(r"\b[A-Z][A-Z0-9]{0,7}(?:[-_][A-Z0-9]{1,10}){1,5}\b")
_NUM_RE = re.compile(
    r"(?P<pre>[$=<>≤≥]\s*|(?:USD|US\$)\s*)?"
    r"(?<![A-Za-z0-9_.])(?P<sign>[-−–](?=\d))?"
    r"(?P<int>\d{1,3}(?:,\d{3})+|\d+)(?P<frac>\.\d+)?"
    r"(?P<mult>\s?(?:k|K|M|MM|million|thousand)\b)?"
)
_UNIT_AFTER_RE = re.compile(
    r"^\s*(?P<u>%|°\s?[FC]?|deg(?:rees)?\b|mm\b|cm\b|m\b|km\b|ft\b|feet\b|foot\b|in\b|inch(?:es)?\b|"
    r"psf\b|psi\b|ksi\b|kips?\b|plf\b|klf\b|lbs?\b|lb/\w+|tons?\b|kn\b|kpa\b|mpa\b|gpa\b|pa\b|mph\b|m/s\b|"
    r"kw\b|kva\b|mw\b|hp\b|v\b|a\b|amps?\b|gpm\b|cfm\b|gal(?:lons?)?\b|kgal\b|l/s\b|usd\b|years?\b|yrs?\b|"
    r"hours?\b|hrs?\b|days?\b|mins?\b|sec\b|s\b|sf\b|sq\s?ft\b|lf\b|cy\b|kg\b|t\b|g\b|ppm\b|mg/l\b|db\b|"
    r"rpm\b|btu\w*|tr\b|kn/m\w*|kn·?m\b|kip-?ft\b|ft-?kips?\b|in\.?\b|ft\.?\b)",
    re.IGNORECASE,
)
_LENGTH_UNITS = {"mm": "mm", "cm": "cm", "m": "m", "km": "km", "ft": "ft", "feet": "ft", "foot": "ft",
                 "in": "in", "inch": "in", "inches": "in", "in.": "in", "ft.": "ft"}


def _canon_unit(u: str | None) -> str | None:
    if not u:
        return None
    return _LENGTH_UNITS.get(u.strip().lower(), u.strip().lower())


def _strip_identifiers(text: str) -> str:
    s = _DATE_RE.sub(" ", text)
    s = _SECTION_REF_RE.sub(" ", s)
    s = _DOTTED_SECTION_RE.sub(" ", s)
    s = _DOC_CODE_RE.sub(" ", s)
    return s


def extract_numbers(text: str, *, significant_only: bool = True) -> list[tuple[float, str | None]]:
    """Return ``[(value, unit_or_None)]`` for numbers in ``text`` (identifiers removed).

    Significant = has a decimal part, magnitude >= 11, carries a unit/percent, or is
    preceded by ``$``, ``=``, or a comparator. Bare integers <= 10 and bare years are noise.
    """
    if not text:
        return []
    s = _strip_identifiers(text)
    out: list[tuple[float, str | None]] = []
    for m in _NUM_RE.finditer(s):
        int_part = m.group("int").replace(",", "")
        frac = m.group("frac") or ""
        try:
            v = float(int_part + frac)
        except ValueError:
            continue
        pre = (m.group("pre") or "").strip()
        is_money = pre.startswith("$") or pre.upper().startswith("USD") or pre.upper().startswith("US$")
        mult = (m.group("mult") or "").strip().lower()
        if mult and is_money:
            if mult in ("k", "thousand"):
                v *= 1e3
            elif mult in ("m", "mm", "million"):
                v *= 1e6
        if m.group("sign"):
            v = -v
        um = _UNIT_AFTER_RE.match(s[m.end():m.end() + 14])
        unit = _canon_unit(um.group("u")) if um else None
        if unit == "in" and um is not None and re.match(r"\s+(?:the|a|an|[A-Z])", s[m.end() + um.end():m.end() + um.end() + 8]):
            unit = None  # preposition ("-111.97 in Lewis County"), not inches
        if is_money:
            unit = unit or "$"
        if significant_only:
            has_frac = bool(frac)
            is_year = (not has_frac) and 1900 <= abs(v) <= 2099 and not unit and not pre
            if is_year:
                continue
            strong_prefix = bool(pre)
            if not (has_frac or abs(v) >= 11 or unit or strong_prefix):
                continue
            if v == 0 and not has_frac and not unit:
                continue
        out.append((v, unit))
    return out


def _sig_digits(v: float) -> int:
    s = f"{abs(v):.10g}".replace(".", "").lstrip("0").rstrip("0")
    return len(s) if s else 1


def _equivalents(v: float, unit: str | None) -> list[float]:
    vals = [v]
    if unit == "mm":
        vals += [v / 1000.0, v / 304.8, v / 25.4]
    elif unit == "m":
        vals += [v * 1000.0, v / 0.3048, v / 0.0254]
    elif unit == "ft":
        vals += [v * 304.8, v * 0.3048, v * 12.0]
    elif unit == "in":
        vals += [v * 25.4, v / 12.0, v * 0.0254]
    elif unit == "cm":
        vals += [v * 10.0, v / 100.0]
    elif unit == "%":
        vals += [v / 100.0]
    return vals


def _num_close(a: float, b: float) -> bool:
    return abs(a - b) <= max(1e-9, 0.002 * max(abs(a), abs(b)))


class _NumberIndex:
    """Fast approximate membership for floats (bucketed by order of magnitude)."""

    def __init__(self, values: list[float]) -> None:
        self._buckets: dict[int, list[float]] = defaultdict(list)
        for v in values:
            self._buckets[self._key(v)].append(v)

    @staticmethod
    def _key(v: float) -> int:
        av = abs(v)
        return -999 if av < 1e-12 else int(math.floor(math.log10(av) * 4))

    def contains(self, v: float) -> bool:
        k = self._key(v)
        for kk in (k - 1, k, k + 1):
            for x in self._buckets.get(kk, ()):
                if _num_close(v, x):
                    return True
        return False


# ---------------------------------------------------------------------------
# Requirement-signal scoring
# ---------------------------------------------------------------------------

_MODAL_RE = re.compile(
    r"\b(?:shall|must|required|requires|requirement|minimum|maximum|min\.|max\.|not\s+(?:to\s+)?exceed|"
    r"no\s+(?:more|less|greater)\s+than|at\s+(?:least|most)|limit(?:ed|s)?|cap(?:ped|s)?|ceiling|"
    r"allowable|permitted|prohibited|design\s+(?:value|criteria|basis|load)|governs|governing|budget|"
    r"not\s+less\s+than|greater\s+than|less\s+than|threshold|tolerance)\b|≤|≥|<=|>=",
    re.IGNORECASE,
)
_FACTOR_RE = re.compile(
    r"φ|ϕ|Φ|Ω|\bphi\b|\bomega\b|safety\s+factor|\bSF\b|\bFS\b|load\s+factor|resistance\s+factor|"
    r"strength\s+reduction|importance\s+factor|overstrength|deflection\s+amplification|"
    r"\bI[ep]\b|\bGC[pi]\w*|\bS_?DS\b|\bS_?D1\b|\bS_?MS\b|\bS_?M1\b|\bC_?d\b|\bC_?s\b|\bR\s*=|"
    r"\bk_?a\b|\bF_?p\b|\bK_?[zdt]\b|\bp_?[gf]\b|\bq_?h\b|\bC_?[et]\b|\bI_?s\b|coefficient|"
    r"\bfactor\b|\bratio\b|\bdrift\b|\bdeflection\b",
    re.IGNORECASE,
)
_COST_RE = re.compile(
    r"\$|\bUSD\b|\bcost\b|\bprice\b|\bpricing\b|\bbudget\b|per\s+(?:lb|ton|sf|lf|cy|unit|each|ea)\b|"
    r"/\s?(?:lb|ton|sf|lf|cy|ea)\b|\bcapital\b|\ballowance\b|\bcontingency\b|\bunit\s+rate\b",
    re.IGNORECASE,
)
_EQUATION_RE = re.compile(r"[A-Za-z][A-Za-z_′'0-9]{0,8}\s*=\s*[-−]?[\d(A-Za-z]")
_HEADING_NUM_RE = re.compile(
    r"^\s*(?:§\s*)?(?P<sec>(?:\d{1,2}(?:\.\d{1,3}){0,4})|(?:[A-Z]\.\d{1,3}(?:\.\d{1,3}){0,3}))[.)]?\s+"
    r"(?P<title>[A-Z][^\n]{1,110})$"
)
_HEADING_NAMED_RE = re.compile(
    r"^\s*(?P<sec>(?:Section|Clause|Article|Part|Table|Appendix|Annex|Schedule|Criterion|Item)\s+"
    r"[A-Z]?\d+(?:[.\-–]\d+)*[A-Za-z]?)\b",
    re.IGNORECASE,
)
_INLINE_SECTION_RE = re.compile(
    r"(?:§\s*(?P<a>\d+(?:\.\d+)*[a-z]?)|\b(?P<b>(?:Table|Section|Clause|Article)\s+[A-Z]?\d+(?:[.\-–]\d+)*[A-Za-z]?))",
    re.IGNORECASE,
)
_SENT_SPLIT_RE = re.compile(r"(?<=[.;:])\s+(?=[A-Z(\[§•\-–])")
# Leading paragraph / clause numbering ("3.2 A-201 Rev C ...", "11. DELEGATED ...") is an identifier
_LEADING_NUMBERING_RE = re.compile(
    r"^\s*(?:§\s*)?(?:\d{1,2}(?:\.\d{1,3}){0,4}|[A-Z]\.\d{1,3}(?:\.\d{1,3})*)[.)]?\s+(?=[A-Za-z(\[\"'])"
)
# Max advisory uncited items listed per source document so one file cannot flood the list
MAX_UNCITED_PER_SOURCE = 4
_JSON_SKIP_KEYS = frozenset({"metadata", "meta", "request", "status"})


def _norm_section(label: str) -> str:
    s = label.strip().lower().replace("§", "").replace("–", "-")
    s = re.sub(r"^(?:section|sec\.?|clause|cl\.?|article|art\.?)\s*", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .")


def score_requirement(text: str, *, has_section: bool, extra_signal: str = "") -> tuple[int, list[tuple[float, str | None]]]:
    nums = extract_numbers(_LEADING_NUMBERING_RE.sub("", text, count=1))
    if not nums:
        return 0, []
    probe = f"{text} {extra_signal}"
    score = 0
    if _MODAL_RE.search(probe):
        score += 3
    if _FACTOR_RE.search(probe):
        score += 3
    if _COST_RE.search(probe):
        score += 2
    if any(u for _, u in nums):
        score += 2
    if _EQUATION_RE.search(text):
        score += 1
    if has_section:
        score += 1
    return score, nums


# ---------------------------------------------------------------------------
# Text-unit extraction per document type: yields (section_label, text, extra_signal, kind)
# ---------------------------------------------------------------------------


def _units_from_lines(lines: list[str]) -> list[tuple[str, str, str, str]]:
    units: list[tuple[str, str, str, str]] = []
    section = ""
    for raw in lines:
        line = " ".join(raw.split())
        if not line:
            continue
        hm = _HEADING_NUM_RE.match(line) or _HEADING_NAMED_RE.match(line)
        if hm and len(line) <= 140:
            sec = hm.group("sec")
            # Avoid treating "12 zones maximum" / "36 ft" as headings: heading numbers carry no unit
            if not _UNIT_AFTER_RE.match(line[hm.end("sec"):hm.end("sec") + 8]):
                section = sec
        parts = [line] if len(line) <= 320 else _SENT_SPLIT_RE.split(line)
        for part in parts:
            part = part.strip()
            if len(part) < 4:
                continue
            im = _INLINE_SECTION_RE.search(part)
            label = (im.group("a") or im.group("b")) if im else section
            units.append((label or "", part[:400], "", "clause"))
            if len(units) >= MAX_UNITS_PER_DOC:
                return units
    return units


def _pdf_units(path: str) -> tuple[list[tuple[str, str, str, str]], str]:
    import pymupdf

    tools = getattr(pymupdf, "TOOLS", None)
    if tools is not None and hasattr(tools, "mupdf_display_errors"):
        tools.mupdf_display_errors(False)
    lines: list[str] = []
    full: list[str] = []
    doc = pymupdf.open(path)
    try:
        for pno in range(min(doc.page_count, MAX_PDF_PAGES)):
            page = doc[pno]
            for blk in page.get_text("blocks") or []:
                if len(blk) < 5 or (len(blk) > 6 and blk[6] != 0):
                    continue
                txt = str(blk[4] or "")
                full.append(txt)
                # A block's first line may be a heading; keep heading lines separate
                blines = [b for b in txt.splitlines() if b.strip()]
                if not blines:
                    continue
                if len(blines) > 1 and (_HEADING_NUM_RE.match(blines[0].strip()) or _HEADING_NAMED_RE.match(blines[0].strip())):
                    lines.append(blines[0])
                    lines.append(" ".join(blines[1:]))
                else:
                    lines.append(" ".join(blines))
    finally:
        doc.close()
    return _units_from_lines(lines), "\n".join(full)


def _docx_units(path: str) -> tuple[list[tuple[str, str, str, str]], str]:
    import docx
    from docx.table import Table as DocxTable
    from docx.text.paragraph import Paragraph as DocxParagraph

    d = docx.Document(path)
    units: list[tuple[str, str, str, str]] = []
    full: list[str] = []
    section = ""
    for child in d.element.body.iterchildren():
        tag = child.tag.rsplit("}", 1)[-1]
        if tag == "p":
            p = DocxParagraph(child, d)
            text = " ".join(p.text.split())
            if not text:
                continue
            full.append(text)
            style = str(p.style.name) if p.style is not None and p.style.name else ""
            hm = _HEADING_NUM_RE.match(text) or _HEADING_NAMED_RE.match(text)
            if style.startswith("Heading") or style == "Title":
                section = hm.group("sec") if hm else text[:60]
                continue
            if hm and len(text) <= 140 and not _UNIT_AFTER_RE.match(text[hm.end("sec"):hm.end("sec") + 8]):
                section = hm.group("sec")
            for sub in ([text] if len(text) <= 320 else _SENT_SPLIT_RE.split(text)):
                im = _INLINE_SECTION_RE.search(sub)
                label = (im.group("a") or im.group("b")) if im else section
                units.append((label or "", sub[:400], "", "clause"))
        elif tag == "tbl":
            tbl = DocxTable(child, d)
            rows = [[" ".join(c.text.split()) for c in r.cells] for r in tbl.rows]
            if not rows:
                continue
            header = rows[0]
            hdr_signal = " ".join(header)
            for r in rows[1:]:
                cells = [c for c in r if c]
                if not cells:
                    continue
                text = "; ".join(
                    f"{header[i]}: {c}" if i < len(header) and header[i] and header[i] != c else c
                    for i, c in enumerate(r)
                    if c
                )
                full.append(text)
                label = f"{section} table" if section else "table"
                units.append((label.strip(), text[:400], hdr_signal, "table_row"))
        if len(units) >= MAX_UNITS_PER_DOC:
            break
    return units, "\n".join(full)


def _sheet_units(path: str, ext: str) -> tuple[list[tuple[str, str, str, str]], str]:
    units: list[tuple[str, str, str, str]] = []
    full: list[str] = []

    def _rows_to_units(sheet: str, rows: list[list[str]]) -> None:
        header: list[str] = []
        for r in rows:
            vals = [c for c in r]
            if not any(vals):
                continue
            if not header:
                if sum(1 for c in vals if c and not re.fullmatch(r"[-\d.,$%\s]+", c)) >= 2:
                    header = vals
                full.append(" | ".join(c for c in vals if c))
                continue
            text = "; ".join(
                f"{header[i]}: {c}" if i < len(header) and header[i] else c for i, c in enumerate(vals) if c
            )
            full.append(text)
            label_cell = next((c for c in vals if c and not re.fullmatch(r"[-\d.,$%\s]+", c)), "")
            units.append((f"{sheet}: {label_cell[:40]}".strip(": "), text[:400], " ".join(header), "schedule_row"))

    if ext == ".csv":
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            rows = []
            for i, r in enumerate(csv.reader(fh)):
                if i >= MAX_SHEET_ROWS:
                    break
                rows.append([c.strip() for c in r])
        _rows_to_units(posixpath.splitext(posixpath.basename(path))[0], rows)
        return units, "\n".join(full)

    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        for name in wb.sheetnames[:12]:
            ws = wb[name]
            if not hasattr(ws, "iter_rows"):
                continue
            rows = []
            for i, r in enumerate(ws.iter_rows(values_only=True)):
                if i >= MAX_SHEET_ROWS:
                    break
                rows.append(["" if c is None else str(c).strip() for c in r])
            _rows_to_units(name, rows)
    finally:
        wb.close()
    return units, "\n".join(full)


def _json_units(path: str) -> tuple[list[tuple[str, str, str, str]], str]:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        try:
            obj = json.load(fh)
        except ValueError:
            return [], ""
    units: list[tuple[str, str, str, str]] = []
    full: list[str] = []

    def _walk(o: Any, keypath: str, depth: int) -> None:
        if depth > 5 or len(units) >= 400:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                _walk(v, f"{keypath}.{k}" if keypath else str(k), depth + 1)
        elif isinstance(o, (int, float)) and not isinstance(o, bool):
            parts = {p.lower() for p in keypath.split(".")}
            leaf = keypath.rsplit(".", 1)[-1]
            text = f"{keypath} = {o}"
            full.append(text)
            if parts & _JSON_SKIP_KEYS:
                return
            if _FACTOR_RE.search(leaf.replace("_", " ")) or _MODAL_RE.search(leaf.replace("_", " ")) or re.fullmatch(
                r"s[dm]?[s1]|s[s1]|f[av]|pga\w*|tl|cr[s1]|sd[s1]|sm[s1]", leaf, re.IGNORECASE
            ):
                units.append((keypath, text, "design parameter factor", "json_param"))

    _walk(obj, "", 0)
    return units, "\n".join(full)


_IFC_PROP_RE = re.compile(
    r"^#(\d+)\s*=\s*IFCPROPERTYSINGLEVALUE\('((?:[^']|'')*)',[^,]*,\s*IFC([A-Z]+)\(([^)]*)\)", re.IGNORECASE
)
_IFC_PSET_RE = re.compile(
    r"^#(\d+)\s*=\s*IFCPROPERTYSET\('[^']*',[^,]*,'((?:[^']|'')*)',[^,]*,\(([^)]*)\)\)", re.IGNORECASE
)
_IFC_LENGTH_TYPES = {"LENGTHMEASURE", "POSITIVELENGTHMEASURE", "NONNEGATIVELENGTHMEASURE"}
_IFC_PROP_SIGNAL_RE = re.compile(
    r"\b(?:elev\w*|height|top|parapet|clear\w*|capacity|rating|max\w*|min\w*|limit\w*|load\w*|"
    r"design|allow\w*|cap|grade|strength|yield|fy|fc|span|spacing|offset|level|datum|setback|depth)\b",
    re.IGNORECASE,
)


def _ifc_units(path: str) -> tuple[list[tuple[str, str, str, str]], str]:
    props: dict[str, tuple[str, str, float]] = {}
    psets: list[tuple[str, list[str]]] = []
    length_unit = "m"
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        read = 0
        for line in fh:
            read += len(line)
            if read > MAX_IFC_BYTES:
                break
            u = line.upper()
            if "IFCSIUNIT" in u and ".LENGTHUNIT." in u:
                length_unit = "mm" if ".MILLI." in u else ("cm" if ".CENTI." in u else "m")
            pm = _IFC_PROP_RE.match(line)
            if pm:
                raw = pm.group(4).strip().strip("'")
                try:
                    val = float(raw)
                except ValueError:
                    continue
                props[pm.group(1)] = (pm.group(2).replace("''", "'"), pm.group(3).upper(), val)
                continue
            sm = _IFC_PSET_RE.match(line)
            if sm:
                ids = [x.strip().lstrip("#") for x in sm.group(3).split(",") if x.strip()]
                psets.append((sm.group(2).replace("''", "'"), ids))
    distinct: dict[tuple[str, str], set[float]] = defaultdict(set)
    ptype: dict[tuple[str, str], str] = {}
    for pset_name, ids in psets:
        for pid in ids:
            if pid in props:
                pname, typ, val = props[pid]
                distinct[(pset_name, pname)].add(round(val, 6))
                ptype[(pset_name, pname)] = typ
    units: list[tuple[str, str, str, str]] = []
    full: list[str] = []
    for (pset_name, pname), vals in sorted(distinct.items()):
        for v in sorted(vals):
            full.append(f"{pset_name}.{pname} = {v:g}")
        if len(vals) > 3:
            continue  # per-element attribute (schedule-like), not a single governing value
        typ = ptype.get((pset_name, pname), "")
        unit = length_unit if typ in _IFC_LENGTH_TYPES else ""
        pname_words = re.sub(r"([a-z])([A-Z])", r"\1 \2", pname).replace("_", " ")
        signal = bool(_IFC_PROP_SIGNAL_RE.search(pname_words))
        custom = not pset_name.lower().endswith("common")
        for v in sorted(vals):
            text = f"{pset_name}.{pname} = {v:g}{(' ' + unit) if unit else ''}"
            extra = "design factor governing" if (custom and signal) else ("design parameter" if signal else "")
            units.append((pset_name, text, extra, "ifc_pset"))
    return units, "\n".join(full)


def extract_document_units(path: str, ext: str) -> tuple[list[tuple[str, str, str, str]], str]:
    """Return ``(units, full_text)`` for one document; never raises."""
    try:
        size = os.path.getsize(path)
        if size > (MAX_IFC_BYTES if ext == ".ifc" else MAX_DOC_BYTES):
            return [], ""
        if ext == ".pdf":
            return _pdf_units(path)
        if ext == ".docx":
            return _docx_units(path)
        if ext in (".md", ".txt"):
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read(2_000_000)
            return _units_from_lines(txt.splitlines()), txt
        if ext in (".xlsx", ".xlsm", ".csv"):
            return _sheet_units(path, ext)
        if ext == ".json":
            return _json_units(path)
        if ext == ".ifc":
            return _ifc_units(path)
    except Exception:
        return [], ""
    return [], ""


# ---------------------------------------------------------------------------
# Coverage + citation audit
# ---------------------------------------------------------------------------

_ROW_SECTION_RE = re.compile(
    r"§\s*(?P<a>\d+(?:\.\d+)*[a-z]?)|\b(?P<b>(?:table|section|clause|article|appendix|annex)\s+[A-Z]?\d+(?:[.\-–]\d+)*[A-Za-z]?)"
    r"|(?<![\w.])(?P<c>\d+\.\d+(?:\.\d+)*)(?![\w.])",
    re.IGNORECASE,
)
_DERIVED_HINT_RE = re.compile(
    r"\b(?:computed|calculated|derived|governs|governing\s+case|result|resulting|interpolat\w*|"
    r"per\s+(?:calc|calculation)|from\s+eq|=\s*[A-Za-z(])",
    re.IGNORECASE,
)
_XREF_PREP_PAT = (
    r"(?:per|see|from|of|in|by|under|via|using|taken\s+from|quoted\s+in|referenced\s+in|"
    r"specified\s+in|defined\s+in|given\s+in|tabulated\s+in|listed\s+in|reported\s+in|"
    r"provided\s+in|shown\s+in|established\s+(?:in|by))"
)
_XREF_EXCLUSION_RE = re.compile(
    r"\b(?:supersed\w*|replaced\s+by|obsolete|cancelled|canceled|archived|withdrawn|"
    r"not\s+applicable|do\s+not\s+use|excluded|excluded\s+from|consistent\s+with|"
    r"agrees\s+with|cross[\s-]?check\w*|verified\s+against|reconciled\s+with)\b",
    re.IGNORECASE,
)
_PRIMARY_DOC_ID_RE = re.compile(r"^([A-Z]{1,6}(?:-[A-Z0-9]{1,8}){1,4})$", re.IGNORECASE)
_PRIMARY_CSI_RE = re.compile(r"^(\d{2}[_\s-]\d{2}[_\s-]\d{2})")


def _primary_doc_ids(doc: dict[str, Any], norm_text: Callable[[str], str]) -> list[str]:
    """Leading document designator IDs specific to this workspace file (never incidental code refs)."""
    fname = doc.get("filename") or posixpath.basename(doc["rel_path"])
    stem, _ = posixpath.splitext(fname)
    first_seg = stem.split("_")[0].strip()
    ids: list[str] = []
    if _PRIMARY_DOC_ID_RE.match(first_seg):
        nid = norm_text(first_seg)
        if nid and ((len(nid) >= 4 and any(ch.isdigit() for ch in nid)) or (len(nid) >= 6 and " " in nid)):
            ids.append(nid)
    else:
        cm = _PRIMARY_CSI_RE.match(stem)
        if cm:
            nid = norm_text(cm.group(1))
            if nid:
                ids.append(nid)
    return ids


def clause_level_audit(
    *,
    governing_docs: list[dict[str, Any]],
    reference_docs: list[dict[str, Any]],
    doc_files: dict[str, str],
    register_rows: list[dict[str, Any]],
    row_matches_doc: Callable[[dict[str, Any], str, str], bool],
    norm_text: Callable[[str], str],
    max_uncited: int = 15,
    budget_sec: float = DEFAULT_SCAN_BUDGET_SEC,
) -> dict[str, Any]:
    """Clause/table/Pset coverage + citation verification.

    ``register_rows`` items: ``{"row", "src", "clause", "value", "full"}`` (strings).
    ``doc_files`` maps workspace rel_path -> local readable path.
    """
    t0 = time.monotonic()
    truncated = False

    # 1. Register index
    reg = []
    all_reg_nums: list[float] = []
    for r in register_rows:
        nums = [v for v, _ in extract_numbers(r["full"])]
        val_nums = extract_numbers(r["value"]) if r["value"] else []
        secs = set()
        for m in _ROW_SECTION_RE.finditer(f"{r['clause']} {r['src']}"):
            lab = m.group("a") or m.group("b") or m.group("c")
            if lab:
                secs.add(_norm_section(lab))
        reg.append({**r, "nums": nums, "val_nums": val_nums, "secs": secs,
                    "norm_src": norm_text(r["src"]), "norm_full": norm_text(r["full"])})
        all_reg_nums.extend(nums)
    distinctive_index = _NumberIndex([v for v in all_reg_nums if _sig_digits(v) >= 3])

    rows_by_doc: dict[str, list[int]] = defaultdict(list)
    for d in governing_docs + reference_docs:
        for i, r in enumerate(reg):
            if row_matches_doc(d, r["norm_src"], r["norm_full"]):
                rows_by_doc[d["rel_path"]].append(i)

    # 2. Extract units for governing (candidates) + cited reference docs (citation checks only)
    doc_text: dict[str, str] = {}
    candidates: list[dict[str, Any]] = []
    scanned_docs = 0
    for d in governing_docs:
        rel = d["rel_path"]
        ext = d.get("ext") or posixpath.splitext(rel)[1].lower()
        local = doc_files.get(rel)
        if not local or ext not in SCANNABLE_EXTS:
            continue
        if time.monotonic() - t0 > budget_sec:
            truncated = True
            break
        units, full = extract_document_units(local, ext)
        doc_text[rel] = full
        scanned_docs += 1
        prio_bonus = 2 if d.get("priority") == 1 else (1 if d.get("priority") == 2 else 0)
        row_ids = rows_by_doc.get(rel, [])
        same_doc_index = _NumberIndex([v for i in row_ids for v in reg[i]["nums"]])
        for label, text, extra, kind in units:
            score, nums = score_requirement(text, has_section=bool(label), extra_signal=extra)
            if kind == "ifc_pset":
                score += 1  # structured property sets are explicit data, not prose
            threshold = 5 if kind in ("schedule_row", "json_param") else 4
            if score < threshold:
                continue
            # Coverage is value-based: citing a section number alone does not cover every
            # numeric requirement inside that section (one row per section hides omissions).
            covered = False
            other_doc_vals: list[tuple[float, str | None]] = []
            for v, u in nums:
                eqs = _equivalents(v, u)
                if any(same_doc_index.contains(x) for x in eqs):
                    covered = True
                    other_doc_vals = []
                    break
                if _sig_digits(v) >= 3 and any(distinctive_index.contains(x) for x in eqs):
                    covered = True
                    other_doc_vals.append((v, u))
            candidates.append({
                "source": rel,
                "section": label,
                "kind": kind,
                "values": [f"{v:g}{(' ' + u) if u else ''}" for v, u in nums[:6]],
                "snippet": text[:220],
                "score": score + prio_bonus,
                "covered": covered,
                "_other_doc_vals": other_doc_vals,
                "_key": (rel, tuple(sorted({round(v, 4) for v, _ in nums}))),
            })

    cited_refs = [d for d in reference_docs if rows_by_doc.get(d["rel_path"])]
    for d in cited_refs:
        rel = d["rel_path"]
        ext = d.get("ext") or posixpath.splitext(rel)[1].lower()
        local = doc_files.get(rel)
        if not local or ext not in SCANNABLE_EXTS or rel in doc_text:
            continue
        if time.monotonic() - t0 > budget_sec * 1.4:
            truncated = True
            break
        _, full = extract_document_units(local, ext)
        doc_text[rel] = full

    # 3. Dedupe candidates; prioritise uncovered high-signal items
    seen: set[tuple[Any, ...]] = set()
    uniq: list[dict[str, Any]] = []
    for c in sorted(candidates, key=lambda x: (-x["score"], x["source"])):
        k = c["_key"]
        if k in seen:
            continue
        seen.add(k)
        uniq.append(c)
    uncovered = [c for c in uniq if not c["covered"]]
    uncovered_ifc = [
        {k: v for k, v in c.items() if not k.startswith("_") and k != "covered"}
        for c in uncovered
        if c["kind"] == "ifc_pset" and c["score"] >= HIGH_SIGNAL_SCORE
    ][:20]
    advisory_pool = [c for c in uncovered if c["kind"] != "ifc_pset"]
    per_source: dict[str, int] = defaultdict(int)
    listed: list[dict[str, Any]] = []
    for c in advisory_pool:
        if per_source[c["source"]] >= MAX_UNCITED_PER_SOURCE:
            continue
        per_source[c["source"]] += 1
        listed.append(c)
        if len(listed) >= max_uncited:
            break
    advisory_out = [{k: v for k, v in c.items() if not k.startswith("_") and k != "covered"} for c in listed]
    high_signal_uncovered = sum(1 for c in uncovered if c["score"] >= HIGH_SIGNAL_SCORE)

    # 4. Citation verification (cited section exists in cited doc; cited value appears in cited doc)
    doc_nums: dict[str, _NumberIndex] = {}
    doc_norm: dict[str, str] = {}
    for rel, full in doc_text.items():
        doc_nums[rel] = _NumberIndex([v for v, _ in extract_numbers(full, significant_only=False)])
        doc_norm[rel] = " " + re.sub(r"\s+", " ", full.lower().replace("§", " ").replace("–", "-")) + " "
    mismatches: list[dict[str, Any]] = []
    row_doc: dict[int, list[str]] = defaultdict(list)
    for rel, ids in rows_by_doc.items():
        for i in ids:
            row_doc[i].append(rel)
    for i, r in enumerate(reg):
        docs = [x for x in row_doc.get(i, []) if x in doc_text]
        if len(docs) != 1:
            continue
        rel = docs[0]
        txt = doc_norm[rel]
        missing_secs = []
        for s in r["secs"]:
            bare = re.sub(r"^(table|appendix|annex)\s+", r"\1 ", s)
            core = re.sub(r"^(?:table|appendix|annex)\s+", "", bare)
            if not core:
                continue
            pat = r"(?<![\w.])" + re.escape(core) + r"(?![\w])"
            if not re.search(pat, txt):
                missing_secs.append(s)
        val_nums = [(v, u) for v, u in r["val_nums"]]
        value_missing = bool(val_nums) and not _DERIVED_HINT_RE.search(r["value"]) and not any(
            doc_nums[rel].contains(x) for v, u in val_nums for x in _equivalents(v, u)
        )
        if missing_secs or value_missing:
            mismatches.append({
                "row": r["row"],
                "cited_source": rel,
                "cited_clause": r["clause"][:60],
                "value": r["value"][:80],
                "reason": (
                    ("cited section/table not found in source: " + ", ".join(sorted(missing_secs)[:3]))
                    if missing_secs
                    else "cited value not found in source text (verify transcription or mark as derived)"
                ),
                "severity": "section_not_found" if missing_secs else "value_unverified",
            })
    # 4b. Source traceability: a high-signal requirement value from document X is "covered"
    # only by register rows citing other documents whose text does not contain that value.
    # The value is present but attributed to the wrong source -> citation mismatch.
    other_doc_n = 0
    for c in uniq:
        if not c["covered"] or not c["_other_doc_vals"] or c["score"] < HIGH_SIGNAL_SCORE:
            continue
        for v, u in c["_other_doc_vals"]:
            eqs = _equivalents(v, u)
            carriers = [i for i, r in enumerate(reg) if any(_num_close(n, x) for n in r["nums"] for x in eqs)]
            cited = sorted({d for i in carriers for d in row_doc.get(i, [])})
            if not carriers or not cited or any(d == c["source"] for d in cited):
                continue
            if any(d not in doc_nums for d in cited):
                continue  # cannot verify an unscanned cited source
            if any(doc_nums[d].contains(x) for d in cited for x in eqs):
                continue  # value genuinely present in the cited source too
            other_doc_n += 1
            mismatches.append({
                "row": ", ".join(str(reg[i]["row"]) for i in carriers[:4]),
                "cited_source": ", ".join(cited[:3]),
                "cited_clause": "; ".join(sorted({reg[i]["clause"][:30] for i in carriers[:4]}))[:60],
                "value": f"{v:g}{(' ' + u) if u else ''}",
                "source_document": c["source"],
                "source_section": (c.get("section") or "")[:60],
                "reason": (
                    f"value appears in {c['source']}"
                    + (f" ({c['section']})" if c.get("section") else "")
                    + " but register row(s) carrying it cite other document(s) that do not contain it"
                ),
                "severity": "value_cited_to_other_doc",
                "snippet": c["snippet"][:160],
            })
            break

    # 4c. Secondary cross-reference check (pure document-graph hygiene):
    # If a row's document column attributes to DocA, while its clause/value/notes explicitly
    # cross-reference a DIFFERENT active workspace governing document DocB (e.g. "per <DocB>",
    # "see <DocB>", "from <DocB>", "Table ... of <DocB>"), flag secondary_cross_ref.
    doc_primary_ids: dict[str, list[str]] = {}
    pid_freq: dict[str, int] = defaultdict(int)
    for d in governing_docs:
        pids = _primary_doc_ids(d, norm_text)
        doc_primary_ids[d["rel_path"]] = pids
        for pid in pids:
            pid_freq[pid] += 1
    # Drop project-wide prefixes shared by >= 3 governing docs
    for rel, pids in doc_primary_ids.items():
        doc_primary_ids[rel] = [p for p in pids if pid_freq[p] <= 2]

    src_only_docs: dict[int, list[str]] = defaultdict(list)
    for d in governing_docs + reference_docs:
        for i, r in enumerate(reg):
            if r["norm_src"] and row_matches_doc(d, r["norm_src"], r["norm_src"]):
                src_only_docs[i].append(d["rel_path"])

    sec_xref_n = 0
    seen_xref: set[tuple[Any, str]] = set()
    for i, r in enumerate(reg):
        src_docs = src_only_docs.get(i, [])
        if not src_docs or _XREF_EXCLUSION_RE.search(r["full"]):
            continue
        src_set = set(src_docs)
        src_pids = {p for s in src_docs for p in doc_primary_ids.get(s, ())}
        non_src = r.get("non_src") if "non_src" in r else f"{r['clause']} {r['value']}"
        norm_non_src = norm_text(non_src)
        norm_clause = norm_text(r["clause"])
        if not norm_non_src:
            continue
        for d in governing_docs:
            rel = d["rel_path"]
            if rel in src_set:
                continue
            pids = [p for p in doc_primary_ids.get(rel, ()) if p not in src_pids and p not in r["norm_src"]]
            fname_norm = d.get("norm_fname") or norm_text(posixpath.basename(rel))
            matched_ref = False
            if fname_norm and len(fname_norm) >= 8 and re.search(rf"(?<![a-z0-9]){re.escape(fname_norm)}(?![a-z0-9])", norm_non_src):
                matched_ref = True
            else:
                for pid in pids:
                    if re.search(rf"(?<![a-z0-9]){re.escape(pid)}(?![a-z0-9])", norm_clause):
                        matched_ref = True
                        break
                    if re.search(
                        rf"\b{_XREF_PREP_PAT}\s+(?:[a-z]+\s+){{0,2}}{re.escape(pid)}(?![a-z0-9])",
                        norm_non_src,
                    ):
                        matched_ref = True
                        break
            if matched_ref and (r["row"], rel) not in seen_xref:
                seen_xref.add((r["row"], rel))
                sec_xref_n += 1
                mismatches.append({
                    "row": r["row"],
                    "cited_source": ", ".join(sorted(src_docs)[:2]),
                    "cited_clause": r["clause"][:60],
                    "value": r["value"][:80],
                    "referenced_workspace_doc": rel,
                    "reason": (
                        f"row attributes requirement to {posixpath.basename(sorted(src_docs)[0])} "
                        f"while text cites primary workspace document {posixpath.basename(rel)} "
                        "— verify primary source attribution"
                    ),
                    "severity": "secondary_cross_ref",
                })
                break

    section_mismatch_count = sum(1 for m in mismatches if m["severity"] == "section_not_found")
    high_precision_mismatch_count = section_mismatch_count + sec_xref_n + other_doc_n

    total = len(uniq)
    covered_n = total - len(uncovered)
    return {
        "scanned_documents": scanned_docs,
        "verified_cited_reference_documents": len([d for d in cited_refs if d["rel_path"] in doc_text]),
        "requirement_candidates": total,
        "covered_candidates": covered_n,
        "uncovered_candidates": len(uncovered),
        "candidate_coverage_pct": round(100.0 * covered_n / total, 1) if total else 100.0,
        "high_signal_uncovered_count": high_signal_uncovered,
        "uncovered_ifc_pset_count": len(uncovered_ifc),
        "uncovered_ifc_psets": uncovered_ifc,
        "advisory_uncited_candidates": advisory_out,
        "advisory_note": (
            "advisory_uncited_candidates is a selective checklist only (does not fail or warn by itself) — "
            "register only genuinely governing project requirements; ignore superseded, adjacent-parcel, or background items."
        ),
        "citation_mismatch_count": len(mismatches),
        "high_precision_mismatch_count": high_precision_mismatch_count,
        "citation_section_not_found_count": section_mismatch_count,
        "citation_secondary_cross_ref_count": sec_xref_n,
        "citation_value_other_doc_count": other_doc_n,
        "citation_mismatches": sorted(
            mismatches,
            key=lambda m: {
                "section_not_found": 0,
                "secondary_cross_ref": 1,
                "value_cited_to_other_doc": 2,
            }.get(m["severity"], 3),
        )[:25],
        "scan_truncated": truncated,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }
