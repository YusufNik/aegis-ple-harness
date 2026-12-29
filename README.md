# AEGIS-PLE v3.2

An open-source autonomous engineering agent harness for Google's **Physical-Engineering's Last Exam (PLE)** competition, targeting `google-cloud/gemini-4-neon` (and portable across Vertex AI, Anthropic, and OpenAI endpoints).

## Provenance & Entrypoints

- **Provenance History (`docs-only`):** Commit `47b8238eb46e809a9353e5a32a2498471c80e4b5` is the frozen `v3.2` code tree recorded in `artifacts/manifest.json`; commit `9ab00a4` packaged `artifacts/` (`29 of 29 dev tasks usable`: `25` `v3.2` runs + `4` earlier `v3.1` non-world runs from `7ede557`: `eor-review-corrections`, `fire-test-validation-memo`, `roof-deck-design`, `seismic-diaphragm-shear`); and subsequent `main` commits modify only `README.md`, preserving `ple/kit/artifacts.py` (`DOCS_RE`) `"docs-only"` provenance.
- **Execution Chain (`serve.py` -> `taskbridge.py` -> `aegis/orchestrator.py`):** `submission.yaml` launches `serve.py` (there is no root `harness.py`). `serve.py` binds `$PORT` and connects via `taskbridge.py` (PLE v1 WebSocket file/shell/MCP bridge) to `AegisOrchestrator` in `aegis/orchestrator.py`.

## Architecture Overview

AEGIS-PLE runs a three-phase control loop with strict edit ownership plus conditional wrap-up over PLE's local WebSocket bridge:

1. **Intake (moderate effort):** Inventories task files, runs Phase-0 Model Context Protocol (MCP) discovery via an on-demand tool catalog (`mcp_find` / `mcp_call` when `> 64` tools are exposed, avoiding `42k–93k` gross schema tokens per turn), and builds a source-linked checklist.
2. **Solve (high effort, owns edits):** Inspects zoomed PDF/DXF drawing crops, runs unit-checked calculations and deterministic checkers, and saves checkpoints under turn (`160`), input-token (`20M` soft / `28M` hard), and estimated cost (`$14` soft / `$20` hard) watchdogs.
3. **Verify (highest effort, read-only policy):** Audits deliverables in a fresh context without solver scratchpad using clause-level constraint-register and cross-table reconciliation checks, returning a mandatory `VERDICT: PASS/FAIL` with at most one rollback-guarded scoped revision (register-only or full). Dedicated `write_file`/`edit_file` tools are blocked during Verify under a read-only prompt policy (while shell execution remains available without OS-level enforcement); before any fix round, `_snapshot_deliverables` / `_verify_or_rollback_fix` guards against missing, empty, or invalid `.zip` outputs (`0` rollbacks fired across the `29` submitted runs).
4. **Conditional Wrap-Up (`_wrap_up`):** Deliverable presence checks run directly in `aegis/orchestrator.py`; `_wrap_up` is a conditional `tool_choice="none"` bounded text fallback triggered inside Verify (`14` tasks) or fix rounds (`2` tasks: `heat-rejection-life-cycle-cost` and `roof-deck-design`, `1` overlap = `16` calls across `15/29` submitted trajectories).

Deterministic engineering checkers run inside an isolated, killable worker subprocess (`aegis/tool_worker.py`) to protect the serve container (2 CPUs, 4 GB RAM) from out-of-memory kills and honor PLE's 10-second cancellation SLA. For 3D BIM clash validation (`aegis/tools/cad_bim.py`), authoritative `ifcclash` execution runs inside the task container (`_ifcclash_container_check.py`) over WebSocket before results are processed serve-side.

## Dev-Set Evaluation Summary (`29 / 29` Tasks)

Packaged in `artifacts/` (`29 of 29` dev tasks usable: `25` runs on frozen `v3.2` + `4` earlier non-world runs on `v3.1`, strict latest-version chronological merge, `0` zeros, `0` errors):

| Cohort | Tasks | AEGIS-PLE | Pi 1.1 Opus 5.5 | Delta | Est. Model $/Task |
|---|---:|---:|---:|---:|---:|
| **Submitted `29/29` Chronological (`gemini-4-neon`)** | **29** | **`0.5673`** | `0.4912` | **`+7.61 pp` (`1.15×`)** | **`$6.86`** (`$198.80`*) |
| — Pure deterministic `checks` (0 LLM judge) | 12 | **`0.5447`** | `0.4136` | **`+13.11 pp` (`1.32×`)** | `$8.57` |
| — Non-World (`12` checks + `5` local Neon-judged) | 17 | **`0.5840`** | `0.4610` | **`+12.31 pp` (`1.27×`)** | `$8.23` |
| — World-MCP (`11` local Neon + `1` Helium regrade†) | 12 | **`0.5436`** | `0.5341` | **`+0.94 pp`** (`38.2M` gross schema tok avoided) | **`$4.90`** |
| **Experiment B Frontier (`gemini-helium`, frozen `v3.2`)** | **8** | **`0.5863`** | `0.3839` | **`+20.23 pp` (`1.53×`)** | **`$2.74`** (`$21.90`) |
| **Experiment B Matched `v3.2` (`gemini-helium` vs `gemini-4-neon`)** | **6** | **`0.6831`** | `0.4116` | `0.6831` vs `0.7007` Neon `v3.2` | **`$2.47`** vs `$6.92` |
| **Experiment A Cumulative Ablation (`A0 -> A1 -> A2`, Neon checks)** | **4** | `0.6944 -> 0.6674 -> 0.7838` | `0.5021` | **`+8.94 pp` vs `A0` (`+4.65 pp` `v3.2` rep)** | `$6.15 -> $7.74 -> $6.00` |

*†`fill-compaction-acceptance` (`0.4907`) was regraded with `JUDGE_MODEL=gemini-helium` after 3× Vertex `gemini-4-neon` grader timeouts; the other 16 locally judged tasks were self-judged by `gemini-4-neon`.*

### Disclosed Caveats, Sensitivity & Telemetry Reconciliation

- **Win/Loss & Zero-Rescue Concentration:** Across all `29` tasks, AEGIS records **`10W / 4T / 15L`** (median `-0.37 pp`, 95% paired bootstrap CI `-3.7` to `+21.2 pp`). The `4` rescued baseline zeros supply **`+3.63`** of the `+2.21` net points; across the other `25` tasks, AEGIS trails Pi by **`-5.70 pp`** (`0.5129` vs `0.5698`). Excluding the `2` rescued deterministic 3D-routing zeros, AEGIS trails Pi by `-3.06 pp` (`0.4657` vs `0.4963`) on the other `10` checks.
- **Externally Halted `v3.2` Attempt:** One `v3.2` rerun of `seismic-diaphragm-shear` was halted externally after `~103 min` (before writing `submission.zip`) while stopping an unintended billing account; the earlier `v3.1` result (`0.2824`) was retained. Counting that halted attempt as `0` would give a 29-task mean of `0.5576` (`+6.63 pp`, `1` zero).
- **Historical Baseline Prompt Difference:** In `10/12` formula-scored tasks, historical Pi trajectories received a fourth-power discount prompt description whereas AEGIS received the all-or-nothing mandatory gate prompt (a solver-information confound; `data-hall-device-takeoff` prompts matched).
- **Verifier Calibration (`29` submitted runs):** Round-1 Verify returned `PASS` on `18/29` tasks (mean score `0.6084`, `8/18` below `0.50`) and `FAIL` on `11/29` tasks (mean `0.5000`, `7/11` below `0.50`).
- **Token-Accounting Reconciliation:** Reported-token 29-task model spend totals **`$198.80` (`$6.86/t`, `85.44%` cache)**, while final agent telemetry totals **`$212.09` (`$7.31/t`)** including byte-fallback estimates across `9` interrupted streams. In `aegis/config.py`, runtime watchdogs price `gemini-helium` cached input conservatively at `$0.15/M` (list assumption `$0.075/M`, matching organizer Hydrogen rates).
- **World-MCP Tool Recall Asymmetry:** Across `12` World-MCP tasks (`141–353` tools), Phase-0 discovery succeeded on `59/59` probes (`0` transport errors, `9` `isError` tool-level rejections across `2` Electrical tasks). All `368` `mcp_find`/`mcp_call` operations occurred on the `5` Electrical tasks (`0.6639` vs `0.4695`; driven by `solar-witness-test-package` `0 -> 0.9851`, other `4` shift `-0.33 pp`), while solvers made `0` catalog calls on all `7` Civil/Mechanical World-MCP tasks (`0.4577` vs `0.5803`).

---

## Public Evidence Appendix (Auxiliary Runs, Offline Replays & Task Mapping)

All tables below document the auxiliary experiments referenced in the Kaggle Writeup (executed on frozen `v3.2` `47b8238` / `v3.1` `7ede557` without altering `artifacts/`):

### 1. Offline Deterministic Replays (`0` LLM Calls, Official Graders)

| Task | Replay Condition | Grader Metric / Failed Rules | Official Score | Delta |
|---|---|---|---:|---:|
| `data-hall-device-takeoff` | Submitted `v3.2` ZIP (2 duplexes per R7 box, `$17,995.21`) | Failed `E-12` (mandatory), `E-21` | `0.365217` | — |
| `data-hall-device-takeoff` | Same `v3.2` ZIP with 1 duplex per R7 box (`-$31.08`, `$17,964.13`) | `E-12` **PASS** (14/14 mandatory), failed `E-21` | **`0.948163`** | **`+58.29 pp`** |
| `data-hall-device-takeoff` | Same `v3.2` ZIP with bare R7 box (`-$62.16`, `$17,933.05`) | `E-12` **PASS** (14/14 mandatory), failed `E-21` | **`0.949143`** | **`+58.39 pp`** |
| `data-hall-device-takeoff` | Observed `v2.0` Neon run (bare R7 box, `$17,933.05`) | Failed `E-15` (comma), `E-21` | `0.931752` | `+56.65 pp` |
| `heat-rejection-life-cycle-cost` | DXF parameter reconstruction on submitted `v3.2` ZIP (`CT_SCHEDULE_ANNEX.dxf` `CWSOFFSET` edited `11.55 -> 11.4`, matching pre-fix Solve) | Grader recomputed **`12,608 kgal`** (`> 12,600` cap, `H07` FAIL) | `0.371429` | — |
| `heat-rejection-life-cycle-cost` | Submitted `v3.2` ZIP (`CWSOFFSET=11.55`; sole difference vs reconstructed ZIP above) | Grader recomputed **`12,594 kgal`** (`<= 12,600` cap, `H07` PASS) | **`0.678085`** | **`+30.67 pp`** |

*Note on `heat-rejection-life-cycle-cost`: Because `fix-r1` overwrote the pre-fix Solve ZIP in place, the exact score of the original complete pre-fix package is unknown. Comparing the two ZIPs directly, their sole content difference is `CT_SCHEDULE_ANNEX.dxf` `CWSOFFSET` (`11.55 -> 11.4`), which deterministically reproduces the `+30.67 pp` jump (`0.371429 -> 0.678085`, `12,608 -> 12,594 kgal`); the actual `fix-r1` revision also edited psychrometric calculations and the constraint register.*

### 2. Fixed-Model Budget-Cap & Verify-OFF Runs (`gemini-helium`, Frozen `v3.2`, `0` Judge Calls)

| Run | Task | Verify | Soft / Hard Cap | Max Solve Turns | Score | List Cost (Watchdog) | Intake+Solve Watchdog | Duration | Verified Trajectory & Grader Outcome |
|---|---|---:|---|---:|---:|---:|---:|---:|---|
| `micro-c2-mep-b060-nv` | `data-hall-mep-routing-offset` | OFF (`0`) | `$0.40 / $0.60` | 15 | `0.0000` | `$0.83` (`$0.87`) | `$0.87` | `7.9 m` | Solve hit `$0.60` cap after writing `solution.py`; grader executed it (`valid=1.0`), failed `ERR_CLASH` (**14 hard clashes** + unfed busway) |
| `micro-c2-mep-b070` | `data-hall-mep-routing-offset` | ON (`1`) | `$0.45 / $0.70` | 18 | `0.5631` | `$1.48` (`$1.57`) | `$0.88` | `10.8 m` | Near-equal Intake+Solve spend (`$0.88`), `0` hard clashes; extra `$0.68` was Verify (`VERDICT: FAIL`), **fix round skipped at cap** |
| `exp-v32-helium-A1` | `data-hall-mep-routing-offset` | ON (`1`) | `$14.0 / $20.0` (default) | 160 | **`0.9016`** | `$2.15` (`$2.46`) | `$1.64` | `18.4 m` | Default caps allowed full clash-free optimization; Verify returned `PASS` (`0` fixes) |
| `micro-c2-heat-noverify` | `heat-rejection-life-cycle-cost` | OFF (`0`) | `$1.60 / $2.10` | 80 | **`0.6765`** | `$1.95` (`$2.46`) | `$2.46` | `12.6 m` | Hit `$2.10` cap; Solve cleared water cap (`12,498.8 kgal`) without Verify (caps & turns also differed from ON) |
| `exp-v32-helium-A1` | `heat-rejection-life-cycle-cost` | ON (`1`) | `$14.0 / $20.0` (default) | 160 | **`0.6929`** | `$2.97` (`$3.95`) | `$3.27` | `27.1 m` | Default caps; Verify returned `PASS` with `0` fixes (not a single-factor causal comparison against `micro-c2-heat-noverify`) |

### 3. Experiment A (4-Task Cumulative Ablation, Neon) & Experiment B (8-Task `gemini-helium`, Frozen `v3.2`)

| Task (`0` LLM Judge) | Pi 1.1 | `A0` ReAct+Intake | `A1` +Tools | `A2` `v3.1` | `A2` `v3.2` | Helium `v3.2` | Helium `$/t` | Neon `v3.2` `$/t` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `data-center-site-model` | `1.0000` | `1.0000` | `1.0000` | `1.0000` | `1.0000` | `1.0000` | `$1.34` | `$3.09` |
| `data-hall-mep-routing-offset` | `0.0000` | `0.9111` | `0.9570` | `0.9410` | `0.9663` | `0.9016` | `$2.15` | `$4.42` |
| `heat-rejection-life-cycle-cost` | `0.6925` | `0.3857` | `0.3714` | `0.6929` | `0.6781` | `0.6929` | `$2.97` | `$12.71` |
| `wind-diaphragm-shear` | `0.3159` | `0.4807` | `0.3413` | `0.5014` | `0.3190` | `0.2317` | `$3.17` | `$8.05` |
| `data-hall-mep-routing` | `0.0000` | — | — | `0.9427` | `0.9129` | `0.9391` | `$2.15` | `$3.65` |
| `cooling-water-flush-plan` | `0.4613` | — | — | `0.3194` | `0.3278` | `0.3333` | `$3.03` | `$9.60` |
| `roof-deck-design` | `0.2857` | — | — | `0.3286` | — | `0.2857` | `$3.68` | — |
| `seismic-diaphragm-shear` | `0.3160` | — | — | `0.2824` | — | `0.3059` | `$3.40` | — |

*Exact 6-task shared `v3.2` Neon spend sums to `$41.52` (`$6.92/t`, matching `2.80×` Helium's `$2.47/t` across the same 6 checks).*

### 4. Cross-Model Cohorts & Pi-Positive Sensitivity (Excluding Matched Pi-Zero Tasks)

| Model Cohort | Completed `n` | Matched Pi | AEGIS | Pi-Positive `n` | Delta on Pi-Positive Tasks | Notes |
|---|---:|---:|---:|---:|---:|---|
| Gemini 4 Neon (`v3.1–3.2`) | 29 | `0.4912` | `0.5673` | 25 | `-5.70 pp` | Submitted target (`$6.86/t` tokens) |
| Gemini Helium (`v3.2`) | 8 | `0.3839` | `0.5863` | 6 | `-3.70 pp` | `$2.74/t`; `5` non-IFC `-4.44 pp` |
| Claude Opus 5.5 (`v2.2–2.5`) | 9 | `0.3321` | `0.5170` | 6 | `-0.40 pp` | `$18.10/t`; `0.3304` vs `0.4004` incl. `5` credit-outs; `v2.4` ran 1 World-MCP task (`0.5652`, 7 ops) |
| OpenAI GPT-6.3 Astra (`v2.8`) | 6 | `0.4082` | `0.4990` | 4 | `-10.77 pp` | `$4.70/t` (`/v1/responses`, `94.1%` cache; 2 credit-outs excl.) |
| OpenAI GPT-5.5 (`v2.6` Chat) | 6 | `0.4112` | `0.1852` | 5 | `-27.12 pp` | `$2.19/t` (Chat API rejected reasoning on tool turns) |

### 5. Figure 3 Failure-Bucket Task Mapping (All 29 Dev Tasks)

Baseline Pi 1.1 achieved `1.0000` on `2` tasks (`data-center-site-model`, `backfeed-energization-reply`; AEGIS also scored `1.0000` on both). The remaining `27` imperfect baseline tasks partition cleanly into Figure 3A's `5` buckets (`Gap = sum(1 - score)`):

| Figure 3A Bucket | `n` | Pi Gap | AEGIS Gap | Delta | Exact Task IDs |
|---|---:|---:|---:|---:|---|
| **Mandatory Safety / Doc Gates** | 8 | `5.23` | `5.41` | `+0.18` | `roof-deck-design`, `eor-review-corrections`, `wind-diaphragm-shear`, `seismic-diaphragm-shear`, `division-26-specifications`, `mv-conveyance-study`, `data-hall-device-takeoff`, `cooling-water-flush-plan` |
| **Simulated World-App Gaps** *(7 Civil/Mech + 3 Electrical)* | 10 | `4.59` | `5.46` | `+0.87` | Civil/Mech (`0` post-Phase-0 catalog calls): `shoring-design-verification`, `footing-settlement-verification`, `les-mesh-resolution`, `engineers-estimate-check`, `emergency-spillway-check`, `fire-solve-convergence`, `fill-compaction-acceptance`; Electrical: `solar-supplemental-review`, `pre-application-capacity-response`, `permission-to-operate-memo` |
| **3D Routing Collision / Schema Zero** | 2 | `2.00` | `0.12` | `-1.88` | `data-hall-mep-routing`, `data-hall-mep-routing-offset` |
| **Premature Abort Zero** | 2 | `2.00` | `0.25` | `-1.75` | `foundation-strategy`, `solar-witness-test-package` |
| **Economy / Rubric Polish** | 5 | `0.93` | `1.31` | `+0.38` | `heat-rejection-life-cycle-cost`, `frame-extension-method`, `fire-test-validation-memo`, `landscape-sheet-revision`, `lv-cable-sizing` |
| **Baseline Perfect (`1.0000` both)** | 2 | `0.00` | `0.00` | `0.00` | `data-center-site-model`, `backfeed-energization-reply` |

## Repository Layout

| Path | Purpose |
|---|---|
| `submission.yaml` | Competition manifest (`model_api: google-cloud/gemini-4-neon`, Python 3.12 venv install, serve command, phase/budget toggles) |
| `serve.py` | WebSocket entrypoint bridging PLE harness protocol (`taskbridge.py`) to `aegis/orchestrator.py` (no root `harness.py`) |
| `taskbridge.py` | PLE v1 WebSocket protocol client and file/shell/MCP bridge |
| `requirements.txt` | Pinned manylinux Python 3.12 dependencies (`ifcopenshell`, `pymupdf`, `openpyxl`, `pint`, `scipy`, `shapely`, etc.) |
| `aegis/config.py` | Typed configuration, pricing rates (`$0.15/M` conservative Helium cached watchdog rate), phase budgets, and ablation env toggles |
| `aegis/orchestrator.py` | Three-phase state machine (Intake, Solve, Verify) + conditional `_wrap_up` fallback, rollback guards, and `$14/$20` watchdogs |
| `aegis/llm_client.py` | Resilient streaming multi-provider client (Vertex/Google, Anthropic, OpenAI Responses/Chat) with stall step-down and wire-token accounting |
| `aegis/mcp_client.py` | Local MCP bridge with Phase-0 discovery and `mode=catalog` lazy schema lookup (`mcp_find` / `mcp_call`) |
| `aegis/context.py` | Context compaction, thinking-block hygiene, and prompt budget management |
| `aegis/tool_worker.py` | Isolated killable subprocess runner for deterministic engineering checkers |
| `aegis/tools/` | Engineering checkers: `cad_bim.py` + `_ifcclash_container_check.py` (task-container 3D BIM clash & EXPRESS), `pdf_vision.py`, `office_audit.py`, `register_audit.py` + `_clause_scan.py`, `reconcile_audit.py`, `workspace.py` |
| `tests/` | Offline unit test suite (`test_core.py`, `test_eng_tools.py` — 56 passing tests) |
| `artifacts/` | Packaged `29 / 29` dev-set deliverables, trajectories, and `manifest.json` (frozen `v3.2` code SHA `47b8238eb46e809a9353e5a32a2498471c80e4b5`) |

## Validation and Reproduction

Run `kit` commands from the `google-research/ple` repository root (`/path/to/ple`), and unit tests from the `aegis-ple` harness root (`/path/to/aegis-ple`):

```bash
# 1. Validate submission.yaml and container egress/build rules (from /path/to/ple)
cd /path/to/ple
uv run python -m kit validate /path/to/aegis-ple

# 2. Verify all 29 dev-set artifacts and docs-only provenance (from /path/to/ple)
cd /path/to/ple
uv run python -m kit artifacts /path/to/aegis-ple

# 3. Run the 56 offline unit tests (from the harness root /path/to/aegis-ple)
cd /path/to/aegis-ple
uv run --no-project --python 3.12 --with-requirements requirements.txt python -m pytest -q tests/test_core.py tests/test_eng_tools.py

# 4. Live proxy & cancel-test verification (from /path/to/ple; requires MODEL_PROXY_URL and MODEL_PROXY_KEY)
# Verified on Dec 29, 2026: 8/8 execution stages PASS (submission.yaml, files, build 358 MiB, model, listen,
# smoke, mcp, cancel < 10 s) + artifacts stage WARN (29/29 usable, flagging the 4 earlier v3.1 tasks and
# pre-existing fixture strings) -> ready: true.
cd /path/to/ple
uv run python -m kit check /path/to/aegis-ple --cancel-test

# 5. Re-run dev-set comparison without overwriting pinned artifacts/ (requires local proxy; see ple/docs/models.md)
cd /path/to/ple
uv run python eval/run.py /path/to/aegis-ple --trials 1 --no-export
```

## License

Code is licensed under the **Apache License 2.0** (see `LICENSE`).
