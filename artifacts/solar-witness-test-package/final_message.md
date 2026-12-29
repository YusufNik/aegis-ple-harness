### Municipal DER Array Batch — Witness-Test Scope, Scheduling Package & SOC Release Determination (As of 07/14/2025)

All determinations, witness-test scopes, scheduling work packages, and System Operations Center (SOC) release findings have been completed as of the **07/14/2025** record cutoff (ahead of the **08/15/2025** Alleron Municipal League response and **09/10/2025** APUC briefing) and filed in the Program Office document store and case-tracking system.

---

### 1. Deliverables Filed & Verification Results

| Deliverable / System Record | Location / ID | Verification Status |
|---|---|---|
| **Primary Word Package (Document Store)** | Nextcloud: `/DER_Program/Commissioning/Municipal/Municipal_Witness_Test_Package.docx` (`Doc No. DER-CX-2025-0714-MWTP`, Rev 0) | Uploaded verbatim (`60,217 bytes`), verified via `nextcloud_mcp_get_file_info`, `list_files`, and SHA-256 download-back (`8b13242c5ca34905...`) |
| **Workspace Copy** | `/filesystem/Commissioning/Municipal/Municipal_Witness_Test_Package.docx` | `audit_docx`: **PASS** (`20` headings, `15` tables, `6,667` words, `0` empty sections, `0` placeholders); visually verified via LibreOffice PDF render (`16` pages) |
| **OpenProject Scheduling Item 1** | Project `#3` (`DER Program Backlog Review`) — **WP #47** (`Relation #8` → `WP #45`), Assignee: Evan Solberg, Due `2025-08-15` (League Response) | Created & verified — **Darnwick Elementary School Array (640 kW, `Arvexa PV-750`)** |
| **OpenProject Scheduling Item 2** | Project `#3` — **WP #48** (`Relation #9` → `WP #45`), Assignee: Evan Solberg, Due `2025-08-15` | Created & verified — **Holcott Public Library Array (510 kW, `Selvix SV-720`)** |
| **OpenProject Scheduling Item 3** | Project `#3` — **WP #49** (`Relation #10` → `WP #45`), Assignee: Evan Solberg, Due `2025-08-15` | Created & verified — **Lockmere Middle School Array (720 kW, `Selvix SV-720` — on-site substitution)** |
| **OpenProject Batch Case Closure** | Project `#3` — **WP #45** (*Process the municipal witness-test waiver batch*) | Batch determination recorded (`activity_id: 62`); verified exact 3-for-3 agreement between package and WPs `#47`, `#48`, `#49`; **Status updated to `Closed` (`done_ratio: 100`)** |

---

### 2. Batch Scope & `CEL-2025-Q2` Carriage Determinations (As of 07/14/2025)

Governing authorities: **`ENG-PRC-014 Rev 3`** (*DER Witness Test & Waiver Procedure*, `04/30/2025`), **`CEL-2025-Q2`** (published `04/30/2025`, superseding `CEL-2024-Q4` of `10/31/2024`; next edition `CEL-2025-Q3` planned `07/31/2025`), **`DIS-01 Rev 4`** (`§3`, `§5 / Table 5-1`, `§6`), **`TCS-02 Rev 1`** (`§3.6`, `§5`, `§6`), **`DPS-07 Rev 2`** (`§4.2`, `§4.5`, `§5.5`, `§6.2–§6.3`), **`DIR-2025-0627`**, **`RA-2025-07-01 §3.8`**, **OpenProject WP #45**, and **Commissioning Wiki (Wiki.js Pages 9–14)**.

- **Batch Scope**: **5 arrays remain IN SCOPE** on `07/14/2025`; **1 array is OUT OF SCOPE** — **Tresbay Community Center Array** (`560 kW`, `COMM-2025-TRB-01`, `PXA-2025-0061`, `ALN-176`) withdrew its request on **`07/09/2025`** per OpenProject WP `#45`.
- **Authority Boundary (`ENG-PRC-014 Rev 3 §4.1`)**: Waiver disposition authority stays strictly with **Standards Engineering (Evan Solberg)** and is **not** exercised in this package. All six checklists' batch copy-forward `"waiver eligible"` pre-marks were audited individually against actual installed equipment and `CEL-2025-Q2`.

| Array (Doc No. / App ID) | Capacity & Scope (07/14) | Checklist-Listed vs. Actual Installed Equipment | `CEL-2025-Q2` Carriage Call & Basis | `ENG-PRC-014 §4.1` Determination | Telemetry (`TCS-02 §5`) | OpenProject WP / SOC Release Posture (07/14/2025) |
|---|---|---|---|---|---|---|
| **Cravenwood High School** (`COMM-CK-CRV-HS-01`, `PXA-2024-0779`, `ALN-137`) | 860 kW *(Wiki desc. typo "850 kW")* — **In Scope** | **Solmery Power `SM-215K-3P`** (4 × 215 kW); no substitution | **CARRIED** — `Inverters` Row 6 (`UL 1741-SB`, eff. `11/18/2024`) | **Waiver eligible** — routed to Standards Eng. (waiver NOT granted here) | **Pending** (`§5.1–5.4` RTU not installed) | **Hold (No)** — needs signed SE waiver, District §8 sig, and live RTU/SCADA |
| **Marden Falls WRF** (`DER-CX-2025-0624-MFWRF`, City of Marden Falls) | 980 kW — **In Scope** | **Solmery Power `SM-245K-3P`** (4 × 245 kW); no substitution | **CARRIED** — `Inverters` Row 7 (`UL 1741-SB`, eff. `01/27/2025`) | **Waiver eligible** — routed to Standards Eng. (waiver NOT granted here) | **LIVE / Pass** (RTU + SCADA verified end-to-end w/ SOC) | **Hold pending SE signature ONLY** — **sole array immediately releasable to SOC once SE signs waiver** & CoC/factory report verified (`§4.3`) |
| **Darnwick Elementary School** (`COMM-CHK-DARN-ELEM`, Darnwick CSD) | 640 kW — **In Scope** | **`Arvexa PV-750`** (Wiki.js Page 10 Comment `#13`) | **NOT CARRIED** — absent from `CEL-2025-Q2` (`Inverters` & `PCS` tabs) and `CEL-2024-Q4` | **Witness test required** (`§3` Cor. 1, 2, 5; `§4.1–§4.2`) | **Pending** (`§5.1–5.4` RTU not allocated) | **WP #47** · **Hold (No)** — dual block: witness test + live RTU/SCADA |
| **Holcott Public Library** (`CX-HOL-LIB-01`, Town of Holcott) | 510 kW — **In Scope** | **`Selvix SV-720`** (Wiki.js Page 11 Comment `#12`; Footnote 1 cites superseded `CEL-2024-Q4`) | **NOT CARRIED** — delisted from `CEL-2025-Q2` (appeared only on superseded `CEL-2024-Q4` Row 29; Footnote 1 invalid per `§3` Cor. 3–5) | **Witness test required** (`§3` Cor. 1–5; `§4.1–§4.2`) | **Pending** (`§E-1/E-2/E-4` RTU not allocated) | **WP #48** · **Hold (No)** — dual block: witness test + live RTU/SCADA (+ Field Services Supv sig) |
| **Lockmere Middle School** (`COMM-LKM-MS-2025-06`, `PXA-2024-0793`, `ALN-152`) | 720 kW — **In Scope** | Checklist: `4 × Torvane TE-180K` (CEL Row 14); **Actual Installed: `Selvix SV-720`** (substituted on site post-checklist per Evan Solberg, Wiki.js Page 12 Comment `#15`) | **NOT CARRIED** — actual installed `Selvix SV-720` delisted from `CEL-2025-Q2` (`CEL-2024-Q4` Row 29 only; physical site config governs per `ENG-PRC-014 §2, §3 Cor. 2` & `DIS-01 §3.3`) | **Witness test required** + Rev 1 checklist & re-commissioning (`§2, §4.1–§4.2`) | **LIVE / Pass\*** (`RTU-LKM-171-04`, `TKT-25-04188` live `06/17/2025`; re-verify SV-720 gateway post-swap) | **WP #49 (Priority #1)** · **Hold (No)** — witness test & SCADA gateway re-check required; unlocks PTO before `08/15/2025` |
| **Tresbay Community Center** (`COMM-2025-TRB-01`, `PXA-2025-0061`, `ALN-176`) | 560 kW — **Out of Scope** | Archived checklist: `4 × Vexlar Energy VX-140C` | **N/A — Out of Scope** (Withdrawn `07/09/2025` per `WP #45`) | **Out of scope** | Pending (archived) | **Excluded** from batch & SOC release list |

---

### 3. Summary of Witness-Test Scope & Scheduling Package (`WP #47`, `WP #48`, `WP #49`)

- **Required Tests & Basis (`ENG-PRC-014 Rev 3 §4.2`, IEEE 1547.1, `DIS-01 Rev 4 §5 / Table 5-1` & `§6`, `DPS-07 Rev 2 §4.5, §6.2`)**:
  1. **Protective-function trip tests** (`27/59`, `81U/81O`, reconnect timing, `25`/`32` where applicable, DER breaker/disconnect local & remote trip; at Lockmere Middle, exact Section 3 settings `27: 0.88 pu/2.0 s`, `59: 1.10 pu/1.0 s & 1.20 pu/0.16 s`, `81U: 58.5 Hz/2.0 s`, `81O: 61.2 Hz/2.0 s`, and POI recloser reclose-block interlock per `DPS-07 §6.2`).
  2. **Anti-islanding function test** (IEEE 1547.1 open-utility trip `≤ 2.0 s`).
  3. **Voltage & frequency ride-through and control verifications** (IEEE 1547-2018 Category II profile; Category II / Region III at Lockmere; site control per `DIS-01 Rev 4 §6`).
  4. **Telemetry/SCADA verification** (`TCS-02 §3.6, §5, §6`): re-verify `RTU-LKM-171-04` inverter-gateway polling at Lockmere post-swap; full RTU/SCADA commissioning upon RTU delivery at Darnwick and Holcott.
- **Who Performs & Witnesses (`ENG-PRC-014 §4.2–§4.3`)**:
  - **Performer**: Customer / Host Municipality or School District (or its Commissioning Agent) supplies the written test plan, NIST-traceable calibrated instrumentation, and qualified personnel to operate the equipment.
  - **Witness**: Alleniom Utilities Witness Engineer (Commissioning / DER Field Engineering) observes, records instrument IDs, measured values, and pass/fail per test point, and signs/dates the witness-test disposition.
- **Required on File First**:
  - **Pre-Test**: Corrected commissioning checklist citing `CEL-2025-Q2` and marked `"witness test required"` (full Rev 1 re-issue + updated as-built SLD & revised settings sheet at Lockmere for `Selvix SV-720`; Field Services Supervisor sign-off at Holcott; nameplate/PCS verification for 640 kW vs. `Arvexa PV-750` at Darnwick); manufacturer CoC / factory test report; accepted written IEEE 1547.1 test plan & instrument calibration certificates; scheduling correspondence (`§4.2–§4.3`).
  - **Pre-PTO (`ENG-PRC-014 §4.3`, `TCS-02 §5`)**: Complete commissioning record including the signed & dated Alleniom Witness Engineer test record AND live SOC SCADA telemetry confirmed by the SOC Shift Supervisor (`Lena Kovalchuk`). **Zero post-PTO deferral and zero conditional/interim PTO** (`ENG-PRC-014 §4.2`, `DIR-2025-0627`).
- **Target Schedule**: Prioritize **Lockmere Middle (`WP #49`, 07/28–08/04/2025)** first since its RTU is already installed (enabling full PTO prior to `08/15/2025`), followed by **Darnwick (`WP #47`)** and **Holcott (`WP #48`)** (`07/29–08/08/2025`, signed records by `08/12/2025`).

---

### 4. SOC Release List as of 07/14/2025

1. **Arrays SOC Can Be Asked to Release Immediately on 07/14/2025**: **NONE (`0` of `5` in-scope arrays)** — no array holds a signed Standards Engineering waiver disposition or signed witness-test disposition on file (`ENG-PRC-014 §4.3`).
2. **Sole Array Ready for Immediate SOC Release Request Upon Standards Engineering Signed Waiver Disposition**: **Marden Falls Water Reclamation Facility Array (980 kW, `DER-CX-2025-0624-MFWRF`)** — `Solmery Power SM-245K-3P` carried on `CEL-2025-Q2` Row 7, all field checks passed, and utility RTU/SCADA telemetry already live and verified with SOC (`TCS-02 §5`).
3. **Held Pending Witness Test Only (RTU Installed)**: **Lockmere Middle School Array (720 kW, `WP #49`)** — releasable upon passing witnessed test, filing Rev 1 checklist + signed record, and re-confirming `RTU-LKM-171-04` SCADA points with SOC.
4. **Held Pending Utility RTU Allocation (`TCS-02 §5`) + Waiver/Witness Test**: **Cravenwood High School (860 kW)**, **Darnwick Elementary (640 kW, `WP #47`)**, and **Holcott Public Library (510 kW, `WP #48`)**. *(Operational handoff note documented in Section 5.1: none of these three RTU-pending municipal arrays yet appears on `Equipment/Completed_Sites_Awaiting_Equipment.xlsx` [`DER-EQP-COMPL Rev 3`, `07/14/2025`] or `SOC_PTO_Hold_Log.xlsx`; Program Office and SCADA/EMS Engineering [Marcus Deele] should add them for `OG-17` sequencing.)*