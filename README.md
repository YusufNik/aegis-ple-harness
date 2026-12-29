# AEGIS-PLE v3.2

An open-source agent harness for Google's **Physical-Engineering's Last Exam (PLE)** competition, targeting `google-cloud/gemini-4-neon` (and portable across Vertex AI, Anthropic, and OpenAI endpoints).

## Provenance & Entrypoints

- **Provenance History (`docs-only`):** Commit `47b8238eb46e809a9353e5a32a2498471c80e4b5` is the frozen `v3.2` code tree recorded in `artifacts/manifest.json`; commit `9ab00a4` packaged `artifacts/` (`29 of 29 dev tasks usable`: `25` `v3.2` runs + `4` earlier `v3.1` non-world runs from `7ede557`: `eor-review-corrections`, `fire-test-validation-memo`, `roof-deck-design`, `seismic-diaphragm-shear`); and subsequent `main` updates (`HEAD`) modify only `README.md`, preserving `ple/kit/artifacts.py` (`DOCS_RE`) `"docs-only"` provenance.
- **Execution Chain (`serve.py` -> `taskbridge.py` -> `aegis/orchestrator.py`):** `submission.yaml` launches `serve.py` (there is no `harness.py`). `serve.py` binds `$PORT` and connects via `taskbridge.py` (PLE v1 WebSocket file/shell/MCP bridge) to `AegisOrchestrator` in `aegis/orchestrator.py`.

## Architecture Overview

AEGIS-PLE runs a four-phase workflow with strict edit ownership over PLE's local WebSocket bridge:

1. **Intake (moderate effort):** Inventories task files, runs Phase-0 Model Context Protocol (MCP) discovery via an on-demand tool catalog (`mcp_find` / `mcp_call` when `> 64` tools are exposed, avoiding `42k–93k` schema tokens per turn), and builds a source-linked checklist.
2. **Solve (high effort, owns edits):** Inspects zoomed PDF/DXF drawing crops, runs unit-checked calculations and deterministic checkers, and saves checkpoints under turn (`160`), input-token (`20M` soft / `28M` hard), and estimated cost (`$14` soft / `$20` hard) watchdogs.
3. **Verify (highest effort, read-only policy):** Audits deliverables in a fresh context without solver scratchpad using clause-level constraint-register and cross-table reconciliation checks, returning a mandatory `VERDICT: PASS/FAIL` with at most one rollback-guarded scoped revision (register-only or full). Dedicated `write_file`/`edit_file` tools are blocked during Verify under a read-only prompt policy (while shell execution remains available without OS-level read-only enforcement); before any fix round, `_snapshot_deliverables` / `_verify_or_rollback_fix` guards against missing, empty, or invalid `.zip` outputs (`0` rollbacks fired in the `29` submitted runs).
4. **Wrap-Up (`_wrap_up`, conditional text fallback):** Existing-output presence checks run directly in `aegis/orchestrator.py`, while `_wrap_up` is a `tool_choice="none"` bounded text fallback triggered inside Verify (`14` tasks) or fix rounds (`2` attempts across `1` task = `15/29` submitted trajectories).

All deterministic engineering checkers run inside an isolated, killable worker subprocess (`aegis/tool_worker.py`) to protect the serve container (2 CPUs, 4 GB RAM) from out-of-memory kills and honor PLE's 10-second cancellation SLA.

## Dev-Set Evaluation Summary (`29 / 29` Tasks)

Packaged in `artifacts/` (`29 of 29` dev tasks usable: `25` runs on frozen `v3.2` + `4` earlier non-world runs on `v3.1`, strict latest-version chronological merge, `0` zeros, `0` errors):

| Cohort | Tasks | AEGIS-PLE | Pi 1.1 Opus 5.5 | Delta | Est. Model $/Task |
|---|---:|---:|---:|---:|---:|
| **Submitted `29/29` Chronological (`gemini-4-neon`)** | **29** | **`0.5673`** | `0.4912` | **`+7.61 pp` (`1.15×`)** | **`$6.86`** (`$198.80`*) |
| — Pure deterministic `checks` (0 LLM judge) | 12 | **`0.5447`** | `0.4136` | **`+13.11 pp` (`1.32×`)** | `$8.57` |
| — Non-World (`12` checks + `5` local Neon-judged) | 17 | **`0.5840`** | `0.4610` | **`+12.31 pp` (`1.27×`)** | `$8.23` |
| — World-MCP (`11` local Neon + `1` Helium regrade†) | 12 | **`0.5436`** | `0.5341` | **`+0.94 pp`** (`38.2M` est. gross schema tok avoided) | **`$4.90`** |
| **Experiment B Frontier (`gemini-helium`, frozen `v3.2`)** | **8** | **`0.5863`** | `0.3839` | **`+20.23 pp` (`1.53×`)** | **`$2.74`** (`$21.90`) |
| **Experiment B Matched `v3.2` (`gemini-helium` vs `gemini-4-neon`)** | **6** | **`0.6831`** | `0.4116` | `0.6831` vs `0.7007` Neon `v3.2` | **`$2.47`** vs `$6.92` |
| **Experiment A Cumulative Ablation (`A0 → A1 → A2`, Neon checks)** | **4** | `0.6944 → 0.6674 → 0.7838` | `0.5021` | **`+8.94 pp` vs `A0` (`+4.65 pp` `v3.2` rep)** | `$6.15 → $7.74 → $6.00` |

*†`fill-compaction-acceptance` (`0.4907`) was regraded with `JUDGE_MODEL=gemini-helium` after 3× Vertex `gemini-4-neon` grader timeouts; the other 16 locally judged tasks were self-judged by `gemini-4-neon`.*

*Caveats, Concentration & Telemetry Reconciliation:*
- **Win/Loss & Zero-Rescue Concentration:** Across all `29` tasks (exact score comparison), AEGIS records **`10W / 4T / 15L`** (`16.45` vs `14.25` points). The `4` rescued baseline zeros supply **`+3.63`** of the `+2.21` net point gain; across the **`25` non-zero Pi tasks**, AEGIS trails Pi by **`-5.70 pp`** (`0.5129` vs `0.5698`).
- **World-MCP Split:** Across all `12` World-MCP tasks (`38.2M` estimated gross schema tokens avoided under full schema injection before catalog lookup overhead), `mode=catalog` incurred **`0` MCP transport errors** and **`9` application-level `isError` tool rejections** (`3` on `solar-supplemental-review`, `6` on `pre-application-capacity-response`). On the `5` Electrical World-MCP tasks (`0.6639` vs `0.4695`), agents executed **`368`** `mcp_find`/`mcp_call` operations across Intake (`99`), Solve (`148`), and Verify (`121`). On the `7` Civil/Mechanical World-MCP tasks (`0.4577` vs `0.5803`), agents executed **`0`** `mcp_find`/`mcp_call` calls and left external project-app records uninspected (even when `footing-settlement-verification` explicitly withheld approval as `NOT VERIFIED`).
- **Helium `6`-Task `v3.2` Match, `5` Non-IFC Checks & Pricing:** On frozen `v3.2`, Helium matches Neon on the `6` shared `v3.2` check tasks (`0.6831 @ $2.47/t` vs `0.7007 @ $6.92/t`), while across the `5` non-IFC deterministic checks in the 8-task Helium cohort, Helium trails Pi (`0.3699` vs `0.4143`). In `aegis/config.py`, runtime budget watchdogs use a conservative `$0.15/M` cached-input rate for `gemini-helium`, whereas analysis telemetry applies the `$0.075/M` list rate.
- **Token-Accounting Reconciliation:** Reported-token 29-task model spend totals **`$198.80` (`$6.86/t`)**, while final `aegis` agent telemetry totals **`$212.09` (`$7.31/t`)** after accounting for `9` interrupted stream attempts.
- **Cross-Model Opus Accounting & World-MCP:** On Claude Opus 5.5 (`v2.2–v2.5`), the `9` latest completed runs score **`0.5170`** vs `0.3321` matched Pi (`$18.10/t`); including `5` `v2.5` API credit-out zeros yields **`0.3304`** vs `0.4004` across `12` latest measured runs. Additionally, Opus `v2.4` completed `engineers-estimate-check` (`0.5652`) using `mode=catalog` (`144` tools, `7` catalog ops), whereas OpenAI ran `0` World-MCP tasks.

## Repository Layout

| Path | Purpose |
|---|---|
| `submission.yaml` | Competition manifest (`model_api: google-cloud/gemini-4-neon`, Python 3.12 venv install, serve command, phase/budget toggles) |
| `serve.py` | WebSocket entrypoint bridging PLE harness protocol (`taskbridge.py`) to `aegis/orchestrator.py` (no `harness.py`) |
| `taskbridge.py` | PLE v1 WebSocket protocol client and file/shell/MCP bridge |
| `requirements.txt` | Pinned manylinux Python 3.12 dependencies (`ifcopenshell`, `pymupdf`, `openpyxl`, `pint`, `scipy`, `shapely`, etc.) |
| `aegis/config.py` | Typed configuration, pricing rates (`$0.15/M` conservative Helium cached watchdog rate), phase budgets, and ablation env toggles |
| `aegis/orchestrator.py` | Four-phase state machine (Intake, Solve, Verify, Wrap-Up), missing/empty/invalid-ZIP rollback guards, and `$14/$20` cost watchdogs |
| `aegis/llm_client.py` | Resilient streaming multi-provider client (Vertex/Google, Anthropic, OpenAI Responses/Chat) with stall step-down and wire-token accounting |
| `aegis/mcp_client.py` | Local MCP bridge with Phase-0 discovery and `mode=catalog` lazy schema lookup (`mcp_find` / `mcp_call`) |
| `aegis/context.py` | Context compaction, thinking-block hygiene, and prompt budget management |
| `aegis/tool_worker.py` | Isolated killable subprocess runner for deterministic engineering checkers |
| `aegis/tools/` | Engineering checkers: `cad_bim.py` + `_ifcclash_container_check.py` (3D BIM mesh clash & EXPRESS), `pdf_vision.py`, `office_audit.py`, `register_audit.py` + `_clause_scan.py`, `reconcile_audit.py`, `workspace.py` |
| `tests/` | Offline unit test suite (`test_core.py`, `test_eng_tools.py` — 56 passing tests) |
| `artifacts/` | Packaged `29 / 29` dev-set deliverables, trajectories, and `manifest.json` (frozen `v3.2` code SHA `47b8238eb46e809a9353e5a32a2498471c80e4b5`) |

## Validation and Reproduction

Run `kit` commands from the `google-research/ple` repository root (`/path/to/ple`), and unit tests from the `aegis-ple` repository root (`/path/to/aegis-ple`):

```bash
# 1. Validate submission.yaml and container egress/build rules (from /path/to/ple)
cd /path/to/ple
uv run python -m kit validate /path/to/aegis-ple

# 2. Verify all 29 dev-set artifacts and docs-only provenance (from /path/to/ple)
cd /path/to/ple
uv run python -m kit artifacts /path/to/aegis-ple

# 3. Run the 56 offline unit tests (from /path/to/aegis-ple via uv or inside plebench-serve)
cd /path/to/aegis-ple
uv run --no-project --python 3.12 --with-requirements requirements.txt python -m pytest -q tests/test_core.py tests/test_eng_tools.py
# Or read-only inside the built plebench-serve container:
# docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/work -v /path/to/aegis-ple:/work:ro -w /work plebench-serve:<tag> /opt/harness/venv/bin/python -m pytest -q -o cache_dir=/tmp/pytest_cache tests/test_core.py tests/test_eng_tools.py

# 4. Live proxy & cancel-test verification (from /path/to/ple; requires MODEL_PROXY_URL and MODEL_PROXY_KEY)
# Prior Dec 27 pass was logged on frozen code commit 47b8238; offline environments leave proxy vars unset.
cd /path/to/ple
uv run python -m kit check /path/to/aegis-ple --cancel-test

# 5. Re-run dev-set comparison without overwriting pinned artifacts/ (requires local proxy; see ple/docs/models.md)
cd /path/to/ple
uv run python eval/run.py /path/to/aegis-ple --trials 1 --no-export
```

## License

Code is licensed under the **Apache License 2.0** (see `LICENSE`).
