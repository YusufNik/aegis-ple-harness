The DER Program Office's formal written pre-application response and complete Program Office Determination & Basis Record for **Northline Renewables LLC's July 2, 2025 pre-application request** (*Elderpine Solar I*, 3.0 MW-AC pure-generation PV on Feeder **ALN-108**) have been completed, verified, filed in the document store, transmitted electronically, and recorded/closed in OpenProject ahead of the **08/15/2025** Alleron Municipal League response deadline.

---

### 1. Deliverables & Filing Locations

| Deliverable / System | Verified Path / Identifier | Verification Result |
|---|---|---|
| **Local Word Deliverable** | `/filesystem/ALN-108_PreApplication_Response.docx` | `54,947 bytes` · 6 pages · `audit_docx: PASS` (0 placeholders, 0 empty sections, 12 headings, 13 tables) · Visually inspected all 6 pages via LibreOffice PDF export |
| **Nextcloud Document Store** | `/DER_Program/Correspondence/ALN-108_PreApplication_Response.docx` | Verified via `apps__nextcloud_mcp_list_files` & `get_file_info` (`54,947 bytes`, exact binary match) |
| **Electronic Mail Transmittal** | Mail ID `<179845038345.1316.10661948991122669657@alleniom.com>` | Sent from `der.program@alleniom.com` to `peter.ashford@northlinerenewables.com` (cc: `june.halloway@alleniom.com`, `harriet.ngoyi@alleniom.com`, `meera.vellanki@alleniom.com`) with `.docx` attached |

---

### 2. Formal Call & Reconciled Capacity Determination (As of `07/14/2025`)

* **Unambiguous Call on 3.0 MW Confirmation Request**: **DECLINED / CANNOT CONFIRM.** Alleniom Utilities cannot confirm **3.0 MW-AC** of available capacity on Feeder **ALN-108** (Elderpine substation, 13.2 kV, Pure Generation).
* **Reconciled Working Interim Available Capacity (as of `07/14/2025`)**: **0.8 MW (800 kW)** — a **2.2 MW (2,200 kW) shortfall** below Northline Renewables' 3.0 MW-AC request.

#### Verified Netting Arithmetic (`verify_units_math`: `PASS`)
$$\text{Working Interim Available Capacity (07/14/2025)} = 3.0\text{ MW} - 1.2\text{ MW} - 1.0\text{ MW} = \mathbf{0.8\text{ MW (800 kW)}}$$
$$\text{Shortfall vs. 3.0 MW-AC Request} = 3.0\text{ MW} - 0.8\text{ MW} = \mathbf{2.2\text{ MW (2,200 kW)}}$$

#### Complete Feeder ALN-108 Active Queue Audit (`Queue/2025-07-14_Active_Queue_Report.xlsx`)
*(Cross-checked against `2025-07-14_On_Hold_Queue_Report.xlsx`, `Withdrawal_Notice_Log.xlsx`, `Existing_DER_Register_Extract.xlsx`, `SIS_Backlog_Status_2025-07.xlsx`, `Abnormality_Hold_List.xlsx`, `Standards_Conflict_Hold_List.xlsx`, and `SOC_PTO_Hold_Log.xlsx` — **0** additional ALN-108, ALN-097, or ALN-103 entries.)*

| ICQ Row / Project ID | Applicant & Site | Capacity | Queue Date | Status (`07/14/2025`) | Classification vs. `05/15/2024` Map | Netting Treatment & Basis |
|---|---|---|---|---|---|---|
| Row 46 · `PXA-2023-0894` | Ravenford Data Services — Ravenford Campus Rooftop PV | `1.1 MW` | `11/20/2023` | `ISA executed` | Pre-publication (in `04/2024` baseline) | **No deduction (`0.0 MW`)** — already embedded in 3.0 MW baseline; confirmed excluded in `PLN-ALN-108-2024-10` §3 |
| Row 102 · `PXA-2024-0091` | Fenwyn Industries Corp — Fenwyn Facility 3 Array | `690 kW` | `04/03/2024` | `construction` | Pre-publication (prior to `05/15/2024` map) | **No deduction (`0.0 MW`)** — already embedded in baseline; `PLN-ALN-108-2024-10` §3 verified `09/18/2024` was the sole post-pub addition through `10/15/2024` |
| Row 175 · `PXA-2024-0231` | Grantwyck Solar LLC — Grantwyck ALN-108 Field Solar | `1.2 MW` | `09/18/2024` | `system impact study` | Post-publication | **Deduct (`−1.2 MW`)** — previously netted in `PLN-ALN-108-2024-10` (`3.0 → 1.8 MW`) |
| Row 342 · `PXA-2025-0044` | Cindermere Renewables LLC — Cindermere Feeder Site A | `1.0 MW` | `02/06/2025` | `technical screening` | Post-publication & post-`10/15/2024` | **Deduct (`−1.0 MW`)** — new post-`10/15/2024` queue entry (`1.8 → 0.8 MW`); supersedes `PLN-ALN-108-2024-10` per §5 Rec #3 |

---

### 3. Summary of Determinations & Governing Bases (Documented in Full in `.docx`)

| ID | Determination Topic | Call Made | Governing Basis |
|---|---|---|---|
| **D-1** | Published Hosting Capacity Map (`3.0 MW`) | **Rejected as current / stale** (14 months overdue on quarterly refresh) | `HCM-2024-Q2` Title Block (Refresh Commitment & Applicability Note); Wiki.js comment #10 (`J. Halloway`); `RA-2025-07-01` §3.7 |
| **D-2** | Prior Q3 2024 Interim Study (`1.8 MW`) | **Superseded / no longer current** | `PLN-ALN-108-2024-10` (`10/15/2024`) §4 limitation #1 & §5 Rec #3 (triggered by `PXA-2025-0044` on `02/06/2025`) |
| **D-3** | Reconciled Working Interim Capacity | **0.8 MW (800 kW)** as of `07/14/2025` (with explicit snapshot, straight-line netting, and non-reservation caveats) | `2025-07-14_Active_Queue_Report.xlsx`; `PLN-ALN-108-2024-10` §§2–4; `HCM-2024-Q2` Applicability Note |
| **D-4** | 3.0 MW Confirmation Request | **Declined / Cannot Confirm** (2.2 MW shortfall; no capacity/queue reservation) | `2025-07-02_PreApp_Request_ALN-108.pdf`; `APUC Electric Tariff Vol. III, §12.3` |
| **D-5** | Technical Conditions, Upgrades & Options | **Advised full requirements & 4 options**: (A) resize/PCS-limit `≤0.8 MW-AC` on ALN-108 (`Cat 2 / SRP-3 Rev 3` Screen D `10:00–16:00` AMI min load or `DIS-01 Rev 4` §3.6 UL 1741/3141 PCS + Control Narrative + ANSI 32 trip); (B) evaluate neighboring Elderpine 13.2 kV Pure Generation feeders **`ALN-097` (6.1 MW pub.)** & **`ALN-103` (5.5 MW pub.)** (0 active/on-hold queue entries as of `07/14/2025`, subject to refresh verification); (C) file 3.0 MW formal SIS on ALN-108 anticipating applicant-funded upgrades; (D) await priority re-study. Flagged mandatory `TCS-02` §5 live SCADA telemetry/RTU (`YOT-8963`/`8856`/`7963`), `DPS-07 Rev 2` §4.2 POI recloser (`ERP-9` Form ER-11 for Cat 2), ~8-month RTU/recloser lead time (`SCADA-EQP-2025-06`) & `OG-17` sequencing (Q4 2026 schedule risk), and `Tariff §12.6` / `DIS-01 Rev 4` §7 no-ISA-amendment finality | `Tariff §12.2, §12.3, §12.6, §12.7`; `DIS-01 Rev 4` Table 3-1, §3.1, §3.6, Table 5-1, §6, §7; `DPS-07 Rev 2` §4.2, §5.3; `TCS-02` §§3–5; `SRP-3 Rev 3` §§3–4; `SCADA-EQP-2025-06`; `OG-17`; `HCM-2024-Q2` |
| **D-6** | Pre-Application Dialogue Meeting | **Granted** — target within 10 business days (by `07/28/2025`) led by June Halloway | `2025-07-02_PreApp_Request_ALN-108.pdf` (Request #3); `DER_Program_Contact_Directory.xlsx` |
| **D-7** | Map Maintenance & Regulatory Alignment | **Priority refresh initiated & case closed** — ALN-108 qualifies at maximum priority on all 3 `HCM-2024-Q2` criteria (earliest post-pub queue `09/18/2024`; `2.2/3.0 = 73.3%` post-pub consumption & `3.0/3.0 = 100%` pre-app request; Pure Generation weighting); supports `08/15/2025` League response and `ERD-IR-2025-07-014` Item 2 (due `08/22/2025`) | `RA-2025-07-01` §3.7; `DIR-2025-0627`; `HCM-2024-Q2` Refresh Prioritization Criteria; `PLN-ALN-108-2024-10` §5 Rec #2–#3; `ERD-IR-2025-07-014` Item 2 |

---

### 4. OpenProject Case Tracking Updates (`Project #3: DER Program Backlog Review`)

All updates were written and verified via readback (`get_work_package` & `list_relations`):

1. **WP #44** (*Respond to the Feeder ALN-108 pre-application request*):
   - Recorded complete call, queue reconciliation, citations, filing paths, and follow-up references in **Activity #61**.
   - Updated status to **`Closed`** (`done_ratio: 100%`).
2. **Follow-Up WP #47** (*Priority Hosting Capacity Map refresh (HCM-2025-Q3) and Feeder ALN-108 re-study*):
   - Created (`Type: Task`, `Priority: High`, `Assignee: June Halloway`, `Version: League Response`, `Start: 2025-07-14`, `Due: 2025-08-15`) and linked to WP #44 (**Relation #8**). Covers formal supersession of `PLN-ALN-108-2024-10`, full ALN-108 re-study, Elderpine `ALN-097`/`ALN-103` baseline verification, and overdue `HCM-2025-Q3` publication ahead of the `08/22/2025` APUC IR Item 2 deadline.
3. **Follow-Up WP #48** (*Conduct pre-application dialogue meeting with Northline Renewables (Feeder ALN-108 / Elderpine area)*):
   - Created (`Type: Task`, `Priority: Normal`, `Assignee: June Halloway`, `Version: League Response`, `Start: 2025-07-14`, `Due: 2025-07-28`) and linked to WP #44 (**Relation #9**).