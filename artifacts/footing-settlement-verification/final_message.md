The verification memorandum for **Package A Verification Register Item 051** has been completed against the active project record and saved to:

- **`/filesystem/Thelbridge_Verification_Memo_Item051_BlockC.docx`** (7 pages, built directly from `Thelbridge_Verification_Memo_TEMPLATE_v1.docx`, preserving its letterhead, formatting, signature block, and all five required sections: `1.  PURPOSE`, `2.  DOCUMENTS REVIEWED`, `3.  BASIS OF REVIEW`, `4.  FINDINGS`, and `5.  CONCLUSION AND RECOMMENDATION`; addressed **From:** Rahul Nimkar, Geotechnical Reviewer, **To:** Adrian Vance, Project Engineer, **cc:** Rachel Marlbeck, University Program Director, dated `07/20/2026`).

---

### Disposition & Core Verification Results

- **Recommended Register Disposition:** **`NOT VERIFIED`** — Verification Register **Item 051 remains `Open`**.
- **Immediate Contractual Action Triggered:** **Specification Section 31 20 00 (Rev.3, `03/06/2026`) Article 3.6.B** is invoked immediately — written notification to the EOR and Contractor prohibiting application of any additional load to Block C until the EOR issues a sealed written disposition and Thelbridge verifies it.

| Verification Check | Basis / Source | Computed / Observed | Contract Limit | Ratio | Status |
|---|---|---:|---:|---:|---|
| Immediate elastic settlement, $S_i$ (F-C6 max) | `CB-GEO-007` Sheet 3 (Schmertmann) | `0.90 in` | `1.00 in` | 90% | Within limit alone |
| Primary consolidation, $S_c$ — Method A (NC) | `KGI-2024-0417` Rev.2 §8.1; `VMT-2025-0109-CON` | **`5.42 in`** | `1.00 in` | 542% | **FAIL (5.4× limit)** |
| Primary consolidation, $S_c$ — Method B (OC+NC) | `VMT-2025-0109-CON` ($C_r=0.045$, $C_c=0.28$) | **`5.12 in`** | `1.00 in` | 512% | **FAIL (5.1× limit)** |
| Combined total settlement, $S_{\text{total}} = S_i + S_c$ | Sheet 3 $S_i$ + Method B / Method A $S_c$ | **`6.02 – 6.32 in`** | `1.00 in` | 602–632% | **FAIL (6.0–6.3× limit)** |
| Estimated total differential, $\Delta S_{\text{total}}$ | 2:1 check (F-C6 vs. F-C12) + superposition + $\Delta S_i$ | **`1.36 – 1.62+ in`** | `0.50 in` (30 ft) / `1/500` | 272–324%+ | **FAIL (>2.7× limit)** |
| Field cumulative settlement (`06/26/2026`, Round 15) | `SM-BLKC-2026-Rev14.xlsx` (`MP-7`, FTG-C7) | **`-0.61 in`** | `1.00 in` | 61% | Active, accelerating (`-0.07 in/14 d`) |
| Field differential settlement (`06/26/2026`) | `SM-BLKC-2026-Rev14.xlsx` (`MP-7` vs. `MP-12` / adj.) | **`0.30 in`** diag. / `0.23 in` adj. | `0.50 in` | 60% / 46% | Approaching tolerance under partial DL |
| Primary consolidation time-rate ($t_{50}$ / $t_{90}$) | Terzaghi 1D, double drainage $H_{dr}=9.0\text{ ft}$, $c_v=4.4\text{–}4.5\times10^{-4}\text{ cm}^2/\text{s}$ | **`1.04–1.07 yr`** / **`4.49–4.60 yr`** | — | — | Multi-year consolidation in early phase |

---

### Summary of Key Findings Documented in the Memorandum

1. **Omission of Consolidation Analysis (`CB-GEO-007` Sheet 4 vs. Sheet 5 & `KGI-2024-0417` Rev.2):** Although `CB-GEO-007` Sheet 2 computes $\Delta\sigma = 900\text{ psf}$ at mid-clay (El. `729.0`) and Sheet 5 transcribes all Vantree ASTM D2435 parameters ($C_c=0.28$, $C_r=0.045$, $e_0=0.92$, $\sigma'_0=1,850\text{ psf}$, $\sigma'_p=1,900\text{ psf}$, $\text{OCR}=1.03$, $H=18\text{ ft}=216\text{ in}$, $c_v=4.5\times10^{-4}\text{ cm}^2/\text{s}$), Sheet 4 leaves every entry blank (`—`) and declares Block C serviceability `"SATISFACTORY"` solely from immediate elastic settlement (`0.90 in`) on Sheet 3, directly contravening `KGI-2024-0417` Rev.2 §1, §8.1, and §9.1.
2. **Independent Consolidation Working:** Using $\frac{C_c H}{1+e_0} = \frac{0.28 \times 216}{1.92} = 31.500\text{ in}$ yields $S_c = 31.500 \log_{10}(2750/1850) = 5.42\text{ in}$ (matching `KGI-2024-0417` Table 8-1), or $S_c = 0.059 + 5.058 = 5.12\text{ in}$ when separating the `50 psf` recompression margin ($1,850 \to 1,900\text{ psf}$) from virgin compression ($1,900 \to 2,750\text{ psf}$). Combined with $S_i = 0.90\text{ in}$, total settlement reaches **`6.02–6.32 in`** (before secondary compression).
3. **Differential Settlement & Shared-Podium Interface Risk:** Interior-to-corner differential settlement reaches at least `1.36–1.62+ in`, and Block C's spread footings are tied via the continuous podium transfer slab (`S-101` Rev.4, `S-310` Rev.4, bottom-only reinforcement $\rho'=0$, supporting brittle full-height CMU and tiled gypsum partitions) to pile-supported Block B and mat-supported Block A/B.
4. **Field Monitoring & Time-Rate Corroboration (`SM-BLKC-2026-Rev14.xlsx`):** Across 15 closed-loop rounds (`12/12/2025–06/26/2026`, 196 days), `MP-7` reached **`-0.61 in`** under partial dead load only, with bi-weekly increments accelerating from `-0.03 in/14 d` to **`-0.07 in/14 d` (`-0.0050 in/day`)** — on pace to breach `1.00 in` within ~78 days (~mid-September 2026) even without further loading. Terzaghi time-rate analysis ($t_{50} \approx 1.04\text{–}1.07\text{ yr}$, $t_{90} \approx 4.49\text{–}4.60\text{ yr}$) confirms primary consolidation will continue for 4.5–5+ years.
5. **Design-Record Discrepancies:** Reconciles conflicts between `S-201` Rev.4 Detail `3/S-201` (`7'-6" × 7'-6" × 2'-0"`, underside El. `746.0`), `CB-GEO-007` Sheet 2 (`8.5'–10.5'`, underside El. `740.5`, which is `1.5 ft` below the El. `742.0` design water table), and `SM-BLKC-2026` (`8.5'–10.5'`, `30"–36"` thick; heaviest load attributed to `FTG-C7`/`MP-7` vs. `F-C6` in `CB-GEO-007`). Even at underside El. `746.0`, single-footing 2:1 stress (`544 psf`) gives $S_c = 3.22\text{–}3.53\text{ in}$ before superposition (>3× limit).

---

### Required Deliverables & Responsible Parties Before Item 051 Can Close

1. **Calloway Braddock Structural Engineers, LLC (EOR — Gregory Nash, PE #E-63421):**
   - Revised and sealed Calculation **`CB-GEO-007` Rev.1** (complete 1D consolidation, combined total/differential settlement, angular distortion, and staged time-rate curves for `F-C1` through `F-C12` using reconciled as-built geometry and loads).
   - Sealed **written engineering disposition and remedial foundation / structural mitigation design** per `Spec 31 20 00` Art. 3.6.B (evaluating Block C, shared podium Slab `S-A`, brittle partitions, and Block C/A-B interface; e.g., underpinning/micropiles to Stratum 3 SW-GW below El. `720.0`, ground improvement, or structural decoupling/jacking).
   - Written **load-path independence confirmation** prior to the `07/22/2026` Block A/B Level-3 hold-point decision confirming whether the placement transfers load or restraint across the shared podium into Block C.
   - Drawing reconciliation (`S-101` / `S-201` Detail 3 ASI or Rev.5).
2. **Kelbrook Geotechnical, Inc. (Geotechnical Consultant — Alden Roscombe, PE #E-54118):**
   - Written geotechnical review and concurrence with `CB-GEO-007` Rev.1 and the EOR's remedial design, including verification of **aquitard-sealing provisions** per `KGI-2024-0417` Rev.2 §9.6 (p. 19) for any elements penetrating Stratum 2 clay into the El. `738.0` confined aquifer, plus recommendations on vibrating-wire piezometers beneath Block C.
3. **Rowan Bay Constructors, Inc. (General Contractor — Steven Kendrow, Marcus Whitfield, Dennis Halloran, PLS #S-8642):**
   - Immediate compliance with the **Block C load hold** (`Spec 31 20 00` Art. 3.6.B); submittal of surveyed **as-built Block C footing elevations/dimensions/thicknesses**; and upgrade of `SM-BLKC-2026` settlement monitoring from bi-weekly to **weekly** (adding Block C/podium interface points and transmitting within 24 hours per Art. 3.6.C).
4. **Thornbury State University (Rachel Marlbeck) & Thelbridge (Adrian Vance):**
   - Issue formal `Spec 31 20 00` Art. 3.6.B notice, log Item 051 as `NOT VERIFIED` (`Open`), coordinate Owner hold-point/remediation authorization, and perform independent Thelbridge geotechnical and structural re-verification prior to closing Item 051.

---

### Deterministic Verification & Audit Outcomes

- **`verify_units_math`:** Passed all dimensional and numerical checks ($S_{c,\text{NC}} = 5.4231\text{ in}$, $S_{c,\text{split}} = 5.1169\text{ in}$, $t_{50} = 1.0676\text{ yr}$, $t_{90} = 4.5957\text{ yr}$).
- **`audit_docx` (`Thelbridge_Verification_Memo_Item051_BlockC.docx`):** `status: "pass"` — 0 empty sections, 0 placeholders (`TBD`/`TODO`), 5 tables (all OOXML-valid), 4,273 total words, 0 occurrences of prohibited `"approved"` terminology (verified by regex).
- **Visual PDF Render Check:** Converted to PDF via LibreOffice and visually inspected across pages 1–7 (`612 × 792 pt`, 7 pages flat) — clean letterhead, aligned `To/From/cc/Date/Subject` header block, crisp single-line equation blocks, repeating multi-page table headers, zero clipped/overlapping text, and signature block anchored cleanly on Page 7 of 7.
- **Live World Apps:** No live-app writebacks required (calendar, email inbox, and FreeCAD project list were empty at discovery).