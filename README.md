# AEGIS-PLE v3.2

An open-source agent harness for Google's **Physical-Engineering's Last Exam (PLE)** competition, targeting `google-cloud/gemini-4-neon` (and portable across Vertex AI, Anthropic, and OpenAI endpoints).

## Architecture Overview

AEGIS-PLE runs a four-phase workflow with strict edit ownership over PLE's local WebSocket bridge:

1. **Intake (moderate effort):** Inventories task files, runs Phase-0 Model Context Protocol (MCP) discovery via an on-demand tool catalog (`mcp_find` / `mcp_call` when `> 64` tools are exposed, avoiding `42k–93k` schema tokens per turn), and builds a source-linked checklist.
2. **Solve (high effort, owns edits):** Inspects zoomed PDF/DXF drawing crops, runs unit-checked calculations and deterministic checkers, and saves checkpoints under turn (`160`), input-token (`20M` soft / `28M` hard), and estimated cost (`$14` soft / `$20` hard) watchdogs.
3. **Verify (highest effort, read-only):** Audits deliverables in a fresh context without solver scratchpad using clause-level constraint-register and cross-table reconciliation checks, emitting a mandatory `VERDICT: PASS/FAIL` with at most one rollback-guarded scoped revision (register-only or full).
4. **Wrap-Up:** Confirms required output deliverables exist and are non-empty before emitting the final summary.

All deterministic engineering checkers run inside an isolated, killable worker subprocess (`aegis/tool_worker.py`) to protect the serve container (2 CPUs, 4 GB RAM) from out-of-memory kills and honor PLE's 10-second cancellation SLA.

## Dev-Set Evaluation Summary (`29 / 29` Tasks)

Packaged in `artifacts/` (`29 of 29` dev tasks usable: `25` runs on frozen `v3.2` + `4` earlier non-world runs on `v3.1`, strict latest-version chronological merge, `0` zeros, `0` errors):

| Cohort | Tasks | AEGIS-PLE | Pi 1.1 Opus 5.5 | Delta | Est. Model $/Task |
|---|---:|---:|---:|---:|---:|
| **Submitted `29/29` Chronological (`gemini-4-neon`)** | **29** | **`0.5673`** | `0.4912` | **`+7.61 pp` (`1.15×`)** | **`$6.86`** (`$198.80`) |
| — Pure deterministic `checks` (0 LLM judge) | 12 | **`0.5447`** | `0.4136` | **`+13.11 pp` (`1.32×`)** | `$8.57` |
| — Non-World (`12` checks + `5` local Neon-judged) | 17 | **`0.5840`** | `0.4610` | **`+12.31 pp` (`1.27×`)** | `$8.23` |
| — World-MCP (`11` local Neon + `1` Helium regrade†) | 12 | **`0.5436`** | `0.5341` | **`+0.94 pp`** (`38.2M` schema tok saved) | **`$4.90`** |
| **Experiment B Frontier (`gemini-helium`, frozen `v3.2`)** | **8** | **`0.5863`** | `0.3839` | **`+20.23 pp` (`1.53×`)** | **`$2.74`** (`$21.90`) |
| **Experiment A Cumulative Ablation (`A0 → A1 → A2`, Neon checks)** | **4** | `0.6944 → 0.6674 → 0.7838` | `0.5021` | **`+8.94 pp` vs `A0` (`+4.65 pp` `v3.2` rep)** | `$6.15 → $7.74 → $6.00` |

*†`fill-compaction-acceptance` (`0.4907`) was regraded with `JUDGE_MODEL=gemini-helium` after 3× Vertex `gemini-4-neon` grader timeouts; the other 16 locally judged tasks were self-judged by `gemini-4-neon`.*

## Repository Layout

| Path | Purpose |
|---|---|
| `submission.yaml` | Competition manifest (`model_api: google-cloud/gemini-4-neon`, Python 3.12 venv install, serve command, phase/budget toggles) |
| `serve.py` | WebSocket entrypoint bridging PLE harness protocol to `aegis.orchestrator` |
| `taskbridge.py` | PLE v1 WebSocket protocol client and file/shell/MCP bridge |
| `requirements.txt` | Pinned manylinux Python 3.12 dependencies (`ifcopenshell`, `pymupdf`, `openpyxl`, `pint`, `scipy`, `shapely`, etc.) |
| `aegis/config.py` | Typed configuration, pricing rates, phase budgets, and ablation env toggles |
| `aegis/orchestrator.py` | Four-phase state machine (Intake, Solve, Verify, Wrap-Up), rollback guards, and `$14/$20` cost watchdogs |
| `aegis/llm_client.py` | Resilient streaming multi-provider client (Vertex/Google, Anthropic, OpenAI Responses/Chat) with stall step-down and wire-token accounting |
| `aegis/mcp_client.py` | Local MCP bridge with Phase-0 discovery and `mode=catalog` lazy schema lookup (`mcp_find` / `mcp_call`) |
| `aegis/context.py` | Context compaction, thinking-block hygiene, and prompt budget management |
| `aegis/tool_worker.py` | Isolated killable subprocess runner for deterministic engineering checkers |
| `aegis/tools/` | Engineering checkers: `cad_bim.py` + `_ifcclash_container_check.py` (3D BIM mesh clash & EXPRESS), `pdf_vision.py`, `office_audit.py`, `register_audit.py` + `_clause_scan.py`, `reconcile_audit.py`, `workspace.py` |
| `tests/` | Offline unit test suite (`test_core.py`, `test_eng_tools.py` — 56 passing tests) |
| `artifacts/` | Packaged `29 / 29` dev-set deliverables, trajectories, and `manifest.json` |

## Validation and Reproduction

From the `google-research/ple` competition repository:

```bash
# 1. Validate submission.yaml and container egress/build rules
uv run python -m kit validate /path/to/aegis-ple

# 2. Verify all 29 dev-set artifacts (zero missing/empty/refused)
uv run python -m kit artifacts /path/to/aegis-ple

# 3. Run the 56 offline unit tests inside the serve environment
pytest -q tests/test_core.py tests/test_eng_tools.py

# 4. Run full dev-set evaluation (requires local Vertex proxy; see ple/docs/models.md)
uv run python eval/run.py /path/to/aegis-ple --trials 1
```

## License

Code is licensed under the **Apache License 2.0** (see `LICENSE`).
