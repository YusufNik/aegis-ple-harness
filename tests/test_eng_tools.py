"""End-to-end pytest suite for AEGIS-PLE workspace & engineering tools.

Exercises every tool in ``aegis.tools`` against real synthetic PDF, PNG, XLSX,
DOCX, DXF, IFC4, and ZIP files using a duck-typed mock ``TaskSession`` backed
by a temporary workspace directory.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from typing import Any

import docx
import ezdxf
import pymupdf
import ifcopenshell
import ifcopenshell.api
import openpyxl
import pytest
from PIL import Image

from aegis.tools import (
    ImageBlock,
    ToolContext,
    ToolResult,
    execute_tool,
    get_tool_definitions,
)
from aegis.tools import workspace as ws_mod


# ---------------------------------------------------------------------------
# Mock TaskSession matching taskbridge.Session protocol
# ---------------------------------------------------------------------------


class MockTaskSession:
    def __init__(
        self,
        workdir: Path,
        *,
        remaining_sec: float | None = 3600.0,
        simulate_10mb_limit: bool = False,
        exec_output_limit: int = 100 * 1024,
    ) -> None:
        self.instruction = "Synthetic engineering test task"
        self.workdir = str(workdir)
        self.limits: dict[str, Any] = {"agent_timeout_sec": 3600}
        self.mcp_servers: list[dict[str, Any]] = []
        self.final_message = ""
        self._remaining_sec = remaining_sec
        self._simulate_10mb_limit = simulate_10mb_limit
        self._exec_output_limit = exec_output_limit
        self.exec_calls: list[tuple[str, int]] = []
        self.read_calls: list[str] = []
        self.write_calls: list[tuple[str, int, bool]] = []

    def time_left(self) -> float | None:
        return self._remaining_sec

    async def exec(self, command: str, timeout_sec: int = 120) -> dict[str, Any]:
        self.exec_calls.append((command, timeout_sec))
        # Bare `python3` inside the simulated task container must resolve to the test
        # interpreter (which has ifcopenshell), regardless of the outer PATH.
        env = os.environ.copy()
        env["PATH"] = os.path.dirname(sys.executable) + os.pathsep + env.get("PATH", "")
        proc = subprocess.run(
            ["bash", "-c", command],
            cwd=self.workdir,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
            env=env,
        )
        raw_out = proc.stdout + proc.stderr
        truncated = len(raw_out) > self._exec_output_limit
        if truncated:
            raw_out = raw_out[: self._exec_output_limit]
        return {
            "ok": True,
            "exit_code": proc.returncode,
            "output": raw_out,
            "truncated": truncated,
            "timed_out": False,
        }

    async def read_file(self, path: str) -> bytes:
        self.read_calls.append(path)
        p = Path(path) if os.path.isabs(path) else Path(self.workdir) / path
        if not p.exists():
            raise FileNotFoundError(f"No such file: {path}")
        data = p.read_bytes()
        if self._simulate_10mb_limit:
            raise RuntimeError(
                f"{path} is {len(data)} bytes, over the 10 MB a read returns; read it in parts"
            )
        return data

    async def write_file(
        self, path: str, data: bytes | str, append: bool = False
    ) -> int:
        p = Path(path) if os.path.isabs(path) else Path(self.workdir) / path
        p.parent.mkdir(parents=True, exist_ok=True)
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self.write_calls.append((str(p), len(raw), append))
        mode = "ab" if append else "wb"
        with open(p, mode) as fh:
            fh.write(raw)
        return p.stat().st_size

    async def http(
        self,
        url: str,
        method: str = "POST",
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        timeout_sec: int = 120,
    ) -> dict[str, Any]:
        return {"status": 200, "headers": {}, "body": b"", "truncated": False}

    async def log(self, text: str) -> None:
        return None

    async def usage(
        self,
        model: str,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
    ) -> None:
        return None


@pytest.fixture
def env(tmp_path: Path) -> tuple[MockTaskSession, ToolContext, Path, Path]:
    workdir = tmp_path / "work"
    scratch = tmp_path / "scratch"
    workdir.mkdir()
    scratch.mkdir()
    session = MockTaskSession(workdir)
    ctx = ToolContext(
        session=session,
        workdir=str(workdir),
        finish_margin_sec=180.0,
        read_only=False,
        max_text_chars=30_000,
        scratch_dir=str(scratch),
    )
    return session, ctx, workdir, scratch


# ---------------------------------------------------------------------------
# 1. Registry, contract, read-only & cancellation tests
# ---------------------------------------------------------------------------


def test_tool_definitions_contract() -> None:
    all_defs = get_tool_definitions(enable_eng_tools=True, read_only=False)
    names = [d["function"]["name"] for d in all_defs]
    assert len(names) == len(set(names))
    assert set(names) == {
        "bash",
        "read_file",
        "write_file",
        "edit_file",
        "list_files",
        "inspect_pdf",
        "render_pdf_page",
        "extract_drawing_text",
        "audit_ifc",
        "audit_dxf",
        "audit_xlsx",
        "audit_docx",
        "audit_zip",
        "verify_units_math",
        "audit_constraint_register",
        "audit_tables_reconcile",
    }
    for n in names:
        assert n != "web_search"
        assert len(n) <= 64
        assert re.match(r"^[A-Za-z0-9_-]+$", n)

    core_only = [d["function"]["name"] for d in get_tool_definitions(enable_eng_tools=False)]
    assert set(core_only) == {"bash", "read_file", "write_file", "edit_file", "list_files"}

    ro_defs = [
        d["function"]["name"] for d in get_tool_definitions(enable_eng_tools=True, read_only=True)
    ]
    assert "write_file" not in ro_defs
    assert "edit_file" not in ro_defs
    assert "audit_ifc" in ro_defs
    assert "inspect_pdf" in ro_defs
    assert "audit_constraint_register" in ro_defs
    assert "audit_tables_reconcile" in ro_defs


def test_read_only_and_error_handling_and_cancellation(env: Any) -> None:
    session, ctx, _, _ = env
    ro_ctx = ToolContext(
        session=session,
        workdir=ctx.workdir,
        read_only=True,
        scratch_dir=ctx.scratch_dir,
    )

    # Read-only blocks write_file and edit_file
    r_w = asyncio.run(execute_tool("write_file", {"path": "a.txt", "content": "x"}, ro_ctx))
    assert r_w.is_error and "read-only" in r_w.text
    r_e = asyncio.run(
        execute_tool("edit_file", {"path": "a.txt", "old_text": "a", "new_text": "b"}, ro_ctx)
    )
    assert r_e.is_error and "read-only" in r_e.text

    # Unknown tool & missing file return is_error=True (never raise)
    r_unk = asyncio.run(execute_tool("nonexistent_tool", {}, ctx))
    assert r_unk.is_error
    r_missing = asyncio.run(execute_tool("read_file", {"path": "does_not_exist.txt"}, ctx))
    assert r_missing.is_error

    # Cancellation MUST propagate!
    async def _raise_asyncio_cancel(*_args: Any, **_kwargs: Any) -> bytes:
        raise asyncio.CancelledError()

    session.read_file = _raise_asyncio_cancel  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(execute_tool("read_file", {"path": "x.txt"}, ctx))

    # taskbridge.Cancelled MUST also propagate if importable
    repo_root = str(Path(__file__).resolve().parents[1])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    import taskbridge  # noqa: E402

    async def _raise_tb_cancel(*_args: Any, **_kwargs: Any) -> bytes:
        raise taskbridge.Cancelled("timeout")

    session.read_file = _raise_tb_cancel  # type: ignore[method-assign]
    with pytest.raises(taskbridge.Cancelled):
        asyncio.run(execute_tool("read_file", {"path": "x.txt"}, ctx))


# ---------------------------------------------------------------------------
# 2. Workspace tools: bash, read_file, write_file, edit_file, list_files
# ---------------------------------------------------------------------------


def test_workspace_core_tools(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    session, ctx, workdir, _ = env

    # bash deadline capping: time_left=250, finish_margin=180 -> max 70s even if 600 requested
    session._remaining_sec = 250.0
    res_bash = asyncio.run(
        execute_tool("bash", {"command": "echo hello_aegis", "timeout_sec": 600}, ctx)
    )
    assert not res_bash.is_error
    assert "hello_aegis" in res_bash.text
    assert session.exec_calls[-1][1] == 70
    assert res_bash.metadata["timeout_sec"] == 70

    # write_file with chunked splitting (monkeypatch chunk size to 16 bytes for fast test)
    monkeypatch.setattr(ws_mod, "MAX_WRITE_CHUNK_BYTES", 16)
    res_w = asyncio.run(
        execute_tool(
            "write_file",
            {"path": "notes/calc.txt", "content": "line1\nline2\nline3\nline4\nline5\n"},
            ctx,
        )
    )
    assert not res_w.is_error
    assert res_w.metadata["chunks"] >= 2

    # write_file append
    res_wa = asyncio.run(
        execute_tool(
            "write_file",
            {"path": "notes/calc.txt", "content": "line6\n", "append": True},
            ctx,
        )
    )
    assert not res_wa.is_error

    # read_file paged text with line numbers
    res_r = asyncio.run(
        execute_tool("read_file", {"path": "notes/calc.txt", "offset": 2, "limit": 3}, ctx)
    )
    assert not res_r.is_error
    assert "     2| line2" in res_r.text
    assert "     4| line4" in res_r.text
    assert "more lines" in res_r.text

    # edit_file unique replacement
    res_ed = asyncio.run(
        execute_tool(
            "edit_file",
            {"path": "notes/calc.txt", "old_text": "line3", "new_text": "LINE_THREE"},
            ctx,
        )
    )
    assert not res_ed.is_error
    assert "LINE_THREE" in (workdir / "notes" / "calc.txt").read_text()

    # edit_file ambiguous match rejected unless replace_all=True
    (workdir / "dup.txt").write_text("foo\nbar\nfoo\n")
    res_amb = asyncio.run(
        execute_tool("edit_file", {"path": "dup.txt", "old_text": "foo", "new_text": "baz"}, ctx)
    )
    assert res_amb.is_error and "matched 2 times" in res_amb.text
    res_all = asyncio.run(
        execute_tool(
            "edit_file",
            {"path": "dup.txt", "old_text": "foo", "new_text": "baz", "replace_all": True},
            ctx,
        )
    )
    assert not res_all.is_error
    assert (workdir / "dup.txt").read_text() == "baz\nbar\nbaz\n"

    # list_files inventory
    res_ls = asyncio.run(execute_tool("list_files", {"path": ".", "pattern": "*.txt"}, ctx))
    assert not res_ls.is_error
    assert "notes/calc.txt" in res_ls.text
    assert "dup.txt" in res_ls.text

    # read_file on large PNG triggers auto-resize & returns native VLM ImageBlock
    huge_img = Image.new("RGB", (2600, 1400), color=(240, 245, 250))
    img_path = workdir / "plan.png"
    huge_img.save(img_path, format="PNG")
    res_img = asyncio.run(execute_tool("read_file", {"path": "plan.png"}, ctx))
    assert not res_img.is_error
    assert len(res_img.images) == 1
    assert isinstance(res_img.images[0], ImageBlock)
    assert res_img.metadata["resized"] is True
    assert max(res_img.metadata["width"], res_img.metadata["height"]) <= 2048
    assert len(base64.b64decode(res_img.images[0].data_b64)) <= 4 * 1024 * 1024

    # Chunked >10 MB fallback test under realistic 100 KB exec stdout cap
    session._simulate_10mb_limit = True
    big_payload = os.urandom(150 * 1024)  # 150 KiB -> requires 3 chunks of <= 64 KiB (<100 KB b64)
    (workdir / "large.bin").write_bytes(big_payload)
    fetched, _ = asyncio.run(ws_mod.fetch_file_bytes(ctx, "large.bin"))
    assert fetched == big_payload

    # Truncated exec output during chunked read MUST raise instead of silently corrupting
    session._exec_output_limit = 1024  # force truncation on 64 KiB chunk
    res_trunc = asyncio.run(execute_tool("read_file", {"path": "large.bin"}, ctx))
    assert res_trunc.is_error and "truncated" in res_trunc.text.lower()
    session._exec_output_limit = 100 * 1024


# ---------------------------------------------------------------------------
# 3. PDF & Vision tools: inspect_pdf, render_pdf_page, extract_drawing_text
# ---------------------------------------------------------------------------


def _make_synthetic_pdf(dest: Path) -> None:
    doc = pymupdf.open()
    # Page 1: Schedule table + engineering notes
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((72, 72), "PANELBOARD SCHEDULE - DATA HALL A", fontsize=14)
    p1.insert_text((72, 100), "Voltage: 480Y/277V 3-Phase 4-Wire", fontsize=11)
    # Draw crisp bordered table for pdfplumber
    x_cols = [72, 200, 320, 440]
    y_rows = [140, 170, 200, 230]
    for y in y_rows:
        p1.draw_line((x_cols[0], y), (x_cols[-1], y))
    for x in x_cols:
        p1.draw_line((x, y_rows[0]), (x, y_rows[-1]))
    table_data = [
        ["Circuit", "Load_kVA", "Breaker_A"],
        ["CKT-1", "45.0", "100A"],
        ["CKT-2", "62.5", "125A"],
    ]
    for r_i, row in enumerate(table_data):
        for c_i, val in enumerate(row):
            p1.insert_text((x_cols[c_i] + 8, y_rows[r_i] + 20), val, fontsize=10)

    # Page 2: Device floorplan with vector tags for takeoff counting
    p2 = doc.new_page(width=792, height=612)
    p2.insert_text((60, 50), "SHEET E-201 LIFE SAFETY & SECURITY DEVICE PLAN", fontsize=13)
    for idx, (x, y) in enumerate([(120, 160), (280, 160), (440, 160)], start=1):
        p2.insert_text((x, y), f"SD-0{idx}", fontsize=10)
    for idx, (x, y) in enumerate([(180, 340), (360, 340)], start=1):
        p2.insert_text((x, y), f"CR-0{idx}", fontsize=10)

    doc.set_toc([[1, "Panelboard Schedule", 1], [1, "Device Plan E-201", 2]])
    doc.save(str(dest))
    doc.close()


def test_pdf_and_vision_tools(env: Any) -> None:
    _, ctx, workdir, scratch = env
    pdf_path = workdir / "drawings.pdf"
    _make_synthetic_pdf(pdf_path)

    # inspect_pdf with regex search & table extraction
    res_insp = asyncio.run(
        execute_tool(
            "inspect_pdf",
            {
                "path": "drawings.pdf",
                "pages": [1, 2],
                "search_regex": r"480Y/277V|SD-0\d",
                "extract_tables": True,
            },
            ctx,
        )
    )
    assert not res_insp.is_error
    data = json.loads(res_insp.text)
    assert data["page_count"] == 2
    assert len(data["toc"]) == 2
    assert data["search_match_count"] == 4  # 480Y/277V + 3 SD-0x
    p1_tables = data["pages_inspected"][0].get("tables", [])
    assert len(p1_tables) >= 1
    flat_cells = " ".join(" ".join(r) for r in p1_tables[0])
    assert "CKT-1" in flat_cells and "62.5" in flat_cells

    # render_pdf_page with high-DPI normalized crop
    res_rend = asyncio.run(
        execute_tool(
            "render_pdf_page",
            {"path": "drawings.pdf", "page": 1, "dpi": 240, "crop": [0.0, 0.0, 0.8, 0.4]},
            ctx,
        )
    )
    assert not res_rend.is_error
    assert len(res_rend.images) == 1
    assert res_rend.images[0].mime_type in ("image/png", "image/jpeg")
    r_meta = json.loads(res_rend.text)
    assert r_meta["dpi"] == 240 and r_meta["crop"] == [0.0, 0.0, 0.8, 0.4]

    # extract_drawing_text: vector symbol takeoff counts
    res_vec = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "drawings.pdf", "page": 2, "symbol_regex": r"\b(?:SD|CR)-\d+\b"},
            ctx,
        )
    )
    assert not res_vec.is_error
    vdata = json.loads(res_vec.text)
    assert vdata["total_symbol_matches"] == 5
    assert sum(v for k, v in vdata["symbol_counts"].items() if k.startswith("SD-")) == 3
    assert sum(v for k, v in vdata["symbol_counts"].items() if k.startswith("CR-")) == 2

    # extract_drawing_text on raster PNG drawing: overview-first default (1 img), attach_tiles=True (5 imgs), + single tile_index
    raster_path = workdir / "sheet_e101.png"
    Image.new("RGB", (800, 600), color=(255, 255, 255)).save(raster_path, format="PNG")
    res_grid_ov = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "sheet_e101.png", "grid_rows": 2, "grid_cols": 2},
            ctx,
        )
    )
    assert not res_grid_ov.is_error
    assert len(res_grid_ov.images) == 1  # Pareto overview-first default

    res_grid_all = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "sheet_e101.png", "grid_rows": 2, "grid_cols": 2, "attach_tiles": True},
            ctx,
        )
    )
    assert not res_grid_all.is_error
    # 1 overview + 4 tiles when attach_tiles=True
    assert len(res_grid_all.images) == 5

    res_tile = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "sheet_e101.png", "grid_rows": 3, "grid_cols": 3, "tile_index": 5},
            ctx,
        )
    )
    assert not res_tile.is_error
    assert len(res_tile.images) == 1
    assert json.loads(res_tile.text)["attached_tile"]["tile_id"] == "R2C2"

    # Zero leaked temp files in scratch dir
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 4. CAD & BIM tools: audit_dxf and audit_ifc
# ---------------------------------------------------------------------------


def _make_synthetic_dxf(dest: Path) -> None:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 1  # Inches
    doc.layers.add("E-FIRE-ALARM", color=1)
    doc.layers.add("E-COMM-WAP", color=3)

    blk_sd = doc.blocks.new(name="SMOKE_DET")
    blk_sd.add_circle((0, 0), radius=6.0)
    blk_wap = doc.blocks.new(name="WAP_CEIL")
    blk_wap.add_lwpolyline([(-4, -4), (4, -4), (4, 4), (-4, 4)], close=True)

    msp = doc.modelspace()
    # 4 smoke detectors (including 2 coincident duplicates at (100, 100))
    for pt in [(100, 100), (100, 100), (200, 100), (300, 100)]:
        msp.add_blockref("SMOKE_DET", pt, dxfattribs={"layer": "E-FIRE-ALARM"})
    # 2 WAPs
    for pt in [(150, 200), (250, 200)]:
        msp.add_blockref("WAP_CEIL", pt, dxfattribs={"layer": "E-COMM-WAP"})
    # Annotations
    msp.add_text("DATA HALL ZONE 1", dxfattribs={"layer": "E-FIRE-ALARM", "insert": (50, 50)})
    msp.add_mtext("NOTE: VERIFY CEILING HEIGHT", dxfattribs={"layer": "E-COMM-WAP", "insert": (50, 250)})
    # Intentional zero-length degenerate LINE
    msp.add_line((10, 10), (10, 10), dxfattribs={"layer": "E-FIRE-ALARM"})
    doc.saveas(str(dest))


def _add_box_product(
    model: Any,
    *,
    ifc_class: str,
    name: str,
    origin: tuple[float, float, float],
    size: tuple[float, float, float],
    storey: Any | None,
    body_ctx: Any,
    pset_name: str | None = None,
    pset_props: dict[str, Any] | None = None,
) -> Any:
    el = ifcopenshell.api.run("root.create_entity", model, ifc_class=ifc_class, name=name)
    if storey is not None:
        ifcopenshell.api.run("spatial.assign_container", model, relating_structure=storey, products=[el])

    # Place element at origin using a 4x4 matrix
    import numpy as np

    mat = np.eye(4, dtype=float)
    mat[0, 3], mat[1, 3], mat[2, 3] = origin
    ifcopenshell.api.run("geometry.edit_object_placement", model, product=el, matrix=mat)

    dx, dy, dz = size
    profile = model.create_entity(
        "IfcRectangleProfileDef",
        ProfileType="AREA",
        XDim=dx,
        YDim=dy,
        Position=model.create_entity(
            "IfcAxis2Placement2D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(dx / 2.0, dy / 2.0)),
        ),
    )
    solid = model.create_entity(
        "IfcExtrudedAreaSolid",
        SweptArea=profile,
        Position=model.create_entity(
            "IfcAxis2Placement3D",
            Location=model.create_entity("IfcCartesianPoint", Coordinates=(0.0, 0.0, 0.0)),
        ),
        ExtrudedDirection=model.create_entity("IfcDirection", DirectionRatios=(0.0, 0.0, 1.0)),
        Depth=dz,
    )
    shape_rep = model.create_entity(
        "IfcShapeRepresentation",
        ContextOfItems=body_ctx,
        RepresentationIdentifier="Body",
        RepresentationType="SweptSolid",
        Items=[solid],
    )
    el.Representation = model.create_entity("IfcProductDefinitionShape", Representations=[shape_rep])

    if pset_name and pset_props:
        pset = ifcopenshell.api.run("pset.add_pset", model, product=el, name=pset_name)
        ifcopenshell.api.run("pset.edit_pset", model, pset=pset, properties=pset_props)
    return el


def _make_synthetic_ifc4(dest: Path) -> None:
    model = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcProject", name="DataHall")
    ifcopenshell.api.run("unit.assign_unit", model, length={"is_metric": True, "raw": "METERS"})
    model_ctx = ifcopenshell.api.run("context.add_context", model, context_type="Model")
    body_ctx = ifcopenshell.api.run(
        "context.add_context",
        model,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=model_ctx,
    )
    site = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcSite", name="Site1")
    bldg = ifcopenshell.api.run("root.create_entity", model, ifc_class="IfcBuilding", name="HallA")
    storey = ifcopenshell.api.run(
        "root.create_entity", model, ifc_class="IfcBuildingStorey", name="Level1"
    )
    ifcopenshell.api.run("aggregate.assign_object", model, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", model, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", model, relating_object=bldg, products=[storey])

    # Pipe 1 (overhead, CHW, X in [0.0, 2.0], Y in [0.0, 0.2], Z in [3.0, 3.2])
    _add_box_product(
        model,
        ifc_class="IfcPipeSegment",
        name="CHW-SEG-1",
        origin=(0.0, 0.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=storey,
        body_ctx=body_ctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW_SUPPLY", "Zone": "OVERHEAD"},
    )
    # Pipe 2 (same-service CHW joint overlap of 50 mm in X: [1.95, 4.0], Y [0.0, 0.2], Z [3.0, 3.2])
    _add_box_product(
        model,
        ifc_class="IfcPipeSegment",
        name="CHW-SEG-2",
        origin=(1.95, 0.0, 3.0),
        size=(2.05, 0.2, 0.2),
        storey=storey,
        body_ctx=body_ctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW_SUPPLY", "Zone": "OVERHEAD"},
    )
    # Busduct / Cable Carrier crossing Pipe 1 (cross-service clash at X [0.8, 1.1], Y [-0.5, 0.5], Z [3.05, 3.25])
    _add_box_product(
        model,
        ifc_class="IfcCableCarrierSegment",
        name="ELEC-TRAY-1",
        origin=(0.8, -0.5, 3.05),
        size=(0.3, 1.0, 0.2),
        storey=storey,
        body_ctx=body_ctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "POWER_A", "Zone": "OVERHEAD"},
    )
    # Underfloor pipe (Z in [-0.6, -0.4], clear of all clashes)
    _add_box_product(
        model,
        ifc_class="IfcPipeSegment",
        name="COND-UF-1",
        origin=(5.0, 5.0, -0.6),
        size=(2.0, 0.15, 0.15),
        storey=storey,
        body_ctx=body_ctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CONDENSATE", "Zone": "UNDERFLOOR"},
    )
    # Orphan terminal (storey=None, no Pset_DCM_*)
    _add_box_product(
        model,
        ifc_class="IfcFlowTerminal",
        name="ORPHAN-TERM",
        origin=(10.0, 10.0, 1.0),
        size=(0.5, 0.5, 0.5),
        storey=None,
        body_ctx=body_ctx,
    )
    model.write(str(dest))


def test_cad_and_bim_tools(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # DXF audit
    dxf_path = workdir / "plan.dxf"
    _make_synthetic_dxf(dxf_path)
    res_dxf = asyncio.run(execute_tool("audit_dxf", {"path": "plan.dxf"}, ctx))
    assert not res_dxf.is_error
    ddata = json.loads(res_dxf.text)
    assert ddata["insunits"]["name"] == "Inches"
    blocks_by_name = {b["name"]: b for b in ddata["blocks"]}
    assert blocks_by_name["SMOKE_DET"]["insert_count"] == 4
    assert blocks_by_name["WAP_CEIL"]["insert_count"] == 2
    assert ddata["degenerate_entity_count"] == 1
    assert len(ddata["duplicate_coincident_inserts"]) == 1
    assert any("DATA HALL ZONE 1" in t["text"] for t in ddata["text_annotations"])

    # IFC4 audit
    ifc_path = workdir / "mep_model.ifc"
    _make_synthetic_ifc4(ifc_path)
    res_ifc = asyncio.run(
        execute_tool(
            "audit_ifc",
            {
                "path": "mep_model.ifc",
                "clash_tolerance_mm": 2.0,
                "pset_prefix": "Pset_DCM_",
            },
            ctx,
        )
    )
    assert not res_ifc.is_error
    idata = json.loads(res_ifc.text)
    assert idata["schema"] == "IFC4"
    assert idata["status"] == "fail"
    assert "Pset_DCM_Routing" in idata["property_sets"]["dcm_psets"]
    assert idata["property_sets"]["missing_prefix_count"] == 1
    assert idata["spatial_containment"]["orphan_count"] == 1
    # Verify BOTH same-service joint overlap (CHW-SEG-1 vs CHW-SEG-2: 50mm) AND cross-service clash!
    assert idata["clashes"]["same_service_joint_overlap_count"] == 1
    assert idata["clashes"]["cross_service_clash_count"] == 1
    same_overlap = idata["clashes"]["same_service_joint_overlaps"][0]
    assert same_overlap["min_overlap_mm"] == pytest.approx(50.0, abs=1.0)
    # Verify elevation zone breakdown: 3 overhead, 1 underfloor, 1 mid_zone
    zones = idata["geometry"]["elevation_zones_all"]
    assert zones["overhead"] == 3
    assert zones["underfloor"] == 1
    assert zones["mid_zone"] == 1

    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 5. Office, ZIP archive, and Pint/SymPy unit math tools
# ---------------------------------------------------------------------------


def _make_synthetic_xlsx(dest: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "LoadCalc"
    ws.append(["Panel", "Load_kW", "PF", "Apparent_kVA"])
    ws.append(["LP-1", 100, 0.85, "=B2/C2"])
    ws.append(["LP-2", 50, 0.0, "#DIV/0!"])
    ws.append(["TOTAL", "=SUM(B2:B3)", "", "=SUM(#REF!)"])
    wb.save(str(dest))


def _make_synthetic_docx(dest: Path) -> None:
    d = docx.Document()
    d.add_heading("1. Executive Summary", level=1)
    d.add_paragraph("This engineering basis of design verifies feeder sizing per NEC 2023.")
    d.add_heading("2. Load Schedule", level=1)
    d.add_paragraph("Pending utility transformer impedance: TBD.")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Feeder"
    tbl.cell(0, 1).text = "Ampacity"
    tbl.cell(1, 0).text = "F-1"
    tbl.cell(1, 1).text = "400A"
    d.add_heading("3. Appendix", level=1)  # Intentionally empty leaf section
    d.save(str(dest))


def test_office_zip_and_math_tools(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # XLSX audit
    xlsx_path = workdir / "calc.xlsx"
    _make_synthetic_xlsx(xlsx_path)
    res_xl = asyncio.run(execute_tool("audit_xlsx", {"path": "calc.xlsx"}, ctx))
    assert not res_xl.is_error
    xdata = json.loads(res_xl.text)
    assert xdata["status"] == "fail"
    assert xdata["total_formula_cells"] == 3
    assert xdata["total_uncached_formulas"] == 3
    assert xdata["total_excel_errors"] == 2
    err_tokens = {e["error"] for e in xdata["sheets"][0]["excel_errors"]}
    assert err_tokens == {"#DIV/0!", "#REF!"}

    # DOCX audit
    docx_path = workdir / "report.docx"
    _make_synthetic_docx(docx_path)
    res_doc = asyncio.run(execute_tool("audit_docx", {"path": "report.docx"}, ctx))
    assert not res_doc.is_error
    docdata = json.loads(res_doc.text)
    assert docdata["heading_count"] == 3
    assert docdata["empty_section_count"] == 1
    assert docdata["empty_sections"][0]["heading"] == "3. Appendix"
    assert docdata["placeholder_count"] == 1
    assert docdata["table_count"] == 1

    # ZIP audit (with healthy JSON/CSV/PDF + XLSX + zero-byte file + symlink + duplicate entry)
    pdf_path = workdir / "calculations.pdf"
    _make_synthetic_pdf(pdf_path)
    zip_path = workdir / "submission.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("results/summary.json", json.dumps({"status": "ok", "score": 1.0}))
        zf.writestr("results/loads.csv", "id,kw\nA,10\nB,20\n")
        zf.write(pdf_path, arcname="results/calculations.pdf")
        zf.write(xlsx_path, arcname="results/calc.xlsx")
        zf.writestr("results/empty.md", "")
        # Duplicate entry
        zf.writestr("results/summary.json", json.dumps({"status": "dup"}))
        # Forbidden Unix symlink entry
        sym_info = zipfile.ZipInfo("results/bad_link")
        sym_info.create_system = 3  # Unix
        sym_info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(sym_info, "/etc/passwd")

    res_zip = asyncio.run(
        execute_tool(
            "audit_zip",
            {
                "path": "submission.zip",
                "required_paths": ["results/summary.json", "results/calculations.pdf", "results/missing.dxf"],
                "deep_audit": True,
            },
            ctx,
        )
    )
    assert not res_zip.is_error
    zdata = json.loads(res_zip.text)
    assert zdata["status"] == "fail"
    assert "results/bad_link" in zdata["symlinks"]
    assert "results/empty.md" in zdata["zero_byte_files"]
    assert "results/summary.json" in zdata["duplicate_entries"]
    assert "results/missing.dxf" in zdata["missing_required_paths"]
    assert zdata["inner_audits"]["results/calc.xlsx"]["excel_errors"] == 2
    assert zdata["inner_audits"]["results/loads.csv"]["row_count"] == 3
    assert zdata["inner_audits"]["results/calculations.pdf"]["status"] == "pass"
    assert zdata["inner_audits"]["results/calculations.pdf"]["page_count"] == 2

    # verify_units_math: 3-phase current, dimensional mismatch, equivalence, SymPy solve
    res_m1 = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "expression": "P / (sqrt(3) * V * pf)",
                "variables": {"P": "150 kW", "V": "480 V", "pf": "0.85"},
                "target_unit": "A",
            },
            ctx,
        )
    )
    assert not res_m1.is_error
    m1 = json.loads(res_m1.text)
    assert m1["status"] == "pass"
    assert m1["evaluation"]["result"]["magnitude"] == pytest.approx(212.267, rel=1e-3)

    # Dimensional mismatch caught deterministically
    res_m2 = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "expression": "L + P",
                "variables": {"L": "10 ft", "P": "5 kW"},
            },
            ctx,
        )
    )
    m2 = json.loads(res_m2.text)
    assert m2["status"] == "fail"
    assert m2["evaluation"]["dimensionally_consistent"] is False

    # Engineering unit equivalence (tons of refrigeration vs BTU/hr, cfm, psf) & SymPy system
    res_m3 = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "check_equivalence": ["100 TR", "1200000 BTU/hour"],
                "equations": ["x + y = 10", "2*x - y = 2"],
            },
            ctx,
        )
    )
    m3 = json.loads(res_m3.text)
    assert m3["status"] == "pass"
    assert m3["equivalence"]["equivalent"] is True
    assert m3["symbolic_solve"]["solutions"][0]["x"]["numeric"] == pytest.approx(4.0)
    assert m3["symbolic_solve"]["solutions"][0]["y"]["numeric"] == pytest.approx(6.0)

    # Verify cfm (NOT centifermi!) and structural psf/kip conversions
    res_m4 = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "expression": "q * w",
                "variables": {"q": "50 psf", "w": "20 ft"},
                "target_unit": "klf",
            },
            ctx,
        )
    )
    m4 = json.loads(res_m4.text)
    assert m4["status"] == "pass"
    assert m4["evaluation"]["result"]["magnitude"] == pytest.approx(1.0, rel=1e-6)

    res_m5 = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "check_equivalence": ["60 cfm", "1 ft**3 / s"],
            },
            ctx,
        )
    )
    m5 = json.loads(res_m5.text)
    assert m5["status"] == "pass"
    assert m5["equivalence"]["equivalent"] is True

    assert list(scratch.iterdir()) == []


def test_heavy_tools_do_not_block_event_loop(env: Any) -> None:
    """Verify CPU-heavy tools run off the asyncio event loop via asyncio.to_thread."""
    _, ctx, workdir, scratch = env
    ifc_path = workdir / "mep_async.ifc"
    _make_synthetic_ifc4(ifc_path)

    async def _run() -> tuple[ToolResult, int]:
        ticks = 0
        done = asyncio.Event()

        async def _heartbeat() -> None:
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.001)

        hb = asyncio.create_task(_heartbeat())
        try:
            res = await execute_tool("audit_ifc", {"path": "mep_async.ifc"}, ctx)
        finally:
            done.set()
            await hb
        return res, ticks

    res, ticks = asyncio.run(_run())
    assert not res.is_error
    assert ticks >= 1
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 6. Cross-provider review regression tests (#34)
# ---------------------------------------------------------------------------


def test_cross_provider_regressions(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # 1a. SymPy AST safety + engineering symbols E, I, Fy (NOT e, sqrt(-1), F*y!)
    res_beam = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "equations": ["delta = P * L**3 / (3 * E * I)"],
                "solve_for": ["I"],
            },
            ctx,
        )
    )
    assert not res_beam.is_error
    bdata = json.loads(res_beam.text)
    assert bdata["status"] == "pass"
    i_expr = bdata["symbolic_solve"]["solutions"][0]["I"]["exact"]
    assert "E" in i_expr and "delta" in i_expr and "I" not in i_expr and "2.718" not in i_expr

    res_fy = asyncio.run(
        execute_tool(
            "verify_units_math",
            {"check_equivalence": ["Fy * Zx", "Zx * Fy"]},
            ctx,
        )
    )
    fy_data = json.loads(res_fy.text)
    assert fy_data["status"] == "pass" and fy_data["equivalence"]["equivalent"] is True

    # RCE attempt & huge exponent rejected cleanly
    res_rce = asyncio.run(
        execute_tool(
            "verify_units_math",
            {"equations": ["__import__('os').system('echo bad') = 0"]},
            ctx,
        )
    )
    assert res_rce.is_error

    res_exp = asyncio.run(
        execute_tool(
            "verify_units_math",
            {"expression": "2 ** 100000"},
            ctx,
        )
    )
    exp_data = json.loads(res_exp.text)
    assert exp_data["status"] == "fail"

    # 1b. ceil(20 ft / 16 in) == 15 (NOT 2!) and ceil(5 ft) raises DimensionalityError
    res_ceil = asyncio.run(
        execute_tool(
            "verify_units_math",
            {
                "expression": "ceil(L / s)",
                "variables": {"L": "20 ft", "s": "16 in"},
            },
            ctx,
        )
    )
    cdata = json.loads(res_ceil.text)
    assert cdata["status"] == "pass"
    assert cdata["evaluation"]["result"]["magnitude"] == 15

    res_ceil_dim = asyncio.run(
        execute_tool(
            "verify_units_math",
            {"expression": "ceil(L)", "variables": {"L": "5 ft"}},
            ctx,
        )
    )
    assert json.loads(res_ceil_dim.text)["status"] == "fail"

    # 2. Sparse 50,000-row XLSX completes fast without materializing empty cells
    sparse_xlsx = workdir / "sparse.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws["A1"] = "Header"
    ws["Z50000"] = 42.0
    wb.save(str(sparse_xlsx))
    res_sp = asyncio.run(execute_tool("audit_xlsx", {"path": "sparse.xlsx"}, ctx))
    assert not res_sp.is_error
    sp_data = json.loads(res_sp.text)
    assert sp_data["sheets"][0]["non_empty_cells"] == 2
    assert sp_data["sheets"][0]["max_row"] == 50000

    # 3a. IFC host-filler exclusion (wall-door through opening must NOT be flagged as clash)
    ifc_wall_door = workdir / "wall_door.ifc"
    m = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="P")
    ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
    mctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
    bctx = ifcopenshell.api.run(
        "context.add_context", m, context_type="Model", context_identifier="Body",
        target_view="MODEL_VIEW", parent=mctx,
    )
    site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="S")
    bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="B")
    st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[st])
    wall = _add_box_product(
        m, ifc_class="IfcWall", name="W1", origin=(0.0, 0.0, 0.0), size=(4.0, 0.2, 3.0),
        storey=st, body_ctx=bctx,
    )
    opening = _add_box_product(
        m, ifc_class="IfcOpeningElement", name="O1", origin=(1.5, 0.0, 0.0), size=(1.0, 0.2, 2.1),
        storey=None, body_ctx=bctx,
    )
    door = _add_box_product(
        m, ifc_class="IfcDoor", name="D1", origin=(1.5, 0.0, 0.0), size=(1.0, 0.2, 2.1),
        storey=st, body_ctx=bctx,
    )
    ifcopenshell.api.run("feature.add_feature", m, feature=opening, element=wall)
    ifcopenshell.api.run("feature.add_filling", m, opening=opening, element=door)
    m.write(str(ifc_wall_door))
    res_wd = asyncio.run(execute_tool("audit_ifc", {"path": "wall_door.ifc"}, ctx))
    assert not res_wd.is_error
    wd_data = json.loads(res_wd.text)
    assert wd_data["clashes"]["total_clashes"] == 0

    # 3b. DXF MINSERT grid counting (2 rows x 3 cols = 6 inserts)
    minsert_dxf = workdir / "minsert.dxf"
    ddoc = ezdxf.new("R2018")
    blk = ddoc.blocks.new(name="RACK_42U")
    blk.add_lwpolyline([(0, 0), (1, 0), (1, 1), (0, 1)], close=True)
    ins = ddoc.modelspace().add_blockref("RACK_42U", (0, 0))
    ins.dxf.row_count = 2
    ins.dxf.column_count = 3
    ins.dxf.row_spacing = 10.0
    ins.dxf.column_spacing = 10.0
    ddoc.saveas(str(minsert_dxf))
    res_mi = asyncio.run(execute_tool("audit_dxf", {"path": "minsert.dxf"}, ctx))
    assert not res_mi.is_error
    mi_data = json.loads(res_mi.text)
    assert mi_data["blocks"][0]["insert_count"] == 6

    # 4a. Rotated (/Rotate 90) PDF coordinate transform + symbol_counts before text_spans
    rot_pdf = workdir / "rotated.pdf"
    pdoc = pymupdf.open()
    rpg = pdoc.new_page(width=600, height=800)
    rpg.insert_text((100, 100), "SD-99", fontsize=12)
    rpg.set_rotation(90)
    # Also add huge E-size 36x48" sheet on page 2 to verify DPI OOM cap
    pdoc.new_page(width=36 * 72, height=48 * 72)
    pdoc.save(str(rot_pdf))
    pdoc.close()

    res_rot = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "rotated.pdf", "page": 1, "crop": [0.8, 0.1, 1.0, 0.35], "symbol_regex": r"SD-\d+"},
            ctx,
        )
    )
    assert not res_rot.is_error
    rot_data = json.loads(res_rot.text)
    assert rot_data["total_symbol_matches"] == 1
    assert res_rot.text.index('"symbol_counts"') < res_rot.text.index('"text_spans"')

    res_big_sheet = asyncio.run(
        execute_tool("render_pdf_page", {"path": "rotated.pdf", "page": 2, "dpi": 300}, ctx)
    )
    assert not res_big_sheet.is_error
    bs_data = json.loads(res_big_sheet.text)
    assert bs_data["dpi_capped"] is True
    assert max(bs_data["width"], bs_data["height"]) <= 2400

    # 5a. audit_zip dotfile (.env) + wrong_location_paths
    z_loc = workdir / "loc.zip"
    with zipfile.ZipFile(z_loc, "w") as zf:
        zf.writestr(".env", "MODE=prod\n")
        zf.writestr("nested/report.json", '{"ok": true}')
    res_zloc = asyncio.run(
        execute_tool(
            "audit_zip",
            {"path": "loc.zip", "required_paths": [".env", "report.json"]},
            ctx,
        )
    )
    zl_data = json.loads(res_zloc.text)
    assert ".env" in zl_data["matched_required_paths"]
    assert "report.json" in zl_data["missing_required_paths"]
    assert zl_data["wrong_location_paths"]["report.json"] == ["nested/report.json"]

    # 5b. 1-bit CAD scan downscale & GIF -> PNG conversion in read_file
    scan_1bit = Image.new("1", (2400, 1200), color=1)
    scan_1bit.save(workdir / "scan.png", format="PNG")
    res_1b = asyncio.run(execute_tool("read_file", {"path": "scan.png"}, ctx))
    assert not res_1b.is_error and len(res_1b.images) == 1
    assert res_1b.images[0].mime_type == "image/png"

    gif_im = Image.new("P", (100, 100), color=1)
    gif_im.save(workdir / "anim.gif", format="GIF")
    res_gif = asyncio.run(execute_tool("read_file", {"path": "anim.gif"}, ctx))
    assert not res_gif.is_error and len(res_gif.images) == 1
    assert res_gif.images[0].mime_type == "image/png"

    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 7. AEGIS-PLE v2.0 regression tests (#50): MEP clearance/headroom & VLM budget
# ---------------------------------------------------------------------------


def test_v2_mep_clearance_and_compact_vlm_budget(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # 1. IFC4 vertical tray-stack clearance (<300mm) + low underside clear-height (500..2600mm)
    ifc_clr = workdir / "mep_clearance.ifc"
    m = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="Hall")
    ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
    mctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
    bctx = ifcopenshell.api.run(
        "context.add_context",
        m,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=mctx,
    )
    site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="S")
    bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="B")
    st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
    st.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[st])

    # Cable tray at Z=[-0.30, -0.20] and CHW pipe directly beneath at Z=[-0.52, -0.416] -> 116mm gap (<300mm!)
    _add_box_product(
        m,
        ifc_class="IfcCableCarrierSegment",
        name="CT-1",
        origin=(0.0, 0.0, -0.30),
        size=(3.0, 0.4, 0.10),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "DATA_TRAY"},
    )
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-1",
        origin=(0.5, 0.0, -0.52),
        size=(2.0, 0.2, 0.104),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )
    # Sprinkler head with underside at 1.89 m above storey base (500..2600mm low clear-height band!)
    _add_box_product(
        m,
        ifc_class="IfcFlowTerminal",
        name="SPR-A01",
        origin=(5.0, 5.0, 1.89),
        size=(0.1, 0.1, 0.1),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "FIRE_SPRINKLER"},
    )
    # Compliant overhead duct at 3.10 m (should NOT trigger clear-height warning)
    _add_box_product(
        m,
        ifc_class="IfcDuctSegment",
        name="SA-DUCT-1",
        origin=(8.0, 8.0, 3.10),
        size=(2.0, 0.5, 0.3),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "SUPPLY_AIR"},
    )
    m.write(str(ifc_clr))

    # Default opt-in clearances = 0.0 (zero hardcoded dev-task thresholds -> passes cleanly)
    res_clr_default = asyncio.run(execute_tool("audit_ifc", {"path": "mep_clearance.ifc"}, ctx))
    assert not res_clr_default.is_error
    assert json.loads(res_clr_default.text)["status"] == "pass"

    # Explicit opt-in clearances (300 mm tray stack + 2600 mm overhead clear-height)
    res_clr = asyncio.run(
        execute_tool(
            "audit_ifc",
            {
                "path": "mep_clearance.ifc",
                "min_tray_clearance_mm": 300.0,
                "min_clear_height_mm": 2600.0,
            },
            ctx,
        )
    )
    assert not res_clr.is_error
    cdata = json.loads(res_clr.text)
    assert cdata["clashes"]["total_clashes"] == 0
    assert cdata["status"] == "warn"
    ca = cdata["clearance_audit"]
    assert ca["tray_clearance_violation_count"] == 1
    assert ca["tray_clearance_violations"][0]["gap_mm"] == pytest.approx(116.0, abs=1.0)
    assert ca["tray_clearance_violations"][0]["relative_position"] == "other_below_tray"
    assert ca["low_clear_height_count"] == 1
    assert ca["low_clear_height_elements"][0]["name"] == "SPR-A01"
    assert ca["low_clear_height_elements"][0]["underside_mm"] == pytest.approx(1890.0, abs=1.0)

    # 2. Compact VLM image budget: full sheet <=1600px & <=900 KiB (auto JPEG q=88 if large noisy PNG),
    #    while cropped zoom preserves high-res <=2048px PNG detail!
    rng = os.urandom(1800 * 1400 * 3)
    noisy = Image.frombytes("RGB", (1800, 1400), rng)
    noisy_path = workdir / "dense_sheet.png"
    noisy.save(noisy_path, format="PNG")
    assert noisy_path.stat().st_size > 1_500_000

    # Full sheet read -> capped to <=1600px and <=900 KiB (JPEG)
    res_full = asyncio.run(execute_tool("read_file", {"path": "dense_sheet.png"}, ctx))
    assert not res_full.is_error and len(res_full.images) == 1
    assert max(res_full.metadata["width"], res_full.metadata["height"]) <= 1600
    assert res_full.metadata["bytes"] <= 900 * 1024
    assert res_full.images[0].mime_type == "image/jpeg"

    # Cropped read of a clean drawing region -> preserves crisp PNG up to 2048px
    clean_sheet = Image.new("RGB", (3000, 2000), color=(255, 255, 255))
    clean_path = workdir / "clean_cad.png"
    clean_sheet.save(clean_path, format="PNG")
    res_crop = asyncio.run(
        execute_tool("read_file", {"path": "clean_cad.png", "crop": [0.0, 0.0, 0.7, 0.7]}, ctx)
    )
    assert not res_crop.is_error and len(res_crop.images) == 1
    # 0.7 * 3000 = 2100 -> downscaled to 2048 (crop max), NOT 1600!
    assert res_crop.metadata["width"] == 2048
    assert res_crop.images[0].mime_type == "image/png"

    # dense_sheet.png (>1.5 MiB) is expected in aegis_file_cache; zero leaked aegis_stage_* files!
    assert [p for p in scratch.iterdir() if p.name != ws_mod.FILE_CACHE_DIRNAME] == []
    ws_mod.clear_file_cache(ctx.scratch_dir)
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 8. AEGIS-PLE v2.1 / v2.6 regression tests (#70, #186): micro-overlap & coplanar touch gate
# ---------------------------------------------------------------------------


def test_v21_ifc_micro_overlap_gate(env: Any) -> None:
    _, ctx, workdir, scratch = env

    ifc_micro = workdir / "mep_micro_overlap.ifc"
    m = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="Hall")
    ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
    mctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
    bctx = ifcopenshell.api.run(
        "context.add_context",
        m,
        context_type="Model",
        context_identifier="Body",
        target_view="MODEL_VIEW",
        parent=mctx,
    )
    site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="S")
    bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="B")
    st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
    st.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[st])

    # Pair 1: Intentional 1.0 mm same-service "engage" penetration ([0.0, 2.0] vs [1.999, 4.0])
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-ENGAGE-1",
        origin=(0.0, 0.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-ENGAGE-2",
        origin=(1.999, 0.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )

    # Pair 2: Exact 0.000 mm coplanar flush butt joint ([0.0, 2.0] vs [2.0, 4.0]) -> caught by v2.6!
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-FLUSH-1",
        origin=(0.0, 2.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-FLUSH-2",
        origin=(2.0, 2.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )

    # Pair 3: Clean 3.0 mm clearance gap ([0.0, 2.0] vs [2.003, 4.003]) -> MUST PASS!
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-CLEAR-1",
        origin=(0.0, 4.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )
    _add_box_product(
        m,
        ifc_class="IfcPipeSegment",
        name="CHW-CLEAR-2",
        origin=(2.003, 4.0, 3.0),
        size=(2.0, 0.2, 0.2),
        storey=st,
        body_ctx=bctx,
        pset_name="Pset_DCM_Routing",
        pset_props={"Service": "CHW"},
    )
    m.write(str(ifc_micro))

    res = asyncio.run(
        execute_tool("audit_ifc", {"path": "mep_micro_overlap.ifc", "container_check": False}, ctx)
    )
    assert not res.is_error
    data = json.loads(res.text)
    assert data["clashes"]["authority"] == "serve_trianglebvh_fallback"
    assert data["status"] == "fail"
    clashes = data["clashes"]
    assert clashes["tolerance_mm"] == pytest.approx(0.1)
    assert clashes["min_touch_clearance_mm"] == pytest.approx(1.0)
    assert clashes["hard_clash_count"] == 0
    assert clashes["micro_overlap_count"] == 1
    # v3.0 calibration (#269): same-service flush joint touches are ADVISORY (graders ignore them)
    assert clashes["coplanar_touch_count"] == 1
    assert clashes["mep_coplanar_touch_count"] == 0
    mo = clashes["micro_overlaps"][0]
    assert mo["severity"] == "micro_overlap"
    assert mo["min_overlap_mm"] == pytest.approx(1.0, abs=0.05)
    assert {mo["a"]["name"], mo["b"]["name"]} == {"CHW-ENGAGE-1", "CHW-ENGAGE-2"}
    ct = clashes["coplanar_touches"][0]
    assert ct["severity"] == "advisory_touch"
    assert ct["contact"] == "end_joint"
    assert ct["gap_mm"] == pytest.approx(0.0, abs=0.01)
    assert {ct["a"]["name"], ct["b"]["name"]} == {"CHW-FLUSH-1", "CHW-FLUSH-2"}
    assert any("2-5 mm" in issue for issue in data["issues"])

    # Standalone 0.000 mm coplanar flush pair -> status == "fail"
    ifc_touch = workdir / "mep_coplanar_only.ifc"
    m2 = ifcopenshell.api.run("project.create_file", version="IFC4")
    p2 = ifcopenshell.api.run("root.create_entity", m2, ifc_class="IfcProject", name="Hall2")
    ifcopenshell.api.run("unit.assign_unit", m2, length={"is_metric": True, "raw": "METERS"})
    mc2 = ifcopenshell.api.run("context.add_context", m2, context_type="Model")
    bc2 = ifcopenshell.api.run(
        "context.add_context", m2, context_type="Model", context_identifier="Body",
        target_view="MODEL_VIEW", parent=mc2,
    )
    s2 = ifcopenshell.api.run("root.create_entity", m2, ifc_class="IfcSite", name="S")
    b2 = ifcopenshell.api.run("root.create_entity", m2, ifc_class="IfcBuilding", name="B")
    st2 = ifcopenshell.api.run("root.create_entity", m2, ifc_class="IfcBuildingStorey", name="L1")
    st2.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m2, relating_object=p2, products=[s2])
    ifcopenshell.api.run("aggregate.assign_object", m2, relating_object=s2, products=[b2])
    ifcopenshell.api.run("aggregate.assign_object", m2, relating_object=b2, products=[st2])
    _add_box_product(
        m2, ifc_class="IfcPipeSegment", name="SPUR-1", origin=(0.0, 0.0, 3.0),
        size=(2.0, 0.2, 0.2), storey=st2, body_ctx=bc2,
        pset_name="Pset_DCM_Routing", pset_props={"Service": "CHW"},
    )
    _add_box_product(
        m2, ifc_class="IfcPipeSegment", name="SPUR-2", origin=(2.0, 0.0, 3.0),
        size=(2.0, 0.2, 0.2), storey=st2, body_ctx=bc2,
        pset_name="Pset_DCM_Routing", pset_props={"Service": "CHW"},
    )
    m2.write(str(ifc_touch))
    res_touch = asyncio.run(
        execute_tool("audit_ifc", {"path": "mep_coplanar_only.ifc", "container_check": False}, ctx)
    )
    tdata = json.loads(res_touch.text)
    # Same-service flush butt joint: advisory only -> passes (matches ifcclash-default graders)
    assert tdata["status"] == "pass"
    assert tdata["verdicts"]["mesh_contacts"] == "PASS"
    assert tdata["clashes"]["hard_clash_count"] == 0
    assert tdata["clashes"]["micro_overlap_count"] == 0
    assert tdata["clashes"]["coplanar_touch_count"] == 1
    assert tdata["clashes"]["advisory_touch_count"] == 1

    # Standalone 3.0 mm clearance gap pair -> status == "pass" (0 clashes, 0 overlaps, 0 touches!)
    ifc_clear = workdir / "mep_clean_3mm.ifc"
    m3 = ifcopenshell.api.run("project.create_file", version="IFC4")
    p3 = ifcopenshell.api.run("root.create_entity", m3, ifc_class="IfcProject", name="Hall3")
    ifcopenshell.api.run("unit.assign_unit", m3, length={"is_metric": True, "raw": "METERS"})
    mc3 = ifcopenshell.api.run("context.add_context", m3, context_type="Model")
    bc3 = ifcopenshell.api.run(
        "context.add_context", m3, context_type="Model", context_identifier="Body",
        target_view="MODEL_VIEW", parent=mc3,
    )
    s3 = ifcopenshell.api.run("root.create_entity", m3, ifc_class="IfcSite", name="S")
    b3 = ifcopenshell.api.run("root.create_entity", m3, ifc_class="IfcBuilding", name="B")
    st3 = ifcopenshell.api.run("root.create_entity", m3, ifc_class="IfcBuildingStorey", name="L1")
    st3.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m3, relating_object=p3, products=[s3])
    ifcopenshell.api.run("aggregate.assign_object", m3, relating_object=s3, products=[b3])
    ifcopenshell.api.run("aggregate.assign_object", m3, relating_object=b3, products=[st3])
    _add_box_product(
        m3, ifc_class="IfcPipeSegment", name="OK-1", origin=(0.0, 0.0, 3.0),
        size=(2.0, 0.2, 0.2), storey=st3, body_ctx=bc3,
        pset_name="Pset_DCM_Routing", pset_props={"Service": "CHW"},
    )
    _add_box_product(
        m3, ifc_class="IfcPipeSegment", name="OK-2", origin=(2.003, 0.0, 3.0),
        size=(2.0, 0.2, 0.2), storey=st3, body_ctx=bc3,
        pset_name="Pset_DCM_Routing", pset_props={"Service": "CHW"},
    )
    # Negative regression (#196): equipment resting flush (0.0 mm) on floor slab AND
    # a hanger proxy touching an overhead pipe at 0.0 mm MUST NOT trigger coplanar_touches!
    _add_box_product(
        m3, ifc_class="IfcSlab", name="AccessFloor", origin=(0.0, 4.0, -0.2),
        size=(4.0, 4.0, 0.2), storey=st3, body_ctx=bc3,
    )
    _add_box_product(
        m3, ifc_class="IfcUnitaryEquipment", name="CRAH-01", origin=(1.0, 5.0, 0.0),
        size=(1.2, 0.9, 2.2), storey=st3, body_ctx=bc3,
    )
    _add_box_product(
        m3, ifc_class="IfcBuildingElementProxy", name="HANGER-01", origin=(0.5, 0.0, 3.2),
        size=(0.1, 0.2, 0.5), storey=st3, body_ctx=bc3,
    )
    m3.write(str(ifc_clear))
    res_clear = asyncio.run(execute_tool("audit_ifc", {"path": "mep_clean_3mm.ifc"}, ctx))
    cldata = json.loads(res_clear.text)
    assert cldata["status"] == "pass"
    assert cldata["clashes"]["hard_clash_count"] == 0
    assert cldata["clashes"]["micro_overlap_count"] == 0
    assert cldata["clashes"]["coplanar_touch_count"] == 0
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 9. AEGIS-PLE v2.2 regression tests (#91): atomic constraint-register hygiene
# ---------------------------------------------------------------------------


def test_v22_atomic_register_row_hygiene(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # Case A: Clean atomic constraint_register.xlsx (one numeric limit per row) -> status == "pass"
    clean_reg = workdir / "clean_constraint_register.xlsx"
    wb_clean = openpyxl.Workbook()
    ws_c = wb_clean.active
    ws_c.title = "Constraint_Register"
    ws_c.append(["Req_ID", "Clause", "Requirement_Description", "Limit"])
    ws_c.append(["CRIT-01", "Clause 5.4.1", "Max diaphragm drift ratio <= 0.43 in", "0.43 in"])
    ws_c.append(["CRIT-02", "Clause 10.2", "Joist spacing 6 ft o.c. (2026-12-25)", "6 ft"])
    ws_c.append(["CRIT-03", "Table 6-2", "Corner uplift GCp = -3.2", "-3.2"])
    ws_c.append(["CRIT-04", "Clause 8.1", "Discharge pH between 6.5 and 8.5", "6.5-8.5"])
    ws_c.append(["CRIT-05", "Clause 3.2", "pg = 63 psf (RC II basis, elev 4,880 ft)", "63 psf"])
    ws_c.append(["CRIT-06", "Clause 4.1", "Fy = 40 ksi, E = 29,500 ksi", "40 ksi"])
    wb_clean.save(str(clean_reg))

    res_clean = asyncio.run(
        execute_tool("audit_xlsx", {"path": "clean_constraint_register.xlsx"}, ctx)
    )
    assert not res_clean.is_error
    cdata = json.loads(res_clean.text)
    assert cdata["status"] == "pass"
    assert cdata["total_packed_multi_limit_rows"] == 0
    assert "packed_multi_limit_warning" not in cdata

    # Case B: Packed 4-limit row in constraint_register.xlsx -> status == "warn" + explicit advice
    packed_reg = workdir / "constraint_register.xlsx"
    wb_bad = openpyxl.Workbook()
    ws_b = wb_bad.active
    ws_b.title = "Constraints"
    ws_b.append(["Req_ID", "Clause", "Requirement_Description"])
    ws_b.append(["CRIT-01", "Clause 5.4.1", "Max diaphragm drift ratio <= 0.43 in"])
    ws_b.append(["CRIT-CARD", "Clause 7.1", "Max 2 gages, 3 patterns, 12 zones, 14 rectangles"])
    wb_bad.save(str(packed_reg))

    res_bad = asyncio.run(execute_tool("audit_xlsx", {"path": "constraint_register.xlsx"}, ctx))
    assert not res_bad.is_error
    bdata = json.loads(res_bad.text)
    assert bdata["status"] == "warn"
    assert bdata["total_packed_multi_limit_rows"] == 1
    assert "one atomic numeric constraint per row" in bdata["packed_multi_limit_warning"]
    flagged = bdata["sheets"][0]["packed_multi_limit_rows"][0]
    assert flagged["row"] == 3
    assert set(flagged["distinct_limits"]) == {"2", "3", "12", "14"}

    # Case C: audit_zip surfaces packed rows inside BOTH inner XLSX and inner CSV registers
    reg_zip = workdir / "register_pkg.zip"
    with zipfile.ZipFile(reg_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(packed_reg, arcname="constraint_register.xlsx")
        zf.writestr(
            "compliance_matrix.csv",
            "id,rule\n"
            "R1,Max 12 zones\n"
            "R2,\"Max 20 ft span, <= 12 psf dead load, >= 1.5 in bearing\"\n",
        )
    res_z = asyncio.run(execute_tool("audit_zip", {"path": "register_pkg.zip"}, ctx))
    assert not res_z.is_error
    zdata = json.loads(res_z.text)
    assert zdata["status"] == "warn"
    assert zdata["inner_audits"]["constraint_register.xlsx"]["packed_multi_limit_row_count"] == 1
    assert zdata["inner_audits"]["compliance_matrix.csv"]["packed_multi_limit_row_count"] == 1
    assert any("Packed multi-limit register rows" in issue for issue in zdata["issues"])

    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 10. AEGIS-PLE v2.5 regression tests (#151): bounded serve-side file cache
# ---------------------------------------------------------------------------


def _make_large_pdf(dest: Path, *, payload_label: str = "REV-A") -> None:
    """Build a valid multi-page PDF exceeding 1 MiB (by embedding a random image)."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=612, height=792)
    p1.insert_text((72, 72), f"ENGINEERING DRAWING {payload_label} - PAGE 1", fontsize=14)
    # Embed a ~1.2 MiB uncompressed-noise PNG so total PDF size exceeds FILE_CACHE_MIN_BYTES (1 MiB)
    noise_im = Image.frombytes("RGB", (700, 620), os.urandom(700 * 620 * 3))
    buf = io.BytesIO()
    noise_im.save(buf, format="PNG")
    p1.insert_image(pymupdf.Rect(72, 120, 500, 500), stream=buf.getvalue())
    p2 = doc.new_page(width=612, height=792)
    p2.insert_text((72, 72), f"ENGINEERING DRAWING {payload_label} - PAGE 2", fontsize=14)
    doc.save(str(dest))
    doc.close()


def test_v25_bounded_file_cache_reuse_invalidation_and_lru(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, ctx, workdir, scratch = env

    large_pdf = workdir / "large_plan.pdf"
    _make_large_pdf(large_pdf, payload_label="REV-A")
    assert large_pdf.stat().st_size > ws_mod.FILE_CACHE_MIN_BYTES

    # 1. Repeated inspect_pdf + render_pdf_page calls on >1 MiB PDF transfer ONLY ONCE!
    session.read_calls.clear()
    res1 = asyncio.run(execute_tool("inspect_pdf", {"path": "large_plan.pdf", "pages": [1]}, ctx))
    assert not res1.is_error
    assert "REV-A" in res1.text
    assert len(session.read_calls) == 1

    res2 = asyncio.run(execute_tool("render_pdf_page", {"path": "large_plan.pdf", "page": 1}, ctx))
    assert not res2.is_error and len(res2.images) == 1
    assert len(session.read_calls) == 1  # serve-side cache hit!

    res3 = asyncio.run(execute_tool("render_pdf_page", {"path": "large_plan.pdf", "page": 2}, ctx))
    assert not res3.is_error and len(res3.images) == 1
    assert len(session.read_calls) == 1  # still cached!

    # 2. Modifying the file invalidates cache cleanly via (mtime_ns, size_bytes)
    _make_large_pdf(large_pdf, payload_label="REV-B-UPDATED")
    st = large_pdf.stat()
    os.utime(large_pdf, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    res4 = asyncio.run(execute_tool("inspect_pdf", {"path": "large_plan.pdf", "pages": [1]}, ctx))
    assert not res4.is_error
    assert "REV-B-UPDATED" in res4.text
    assert len(session.read_calls) == 2  # invalidated and re-fetched once!

    # 3. Simulated >10 MiB chunked transfer caches after 1st pull -> 0 chunked execs on 2nd call!
    chunked_pdf = workdir / "huge_chunked.pdf"
    _make_large_pdf(chunked_pdf, payload_label="HUGE-1")
    session._simulate_10mb_limit = True
    session.exec_calls.clear()
    r_c1 = asyncio.run(execute_tool("render_pdf_page", {"path": "huge_chunked.pdf", "page": 1}, ctx))
    assert not r_c1.is_error and len(r_c1.images) == 1
    chunk_execs_first = sum(1 for cmd, _ in session.exec_calls if "b64encode" in cmd)
    assert chunk_execs_first >= 16  # >1 MiB in 64 KiB chunks

    session.exec_calls.clear()
    r_c2 = asyncio.run(execute_tool("render_pdf_page", {"path": "huge_chunked.pdf", "page": 2}, ctx))
    assert not r_c2.is_error and len(r_c2.images) == 1
    chunk_execs_second = sum(1 for cmd, _ in session.exec_calls if "b64encode" in cmd)
    assert chunk_execs_second == 0  # ZERO chunked reads on cache hit!
    session._simulate_10mb_limit = False

    # 4. Bounded LRU eviction under tight cap + clear_file_cache cleanup
    ws_mod.clear_file_cache(ctx.scratch_dir)
    monkeypatch.setattr(ws_mod, "FILE_CACHE_MAX_BYTES", 2 * 1024 * 1024)
    pdf_a = workdir / "lru_a.pdf"
    pdf_b = workdir / "lru_b.pdf"
    _make_large_pdf(pdf_a, payload_label="LRU-A")
    _make_large_pdf(pdf_b, payload_label="LRU-B")
    asyncio.run(execute_tool("inspect_pdf", {"path": "lru_a.pdf", "pages": [1]}, ctx))
    asyncio.run(execute_tool("inspect_pdf", {"path": "lru_b.pdf", "pages": [1]}, ctx))
    cache_dir = scratch / ws_mod.FILE_CACHE_DIRNAME
    cached_files = list(cache_dir.rglob("cache_*"))
    total_cached = sum(p.stat().st_size for p in cached_files)
    assert total_cached <= 2 * 1024 * 1024
    assert len(cached_files) == 1  # oldest entry evicted cleanly!

    removed = ws_mod.clear_file_cache(ctx.scratch_dir)
    assert removed >= 1
    assert not cache_dir.exists()
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 11. AEGIS-PLE v2.7 regression tests (#207): IFC4 EXPRESS schema validation gate
# ---------------------------------------------------------------------------


def test_v27_ifc_express_schema_validation_gate(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # Helper creating a minimal valid IFC4 model with 1 overhead pipe
    def _build_base_model() -> tuple[Any, Any]:
        m = ifcopenshell.api.run("project.create_file", version="IFC4")
        proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="Hall")
        ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
        mctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
        bctx = ifcopenshell.api.run(
            "context.add_context",
            m,
            context_type="Model",
            context_identifier="Body",
            target_view="MODEL_VIEW",
            parent=mctx,
        )
        site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="S")
        bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="B")
        st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
        st.Elevation = 0.0
        ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
        ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
        ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[st])
        pipe = _add_box_product(
            m,
            ifc_class="IfcPipeSegment",
            name="CHW-MAIN-1",
            origin=(0.0, 0.0, 3.0),
            size=(2.0, 0.2, 0.2),
            storey=st,
            body_ctx=bctx,
            pset_name="Pset_DCM_Routing",
            pset_props={"Service": "CHW"},
        )
        return m, pipe

    # 1. Clean IFC4 model passes EXPRESS schema validation with 0 errors
    m_clean, _ = _build_base_model()
    clean_path = workdir / "clean_express.ifc"
    m_clean.write(str(clean_path))
    res_clean = asyncio.run(execute_tool("audit_ifc", {"path": "clean_express.ifc"}, ctx))
    assert not res_clean.is_error
    cdata = json.loads(res_clean.text)
    assert cdata["schema_validation_ran"] is True
    assert cdata["schema_express_rules_ran"] is True
    assert cdata["schema_error_count"] == 0
    assert cdata["schema_errors"] == []
    assert cdata["status"] == "pass"

    # 2. Duplicate IfcRelDefinesByProperties referencing two IfcPropertySets with the SAME
    #    Name on one element violates IFC4 IfcUniqueDefinitionNames -> status == "fail"!
    m_dup, pipe_dup = _build_base_model()
    extra_prop = m_dup.create_entity(
        "IfcPropertySingleValue",
        Name="Zone",
        NominalValue=m_dup.create_entity("IfcLabel", "OVERHEAD"),
    )
    dup_pset = m_dup.create_entity(
        "IfcPropertySet",
        GlobalId=ifcopenshell.guid.new(),
        Name="Pset_DCM_Routing",  # Duplicate pset name on same pipe!
        HasProperties=[extra_prop],
    )
    m_dup.create_entity(
        "IfcRelDefinesByProperties",
        GlobalId=ifcopenshell.guid.new(),
        RelatedObjects=[pipe_dup],
        RelatingPropertyDefinition=dup_pset,
    )
    dup_path = workdir / "dup_pset_express.ifc"
    m_dup.write(str(dup_path))
    res_dup = asyncio.run(execute_tool("audit_ifc", {"path": "dup_pset_express.ifc"}, ctx))
    assert not res_dup.is_error
    ddata = json.loads(res_dup.text)
    assert ddata["schema_validation_ran"] is True
    assert ddata["schema_express_rules_ran"] is True
    assert ddata["schema_error_count"] >= 1
    assert any("IfcUniqueDefinitionNames" in err for err in ddata["schema_errors"])
    assert ddata["status"] == "fail"
    assert any("gate_0" in issue for issue in ddata["issues"])
    assert list(scratch.iterdir()) == []


# ---------------------------------------------------------------------------
# 12. AEGIS-PLE v3.0 Stage-2 Red-Team & High-ROI Tool Regression Suite (#247)
# ---------------------------------------------------------------------------


def test_v3_edit_file_speed_oom_strict_bool_and_paginated_list_files(env: Any) -> None:
    _, ctx, workdir, _ = env

    # R1: 240 KB file with 120,000 matches MUST NOT stall the event loop (was 28.13 s -> < 0.2 s!)
    big_txt = workdir / "repeated_240kb.txt"
    big_txt.write_bytes(b"x\n" * 120_000)
    t0 = time.monotonic()
    res_amb = asyncio.run(
        execute_tool(
            "edit_file",
            {"path": "repeated_240kb.txt", "old_text": "x", "new_text": "y"},
            ctx,
        )
    )
    dt = time.monotonic() - t0
    assert res_amb.is_error and "matched 120000 times" in res_amb.text
    assert res_amb.metadata["lines"] == list(range(1, 21))
    assert dt < 0.5, f"edit_file took {dt:.3f}s (expected < 0.5s)"

    # R1: Unbounded replace_all expansion rejected cleanly BEFORE OOM
    res_oom = asyncio.run(
        execute_tool(
            "edit_file",
            {
                "path": "repeated_240kb.txt",
                "old_text": "x",
                "new_text": "A" * 500,
                "replace_all": True,
            },
            ctx,
        )
    )
    assert res_oom.is_error and "safety cap" in res_oom.text

    # R9: Strict boolean coercion (rejects "false" -> True!)
    res_b1 = asyncio.run(
        execute_tool("write_file", {"path": "b.txt", "content": "hi", "append": "false"}, ctx)
    )
    assert res_b1.is_error and "boolean" in res_b1.text
    res_b2 = asyncio.run(
        execute_tool(
            "edit_file",
            {"path": "repeated_240kb.txt", "old_text": "x", "new_text": "y", "replace_all": "false"},
            ctx,
        )
    )
    assert res_b2.is_error and "boolean" in res_b2.text

    # R11: Byte-paginated list_files on 1,100 long-path files stays strictly under 100 KiB cap
    many_dir = workdir / "many_files"
    many_dir.mkdir()
    for i in range(1100):
        (many_dir / f"project_engineering_deliverable_sheet_{i:04d}_rev_final_checked.txt").write_text("ok")

    res_p1 = asyncio.run(
        execute_tool("list_files", {"path": "many_files", "max_entries": 1000}, ctx)
    )
    assert not res_p1.is_error
    assert res_p1.metadata["truncated"] is True
    next_cur = res_p1.metadata["next_cursor"]
    assert isinstance(next_cur, int) and next_cur > 0

    res_p2 = asyncio.run(
        execute_tool(
            "list_files",
            {"path": "many_files", "max_entries": 1000, "cursor": next_cur},
            ctx,
        )
    )
    assert not res_p2.is_error
    assert res_p2.metadata["count"] > 0


def test_v3_worker_kill_on_cancel_and_redos_timeout(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import aegis.tools.pdf_vision as pv_mod
    from aegis.tool_worker import run_in_worker

    _, ctx, workdir, scratch = env

    # R3: Cancelling a blocked native/sleep task inside tool_worker MUST kill & reap in < 1.0 s!
    async def _run_cancel_test() -> float:
        task = asyncio.create_task(run_in_worker("time:sleep", 30.0, timeout_sec=30.0))
        await asyncio.sleep(0.15)
        t_cancel = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - t_cancel

    cancel_dt = asyncio.run(_run_cancel_test())
    assert cancel_dt < 1.0, f"Worker kill-on-cancel took {cancel_dt:.3f}s (must be < 1.0s)"

    # Verify worker transparently respawns cleanly after SIGKILL
    val = asyncio.run(run_in_worker("math:sqrt", 144.0, timeout_sec=10.0))
    assert val == pytest.approx(12.0)

    # R3: Exponential ReDoS regex inside inspect_pdf is terminated at worker timeout -> incomplete (not hang!)
    redos_pdf = workdir / "redos.pdf"
    doc = pymupdf.open()
    pg = doc.new_page()
    pg.insert_text((50, 50), "a" * 30 + "!", fontsize=11)
    doc.save(str(redos_pdf))
    doc.close()

    monkeypatch.setattr(pv_mod, "_PDF_WORKER_TIMEOUT_SEC", 0.8)
    t0 = time.monotonic()
    res_redos = asyncio.run(
        execute_tool(
            "inspect_pdf",
            {"path": "redos.pdf", "search_regex": r"(a+)+b"},
            ctx,
        )
    )
    dt_redos = time.monotonic() - t0
    assert res_redos.is_error
    assert dt_redos < 3.0
    rdata = json.loads(res_redos.text)
    assert rdata["status"] == "incomplete" and rdata["kind"] == "timeout"
    assert list(scratch.iterdir()) == []


def test_v3_ram_bombs_and_r13_office_pdf_hardening(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # R6: Giant /UserUnit-scale PDF page (80,000 pt x 80,000 pt) MUST render safely (not 4.8 GB OOM!)
    giant_pdf = workdir / "giant_sheet.pdf"
    gdoc = pymupdf.open()
    gpg = gdoc.new_page(width=14400, height=14400)  # 200 in x 200 in!
    gpg.insert_text((100, 100), "HUGE ARCHITECTURAL SHEET", fontsize=48)
    gdoc.save(str(giant_pdf))
    gdoc.close()
    res_giant = asyncio.run(
        execute_tool("render_pdf_page", {"path": "giant_sheet.pdf", "page": 1, "dpi": 300}, ctx)
    )
    assert not res_giant.is_error and len(res_giant.images) == 1
    gmeta = json.loads(res_giant.text)
    assert gmeta["dpi_capped"] is True
    assert max(gmeta["width"], gmeta["height"]) <= 1600
    assert gmeta["bytes"] <= 900 * 1024

    # R13: Capturing-group symbol_regex preserves full tokens (X-101, Y-101) + compact pipe spans + tile_index default grid
    sym_pdf = workdir / "sym_groups.pdf"
    sdoc = pymupdf.open()
    spg = sdoc.new_page(width=612, height=792)
    spg.insert_text((72, 72), "X-101  Y-101  X-101", fontsize=12)
    sdoc.save(str(sym_pdf))
    sdoc.close()
    res_sym = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "sym_groups.pdf", "page": 1, "symbol_regex": r"[XY]-(\d+)"},
            ctx,
        )
    )
    assert not res_sym.is_error
    sdata = json.loads(res_sym.text)
    assert sdata["symbol_counts"] == {"X-101": 2, "Y-101": 1}  # NOT merged into {"101": 3}!
    assert sdata["spans_format"] == "x|y|font_pt|text"
    assert isinstance(sdata["text_spans"][0], str)

    res_tidx = asyncio.run(
        execute_tool(
            "extract_drawing_text",
            {"path": "sym_groups.pdf", "page": 1, "tile_index": 2},  # no grid_rows/grid_cols!
            ctx,
        )
    )
    assert not res_tidx.is_error and len(res_tidx.images) == 1
    assert json.loads(res_tidx.text)["attached_tile"]["tile_id"] == "R1C2"

    # R6 + R13: Streaming OOXML audit_xlsx with real Chartsheet + comparator-based packed-row fix
    cs_xlsx = workdir / "register_with_chart.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Register"
    ws.append(["Req_ID", "Rule"])
    # Single-constraint engineering description with "in" preposition & single "=" MUST NOT false-flag!
    ws.append(["R1", "Deck 20 gage in roof, span 6.25 ft, D/240 = 0.31 in"])
    ws.append(["R2", "=SUM(1,2)"])
    wb.create_chartsheet("SummaryChart")
    wb.save(str(cs_xlsx))
    res_cs = asyncio.run(execute_tool("audit_xlsx", {"path": "register_with_chart.xlsx"}, ctx))
    assert not res_cs.is_error
    cs_data = json.loads(res_cs.text)
    assert cs_data["sheet_count"] == 2
    assert cs_data["total_packed_multi_limit_rows"] == 0
    by_name = {s["name"]: s for s in cs_data["sheets"]}
    assert by_name["SummaryChart"]["sheet_type"] == "chartsheet"
    assert by_name["Register"]["formula_cells"] == 1

    # R13: DOCX heading followed directly by table is NOT empty; footer TBD IS caught!
    doc_tbl = workdir / "heading_table.docx"
    d = docx.Document()
    d.add_heading("1. Schedule Only Section", level=1)
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Tag"
    tbl.cell(0, 1).text = "Rating"
    tbl.cell(1, 0).text = "P-1"
    tbl.cell(1, 1).text = "100A"
    d.sections[0].footer.paragraphs[0].text = "Drawing Status: TBD"
    d.save(str(doc_tbl))
    res_dtbl = asyncio.run(execute_tool("audit_docx", {"path": "heading_table.docx"}, ctx))
    dtbl_data = json.loads(res_dtbl.text)
    assert dtbl_data["empty_section_count"] == 0  # Table credited to Heading 1!
    assert dtbl_data["placeholder_count"] == 1  # Footer TBD caught!

    # R13: Empty ZIP -> fail; vector-only 1-page PDF in ZIP -> pass; JSON NaN in ZIP -> fail
    empty_z = workdir / "empty.zip"
    with zipfile.ZipFile(empty_z, "w"):
        pass
    assert json.loads(asyncio.run(execute_tool("audit_zip", {"path": "empty.zip"}, ctx)).text)["status"] == "fail"

    vec_pdf = workdir / "vector_only.pdf"
    vdoc = pymupdf.open()
    vpg = vdoc.new_page(width=400, height=400)
    vpg.draw_rect(pymupdf.Rect(50, 50, 350, 350))
    vdoc.save(str(vec_pdf))
    vdoc.close()
    vec_z = workdir / "vec_and_nan.zip"
    with zipfile.ZipFile(vec_z, "w") as zf:
        zf.write(vec_pdf, arcname="drawing.pdf")
        zf.writestr("bad.json", '{"val": NaN}')
    vz = json.loads(asyncio.run(execute_tool("audit_zip", {"path": "vec_and_nan.zip"}, ctx)).text)
    assert vz["inner_audits"]["drawing.pdf"]["status"] == "pass"
    assert vz["inner_audits"]["bad.json"]["status"] == "fail"
    assert vz["status"] == "fail"

    # R13: SymPy empty solution returns status="fail"
    res_incons = asyncio.run(
        execute_tool("verify_units_math", {"equations": ["x = 1", "x = 2"]}, ctx)
    )
    inc_data = json.loads(res_incons.text)
    assert inc_data["status"] == "fail"
    assert inc_data["symbolic_solve"]["solution_count"] == 0
    assert list(scratch.iterdir()) == []


def test_v3_ifc_trianglebvh_diagonal_baseline_diff_and_nested_dxf(env: Any) -> None:
    import numpy as np

    _, ctx, workdir, scratch = env

    # Helper to build an IFC4 with rotated or placed boxes
    def _new_ifc_shell() -> tuple[Any, Any, Any]:
        m = ifcopenshell.api.run("project.create_file", version="IFC4")
        proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="Hall")
        ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
        mctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
        bctx = ifcopenshell.api.run(
            "context.add_context", m, context_type="Model", context_identifier="Body",
            target_view="MODEL_VIEW", parent=mctx,
        )
        site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="S")
        bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="B")
        st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
        st.Elevation = 0.0
        ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
        ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
        ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[st])
        return m, st, bctx

    # 1. Two 45-degree diagonal pipes whose AABBs overlap massively (> 1 m) yet 3D meshes are 300 mm apart!
    m_diag, st_d, bctx_d = _new_ifc_shell()
    for name, oy in (("DIAG-1", 0.0), ("DIAG-2", 0.55)):
        el = _add_box_product(
            m_diag, ifc_class="IfcPipeSegment", name=name, origin=(0.0, oy, 3.0),
            size=(3.0, 0.15, 0.15), storey=st_d, body_ctx=bctx_d,
            pset_name="Pset_DCM_Routing", pset_props={"Service": "CHW"},
        )
        c45 = math.cos(math.pi / 4.0)
        s45 = math.sin(math.pi / 4.0)
        rot = np.array(
            [[c45, -s45, 0.0, 0.0], [s45, c45, 0.0, oy], [0.0, 0.0, 1.0, 3.0], [0.0, 0.0, 0.0, 1.0]],
            dtype=float,
        )
        ifcopenshell.api.run("geometry.edit_object_placement", m_diag, product=el, matrix=rot)
    m_diag.write(str(workdir / "diagonal_clear.ifc"))

    res_diag = asyncio.run(execute_tool("audit_ifc", {"path": "diagonal_clear.ifc"}, ctx))
    assert not res_diag.is_error
    dd = json.loads(res_diag.text)
    assert dd["clashes"]["engine"] == "opencascade.trianglebvh"
    assert dd["clashes"]["authority"] == "task_container_ifcclash"
    assert dd["clashes"]["total_clashes"] == 0
    assert dd["verdicts"]["mesh_contacts"] == "PASS"
    assert dd["status"] == "pass"

    # 2. baseline_path diff: pre-existing RACK-1 on Floor ignored; newly shifted RACK-2 on Floor FAILS!
    m_base, st_b, bctx_b = _new_ifc_shell()
    floor_b = _add_box_product(m_base, ifc_class="IfcSlab", name="AccessFloor", origin=(0.0, 0.0, -0.2), size=(10.0, 10.0, 0.2), storey=st_b, body_ctx=bctx_b)
    rack1_b = _add_box_product(m_base, ifc_class="IfcFurniture", name="RACK-1", origin=(1.0, 1.0, 0.0), size=(0.6, 1.0, 2.0), storey=st_b, body_ctx=bctx_b)
    rack2_b = _add_box_product(m_base, ifc_class="IfcFurniture", name="RACK-2", origin=(4.0, 1.0, 0.010), size=(0.6, 1.0, 2.0), storey=st_b, body_ctx=bctx_b)
    m_base.write(str(workdir / "baseline.ifc"))

    m_cand = ifcopenshell.open(str(workdir / "baseline.ifc"))
    r2_cand = next(el for el in m_cand.by_type("IfcFurniture") if el.Name == "RACK-2")
    mat_drop = np.eye(4, dtype=float)
    mat_drop[0, 3], mat_drop[1, 3], mat_drop[2, 3] = 4.0, 1.0, 0.0  # dropped onto floor slab (0.000 mm touch!)
    ifcopenshell.api.run("geometry.edit_object_placement", m_cand, product=r2_cand, matrix=mat_drop)
    m_cand.write(str(workdir / "candidate.ifc"))

    res_diff = asyncio.run(
        execute_tool("audit_ifc", {"path": "candidate.ifc", "baseline_path": "baseline.ifc"}, ctx)
    )
    assert not res_diff.is_error
    df = json.loads(res_diff.text)
    assert df["clashes"]["baseline_diff_active"] is True
    assert df["clashes"]["pre_existing_baseline_contacts_ignored"] >= 1
    assert df["clashes"]["new_non_mep_contact_count"] == 1
    assert df["verdicts"]["mesh_contacts"] == "FAIL"
    assert df["status"] == "fail"
    new_names = {df["clashes"]["new_introduced_contacts"][0]["a"]["name"], df["clashes"]["new_introduced_contacts"][0]["b"]["name"]}
    assert new_names == {"RACK-2", "AccessFloor"}
    del floor_b, rack1_b, rack2_b

    # 3. R13: Nested DXF block inserts counted recursively (3 BAY x 2 RACK = 6 RACK) + cycle guard!
    nested_dxf = workdir / "nested_blocks.dxf"
    ndoc = ezdxf.new("R2018")
    b_rack = ndoc.blocks.new(name="RACK_UNIT")
    b_rack.add_lwpolyline([(0, 0), (1, 0), (1, 1), (0, 1)], close=True)
    b_bay = ndoc.blocks.new(name="RACK_BAY")
    b_bay.add_blockref("RACK_UNIT", (0, 0))
    b_bay.add_blockref("RACK_UNIT", (2, 0))
    for i in range(3):
        ndoc.modelspace().add_blockref("RACK_BAY", (i * 10, 0))
    ndoc.saveas(str(nested_dxf))
    res_ndxf = asyncio.run(execute_tool("audit_dxf", {"path": "nested_blocks.dxf"}, ctx))
    assert not res_ndxf.is_error
    nd = json.loads(res_ndxf.text)
    by_blk = {b["name"]: b for b in nd["blocks"]}
    assert by_blk["RACK_BAY"]["insert_count"] == 3
    assert by_blk["RACK_UNIT"]["insert_count"] == 6
    assert by_blk["RACK_UNIT"]["nested_insert_count"] == 6
    assert list(scratch.iterdir()) == []


def test_v3_register_audit_and_tables_reconcile_end_to_end(env: Any) -> None:
    _, ctx, workdir, scratch = env

    # 1. audit_constraint_register over WS MockTaskSession
    (workdir / "project/criteria").mkdir(parents=True)
    (workdir / "project/archive").mkdir(parents=True)
    (workdir / "project/criteria/EOR-50_Criteria_Rev2.pdf").write_bytes(b"%PDF-1.4")
    (workdir / "project/criteria/UNCITED-99_Geotech_Report.pdf").write_bytes(b"%PDF-1.4")
    (workdir / "project/archive/EOR-50_Criteria_Rev1_SUPERSEDED.pdf").write_bytes(b"%PDF-1.4")

    reg = workdir / "constraint_register.csv"
    reg.write_text(
        "document,clause,value\n"
        "EOR-50 Rev 2,Sec 3.1,Max drift <= 0.40 in\n"
        "EOR-50 Rev 2,Sec 4.2,Min f'c = 4500 psi\n"
        "EOR-50 Rev 1,Sec 1.0,Legacy load = 20 psf\n",
        encoding="utf-8",
    )
    res_reg = asyncio.run(
        execute_tool(
            "audit_constraint_register",
            {"path": "constraint_register.csv", "max_rows": 2},
            ctx,
        )
    )
    assert not res_reg.is_error
    rd = json.loads(res_reg.text)
    assert rd["status"] == "fail"
    assert rd["row_summary"]["exceeds_max_rows"] is True
    assert rd["document_coverage"]["superseded_citation_count"] == 1
    assert [u["path"] for u in rd["document_coverage"]["uncovered_governing_docs"]] == [
        "project/criteria/UNCITED-99_Geotech_Report.pdf"
    ]

    # 2. audit_tables_reconcile catching E-10 BOM anchor doubling + missing pair + line arithmetic
    pkg = workdir / "deliverables.zip"
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr(
            "locations.csv",
            "sheet,type_mark,condition,count\n"
            "E-1,R2,DRY-STUD,6\n"
            "E-2,J1,DAMP,2\n",
        )
        zf.writestr(
            "bom.csv",
            "line_item,for_type_mark,condition,quantity,unit_price,extended_price\n"
            "BOX-2G,R2,DRY-STUD,12,2.50,30.00\n",
        )
    res_rec = asyncio.run(
        execute_tool("audit_tables_reconcile", {"paths": ["deliverables.zip"]}, ctx)
    )
    assert not res_rec.is_error
    rc = json.loads(res_rec.text)
    assert rc["status"] == "fail"
    assert rc["cross_table"]["bom_anchor_mismatch_count"] == 1
    assert rc["cross_table"]["key_set_mismatch_count"] >= 1

    # 3. Verify reconcile_audit bounded ZIP cap skips oversized CSV member cleanly with warn
    import aegis.tools.reconcile_audit as rec_mod

    huge_csv_zip = workdir / "capped_tables.zip"
    with zipfile.ZipFile(huge_csv_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("small.csv", "id,qty\nA,1\nB,2\n")
        zf.writestr("oversized.csv", "id,qty\n" + ("X,1\n" * 5000))
    orig_cap = rec_mod._MAX_RECONCILE_MEMBER_BYTES
    try:
        rec_mod._MAX_RECONCILE_MEMBER_BYTES = 1024
        rc_cap = rec_mod.audit_tables_reconcile_local(str(huge_csv_zip))
    finally:
        rec_mod._MAX_RECONCILE_MEMBER_BYTES = orig_cap
    assert rc_cap["status"] == "warn"
    assert rc_cap["skipped_over_budget_files"] == ["oversized.csv"]
    assert rc_cap["sources"] == ["small.csv"]
    assert list(scratch.iterdir()) == []


def test_v3_ifc_task_container_ifcclash_authority_floor_cutouts_and_fallback(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#269 calibration: authoritative in-container ifcclash-default verdict."""
    import aegis.tools.cad_bim as cad_mod

    session, ctx, workdir, scratch = env
    m = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="Hall")
    ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "METERS"})
    mctx = ifcopenshell.api.run("context.add_context", m, context_type="Model")
    bctx = ifcopenshell.api.run(
        "context.add_context", m, context_type="Model", context_identifier="Body",
        target_view="MODEL_VIEW", parent=mctx,
    )
    site = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcSite", name="S")
    bldg = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuilding", name="B")
    st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
    st.Elevation = 0.0
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[site])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=site, products=[bldg])
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=bldg, products=[st])

    floor = _add_box_product(
        m, ifc_class="IfcCovering", name="ACCESS FLOOR PANELS", origin=(0.0, 0.0, 0.57),
        size=(10.0, 10.0, 0.03), storey=st, body_ctx=bctx,
    )
    floor.PredefinedType = "FLOORING"
    # Vertical CHW riser passing through the access floor -> floor cut-out (excused, never a clash)
    _add_box_product(
        m, ifc_class="IfcPipeSegment", name="CHW-RISER-1", origin=(2.0, 2.0, 0.0),
        size=(0.15, 0.15, 3.0), storey=st, body_ctx=bctx,
        pset_name="Pset_DCM_Routing", pset_props={"Service": "CHW"},
    )
    # Rack sunk 10 mm into the access floor -> exact-box interpenetration > 2 mm (hard clash!)
    _add_box_product(
        m, ifc_class="IfcFurniture", name="RACK-A01", origin=(5.0, 5.0, 0.59),
        size=(0.6, 1.2, 2.0), storey=st, body_ctx=bctx,
    )
    # Two consecutive same-service tray segments butted flush -> advisory only
    for name, ox in (("CT-1-01", 0.0), ("CT-1-02", 3.0)):
        _add_box_product(
            m, ifc_class="IfcCableCarrierSegment", name=name, origin=(ox, 8.0, 3.0),
            size=(3.0, 0.3, 0.1), storey=st, body_ctx=bctx,
            pset_name="Pset_DCM_Routing", pset_props={"Service": "DATA"},
        )
    m.write(str(workdir / "floor_cutouts.ifc"))

    session.exec_calls.clear()
    res = asyncio.run(execute_tool("audit_ifc", {"path": "floor_cutouts.ifc"}, ctx))
    assert not res.is_error
    d = json.loads(res.text)
    cl = d["clashes"]
    assert cl["authority"] == "task_container_ifcclash"
    assert cl["container_check"]["excused_floor_penetrations"] >= 1
    assert cl["excused_floor_penetration_count"] >= 1
    hard_names = [{p["a"]["name"], p["b"]["name"]} for p in cl["container_hard_clashes"]]
    assert hard_names == [{"RACK-A01", "ACCESS FLOOR PANELS"}]
    assert cl["total_clashes"] == 1
    assert d["verdicts"]["mesh_contacts"] == "FAIL"
    assert d["status"] == "fail"
    # The ifcclash script ran in the TASK container (exec) and cleaned up its temp file
    assert any("_ifcclash_" in cmd for cmd, _ in session.exec_calls)
    assert not list(Path("/tmp").glob(".aegis_ifcclash_*.py"))

    # Fallback (task image without ifcopenshell / script unavailable) -> serve-side policy,
    # where floor cut-outs stay excused and same-service flush joints stay advisory.
    monkeypatch.setattr(cad_mod, "_CONTAINER_CLASH_SCRIPT_PATH", Path("/nonexistent/aegis_check.py"))
    res_fb = asyncio.run(execute_tool("audit_ifc", {"path": "floor_cutouts.ifc"}, ctx))
    fb = json.loads(res_fb.text)
    assert fb["clashes"]["authority"] == "serve_trianglebvh_fallback"
    assert fb["clashes"]["excused_floor_penetration_count"] >= 1
    assert fb["clashes"]["mep_coplanar_touch_count"] == 0
    assert fb["clashes"]["hard_clash_count"] == 1  # rack sunk 10 mm into floor
    assert fb["status"] == "fail"
    assert list(scratch.iterdir()) == []


def test_v3_tool_worker_cwd_isolation_from_stale_aegis_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#269: a stale `aegis/` package in the caller's cwd must never shadow the worker module."""
    from aegis.tool_worker import run_in_worker, shutdown_tool_worker

    stale = tmp_path / "stale_cwd"
    (stale / "aegis").mkdir(parents=True)
    (stale / "aegis" / "__init__.py").write_text("# stale package without tool_worker\n")
    monkeypatch.chdir(stale)
    shutdown_tool_worker()  # force a fresh spawn from the stale cwd
    try:
        assert asyncio.run(run_in_worker("math:sqrt", 81.0, timeout_sec=20.0)) == pytest.approx(9.0)
    finally:
        shutdown_tool_worker()


# ---------------------------------------------------------------------------
# 13. AEGIS-PLE v3.1 (#304): clause / table / IFC-Pset / schedule-level register coverage
# ---------------------------------------------------------------------------


def _build_clause_workspace(workdir: Path) -> None:
    """Synthetic governing documents carrying numeric requirements in clauses, tables, Psets, schedules."""
    (workdir / "project/criteria").mkdir(parents=True)
    (workdir / "project/vendor").mkdir(parents=True)
    (workdir / "project/cost").mkdir(parents=True)
    (workdir / "project/model").mkdir(parents=True)

    pdf = pymupdf.open()
    pg = pdf.new_page(width=612, height=792)
    lines = [
        "6 SEISMIC DESIGN",
        "6.1 Anchorage",
        "Wall anchorage force shall be Fp = 0.4 SDS ka Ie Wp with ka = 1.2.",
        "6.2 Deflection",
        "Maximum diaphragm deflection shall not exceed 0.75 in.",
        "Table 4 Deck capacity: Sn = 1,240 plf",
    ]
    for i, ln in enumerate(lines):
        pg.insert_text((72, 80 + 28 * i), ln, fontsize=10)
    pdf.save(str(workdir / "project/criteria/SDC-9_Design_Criteria.pdf"))
    pdf.close()

    d = docx.Document()
    d.add_heading("5 Design Values", level=1)
    d.add_paragraph("Resistance factor φ = 0.75 shall be used for tie-down anchors.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text = "Item"
    t.cell(0, 1).text = "Unit cost"
    t.cell(1, 0).text = "Chord steel"
    t.cell(1, 1).text = "$2.85/lb"
    d.save(str(workdir / "project/vendor/CAT-77_Connector_Catalogue.docx"))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["Item", "Amount"])
    ws.append(["Capital cap (not to exceed)", 395000])
    ws.append(["Contingency", "10%"])
    wb.save(str(workdir / "project/cost/COST-12_Cost_Plan.xlsx"))

    m = ifcopenshell.api.run("project.create_file", version="IFC4")
    proj = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcProject", name="P")
    ifcopenshell.api.run("unit.assign_unit", m, length={"is_metric": True, "raw": "MILLIMETERS"})
    st = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcBuildingStorey", name="L1")
    ifcopenshell.api.run("aggregate.assign_object", m, relating_object=proj, products=[st])
    for i in range(5):
        w = ifcopenshell.api.run("root.create_entity", m, ifc_class="IfcWall", name=f"PANEL-{i}")
        ifcopenshell.api.run("spatial.assign_container", m, relating_structure=st, products=[w])
        p1 = ifcopenshell.api.run("pset.add_pset", m, product=w, name="Pset_PrecastPanel")
        ifcopenshell.api.run("pset.edit_pset", m, pset=p1, properties={"ParapetTopElevation": 10972.8})
        p2 = ifcopenshell.api.run("pset.add_pset", m, product=w, name="Pset_WallCommon")
        ifcopenshell.api.run("pset.edit_pset", m, pset=p2, properties={"Width": 2400.0 + 300.0 * i})
    m.write(str(workdir / "project/model/MODEL-1_Federated.ifc"))


_CLAUSE_REGISTER_CSV = (
    "document,clause,value\n"
    "SDC-9 Design Criteria,§6.2,Maximum diaphragm deflection 0.75 in\n"
    "SDC-9 Design Criteria,Table 9,Deck Sn = 1240 plf\n"
    "SDC-9 Design Criteria,§6.2,Max drift ratio 0.025\n"
    "CAT-77 Connector Catalogue,§5,Chord steel unit cost $2.85/lb\n"
)


def _assert_clause_findings(res: dict[str, Any]) -> None:
    cc = res["clause_coverage"]
    assert cc is not None and cc["scanned_documents"] == 4
    advisory = cc["advisory_uncited_candidates"]
    ifc_psets = cc["uncovered_ifc_psets"]
    assert len(advisory) <= 15
    assert all(c["kind"] != "ifc_pset" for c in advisory)
    flat = [(c["source"], " ".join(c["values"]), c["kind"]) for c in advisory]

    def _has(src_part: str, val: str) -> bool:
        return any(src_part in s and val in v for s, v, _ in flat)

    # Missing requirements inside an already-cited document (clause-level, not document-level!)
    assert _has("SDC-9", "1.2")  # ka = 1.2 in 6.1
    assert _has("CAT-77", "0.75")  # resistance factor phi = 0.75 (doc cited for unit cost only)
    # Schedule governing value in advisory list + IFC property-set in dedicated uncovered_ifc_psets
    assert _has("COST-12", "395000")
    assert cc["uncovered_ifc_pset_count"] >= 1
    assert any("MODEL-1" in c["source"] and "10972.8" in " ".join(c["values"]) for c in ifc_psets)
    # Per-element Pset attribute (5 distinct widths) is NOT a governing single value
    assert not any("Width" in c["snippet"] for c in ifc_psets + advisory)
    # Covered values never reported
    assert not _has("SDC-9", "1240")
    assert not _has("CAT-77", "2.85")
    assert not any(s.endswith("SDC-9_Design_Criteria.pdf") and v.startswith("0.75") for s, v, _ in flat)
    # Citation verification
    sev = {(m["cited_clause"], m["severity"]) for m in cc["citation_mismatches"]}
    assert ("Table 9", "section_not_found") in sev
    assert ("§6.2", "value_unverified") in sev
    assert cc["high_precision_mismatch_count"] >= 1
    assert cc["elapsed_s"] < 10.0
    assert res["status"] == "warn"
    assert any("IFC Pset_*" in i for i in res["issues"])
    assert any("high-precision citation mismatch" in i for i in res["issues"])


def test_v31_clause_level_register_coverage_local_mode(tmp_path: Path) -> None:
    from aegis.tools.register_audit import audit_constraint_register_local

    workdir = tmp_path / "task"
    _build_clause_workspace(workdir)
    reg = tmp_path / "constraint_register.csv"
    reg.write_text(_CLAUSE_REGISTER_CSV, encoding="utf-8")
    res = audit_constraint_register_local(str(reg), str(workdir), max_rows=50)
    _assert_clause_findings(res)

    # clause_scan=False keeps the v3.0 document-level behaviour
    res_doc = audit_constraint_register_local(str(reg), str(workdir), max_rows=50, clause_scan=False)
    assert res_doc["clause_coverage"] is None

    # Completing all governing docs + IFC Psets + valid citations yields status=="pass" even when
    # non-blocking prose advisory_uncited_candidates (e.g. COST-12 Contingency 10%) remain!
    reg_clean = tmp_path / "constraint_register_clean.csv"
    reg_clean.write_text(
        "document,clause,value\n"
        "SDC-9 Design Criteria,§6.2,Maximum diaphragm deflection 0.75 in\n"
        "SDC-9 Design Criteria,Table 4,Deck Sn = 1240 plf\n"
        "SDC-9 Design Criteria,§6.1,Wall anchorage ka = 1.2\n"
        "CAT-77 Connector Catalogue,§5,Chord steel unit cost $2.85/lb\n"
        "CAT-77 Connector Catalogue,§5,Tie-down resistance factor phi = 0.75\n"
        "COST-12 Cost Plan,Budget,Capital cap 395000 USD\n"
        "MODEL-1 Federated model,Pset_PrecastPanel,Parapet top elevation 10972.8 mm\n",
        encoding="utf-8",
    )
    res_clean = audit_constraint_register_local(str(reg_clean), str(workdir), max_rows=50)
    cc_clean = res_clean["clause_coverage"]
    assert res_clean["status"] == "pass", res_clean["issues"]
    assert cc_clean["uncovered_ifc_pset_count"] == 0
    assert cc_clean["high_precision_mismatch_count"] == 0
    assert len(cc_clean["advisory_uncited_candidates"]) >= 1  # Contingency 10% is advisory only
    vals = " ".join(" ".join(c["values"]) for c in cc_clean["advisory_uncited_candidates"])
    for v in ("1.2", "395000", "10972.8"):
        assert v not in vals


def test_v31_clause_level_register_coverage_via_tool_handler(env: Any) -> None:
    """End-to-end over the WS mock: docs are fetched from the 'task container' into serve scratch."""
    session, ctx, workdir, scratch = env
    _build_clause_workspace(workdir)
    (workdir / "output").mkdir()
    (workdir / "output/constraint_register.csv").write_text(_CLAUSE_REGISTER_CSV, encoding="utf-8")
    res = asyncio.run(
        execute_tool("audit_constraint_register", {"path": "output/constraint_register.csv"}, ctx)
    )
    assert not res.is_error, res.text[:500]
    data = json.loads(res.text)
    _assert_clause_findings(data)
    assert res.metadata["uncovered_ifc_psets"] >= 1
    assert res.metadata["advisory_uncited_candidates"] >= 3
    assert list(scratch.iterdir()) in ([], [scratch / ws_mod.FILE_CACHE_DIRNAME])
    ws_mod.clear_file_cache(ctx.scratch_dir)


def test_v31_numeric_extraction_ignores_identifiers() -> None:
    from aegis.tools._clause_scan import extract_numbers

    vals = [v for v, _ in extract_numbers("Per §6.2.3 and Table 4-1 of EOR-DC-RD-01 Rev 2 (2026-07-14), pf = 43.66 psf")]
    assert vals == [43.66]
    money = extract_numbers("Capital cap $395k; chord steel $2.85/lb")
    assert (395000.0, "$") in money and any(abs(v - 2.85) < 1e-9 for v, _ in money)
    assert extract_numbers("Provide 2 anchors per panel in 2026") == []
    assert [v for v, _ in extract_numbers("phi = 0.75; R = 3")] == [0.75, 3.0]


def test_v31_value_cited_to_other_document_is_a_citation_mismatch(tmp_path: Path) -> None:
    """A governing value carried only by rows citing a document that lacks it is not silently 'covered'."""
    from aegis.tools.register_audit import audit_constraint_register_local

    workdir = tmp_path / "task"
    _build_clause_workspace(workdir)
    reg = tmp_path / "constraint_register.csv"
    # 395000 lives in COST-12 (schedule), 10972.8 in MODEL-1 (Pset) -- both attributed to SDC-9 here.
    reg.write_text(
        _CLAUSE_REGISTER_CSV
        + "SDC-9 Design Criteria,§6.1,Capital cap 395000 USD\n"
        + "SDC-9 Design Criteria,§6.1,Parapet top elevation 10972.8 mm\n",
        encoding="utf-8",
    )
    res = audit_constraint_register_local(str(reg), str(workdir), max_rows=50)
    cc = res["clause_coverage"]
    other = [m for m in cc["citation_mismatches"] if m["severity"] == "value_cited_to_other_doc"]
    assert cc["citation_value_other_doc_count"] == len(other) >= 1
    assert any(
        m["value"] == "395000" and "COST-12" in m["source_document"] and m["cited_clause"] == "§6.1"
        for m in other
    )
    assert all("SDC-9" in m["cited_source"] for m in other)
    assert res["status"] in ("warn", "fail")

    # Correct attribution clears the finding.
    reg_ok = tmp_path / "constraint_register_ok.csv"
    reg_ok.write_text(
        _CLAUSE_REGISTER_CSV
        + "COST-12 Cost Plan,Budget,Capital cap 395000 USD\n"
        + "MODEL-1 Federated model,Pset_PrecastPanel,Parapet top elevation 10972.8 mm\n",
        encoding="utf-8",
    )
    cc_ok = audit_constraint_register_local(str(reg_ok), str(workdir), max_rows=50)["clause_coverage"]
    assert cc_ok["citation_value_other_doc_count"] == 0


def test_v31_secondary_cross_ref_and_json_metadata_skip(tmp_path: Path) -> None:
    """Row citing DocA while text explicitly references primary workspace DocB triggers secondary_cross_ref; JSON metadata.* skipped."""
    from aegis.tools.register_audit import audit_constraint_register_local

    workdir = tmp_path / "task"
    _build_clause_workspace(workdir)
    (workdir / "project/criteria/HAZ-01_Hazard.json").write_text(
        json.dumps(
            {
                "response": {
                    "data": {"sds": 0.407},
                    "metadata": {"pgadFloor": 0.53, "pgadPercentileFactor": 1.0},
                }
            }
        ),
        encoding="utf-8",
    )
    reg = tmp_path / "constraint_register.csv"
    reg.write_text(
        "document,clause,value,notes\n"
        "SDC-9 Design Criteria,§6.2,Maximum diaphragm deflection 0.75 in,Primary criteria\n"
        "SDC-9 Design Criteria,§6.1,Tie-down factor phi = 0.75,Quoted per CAT-77 §5\n"
        "SDC-9 Design Criteria,§6.1,Wall anchorage ka = 1.2,Supersedes COST-12 draft\n"
        "CAT-77 Connector Catalogue,§5,Chord steel unit cost $2.85/lb,Vendor rate\n"
        "COST-12 Cost Plan,Budget,Capital cap 395000 USD,Budget ceiling\n"
        "MODEL-1 Federated model,Pset_PrecastPanel,Parapet top elevation 10972.8 mm,Model datum\n"
        "HAZ-01 Hazard,data,SDS = 0.407,Site hazard\n",
        encoding="utf-8",
    )
    res = audit_constraint_register_local(str(reg), str(workdir), max_rows=50)
    cc = res["clause_coverage"]
    # JSON metadata.* keys must never appear in advisory_uncited_candidates
    assert not any("metadata" in c["section"].lower() for c in cc["advisory_uncited_candidates"])
    # Secondary cross-ref flags row 3 ("per CAT-77 §5" under SDC-9) but NOT row 4 ("Supersedes COST-12")
    xrefs = [m for m in cc["citation_mismatches"] if m["severity"] == "secondary_cross_ref"]
    assert cc["citation_secondary_cross_ref_count"] == 1
    assert len(xrefs) == 1
    assert xrefs[0]["row"] == 3
    assert "CAT-77" in xrefs[0]["referenced_workspace_doc"]
    assert "SDC-9" in xrefs[0]["cited_source"]
    assert res["status"] == "warn"
    assert any("secondary_cross_ref" in i for i in res["issues"])
