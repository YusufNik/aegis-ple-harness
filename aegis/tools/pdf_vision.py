"""Serve-side PDF & multimodal engineering drawing tools (pymupdf + pdfplumber + pillow).

All heavy native execution runs inside the killable, memory-bounded
``aegis.tool_worker`` subprocess (zero eager native imports in the serve process):

- ``inspect_pdf``: page count, dimensions, TOC, per-page text/table extraction,
  full-document regex search (ReDoS-safe via killable worker), and O(1) vector
  stream/image/annotation diagnostics (never calls ``get_drawings()``).
- ``render_pdf_page``: renders any PDF page (or normalized crop box) using an
  exact fractional ``pymupdf.Matrix`` bounded by max side AND max total pixels
  (immune to `/UserUnit` 4.8 GB RGB bombs!) into a native VLM ``ImageBlock``.
- ``extract_drawing_text``: extracts vector text spans with normalized ``(x, y)``
  coordinates (stripping ``TEXT_PRESERVE_IMAGES`` to avoid embedded-raster RAM
  bloat), exact regex symbol takeoff counts via ``finditer().group(0)``, compact
  pipe-delimited span output (2.0-2.7x fewer tokens), and overview-first indexed
  overlapping grid tiling for dense raster/PDF drawings.
"""

from __future__ import annotations

import io
import math
import posixpath
import re
from collections import Counter
from typing import Any

from aegis.tool_worker import WorkerExecutionError, run_in_worker
from aegis.tools import ImageBlock, ToolContext, ToolResult
from aegis.tools.workspace import (
    detect_image_mime,
    encode_image_for_vlm,
    encode_pil_image_for_vlm,
    json_result,
    staged_task_file,
    strict_bool,
    validate_crop_box,
)

_MAX_TABLE_PAGES = 10
_MAX_SEARCH_MATCHES = 100
_MAX_GRID_DIM = 6
_MAX_AUTO_TILES = 4
_MAX_RENDER_PIXELS_SIDE = 2400
_MAX_FULL_PAGE_PIXELS_SIDE = 1600
# Hard RGB pixel cap per render (6 MP RGB = ~18 MB uncompressed, prevents /UserUnit OOM!)
_MAX_RENDER_TOTAL_PIXELS = 6_000_000
_PDF_WORKER_TIMEOUT_SEC = 30.0


def _silence_mupdf(pymupdf_mod: Any) -> None:
    """Suppress MuPDF font/structure stderr spam inside the worker."""
    tools = getattr(pymupdf_mod, "TOOLS", None)
    if tools is not None:
        if hasattr(tools, "mupdf_display_errors"):
            tools.mupdf_display_errors(False)
        if hasattr(tools, "mupdf_display_warnings"):
            tools.mupdf_display_warnings(False)


def _compute_render_scale(
    requested_dpi: int,
    width_pt: float,
    height_pt: float,
    max_pixels_side: int = _MAX_RENDER_PIXELS_SIDE,
    max_total_pixels: int = _MAX_RENDER_TOTAL_PIXELS,
) -> tuple[float, float, bool]:
    """Compute exact fractional PyMuPDF scale factor bounded by side AND pixel area.

    Unlike a fixed DPI floor (e.g. ``max(36, ...)``), fractional scaling guarantees
    even giant ``/UserUnit`` architectural sheets (e.g. ``80,000 pt``) render safely
    inside ``max_pixels_side`` and ``max_total_pixels`` without multi-GiB RGB OOM.

    Returns ``(scale, effective_dpi, was_capped)``.
    """
    req_scale = float(requested_dpi) / 72.0
    w_pt = max(1e-6, float(width_pt))
    h_pt = max(1e-6, float(height_pt))
    max_dim_pt = max(w_pt, h_pt)

    side_scale = float(max_pixels_side) / max_dim_pt
    area_scale = math.sqrt(float(max_total_pixels) / (w_pt * h_pt))
    scale = min(req_scale, side_scale, area_scale)
    # Guard against degenerate zero-pixel output on absurd aspect ratios
    scale = max(scale, 1.0 / max_dim_pt)
    eff_dpi = round(scale * 72.0, 2)
    return scale, eff_dpi, (scale < req_scale - 1e-6)


def _parse_page_list(pages: Any, page_count: int, default_max: int = 5) -> list[int]:
    if pages is None:
        return list(range(1, min(page_count, default_max) + 1))
    if not isinstance(pages, list):
        raise ValueError("'pages' must be a list of 1-indexed page numbers")
    out: list[int] = []
    seen: set[int] = set()
    for p in pages:
        idx = int(p)
        if idx < 1 or idx > page_count:
            raise ValueError(f"page {idx} out of range (1..{page_count})")
        if idx not in seen:
            seen.add(idx)
            out.append(idx)
    return out


def _inspect_pdf_sync(
    local_path: str,
    resolved: str,
    size_bytes: int,
    pages_arg: Any,
    search_regex: str | None,
    extract_tables: bool,
    max_chars_per_page: int,
) -> dict[str, Any]:
    import pymupdf

    _silence_mupdf(pymupdf)
    compiled_re: re.Pattern[str] | None = (
        re.compile(search_regex, re.IGNORECASE) if search_regex else None
    )

    doc = pymupdf.open(local_path)
    try:
        page_count = doc.page_count
        raw_toc = doc.get_toc(simple=True) or []
        toc = [
            {"level": int(lvl), "title": str(title), "page": int(pg)}
            for lvl, title, pg in raw_toc[:100]
        ]

        page_sizes: list[dict[str, Any]] = []
        for idx in range(page_count):
            rect = doc[idx].rect
            w_pt, h_pt = float(rect.width), float(rect.height)
            page_sizes.append(
                {
                    "page": idx + 1,
                    "width_pt": round(w_pt, 1),
                    "height_pt": round(h_pt, 1),
                    "width_in": round(w_pt / 72.0, 2),
                    "height_in": round(h_pt / 72.0, 2),
                    "orientation": "landscape" if w_pt >= h_pt else "portrait",
                }
            )

        search_matches: list[dict[str, Any]] = []
        total_search_matches = 0
        matched_pages: set[int] = set()
        if compiled_re is not None:
            for idx in range(page_count):
                txt = doc[idx].get_text("text") or ""
                for m in compiled_re.finditer(txt):
                    matched_pages.add(idx + 1)
                    total_search_matches += 1
                    if len(search_matches) < _MAX_SEARCH_MATCHES:
                        s = max(0, m.start() - 70)
                        e = min(len(txt), m.end() + 70)
                        snippet = " ".join(txt[s:e].split())
                        search_matches.append(
                            {
                                "page": idx + 1,
                                "match": m.group(0),
                                "context": snippet,
                            }
                        )

        if pages_arg is not None:
            target_pages = _parse_page_list(pages_arg, page_count)
        elif compiled_re is not None and matched_pages:
            target_pages = sorted(matched_pages)[:8]
        else:
            target_pages = _parse_page_list(None, page_count, default_max=5)

        pages_out: list[dict[str, Any]] = []
        for pno in target_pages:
            pg = doc[pno - 1]
            txt = pg.get_text("text") or ""
            imgs = pg.get_images(full=False)
            annots = list(pg.annots() or [])
            annot_types = Counter(
                (a.type[1] if isinstance(a.type, tuple) and len(a.type) > 1 else str(a.type))
                for a in annots
            )
            # O(1) content-stream presence check (avoids pg.get_drawings() 750 MB CAD explosion!)
            try:
                has_vector = bool(pg.get_contents())
            except Exception:
                has_vector = False

            text_truncated = len(txt) > max_chars_per_page
            is_scanned = len(txt.strip()) < 25 and len(imgs) > 0
            pages_out.append(
                {
                    "page": pno,
                    "char_count": len(txt),
                    "text_truncated": text_truncated,
                    "text": txt[:max_chars_per_page],
                    "image_count": len(imgs),
                    "has_vector_content": has_vector,
                    "annotation_count": len(annots),
                    "annotation_types": dict(annot_types),
                    "is_likely_scanned": is_scanned,
                }
            )
    finally:
        doc.close()

    if extract_tables and target_pages:
        import pdfplumber

        table_pages = target_pages[:_MAX_TABLE_PAGES]
        tables_by_page: dict[int, list[list[list[str]]]] = {}
        with pdfplumber.open(local_path) as pdf:
            for pno in table_pages:
                raw_tables = pdf.pages[pno - 1].extract_tables() or []
                cleaned: list[list[list[str]]] = []
                for tbl in raw_tables[:10]:
                    cleaned_rows = [
                        [("" if cell is None else str(cell).strip()) for cell in row]
                        for row in (tbl or [])[:100]
                    ]
                    cleaned.append(cleaned_rows)
                tables_by_page[pno] = cleaned
        for pentry in pages_out:
            pno = pentry["page"]
            if pno in tables_by_page:
                pentry["tables"] = tables_by_page[pno]
                pentry["table_count"] = len(tables_by_page[pno])

    payload: dict[str, Any] = {
        "path": resolved,
        "bytes": size_bytes,
        "page_count": page_count,
        "toc": toc,
        "page_sizes": page_sizes if page_count <= 40 else page_sizes[:40],
        "pages_inspected": pages_out,
    }
    if compiled_re is not None:
        payload["search_regex"] = str(search_regex)
        payload["search_match_count"] = total_search_matches
        payload["search_matches_truncated"] = total_search_matches > len(search_matches)
        payload["search_matched_pages"] = sorted(matched_pages)
        payload["search_matches"] = search_matches
    return payload


async def handle_inspect_pdf(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    search_regex = args.get("search_regex")
    extract_tables = strict_bool(args.get("extract_tables", False), "extract_tables", default=False)
    max_chars_per_page = max(200, min(20_000, int(args.get("max_chars_per_page", 3500))))

    search_str: str | None = None
    if search_regex:
        search_str = str(search_regex)
        try:
            re.compile(search_str, re.IGNORECASE)
        except re.error as exc:
            return ToolResult(text=f"error: invalid search_regex: {exc}", is_error=True)

    async with staged_task_file(ctx, path, suffix=".pdf") as (local_path, resolved, size_bytes):
        try:
            payload = await run_in_worker(
                "aegis.tools.pdf_vision:_inspect_pdf_sync",
                local_path,
                resolved,
                size_bytes,
                args.get("pages"),
                search_str,
                extract_tables,
                max_chars_per_page,
                timeout_sec=_PDF_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )

    return json_result(payload, metadata={"path": resolved, "page_count": payload["page_count"]})


def _render_pdf_page_sync(
    local_path: str,
    resolved: str,
    page_num: int,
    dpi: int,
    crop: tuple[float, float, float, float] | None,
) -> ToolResult:
    with open(local_path, "rb") as fh:
        head = fh.read(32)
    mime = detect_image_mime(head)
    if mime is not None:
        with open(local_path, "rb") as fh:
            data = fh.read()
        label = (
            f"{posixpath.basename(resolved)}"
            if crop is None
            else f"{posixpath.basename(resolved)} crop {[round(c, 3) for c in crop]}"
        )
        img_block, info = encode_image_for_vlm(data, label=label, crop=crop)
        return json_result(
            {
                "path": resolved,
                "source_type": "image",
                "crop": list(crop) if crop else None,
                **info,
            },
            images=[img_block],
            metadata={"path": resolved, "kind": "image_crop"},
        )

    import pymupdf

    _silence_mupdf(pymupdf)
    doc = pymupdf.open(local_path)
    try:
        if page_num < 1 or page_num > doc.page_count:
            return ToolResult(
                text=f"error: page {page_num} out of range (1..{doc.page_count}) for '{resolved}'",
                is_error=True,
            )
        pg = doc[page_num - 1]
        rect = pg.rect
        clip_rect: Any = None
        if crop is not None:
            x0, y0, x1, y1 = crop
            clip_rect = pymupdf.Rect(
                rect.x0 + x0 * rect.width,
                rect.y0 + y0 * rect.height,
                rect.x0 + x1 * rect.width,
                rect.y0 + y1 * rect.height,
            )
        target_rect = clip_rect if clip_rect is not None else rect
        max_px = _MAX_RENDER_PIXELS_SIDE if crop is not None else _MAX_FULL_PAGE_PIXELS_SIDE
        scale, effective_dpi, dpi_capped = _compute_render_scale(
            dpi,
            float(target_rect.width),
            float(target_rect.height),
            max_pixels_side=max_px,
        )
        mat = pymupdf.Matrix(scale, scale)
        pix = pg.get_pixmap(matrix=mat, clip=clip_rect, alpha=False)
        png_bytes = pix.tobytes("png")
        page_count = doc.page_count
        page_w_pt, page_h_pt = float(rect.width), float(rect.height)
    finally:
        doc.close()

    label = (
        f"{posixpath.basename(resolved)} p.{page_num}"
        if crop is None
        else f"{posixpath.basename(resolved)} p.{page_num} crop {[round(c, 3) for c in crop]}"
    )
    img_block, info = encode_image_for_vlm(
        png_bytes,
        label=label,
        preserve_crop_detail=(crop is not None),
    )
    return json_result(
        {
            "path": resolved,
            "source_type": "pdf",
            "page": page_num,
            "page_count": page_count,
            "page_size_pt": [round(page_w_pt, 1), round(page_h_pt, 1)],
            "requested_dpi": dpi,
            "dpi": effective_dpi,
            "dpi_capped": dpi_capped,
            "crop": list(crop) if crop else None,
            **info,
        },
        images=[img_block],
        metadata={"path": resolved, "page": page_num, "dpi": effective_dpi},
    )


async def handle_render_pdf_page(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    page_num = int(args.get("page", 1))
    dpi = max(72, min(300, int(args.get("dpi", 150))))
    crop = validate_crop_box(args.get("crop"))

    async with staged_task_file(ctx, path) as (local_path, resolved, _):
        try:
            return await run_in_worker(
                "aegis.tools.pdf_vision:_render_pdf_page_sync",
                local_path,
                resolved,
                page_num,
                dpi,
                crop,
                timeout_sec=_PDF_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )


def _draw_grid_overlay(
    im: Any,
    rows: int,
    cols: int,
) -> tuple[Any, list[dict[str, Any]]]:
    """Draw labeled tile grid lines on a copy of ``im`` and return PIL Image + tile specs."""
    from PIL import ImageDraw

    overlay = im.convert("RGB").copy()
    w, h = overlay.size
    draw = ImageDraw.Draw(overlay)
    line_w = max(2, int(round(min(w, h) / 400)))
    overlap = 0.05

    for r in range(1, rows):
        y = int(round(r * h / rows))
        draw.line([(0, y), (w, y)], fill=(220, 30, 30), width=line_w)
    for c in range(1, cols):
        x = int(round(c * w / cols))
        draw.line([(x, 0), (x, h)], fill=(220, 30, 30), width=line_w)

    tiles: list[dict[str, Any]] = []
    idx = 0
    for r in range(rows):
        for c in range(cols):
            idx += 1
            x0_base = c / cols
            x1_base = (c + 1) / cols
            y0_base = r / rows
            y1_base = (r + 1) / rows
            pad_x = overlap / cols
            pad_y = overlap / rows
            crop_box = [
                round(max(0.0, x0_base - pad_x), 4),
                round(max(0.0, y0_base - pad_y), 4),
                round(min(1.0, x1_base + pad_x), 4),
                round(min(1.0, y1_base + pad_y), 4),
            ]
            tile_id = f"R{r + 1}C{c + 1}"
            tiles.append(
                {
                    "tile_index": idx,
                    "tile_id": tile_id,
                    "row": r + 1,
                    "col": c + 1,
                    "crop": crop_box,
                }
            )
            lx = int(round(x0_base * w)) + 6
            ly = int(round(y0_base * h)) + 6
            tag = f"#{idx} {tile_id}"
            draw.rectangle([lx - 2, ly - 2, lx + len(tag) * 7 + 6, ly + 15], fill=(220, 30, 30))
            draw.text((lx + 2, ly), tag, fill=(255, 255, 255))

    return overlay, tiles


def _attach_grid_images(
    im: Any,
    resolved: str,
    page_tag: str,
    grid_rows: int,
    grid_cols: int,
    tile_index: Any,
    attach_tiles: bool,
    payload: dict[str, Any],
    images_out: list[ImageBlock],
) -> ToolResult | None:
    """Attach overview-first or specific tile image directly from in-memory PIL Image (0 PNG roundtrips)."""
    overlay_im, tiles = _draw_grid_overlay(im, grid_rows, grid_cols)
    payload["grid"] = {"rows": grid_rows, "cols": grid_cols, "total_tiles": len(tiles)}
    payload["tiles"] = tiles
    base = posixpath.basename(resolved)
    prefix = f"{base} {page_tag}".strip()

    if tile_index is not None:
        t_idx = int(tile_index)
        if t_idx < 1 or t_idx > len(tiles):
            return ToolResult(
                text=f"error: tile_index {t_idx} out of range (1..{len(tiles)})",
                is_error=True,
            )
        t = tiles[t_idx - 1]
        blk, info = encode_pil_image_for_vlm(
            im,
            label=f"{prefix} tile #{t_idx} ({t['tile_id']})",
            crop=tuple(t["crop"]),
        )
        images_out.append(blk)
        payload["attached_tile"] = {**t, **info}
        return None

    ov_blk, _ = encode_pil_image_for_vlm(
        overlay_im,
        label=f"{prefix} {grid_rows}x{grid_cols} grid overview",
        max_dim=1600,
    )
    images_out.append(ov_blk)
    if attach_tiles and len(tiles) <= _MAX_AUTO_TILES:
        for t in tiles:
            blk, _ = encode_pil_image_for_vlm(
                im,
                label=f"{prefix} tile #{t['tile_index']} ({t['tile_id']})",
                crop=tuple(t["crop"]),
                max_dim=1536,
            )
            images_out.append(blk)
        payload["note"] = "Attached annotated grid overview + all tiles."
    else:
        payload["note"] = (
            f"Attached annotated {grid_rows}x{grid_cols} grid overview (overview-first Pareto mode). "
            f"Call extract_drawing_text with tile_index=1..{len(tiles)} to zoom specific tiles "
            "or attach_tiles=true for all tiles (when <=4)."
        )
    return None


def _extract_drawing_text_sync(
    local_path: str,
    resolved: str,
    page_num: int,
    crop: tuple[float, float, float, float] | None,
    symbol_regex: str | None,
    grid_rows: int,
    grid_cols: int,
    tile_index: Any,
    attach_tiles: bool,
    compact_spans: bool,
    max_items: int,
) -> ToolResult:
    from PIL import Image

    with open(local_path, "rb") as fh:
        head = fh.read(32)
    mime = detect_image_mime(head)
    images_out: list[ImageBlock] = []
    payload: dict[str, Any] = {"path": resolved}

    # If caller requests a specific tile_index without explicit grid dims, default to 2x2
    if tile_index is not None and (grid_rows == 0 or grid_cols == 0):
        grid_rows, grid_cols = 2, 2

    if mime is not None:
        if grid_rows == 0 or grid_cols == 0:
            grid_rows, grid_cols = 2, 2
        with Image.open(local_path) as im_raw:
            im = im_raw.copy()
        if crop is not None:
            w, h = im.size
            im = im.crop(
                (
                    int(round(crop[0] * w)),
                    int(round(crop[1] * h)),
                    int(round(crop[2] * w)),
                    int(round(crop[3] * h)),
                )
            )
        payload.update(
            {
                "source_type": "raster_image",
                "image_size": [im.width, im.height],
            }
        )
        err = _attach_grid_images(
            im,
            resolved,
            "",
            grid_rows,
            grid_cols,
            tile_index,
            attach_tiles,
            payload,
            images_out,
        )
        if err is not None:
            return err
        return json_result(
            payload,
            images=images_out,
            metadata={"path": resolved, "kind": "raster_grid", "tiles": len(payload["tiles"])},
        )

    import pymupdf

    _silence_mupdf(pymupdf)
    compiled_sym: re.Pattern[str] | None = (
        re.compile(symbol_regex, re.IGNORECASE) if symbol_regex else None
    )

    doc = pymupdf.open(local_path)
    try:
        if page_num < 1 or page_num > doc.page_count:
            return ToolResult(
                text=f"error: page {page_num} out of range (1..{doc.page_count})",
                is_error=True,
            )
        pg = doc[page_num - 1]
        rect = pg.rect
        rot_mat = pg.rotation_matrix
        pw = max(1e-6, float(rect.width))
        ph = max(1e-6, float(rect.height))

        # Strip TEXT_PRESERVE_IMAGES so embedded 50 MB rasters are NEVER copied into text_dict!
        text_flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
        text_dict = pg.get_text("dict", flags=text_flags)
        raw_spans: list[dict[str, Any]] = []
        dedup_seen: list[tuple[str, float, float]] = []

        for block in text_dict.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    txt = str(span.get("text") or "").strip()
                    if not txt:
                        continue
                    srect = pymupdf.Rect(span["bbox"]) * rot_mat
                    bx0, by0, bx1, by1 = (
                        float(srect.x0),
                        float(srect.y0),
                        float(srect.x1),
                        float(srect.y1),
                    )
                    nx0 = (bx0 - rect.x0) / pw
                    ny0 = (by0 - rect.y0) / ph
                    nx1 = (bx1 - rect.x0) / pw
                    ny1 = (by1 - rect.y0) / ph
                    cx = (nx0 + nx1) * 0.5
                    cy = (ny0 + ny1) * 0.5

                    if crop is not None:
                        if not (crop[0] <= cx <= crop[2] and crop[1] <= cy <= crop[3]):
                            continue

                    is_dup = False
                    for prev_txt, px, py in dedup_seen[-40:]:
                        if prev_txt == txt and math.hypot(bx0 - px, by0 - py) < 1.5:
                            is_dup = True
                            break
                    if is_dup:
                        continue
                    dedup_seen.append((txt, bx0, by0))

                    raw_spans.append(
                        {
                            "text": txt,
                            "x": round(cx, 4),
                            "y": round(cy, 4),
                            "bbox": [round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4)],
                            "font_size": round(float(span.get("size", 0.0)), 1),
                        }
                    )

        raw_spans.sort(key=lambda s: (round(s["y"], 2), s["x"]))

        # Use finditer().group(0) so regexes with capturing groups like "[XY]-(\d+)" preserve
        # full symbol names ("X-101", "Y-101") instead of merging them into group 1 ("101")!
        symbol_counts: Counter[str] = Counter()
        symbol_hits: list[dict[str, Any]] = []
        if compiled_sym is not None:
            for sp in raw_spans:
                for m in compiled_sym.finditer(sp["text"]):
                    tok = m.group(0).strip()
                    if not tok:
                        continue
                    symbol_counts[tok] += 1
                    if len(symbol_hits) < max_items:
                        symbol_hits.append(
                            {"symbol": tok, "text": sp["text"], "x": sp["x"], "y": sp["y"]}
                        )

        img_count = len(pg.get_images(full=False))
        is_raster_only = len(raw_spans) == 0 and img_count > 0

        payload.update(
            {
                "source_type": "pdf",
                "page": page_num,
                "page_count": doc.page_count,
                "rotation_deg": int(pg.rotation),
                "page_size_pt": [round(pw, 1), round(ph, 1)],
                "crop": list(crop) if crop else None,
                "total_text_spans": len(raw_spans),
                "is_raster_only": is_raster_only,
            }
        )
        if compiled_sym is not None:
            payload["symbol_regex"] = str(symbol_regex)
            payload["total_symbol_matches"] = sum(symbol_counts.values())
            payload["symbol_counts"] = dict(symbol_counts.most_common())
            payload["symbol_locations"] = symbol_hits

        if compact_spans:
            # Pipe-delimited compact spans ("x|y|pt|text") cut token footprint 2.0-2.7x!
            payload["spans_format"] = "x|y|font_pt|text"
            payload["text_spans"] = [
                f"{sp['x']:.4f}|{sp['y']:.4f}|{sp['font_size']:.1f}|{sp['text']}"
                for sp in raw_spans[:max_items]
            ]
        else:
            payload["text_spans"] = raw_spans[:max_items]
        payload["spans_truncated"] = len(raw_spans) > max_items

        if grid_rows > 0 and grid_cols > 0:
            clip_rect = None
            if crop is not None:
                clip_rect = pymupdf.Rect(
                    rect.x0 + crop[0] * pw,
                    rect.y0 + crop[1] * ph,
                    rect.x0 + crop[2] * pw,
                    rect.y0 + crop[3] * ph,
                )
            t_rect = clip_rect if clip_rect is not None else rect
            scale, _, _ = _compute_render_scale(180, float(t_rect.width), float(t_rect.height))
            pix = pg.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=clip_rect, alpha=False)
            im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            err = _attach_grid_images(
                im,
                resolved,
                f"p.{page_num}",
                grid_rows,
                grid_cols,
                tile_index,
                attach_tiles,
                payload,
                images_out,
            )
            if err is not None:
                return err
    finally:
        doc.close()

    return json_result(
        payload,
        images=images_out,
        metadata={
            "path": resolved,
            "page": page_num,
            "total_text_spans": payload.get("total_text_spans", 0),
        },
    )


async def handle_extract_drawing_text(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        return ToolResult(text="error: 'path' must be a non-empty string", is_error=True)

    page_num = int(args.get("page", 1))
    crop = validate_crop_box(args.get("crop"))
    symbol_regex = args.get("symbol_regex")
    grid_rows = max(0, min(_MAX_GRID_DIM, int(args.get("grid_rows", 0))))
    grid_cols = max(0, min(_MAX_GRID_DIM, int(args.get("grid_cols", 0))))
    tile_index = args.get("tile_index")
    attach_tiles = strict_bool(args.get("attach_tiles", False), "attach_tiles", default=False)
    compact_spans = strict_bool(args.get("compact", True), "compact", default=True)
    max_items = max(10, min(1500, int(args.get("max_items", 300))))

    sym_str: str | None = None
    if symbol_regex:
        sym_str = str(symbol_regex)
        try:
            re.compile(sym_str, re.IGNORECASE)
        except re.error as exc:
            return ToolResult(text=f"error: invalid symbol_regex: {exc}", is_error=True)

    async with staged_task_file(ctx, path) as (local_path, resolved, _):
        try:
            return await run_in_worker(
                "aegis.tools.pdf_vision:_extract_drawing_text_sync",
                local_path,
                resolved,
                page_num,
                crop,
                sym_str,
                grid_rows,
                grid_cols,
                tile_index,
                attach_tiles,
                compact_spans,
                max_items,
                timeout_sec=_PDF_WORKER_TIMEOUT_SEC,
            )
        except WorkerExecutionError as exc:
            return json_result(
                {"path": resolved, "status": "incomplete", "error": str(exc), "kind": exc.kind},
                is_error=True,
                metadata={"path": resolved, "incomplete": True, "kind": exc.kind},
            )


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "inspect_pdf",
            "description": (
                "Inspect a PDF document deterministically: returns page count, page sizes, "
                "table of contents, per-page text, embedded image/vector/annotation flags, "
                "optional full-document regex search, and optional structured table extraction."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to PDF file in task workspace."},
                    "pages": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Optional 1-indexed page numbers to extract (default first 5 pages).",
                    },
                    "search_regex": {
                        "type": "string",
                        "description": "Optional case-insensitive regex to search across all pages.",
                    },
                    "extract_tables": {
                        "type": "boolean",
                        "description": "If true, extract structured tables via pdfplumber on inspected pages (up to 10 pages).",
                        "default": False,
                    },
                    "max_chars_per_page": {
                        "type": "integer",
                        "description": "Max text characters returned per page (default 3500).",
                        "default": 3500,
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "render_pdf_page",
            "description": (
                "Render a PDF page (or crop a PDF page / PNG drawing sheet using normalized "
                "[x0, y0, x1, y1] coordinates at up to 300 DPI) to a crisp PNG and attach it "
                "as a native VLM image block for visual inspection of schedules, legends, and callouts."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to PDF or raster image file."},
                    "page": {
                        "type": "integer",
                        "description": "1-indexed PDF page number (default 1).",
                        "default": 1,
                    },
                    "dpi": {
                        "type": "integer",
                        "description": "Render resolution in DPI (72..300, default 150; use 250-300 for tight crops).",
                        "default": 150,
                    },
                    "crop": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Optional normalized crop box [x0, y0, x1, y1] with values in 0.0..1.0.",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "extract_drawing_text",
            "description": (
                "Extract vector text spans with normalized (x, y) coordinates from a PDF engineering "
                "drawing with optional regex symbol takeoff counting, OR split a dense PDF/PNG "
                "drawing into an indexed overlapping grid (overview-first; request tile_index=1..N "
                "to zoom specific tiles or attach_tiles=true for <=4 tiles)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Path to PDF or PNG/JPEG drawing sheet."},
                    "page": {
                        "type": "integer",
                        "description": "1-indexed PDF page number (default 1).",
                        "default": 1,
                    },
                    "crop": {
                        "type": "array",
                        "items": {"type": "number"},
                        "minItems": 4,
                        "maxItems": 4,
                        "description": "Optional normalized [x0, y0, x1, y1] sub-region.",
                    },
                    "symbol_regex": {
                        "type": "string",
                        "description": "Optional regex pattern for deterministic vector symbol takeoff counting.",
                    },
                    "grid_rows": {
                        "type": "integer",
                        "description": "Number of grid rows (1..6) to tile a dense drawing (default 2 for raster).",
                        "default": 0,
                    },
                    "grid_cols": {
                        "type": "integer",
                        "description": "Number of grid columns (1..6) to tile a dense drawing (default 2 for raster).",
                        "default": 0,
                    },
                    "tile_index": {
                        "type": "integer",
                        "description": "Optional 1-indexed tile number to return zoomed at high resolution.",
                    },
                    "attach_tiles": {
                        "type": "boolean",
                        "description": "When true and total tiles <= 4, attach all tile crops alongside the overview (default false).",
                        "default": False,
                    },
                    "compact": {
                        "type": "boolean",
                        "description": "Return compact pipe-delimited text_spans ('x|y|pt|text') to save tokens (default true).",
                        "default": True,
                    },
                    "max_items": {
                        "type": "integer",
                        "description": "Max text spans / symbol hits to return (default 300).",
                        "default": 300,
                    },
                },
                "required": ["path"],
            },
        },
    },
]

TOOL_HANDLERS = {
    "inspect_pdf": handle_inspect_pdf,
    "render_pdf_page": handle_render_pdf_page,
    "extract_drawing_text": handle_extract_drawing_text,
}
