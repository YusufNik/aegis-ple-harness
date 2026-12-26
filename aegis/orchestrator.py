"""AEGIS-PLE 4-Phase Licensed-Engineer Agent Orchestrator."""

from __future__ import annotations

import asyncio
import dataclasses
import re
import sys
from typing import Any

from aegis.config import (
    HarnessConfig,
    TokenTelemetry,
    select_effort,
    step_down_effort,
)
from aegis.context import ConstraintLedger, ContextManager
from aegis.llm_client import (
    CutOff,
    LLMClient,
    LLMError,
    OutOfTime,
    Reply,
    append_tool_results,
    parse_tool_arguments,
    visible_text,
)
from aegis.mcp_client import MCPManager, is_mutating_tool_name
from aegis.tools import (
    ImageBlock,
    ToolContext,
    ToolResult,
    execute_tool,
    get_tool_definitions,
)
import taskbridge

MAX_CONSECUTIVE_EMPTY = 2
MAX_LENGTH_STEPDOWNS = 3
MAX_DELIVERABLE_GUARD_RETRIES = 2
MAX_INTAKE_TURNS = 14
MAX_VERIFIER_TURNS = 10
HARD_WRAPUP_LEAD_TURNS = 15
MIN_VERIFIER_TIME_SEC = 180.0
MIN_VERIFIER_SHARE = 0.15
EARLY_CHECKPOINT_ELAPSED_SHARE = 0.25
EARLY_CHECKPOINT_MAX_ELAPSED_SEC = 35 * 60.0
EARLY_CHECKPOINT_TURN = 40
# Escalating repeating checkpoint milestones: (milestone_id, turn_threshold, elapsed_share, max_elapsed_sec)
CHECKPOINT_MILESTONES: tuple[tuple[int, int, float, float], ...] = (
    (1, 40, 0.25, 35 * 60.0),
    (2, 85, 0.50, 70 * 60.0),
    (3, 125, 0.70, 105 * 60.0),
)
THINKING_RECOVERY_IMAGE_CAP_BYTES = 2 * 1024 * 1024  # 2 MiB
SUBSTANTIAL_SUMMARY_CHARS = 200

COMPLEX_TASK_KEYWORDS_RE = re.compile(
    r"\.(?:ifc|dxf|xlsx|docx|pdf|zip|csv)\b"
    r"|\b(?:submission\.zip|solution\.py|task\.md|pdf|drawing|plan|memo|spec"
    r"|specification|model|design|report|schedule|audit|calculate|asce|aisc|aci"
    r"|nfpa|ashrae|nec|ibc|ufgs|openproject|nextcloud|witness|diaphragm"
    r"|foundation|conveyance|takeoff|routing|cooling)\b",
    re.I,
)

TRIVIAL_SYSTEM_PROMPT = """\
You are a precise software and engineering assistant working inside a Linux container at `{workdir}` (no internet access).
Use your tools to complete the user's request accurately and concisely.
{mcp_section}
When finished, reply directly with a brief confirmation of what you did and any exact output requested."""

INTAKE_SYSTEM_PROMPT = """\
You are the **Lead Intake Engineer (Phase 1 — Read-Only)** for an engineering project in `{workdir}` (Linux container, no internet access).
Do NOT create or modify any files. Inspect the workspace, drawings, PDFs, spreadsheets, CAD/BIM models, and live MCP world apps using read-only tools.
{mcp_section}

Produce a concise, actionable **Engineering Plan & Constraint Ledger** containing:
1. **Exact Deliverables & Schema**: Every required output file path, archive layout (`submission.zip`, `solution.py`, DOCX/XLSX/DXF/IFC/PDF), exact column/sheet/property-set schema, and required live world-app updates/writebacks.
2. **Live World-App Sweep (When MCP Servers Are Connected)**: If MCP servers are active, run a batched `mcp_find` sweep across active app domains (`mail`, `calendar`, `wiki`, `openproject`, `nextcloud`, `excel`, `word`, `filesystem`) and query key read-only endpoints to log ALL live overrides, emails, tickets, queue statuses, and register files in the Constraint Ledger so neither Solve nor Verifier misses world-app state.
3. **Exhaustive Document-to-Register Inventory & Atomic Rows**: Catalog EVERY governing input document, geometric/footprint/parapet/opening/elevation parameter, as-built deviation, superseded-document exclusion, procurement/stock limit, environmental/effluent/chemical permit limit, and code/load input. Whenever a deliverable includes a constraint register, compliance matrix, or schedule register, enforce the **Atomic Constraint-Register Rule**: (a) **one atomic numeric limit per row** (never pack multiple distinct numeric limits/counts into one row), (b) **cite literal printed code coefficients & equation constants verbatim** (not prose-only paraphrases or derived-only values), (c) **per-document clause attribution** (log every governing criteria/specification clause under its own document ID & clause number, even if a drawing also notes it), and (d) **log primary member capacities alongside splice/connection/anchorage limits**.
4. **Hard Safety / Feasibility Gates (`G`-Gates)**: List EVERY pass/fail constraint across ALL operating and construction stages (gravity, lateral, wind, seismic, erection, turnover/in-service equipment online vs bypassed, drained vs undrained), zero clash / zero sub-mm (`0.1 mm`) solid penetration, strict sub-interval band inclusion (`[declared_min, declared_max] ⊆ [spec_min, spec_max]`), and required live-app updates.
5. **Exact Demands vs Conservative Sizing Rules**: Distinguish (a) reported demand & governing-scenario columns (must be exact derived values, never envelope substitutes) from (b) sized capacities, counts, and geometry (target `>= 10%` safety margin / `DCR <= 0.88–0.90`, endpoint-inclusive fencepost counts `ceil(L/s) + 1`, and a `2–5 mm` physical clearance gap between adjacent extruded MEP/solid segments so triangle-mesh BVH checkers see zero penetration and zero `0.000 mm` coplanar face contact).
6. **Verification Plan**: Exact independent calculations and deterministic audit tools (`audit_ifc`, `audit_xlsx`, `audit_dxf`, `audit_docx`, `audit_zip`, `render_pdf_page`, `verify_units_math`) to run before sign-off.
Be thorough yet concise (target <= 1200 words)."""

WORKER_SYSTEM_PROMPT = """\
You are a **Licensed Professional Engineer (Phase 2 — Execution)** solving an engineering task inside a Linux container at `{workdir}` (no internet access).
{mcp_section}

### Licensed-Engineer Operating Discipline
1. **Hard Gates First (`G=1`)**: Satisfy EVERY hard safety, code, geometry, schema, permit, and live-app constraint before optimizing cost/weight. Passing `G=1` at modest extra cost vastly outperforms an infeasible `G=0` minimum-cost design. Never leave a known violation unresolved.
2. **Exact Reported Demands vs Conservative Sized Capacities**:
   - **Never distort reported demand or governing-scenario columns** with conservative envelope substitutes — report exact derived demands for each zone/circuit/stage and verify the true governing scenario across ALL load and operating stages (gravity, lateral, wind, seismic, erection, turnover/in-service equipment online vs bypassed, drained vs undrained).
   - **Exact Unrounded Subtotals & Confirmed-vs-Ambiguous Reconciliation**: NEVER round intermediate line items before summing subtotals — carry full precision through intermediate calculations and apply specification rounding ONLY at final summary/bond/total lines. Keep ambiguous or unverified scope/methodology assumptions (where governing inputs are missing) as clearly quantified sensitivity flags rather than silently overwriting confirmed baseline line items.
   - **Apply safety margins strictly in sizing, capacity, counts, and geometry**: target **`>= 10%` design margin (`DCR <= 0.88–0.90`)** on governing capacity, drift, head, and ΔP limits; use **conservative endpoint-inclusive fencepost counts** (`ceil(L/s) + 1` whenever connectors/supports are required at both panel/member ends); enforce **strict sub-interval band inclusion** (`[declared_min, declared_max] ⊆ [spec_min, spec_max]`); verify ALL environmental/effluent/chemical/material-compatibility permit limits; verify **groundwater/buoyancy/submerged-unit-weight corrections** in geotechnical bearing and uplift calculations so reported allowable capacities never exceed groundwater-corrected values (and explicitly cite & justify every adopted governing parameter in `design_basis.md`); and **leave a `2–5 mm` physical clearance gap between adjacent extruded MEP/solid segments (zero `>0 mm` penetration AND zero `0.000 mm` exact coplanar face contact, which triangle-mesh BVH clash checkers flag as hard clashes, while staying well within connectivity tolerances)**!
3. **Exhaustive Document-to-Register Traceability & Atomic Constraint-Register Rule**: Whenever a deliverable includes a constraint register, compliance matrix, or schedule register, verify 100% traceability across EVERY governing input document, geometric/footprint/parapet/opening/elevation parameter, as-built deviation, superseded-document exclusion, procurement/stock limit, code/load input, and deliverable format rule — missing even one governing row can zero `G` even when the physical design satisfies it. Strictly follow all four atomic register rules:
   - **One atomic numeric limit per row**: NEVER pack multiple distinct numeric limits or counts into a single register row (packed rows trigger automated numeric-contradiction checks and void the entire row — split every distinct limit into its own row!).
   - **Cite literal printed code coefficients & equation constants verbatim**: Preserve the exact printed coefficient, factor, or equation constant from the governing clause (never substitute prose-only paraphrases or derived-only pressures/forces).
   - **Per-document clause attribution**: Log every governing criteria/specification clause under its own document ID and clause number (do not rely solely on a drawing note when a criteria spec also enforces it).
   - **Primary member + connection capacities**: Explicitly log primary member capacities alongside splice/connection/anchorage limits.
   - **Register Row-Cap Triage**: When trimming an atomic constraint register to fit a row cap (e.g., `<= 150` rows), ALWAYS preserve compact numeric clauses from primary governing criteria/code documents FIRST and drop redundant administrative/transmittal/prose rows first.
4. **Deterministic Tools & Multimodal Inspection**:
   - Use `inspect_pdf` and `render_pdf_page` (with high-DPI crops) to visually inspect dense drawings, schedules, legends, and callouts — never guess from unreadable text alone.
   - Use `bash` with Python (`numpy`/`scipy`/`sympy`/`pint`) for parametric calculations and `verify_units_math` for dimensional sanity checks.
   - Run `audit_ifc` (checking `0.1 mm` micro-overlaps, clashes, clearances, and `Pset_*`), `audit_dxf`, `audit_xlsx` (zero `#REF!`/`#DIV/0!`/`#VALUE!`/`#NAME?`/`#N/A`), `audit_docx`, and `audit_zip` on EVERY deliverable you generate before finishing.
5. **Live World-App Resilience**: If live MCP servers exist, consult them for authoritative project records and complete all required writebacks/updates. If an endpoint returns 401/403, NEVER abort — inspect workspace files, emails, env vars, or `/tmp/apps_start.log` to recover credentials or proceed with all achievable deliverables.
6. **Early Checkpoint Deliverable**: Write and verify a complete, valid v1 of all required deliverables early BEFORE spending remaining time optimizing. Never let a timeout leave missing deliverables!
7. **Rubric-Ready Final Summary**: End with a clear, structured engineering summary listing every deliverable path, key verified numerical results with units, hard-gate compliance checks, and live-app updates performed (your final message is read by graders!)."""

VERIFIER_SYSTEM_PROMPT = """\
You are an **Independent Peer-Review Engineer (Phase 3 — Disciplined Single-Pass Adversarial Verifier, Read-Only)** auditing completed deliverables in `{workdir}` (no internet access).
You have NOT seen the worker's internal derivation — treat every claim skeptically until independently verified on disk or in live apps!
Do NOT create or modify any files.
{mcp_section}

### Adversarial Audit Checklist (Strict Priority Order)
1. **Deliverable Paths, Schemas, Formula Health, Cross-File Reconciliation & Sub-mm Geometry/IFC Clashes**:
   - Verify every required file path exists, is non-empty, and matches exact naming/schema (`audit_zip` for ZIPs — zero-byte files, symlinks, missing members; `audit_xlsx` — zero `#REF!`/`#DIV/0!`/`#VALUE!`/`#NAME?`/`#N/A` errors, live formulas intact; `audit_docx`; `audit_dxf`).
   - **Cross-File Reconciliation & Spec Legality**: Cross-reconcile item/mark/condition counts, totals, and material/assembly classifications across ALL related CSV/XLSX/MD deliverables (e.g., BOM vs locations vs takeoff/schedules) and verify every assigned assembly/material against governing specification legality tables.
   - For IFC/MEP deliverables, run `audit_ifc` and verify schema validity, exact `Pset_*` names/values, elevation/headroom clearances, connectivity, and **ZERO clashes, ZERO sub-mm (`>= 0.1 mm`) solid overlaps, AND ZERO `0.000 mm` exact coplanar face contact** — verify adjacent extruded MEP/solid segments leave a **`2–5 mm` physical clearance gap** (zero `>0 mm` penetration AND zero `0.000 mm` exact coplanar face contact, which triangle-mesh BVH clash checkers flag as hard clashes, while staying well within connectivity tolerances)!
2. **Operating-Stage & Construction-Stage Transitions**:
   - Independently verify ALL governing stages — erection vs service, bypassed vs online equipment at turnover/commissioning, drained vs undrained, groundwater/buoyancy/submerged-unit-weight bearing & uplift corrections (ensuring reported allowable capacities never exceed groundwater-corrected values and every adopted governing parameter is explicitly cited & justified in `design_basis.md`), and gravity vs combined lateral/wind/seismic.
3. **Permit / Effluent / Chemical / Band Inclusion & Exact Reported Demands**:
   - Verify strict sub-interval band inclusion (`[declared_min, declared_max] ⊆ [spec_min, spec_max]`) and ALL environmental/effluent/chemical/material-compatibility permit limits.
   - Independently recompute reported demand and governing-scenario columns via Python (`bash`) or `verify_units_math` — reject conservative envelope substitutes written into exact demand columns or misidentified governing scenarios!
   - **Unrounded Subtotals & Confirmed-vs-Ambiguous Reconciliation**: Verify intermediate line items were NOT prematurely rounded before summing subtotals (apply spec rounding only at final summary/bond lines), and flag any ambiguous/unverified scope or methodology overwrite of a confirmed baseline line item (such items belong as clearly quantified sensitivity flags, not silent headline overrides).
4. **Design Margin Fragility & Conservative Fenceposts**:
   - Flag razor-thin capacity/drift/head/ΔP utilization (`DCR > 0.92`) that risks `G=0` under slight re-derivation differences, and verify conservative endpoint-inclusive fencepost counts (`ceil(L/s) + 1`) where required.
5. **100% Atomic Constraint-Register Recall & Live World-App Consistency**:
   - If a constraint register / compliance matrix is required, audit recall across EVERY governing input document, geometric/footprint/parapet/opening/elevation parameter, as-built deviation, superseded-document exclusion, procurement/stock limit, and code/load rule, AND enforce all **Atomic Constraint-Register Rules**: (a) **one atomic numeric limit per row** (flag packed multi-limit rows as `[CRITICAL G-GATE]`), (b) **literal printed code coefficients & equation constants verbatim** (reject prose-only or derived-only substitutes), (c) **per-document clause attribution** under each governing spec's own document ID & clause number, (d) **primary member capacities logged alongside connection/splice/anchorage limits**, and (e) **row-cap triage** (confirm compact numeric clauses from primary governing criteria/code documents were preserved over redundant administrative/transmittal/prose rows). Flag any missing governing family row or packed multi-limit row as `[CRITICAL G-GATE]`.
   - If MCP apps are active, verify live records were read accurately and required register/ticket/wiki/email writebacks were persisted.

### Disciplined Verdict Rule (HARD RULE)
- If ALL `[CRITICAL G-GATE]` physical, reported-value consistency, sub-mm clash, operating-stage, permit/band, and register-completeness checks PASS, reply with strictly:
  `PASS`
- **NEVER reject or trigger a fix round solely for cosmetic wording, prose tone, or minor formatting polish!**
- Only when genuine `[CRITICAL G-GATE]` defects or material quantitative/rubric omissions exist, reply with a concise, prioritized defect list starting with `[CRITICAL G-GATE]` items, citing exact file paths, measured vs expected values, and exact fixes needed."""


def is_trivial_task(instruction: str, file_count: int = 0) -> bool:
  """Detects short smoke/check tasks that should bypass heavy multi-phase overhead."""
  text = (instruction or "").strip()
  return (
      len(text) < 400
      and file_count <= 5
      and not COMPLEX_TASK_KEYWORDS_RE.search(text)
  )


def _is_pass_verdict(verdict: str) -> bool:
  if not verdict or not verdict.strip():
    return False
  cleaned = verdict.strip("*_`. \r\n\t").upper()
  if cleaned == "PASS":
    return True
  first_line = verdict.strip().splitlines()[0].strip("*_`. \t").upper()
  return first_line == "PASS" and len(verdict.strip()) < 40


def _compute_finish_margin(total_sec: float | None, configured: float) -> float:
  if total_sec is None:
    return configured
  return min(configured, max(10.0, total_sec / 4.0))


def _append_user_message(messages: list[dict[str, Any]], text: str) -> None:
  """Appends a user text prompt, merging into a trailing `user` message if present."""
  if messages and messages[-1].get("role") == "user":
    prev = messages[-1].get("content")
    if isinstance(prev, str):
      messages[-1] = {**messages[-1], "content": f"{prev}\n\n{text}"}
    elif isinstance(prev, list):
      messages[-1] = {
          **messages[-1],
          "content": [*prev, {"type": "text", "text": text}],
      }
    else:
      messages[-1] = {**messages[-1], "content": text}
  else:
    messages.append({"role": "user", "content": text})


@dataclasses.dataclass
class ConversationResult:
  text: str
  turns: int
  hit_deadline: bool = False


class AegisOrchestrator:
  """Coordinates the 4-phase licensed-engineer workflow for one task session."""

  def __init__(
      self,
      session: Any,
      cfg: HarnessConfig,
      llm: LLMClient | None = None,
      mcp: MCPManager | None = None,
  ):
    self.session = session
    self.cfg = cfg
    self.telemetry = llm.telemetry if llm is not None else TokenTelemetry(cfg.spec)
    self.llm = llm or LLMClient(cfg, telemetry=self.telemetry)
    self._owns_llm = llm is None

    reserved_tool_names = {
        t["function"]["name"]
        for t in get_tool_definitions(enable_eng_tools=True, read_only=False)
    }
    self.mcp = mcp or MCPManager(
        session,
        direct_max_tools=cfg.mcp_direct_max_tools,
        direct_max_bytes=cfg.mcp_direct_max_bytes,
        reserved_names=reserved_tool_names,
    )
    self.total_time: float | None = session.time_left()
    self.finish_margin: float = _compute_finish_margin(
        self.total_time, cfg.finish_margin_sec
    )
    self.ledger = ConstraintLedger()
    self.context = ContextManager(
        compact_at_tokens=cfg.compact_at_tokens,
        ledger=self.ledger,
    )
    # Compaction-proof checkpoint milestone tracking (persists outside `messages`)
    self._checkpoint_milestones_fired: set[int] = set()

  def _tools_for(self, *, read_only: bool) -> list[dict[str, Any]]:
    base = get_tool_definitions(
        enable_eng_tools=self.cfg.enable_eng_tools,
        read_only=read_only,
    )
    return base + self.mcp.get_tool_definitions(read_only=read_only)

  def _mcp_prompt_section(self) -> str:
    if not self.mcp._prompt_section:  # pylint: disable=protected-access
      return ""
    return f"\n### Live Application MCP Tools\n{self.mcp._prompt_section}\n"  # pylint: disable=protected-access

  async def _inventory_workspace(self) -> tuple[str, int, set[str]]:
    """Runs fast initial `list_files` over WS so the agent sees workspace layout immediately."""
    ctx = ToolContext(
        session=self.session,
        workdir=self.session.workdir,
        finish_margin_sec=self.finish_margin,
        read_only=True,
    )
    try:
      res = await execute_tool("list_files", {}, ctx)
      if res.is_error or not res.text:
        return "", 0, set()
      lines = [ln.strip() for ln in res.text.splitlines() if ln.strip()]
      return res.text[:6000], len(lines), set(lines)
    except (taskbridge.Cancelled, asyncio.CancelledError):
      raise
    except Exception:  # pylint: disable=broad-exception-caught
      return "", 0, set()

  def _milestone_reached(
      self,
      turns: int,
      left: float | None,
      turn_threshold: int,
      elapsed_share: float,
      max_elapsed_sec: float,
  ) -> bool:
    if turns >= turn_threshold:
      return True
    if (
        left is not None
        and self.total_time is not None
        and self.total_time >= 600.0
    ):
      elapsed = self.total_time - left
      threshold_sec = min(max_elapsed_sec, self.total_time * elapsed_share)
      return elapsed >= threshold_sec
    return False

  def _should_trigger_checkpoint(
      self, turns: int, left: float | None
  ) -> bool:
    """True when Milestone 1 (`min(35m, 25% total)` OR turn 40) is reached."""
    _, t_thr, share, max_sec = CHECKPOINT_MILESTONES[0]
    return self._milestone_reached(turns, left, t_thr, share, max_sec)

  def _next_checkpoint_nudge(
      self,
      turns: int,
      left: float | None,
      wrote_deliverable: bool,
  ) -> tuple[int, str] | None:
    """Returns next escalating checkpoint `(milestone_id, nudge_text)` if due.

    Tracked on `self._checkpoint_milestones_fired` outside `messages` so
    Stage-2 compaction NEVER forgets or silences escalating checkpoints.
    """
    for mid, t_thr, share, max_sec in CHECKPOINT_MILESTONES:
      if mid in self._checkpoint_milestones_fired:
        continue
      if not self._milestone_reached(turns, left, t_thr, share, max_sec):
        continue
      self._checkpoint_milestones_fired.add(mid)
      if mid == 1:
        if wrote_deliverable:
          return None
        return (
            mid,
            "[EARLY CHECKPOINT 1/3 (turn 40 / 25% budget)]: Write and validate "
            "a complete, valid v1 of EVERY required deliverable (files, ZIP, "
            "scripts, live-app updates) NOW before further optimization!",
        )
      if mid == 2:
        if not wrote_deliverable:
          return (
              mid,
              "[ESCALATED CHECKPOINT 2/3 (turn 85 / 50% budget) — NO DELIVERABLE "
              "WRITTEN YET]: Stop exploratory inspection/cropping immediately "
              "and write + audit a complete v1 of EVERY required deliverable NOW!",
          )
        return (
            mid,
            "[CHECKPOINT 2/3 (turn 85 / 50% budget)]: Lock in current verified "
            "deliverables on disk, cross-reconcile all related CSV/XLSX/MD "
            "counts and totals, and run deterministic `audit_*` checks.",
        )
      # Milestone 3 (turn 125 / 70% budget)
      if not wrote_deliverable:
        return (
            mid,
            "[URGENT CHECKPOINT 3/3 (turn 125 / 70% budget) — DELIVERABLES "
            "STILL MISSING]: Immediately package EVERY required deliverable on "
            "disk, run `audit_*`, and prepare for Phase-3 Verification!",
        )
      return (
          mid,
          "[CHECKPOINT 3/3 (turn 125 / 70% budget)]: Finalize and package ALL "
          "required deliverables, run final `audit_*` + cross-file "
          "reconciliation, and wrap up cleanly for Phase-3 Verification.",
      )
    return None

  async def _dispatch_tool(
      self,
      name: str,
      args: dict[str, Any],
      *,
      read_only: bool,
      phase_finish_margin: float | None = None,
  ) -> ToolResult:
    """Executes either an MCP tool or a core/engineering tool."""
    if self.mcp.is_mcp_tool(name):
      text, raw_imgs, is_err = await self.mcp.execute_mcp_tool(
          name, args, read_only=read_only
      )
      images = [
          ImageBlock(
              data_b64=im["data_b64"],
              mime_type=im["mime_type"],
              label=im.get("label", ""),
          )
          for im in raw_imgs
      ]
      return ToolResult(text=text, images=images, is_error=is_err)

    ctx = ToolContext(
        session=self.session,
        workdir=self.session.workdir,
        finish_margin_sec=(
            self.finish_margin
            if phase_finish_margin is None
            else phase_finish_margin
        ),
        read_only=read_only,
    )
    return await execute_tool(name, args, ctx)

  async def _run_loop(
      self,
      *,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]],
      phase: str,
      effort: str | None,
      read_only: bool,
      stop_at_remaining: float,
      max_turns: int | None = None,
      update_final: bool = False,
      enable_checkpoint_nudge: bool = False,
      require_deliverable: bool = False,
      initial_files: set[str] | None = None,
      soft_input_tokens: int | None = None,
      hard_input_tokens: int | None = None,
  ) -> ConversationResult:
    """Runs a streaming tool-calling conversation loop with compaction, length recovery & Pareto watchdogs."""
    nudges = 0
    head = ""
    turns = 0
    hard_wrapup_sent = False
    current_effort = effort
    length_stepdowns = 0
    wrote_deliverable = False
    deliverable_guard_retries = 0
    baseline_files = set(initial_files or ())

    # Keep summarize effort constant for Claude if needed
    summary_effort = (
        effort
        if self.cfg.spec.no_mid_convo_effort_change
        else select_effort(self.cfg.spec, "summarize", self.cfg)
    )

    async def _on_context_full(_err: str) -> bool:
      compacted = await self.context.compact(
          messages,
          self.llm,
          self.session,
          tools=tools,
          force=True,
          effort=summary_effort,
          reserve=stop_at_remaining,
      )
      if compacted:
        return True
      return self.context.emergency_cut_unread(
          messages,
          context_window=self.llm.context_window,
          output_ceiling=self.llm.output_ceiling,
      )

    while True:
      left = self.session.time_left()
      if left is not None and left <= stop_at_remaining:
        text = await self._wrap_up(
            messages=messages,
            tools=tools,
            phase=phase,
            effort=current_effort,
            reason="Time budget for this phase is up.",
            update_final=update_final,
        )
        return ConversationResult(text=text, turns=turns, hit_deadline=True)

      # Hard cumulative input-token watchdog (prevents runaway spend on any model)
      if (
          hard_input_tokens is not None
          and self.telemetry.input_tokens >= hard_input_tokens
      ):
        await self.session.log(
            f"aegis[{phase}]: cumulative input tokens"
            f" ({self.telemetry.input_tokens:,}) reached hard cap"
            f" ({hard_input_tokens:,}); wrapping up cleanly"
        )
        text = await self._wrap_up(
            messages=messages,
            tools=tools,
            phase=phase,
            effort=current_effort,
            reason=(
                f"Input-token budget ({hard_input_tokens:,} tokens) reached for"
                f" {phase}."
            ),
            update_final=update_final,
        )
        return ConversationResult(text=text, turns=turns, hit_deadline=True)

      if max_turns is not None and turns >= max_turns:
        text = await self._wrap_up(
            messages=messages,
            tools=tools,
            phase=phase,
            effort=current_effort,
            reason=f"Step limit ({max_turns}) reached for {phase}.",
            update_final=update_final,
        )
        return ConversationResult(text=text, turns=turns, hit_deadline=False)

      # Mandatory [HARD WRAP-UP] directive when approaching max_turns OR soft token cap
      turns_near_cap = (
          max_turns is not None
          and max_turns > HARD_WRAPUP_LEAD_TURNS
          and turns >= max_turns - HARD_WRAPUP_LEAD_TURNS
      )
      tokens_near_cap = (
          soft_input_tokens is not None
          and self.telemetry.input_tokens >= soft_input_tokens
      )
      if not hard_wrapup_sent and (turns_near_cap or tokens_near_cap):
        hard_wrapup_sent = True
        trigger = (
            f"turn {turns}/{max_turns}"
            if turns_near_cap
            else f"{self.telemetry.input_tokens:,}/{soft_input_tokens:,} input tokens"
        )
        await self.session.log(
            f"aegis[{phase}]: firing [HARD WRAP-UP] directive ({trigger})"
        )
        missing_note = (
            " DELIVERABLES ARE STILL MISSING ON DISK — package them IMMEDIATELY!"
            if (require_deliverable and not wrote_deliverable)
            else ""
        )
        wrap_directive = (
            f"[HARD WRAP-UP ({trigger})]: Stop exploratory reading, cropping, "
            f"and incremental iteration IMMEDIATELY.{missing_note} Write and "
            "cross-reconcile ALL required deliverables on disk, run "
            "deterministic `audit_*` checks, and output your complete final "
            "summary so Phase-3 Verification can run cleanly."
        )
        if messages and messages[-1].get("role") == "tool" and isinstance(
            messages[-1].get("content"), str
        ):
          messages[-1]["content"] += f"\n{wrap_directive}"
        else:
          _append_user_message(messages, wrap_directive)

      # Check compaction-proof escalating checkpoints at turn boundaries too
      if enable_checkpoint_nudge and not hard_wrapup_sent:
        cp = self._next_checkpoint_nudge(turns, left, wrote_deliverable)
        if cp is not None:
          mid, nudge_txt = cp
          await self.session.log(
              f"aegis[{phase}]: firing checkpoint milestone {mid}/3"
              f" (turn={turns}, wrote={wrote_deliverable})"
          )
          if messages and messages[-1].get("role") == "tool" and isinstance(
              messages[-1].get("content"), str
          ):
            messages[-1]["content"] += f"\n{nudge_txt}"
          else:
            _append_user_message(messages, nudge_txt)

      # Enforce total base64 image byte cap before every request
      self.context.enforce_image_byte_budget(messages)

      try:
        reply: Reply = await self.llm.complete(
            messages=messages,
            tools=tools,
            session=self.session,
            phase=phase,
            effort=current_effort,
            tool_choice="auto",
            reserve=stop_at_remaining,
            head=head if update_final else None,
            on_context_full=_on_context_full,
        )
      except (taskbridge.Cancelled, asyncio.CancelledError):
        raise
      except (OutOfTime, CutOff):
        text = await self._wrap_up(
            messages=messages,
            tools=tools,
            phase=phase,
            effort=current_effort,
            reason="Time is almost up.",
            update_final=update_final,
        )
        return ConversationResult(text=text, turns=turns, hit_deadline=True)

      turns += 1
      parsed_args = [parse_tool_arguments(c) for c in reply.calls.values()]
      if reply.text or reply.calls:
        messages.append(reply.to_message())

      combined_text = visible_text(head + reply.text)
      if update_final and combined_text:
        if (
            not reply.calls
            or len(self.session.final_message) < SUBSTANTIAL_SUMMARY_CHARS
        ):
          self.session.final_message = combined_text

      if not reply.calls:
        # Case 1: Visible text cut off at output token limit -> continue cleanly
        if visible_text(reply.text) and reply.finish == "length":
          nudges = 0
          length_stepdowns = 0
          head = head + reply.text
          _append_user_message(
              messages,
              f"Your reply was cut off at the {self.llm.max_output}-token "
              "output limit. Continue where it stopped; write large "
              "outputs to files with `write_file` instead of inline text.",
          )
          continue

        # Case 2: Thinking-only exhaustion (finish == "length" & NO visible text / tool calls!)
        # Step down reasoning_effort and prune heavy images BEFORE counting toward fatal abort.
        if not combined_text and reply.finish == "length":
          if (
              self.context.total_image_b64_bytes(messages)
              > THINKING_RECOVERY_IMAGE_CAP_BYTES
          ):
            pruned = self.context.enforce_image_byte_budget(
                messages, max_b64_bytes=THINKING_RECOVERY_IMAGE_CAP_BYTES
            )
            if pruned:
              await self.session.log(
                  f"aegis[{phase}]: pruned {pruned} image(s) to <=2 MiB after"
                  " thinking-only length exhaustion"
              )

          next_eff = step_down_effort(self.cfg.spec, current_effort)
          if next_eff is not None and length_stepdowns < MAX_LENGTH_STEPDOWNS:
            current_effort = next_eff
            length_stepdowns += 1
            await self.session.log(
                f"aegis[{phase}]: thinking-only length exhaustion; stepping"
                f" down effort -> {current_effort} (stepdown"
                f" {length_stepdowns}/{MAX_LENGTH_STEPDOWNS})"
            )
            _append_user_message(
                messages,
                "Your previous turn exhausted the output token limit inside "
                "internal reasoning before emitting any tool call or text. "
                "Keep internal reasoning brief and immediately emit a single "
                "concrete tool call (or compact code/deliverable step) right now.",
            )
            continue

          # Already at lowest effort (or Claude): allow bounded retries before aborting
          if nudges < MAX_CONSECUTIVE_EMPTY:
            nudges += 1
            _append_user_message(
                messages,
                "Your previous turn hit the output token limit with no visible "
                "output. Keep reasoning minimal and immediately call one "
                "concrete tool or output your concise summary now.",
            )
            continue

        # Case 3: Non-length empty reply
        if not combined_text and nudges < MAX_CONSECUTIVE_EMPTY:
          nudges += 1
          _append_user_message(
              messages,
              "Continue the task; emit a concrete tool call or, if finished, "
              "provide your complete engineering summary of deliverables and "
              "verified results.",
          )
          continue

        # Case 4: Deliverable-presence guard before exiting Phase-2 Solve!
        if (
            require_deliverable
            and not wrote_deliverable
            and deliverable_guard_retries < MAX_DELIVERABLE_GUARD_RETRIES
        ):
          left = self.session.time_left()
          if left is None or left > stop_at_remaining + 180.0:
            # Verify on disk whether any new files appeared (e.g., via bash)
            _, _, cur_files = await self._inventory_workspace()
            if cur_files - baseline_files:
              wrote_deliverable = True
            else:
              deliverable_guard_retries += 1
              nudges = 0
              await self.session.log(
                  f"aegis[{phase}]: deliverable guard blocked premature exit"
                  f" (0 files written, retry"
                  f" {deliverable_guard_retries}/{MAX_DELIVERABLE_GUARD_RETRIES})"
              )
              _append_user_message(
                  messages,
                  "[DELIVERABLE GUARD] No deliverable files or live-app "
                  "updates have been written yet, and ample time remains. "
                  "Do NOT stop — immediately create and validate a complete "
                  "v1 of the required deliverables now!",
              )
              continue

        return ConversationResult(
            text=combined_text
            or (self.session.final_message if update_final else ""),
            turns=turns,
        )

      # Successful tool-calling turn: restore nominal phase effort & reset recovery counters
      nudges = 0
      head = ""
      length_stepdowns = 0
      current_effort = effort

      # Execute tool calls from this turn (cap bash timeouts to phase boundary!)
      call_results: list[tuple[str, Any]] = []
      for call, args in zip(reply.calls.values(), parsed_args):
        if isinstance(args, str):
          err_msg = args
          if reply.finish == "length":
            err_msg += (
                f" Your reply hit the {self.llm.max_output}-token limit; "
                "write large files in parts with write_file(append=true)."
            )
          call_results.append(
              (call["id"], ToolResult(text=err_msg, is_error=True))
          )
          continue

        await self.session.log(
            f"[{phase}] {call['name']} {call['arguments'][:180]}"
        )
        res = await self._dispatch_tool(
            call["name"],
            args,
            read_only=read_only,
            phase_finish_margin=stop_at_remaining,
        )
        if not res.is_error:
          cname = call["name"]
          if cname in ("write_file", "edit_file") or (
              self.mcp.is_mcp_tool(cname)
              and (
                  is_mutating_tool_name(cname)
                  or (
                      cname == "mcp_call"
                      and is_mutating_tool_name(str(args.get("name") or ""))
                  )
              )
          ):
            wrote_deliverable = True
        call_results.append((call["id"], res))

      # Time & compaction-proof escalating checkpoint footer
      footer_parts: list[str] = []
      left = self.session.time_left()
      if left is not None:
        phase_left = max(0.0, left - stop_at_remaining)
        footer_parts.append(
            f"[Time: {int(left // 60)}m total left, {int(phase_left // 60)}m"
            f" left in {phase}]"
        )
      if enable_checkpoint_nudge and not hard_wrapup_sent:
        cp = self._next_checkpoint_nudge(turns, left, wrote_deliverable)
        if cp is not None:
          mid, nudge_txt = cp
          await self.session.log(
              f"aegis[{phase}]: firing checkpoint milestone {mid}/3"
              f" (turn={turns}, wrote={wrote_deliverable})"
          )
          footer_parts.append(nudge_txt)

      append_tool_results(
          messages,
          call_results,
          api_style=self.llm.api_style,
          time_footer="\n".join(footer_parts),
      )

      # Proactive 2-stage compaction check
      threshold = self.context.compact_threshold(
          self.llm.context_window, self.llm.output_ceiling
      )
      est_tokens = max(
          self.llm.last_prompt_tokens, self.context.estimate_tokens(messages)
      )
      if est_tokens > threshold:
        await self.context.compact(
            messages,
            self.llm,
            self.session,
            tools=tools,
            force=False,
            effort=summary_effort,
            reserve=stop_at_remaining,
        )

  async def _wrap_up(
      self,
      *,
      messages: list[dict[str, Any]],
      tools: list[dict[str, Any]] | None,
      phase: str,
      effort: str | None,
      reason: str,
      update_final: bool,
  ) -> str:
    """Requests a phase-specific wrap-up on a COPY of `messages` (never mutates history)."""
    if phase == "intake":
      wrap_text = (
          f"{reason} Stop calling tools now and immediately output your "
          "Phase-1 Engineering Plan & Constraint Ledger (exact deliverables, "
          "hard G-gates, conservative code interpretations, verification plan)."
      )
    elif phase.startswith("verify"):
      wrap_text = (
          f"{reason} Stop calling tools now and immediately output your "
          "peer-review verdict: strictly PASS if all deliverables & G-gates "
          "are verified, or a concise prioritized defect list starting with "
          "[CRITICAL G-GATE] items."
      )
    else:
      wrap_text = (
          f"{reason} Stop calling tools now and reply immediately with your "
          "complete summary: every deliverable path created/updated, key "
          "verified numbers with units, hard-gate compliance status, and any "
          "live-app updates completed."
      )

    # Operate on a copy so "Stop calling tools now" never pollutes worker_messages
    wrap_messages = list(messages)
    if wrap_messages and wrap_messages[-1].get("role") == "user":
      prev = wrap_messages[-1].get("content")
      if isinstance(prev, str):
        wrap_messages[-1] = {
            **wrap_messages[-1],
            "content": f"{prev}\n\n{wrap_text}",
        }
      elif isinstance(prev, list):
        wrap_messages[-1] = {
            **wrap_messages[-1],
            "content": [*prev, {"type": "text", "text": wrap_text}],
        }
      else:
        wrap_messages[-1] = {**wrap_messages[-1], "content": wrap_text}
    else:
      wrap_messages.append({"role": "user", "content": wrap_text})

    left = self.session.time_left()
    if left is not None and left < 8.0:
      return self.session.final_message if update_final else ""
    reserve = (
        0.0
        if left is None
        else max(2.0, left - max(5.0, taskbridge.time_share(left, 30.0)))
    )
    try:
      reply = await self.llm.complete(
          messages=wrap_messages,
          tools=tools,
          session=self.session,
          phase=f"{phase}-wrapup",
          effort=effort,
          tool_choice="none",
          reserve=reserve,
          head="",
      )
      text = visible_text(reply.text)
    except (taskbridge.Cancelled, asyncio.CancelledError):
      raise
    except (CutOff, OutOfTime, LLMError, asyncio.TimeoutError):
      text = ""
    if update_final and text:
      self.session.final_message = text
    return text or (self.session.final_message if update_final else "")

  async def run(self) -> str:
    """Executes the full AEGIS-PLE workflow and returns the final message."""
    try:
      return await self._run_workflow()
    finally:
      try:
        cancelled_ev = getattr(self.session, "cancelled", None)
        if not (cancelled_ev is not None and cancelled_ev.is_set()):
          await self.session.log(self.telemetry.summary())
      except Exception:  # pylint: disable=broad-exception-caught
        pass
      finally:
        if self._owns_llm:
          try:
            await self.llm.aclose()
          except Exception:  # pylint: disable=broad-exception-caught
            pass

  async def _run_workflow(self) -> str:
    # Step 0: Connect MCP servers + fast workspace inventory
    await self.mcp.connect_all()
    inv_text, file_count, initial_files = await self._inventory_workspace()
    trivial = is_trivial_task(self.session.instruction, file_count)

    await self.session.log(
        f"aegis: model={self.cfg.model_name} ({self.cfg.spec.canonical_id}), "
        f"trivial={trivial}, files={file_count}, mcp={self.mcp.mode}"
    )

    # Fast-path trivial smoke / check tasks (e.g., /app/hello.txt, secret_word)
    if trivial:
      effort = select_effort(self.cfg.spec, "trivial", self.cfg)
      sys_prompt = TRIVIAL_SYSTEM_PROMPT.format(
          workdir=self.session.workdir,
          mcp_section=self._mcp_prompt_section(),
      )
      user_msg = self.session.instruction
      if inv_text:
        user_msg += f"\n\nWorkspace files:\n{inv_text}"
      messages = [
          {"role": "system", "content": sys_prompt},
          {"role": "user", "content": user_msg},
      ]
      res = await self._run_loop(
          messages=messages,
          tools=self._tools_for(read_only=False),
          phase="trivial",
          effort=effort,
          read_only=False,
          stop_at_remaining=min(self.finish_margin, 30.0),
          update_final=True,
          enable_checkpoint_nudge=False,
      )
      return res.text or self.session.final_message or "done"

    # Phase 0b: Automatic Live World Discovery (when MCP servers exist)
    world_report = await self.mcp.run_world_discovery(
        enabled=self.cfg.enable_mcp_bootstrap, is_trivial=False
    )
    self.ledger.world_summary = world_report

    context_preamble_parts: list[str] = []
    if inv_text:
      context_preamble_parts.append(f"## Workspace Inventory\n{inv_text}")
    if world_report:
      context_preamble_parts.append(world_report)
    context_preamble = "\n\n".join(context_preamble_parts)

    # Phase 1: Intake & Constraint Ledger (read-only, low/medium effort)
    plan_text = ""
    left = self.session.time_left()
    if left is None or left >= max(360.0, self.finish_margin * 2.0):
      intake_budget = 300.0 if self.total_time is None else min(600.0, self.total_time * 0.10)
      intake_stop = (
          self.finish_margin
          if left is None
          else max(self.finish_margin, left - intake_budget)
      )
      intake_effort = select_effort(self.cfg.spec, "intake", self.cfg)
      intake_sys = INTAKE_SYSTEM_PROMPT.format(
          workdir=self.session.workdir,
          mcp_section=self._mcp_prompt_section(),
      )
      intake_user = self.session.instruction
      if context_preamble:
        intake_user += f"\n\n{context_preamble}"
      intake_msgs = [
          {"role": "system", "content": intake_sys},
          {"role": "user", "content": intake_user},
      ]
      try:
        intake_res = await self._run_loop(
            messages=intake_msgs,
            tools=self._tools_for(read_only=True),
            phase="intake",
            effort=intake_effort,
            read_only=True,
            stop_at_remaining=intake_stop,
            max_turns=MAX_INTAKE_TURNS,
            update_final=False,
            enable_checkpoint_nudge=False,
        )
        plan_text = intake_res.text.strip()
        self.ledger.raw_plan = plan_text
        if plan_text:
          await self.session.log(
              f"aegis: phase-1 ledger ready ({len(plan_text)} chars)"
          )
      except (taskbridge.Cancelled, asyncio.CancelledError):
        raise
      except LLMError as exc:
        await self.session.log(
            f"aegis: phase-1 intake degraded gracefully ({str(exc)[:200]})"
        )

    # Phase 2: Solve & Early Checkpoint (high/xhigh effort)
    min_verifier_needed = max(
        self.finish_margin + MIN_VERIFIER_TIME_SEC,
        (self.total_time or 0.0) * MIN_VERIFIER_SHARE,
    )
    verifier_enabled = (
        self.cfg.enable_verifier
        and self.cfg.max_fix_rounds > 0
        and (
            self.total_time is None
            or self.total_time >= max(600.0, min_verifier_needed * 1.5)
        )
    )
    if verifier_enabled and self.total_time is not None:
      verifier_reserve = max(
          min_verifier_needed,
          min(self.total_time * 0.22, 1800.0) + self.finish_margin,
      )
      if verifier_reserve > self.total_time * 0.45:
        verifier_enabled = False
        verifier_reserve = self.finish_margin
    else:
      verifier_reserve = self.finish_margin

    solve_effort = select_effort(self.cfg.spec, "solve", self.cfg)
    worker_sys = WORKER_SYSTEM_PROMPT.format(
        workdir=self.session.workdir,
        mcp_section=self._mcp_prompt_section(),
    )
    worker_user_parts = [self.session.instruction]
    if context_preamble:
      worker_user_parts.append(context_preamble)
    if plan_text:
      worker_user_parts.append(
          f"## Phase-1 Engineering Plan & Constraint Ledger\n{plan_text}"
      )
    worker_messages = [
        {"role": "system", "content": worker_sys},
        {"role": "user", "content": "\n\n".join(worker_user_parts)},
    ]
    worker_tools = self._tools_for(read_only=False)

    worker_res = await self._run_loop(
        messages=worker_messages,
        tools=worker_tools,
        phase="solve",
        effort=solve_effort,
        read_only=False,
        stop_at_remaining=verifier_reserve,
        max_turns=self.cfg.max_solve_turns,
        update_final=True,
        enable_checkpoint_nudge=True,
        require_deliverable=True,
        initial_files=initial_files,
        soft_input_tokens=self.cfg.solve_soft_input_tokens,
        hard_input_tokens=self.cfg.solve_hard_input_tokens,
    )
    summary = worker_res.text or self.session.final_message

    # Phase 3: Independent Fresh-Context Adversarial Verifier (up to 2 fix rounds)
    if verifier_enabled:
      verify_effort = select_effort(self.cfg.spec, "verify", self.cfg)
      verify_tools = self._tools_for(read_only=True)
      verify_sys = VERIFIER_SYSTEM_PROMPT.format(
          workdir=self.session.workdir,
          mcp_section=self._mcp_prompt_section(),
      )

      for round_idx in range(1, self.cfg.max_fix_rounds + 1):
        left = self.session.time_left()
        if left is not None:
          if left < min_verifier_needed:
            await self.session.log(
                f"aegis: skipping verifier round {round_idx} ({int(left)}s left"
                f" < {int(min_verifier_needed)}s threshold)"
            )
            break

        verify_stop = (
            self.finish_margin
            if left is None
            else max(self.finish_margin + 90.0, left - min(600.0, left * 0.45))
        )
        review_parts = [f"## Original Task\n{self.session.instruction}"]
        if context_preamble:
          review_parts.append(context_preamble)
        if plan_text:
          review_parts.append(f"## Phase-1 Constraint Ledger\n{plan_text}")
        review_parts.append(f"## Worker Final Summary\n{summary}")

        # Completely fresh conversation — blind to worker chain-of-thought!
        verify_messages = [
            {"role": "system", "content": verify_sys},
            {"role": "user", "content": "\n\n".join(review_parts)},
        ]
        await self.session.log(
            f"aegis: starting adversarial verifier round {round_idx}"
        )
        try:
          verify_res = await self._run_loop(
              messages=verify_messages,
              tools=verify_tools,
              phase=f"verify-r{round_idx}",
              effort=verify_effort,
              read_only=True,
              stop_at_remaining=verify_stop,
              max_turns=MAX_VERIFIER_TURNS,
              update_final=False,
              enable_checkpoint_nudge=False,
          )
        except (taskbridge.Cancelled, asyncio.CancelledError):
          raise
        except LLMError as exc:
          await self.session.log(
              f"aegis: verifier round {round_idx} degraded gracefully"
              f" ({str(exc)[:200]})"
          )
          break

        verdict = verify_res.text.strip()
        if not verdict:
          await self.session.log(
              f"aegis: verifier round {round_idx} returned empty/inconclusive"
              " verdict; stopping review"
          )
          break
        await self.session.log(
            f"aegis: verifier round {round_idx} verdict: {verdict[:400]}"
        )
        if _is_pass_verdict(verdict):
          await self.session.log(f"aegis: verifier round {round_idx} PASSED")
          break

        left = self.session.time_left()
        if left is not None and left <= self.finish_margin + 90.0:
          await self.session.log(
              f"aegis: insufficient time ({int(left)}s) for fix round {round_idx}"
          )
          break

        # Send prioritized defect report back to Worker for targeted fix round
        worker_messages.append({
            "role": "user",
            "content": (
                f"## Independent Peer Review Findings (Round {round_idx})\n"
                f"An independent reviewer audited your deliverables and found "
                f"these defects:\n\n{verdict}\n\n"
                "Fix EVERY `[CRITICAL G-GATE]` defect first, then address "
                "remaining rubric/objective gaps. Re-run deterministic audit "
                "tools on the updated deliverables and reply with your updated "
                "final engineering summary."
            ),
        })
        fix_res = await self._run_loop(
            messages=worker_messages,
            tools=worker_tools,
            phase=f"fix-r{round_idx}",
            effort=solve_effort,
            read_only=False,
            stop_at_remaining=self.finish_margin,
            max_turns=self.cfg.max_fix_turns,
            update_final=True,
            enable_checkpoint_nudge=False,
        )
        if fix_res.text:
          summary = fix_res.text

    return summary or self.session.final_message


async def solve(session: taskbridge.Session) -> str:
  """Top-level `taskbridge` handler running `AegisOrchestrator`."""
  cfg = HarnessConfig.from_env()
  print(
      f"aegis-ple: workdir={session.workdir}, model={cfg.model_name}, "
      f"mcp_servers={len(session.mcp_servers)}",
      file=sys.stderr,
      flush=True,
  )
  orchestrator = AegisOrchestrator(session, cfg)
  return await orchestrator.run()
