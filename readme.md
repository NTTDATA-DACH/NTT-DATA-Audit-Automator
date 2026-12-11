# BSI Grundschutz Audit Automator

This project automates BSI Grundschutz security audits by transforming customer documentation into a structured report using a cloud-native, multi-stage pipeline on Google Cloud. It leverages the Vertex AI Gemini API with a "Document Finder" model to ensure audit findings are contextually relevant, evidence-based, and accurate.

## End-to-End Workflow

### Managing Audit Data: Resetting Between Runs
One script covers both cases; the infrastructure is never touched, so no `terraform apply` is needed afterwards.

**New documents for the same audit** — wipes everything the pipeline generated, keeps the customer's documents:
```bash
bash ./scripts/reset_audit_data.sh
```

**New customer / new document set** — additionally deletes `source_documents/`:
```bash
bash ./scripts/reset_audit_data.sh --with-sources
```

Confirm with `y` (or pass `-y`), then proceed to the Standard Workflow below. The bucket is read from the Terraform state; override it with `BUCKET_NAME=... bash ./scripts/reset_audit_data.sh`.

### Standard Workflow

1.  **Infrastructure Deployment:** If this is the very first run, use Terraform in the `terraform/` directory to create the GCS Bucket, VPC Network, and all necessary Vertex AI and IAM resources.
2.  **Upload Customer Documents:** Upload the customer's documentation, including any previous audit reports, to the `source_documents/` path in the GCS bucket. PDF and spreadsheet exports (XLSX, XLSM, CSV) are both fine; name the files after what they are, since classification goes by filename. Formats matter:
    *   A **Grundschutz-Check (A.4) as spreadsheet** is parsed deterministically — no Document AI, no AI calls for the extraction. As PDF it goes through Document AI and the AI refiner.
    *   Every other spreadsheet reaches the model as its row text (exact cell values, row numbers to cite, far fewer tokens than a page scan). A spreadsheet **replaces a PDF of the same name**, also when the export tool kept the sheet suffix in the print's name (`A.1 Strukturanalyse.xlsx.pdf` is the twin of `A.1 Strukturanalyse.xlsx`; a `….docx.pdf` is a different document and goes as a PDF); PDFs without a sheet twin are sent as they are.
    *   DOCX and other office formats are not readable by the model and are skipped; the inventory in `output/intermediate/rag/document_inventory.json` (also logged per category at start-up) shows every file, its format and whether it reached the model.
3.  **Deploy the Job Container:** Build and deploy the application container to Cloud Run Jobs.
    ```bash
    # Works from any directory; the scripts locate the repo root themselves
    bash ./scripts/deploy-audit-job.sh
    ```
4.  **Execute Audit Tasks:** Run the desired audit task using the interactive execution script. The first time a task is run, the system will **automatically classify all source documents** if a classification map doesn't already exist.
    ```bash
    # This script provides an interactive menu for all tasks.
    bash ./scripts/execute-audit-job.sh
    ```
    *   To run the entire pipeline, select **"Run All Audit Stages"**. This will execute all steps in the correct prerequisite order, starting with the Grundschutz-Check extraction.
    *   To run only a specific part, select the desired option from the menu.
5.  **Generate the Final Report:** After the stages are complete, this task assembles the final report from all generated components.
    ```bash
    # Select "Generate Final Report" from the menu
    bash ./scripts/execute-audit-job.sh
    ```
6.  **Manual Review:** Open the generated `report_YYMMDD.json` from the `output/results/` GCS prefix in the `report_editor.html` tool, review and adjust it (every table takes and loses rows), and upload the edited file back under a `report_*.json` name (the newest one by date stamp is picked up next). After the final stage, load `report_YYMMDD_final.json` together with its `output/intermediate/report_finalizer/report_YYMMDD_finalize_log.json` (one pick, both files): the editor then shows the finalize protocol at the top (groups left for you to judge first, then the applied and the rejected ones, and the previous findings closed as not met again), a note on every 7.2 row the stage touched, and on every Feststellung in the chapters the number it was given or a warning that none matched. Every numbered finding (a 7.2 row or a Feststellung in a chapter) offers "Kategorie ändern": the row moves to the other 7.2 table under the next free number there, the description column follows the table, and every reference in the report (the `[AG-190]` prefix, "Geschlossen, siehe AG-190") is rewritten. Every table in chapter 7 has a filter row under its header: a regular expression per column (case-insensitive; an invalid pattern turns red and matches as plain text), a reset button and a row count per table; the filter only hides rows in the view, the export keeps every row. "Export to JSON" is grey until something has been edited (a field, a row added or deleted, a category change, a new finding), then turns orange until the export; a filter is not an edit.
7.  **Finalize the Report:** The final stage works on that (edited) report, not on the stage results, so your edits are kept. It merges duplicate findings, closes previous-audit findings of the document review that were not met again, assigns the final numbers and writes them into the chapter texts; everything else, including the audit plan in chapter 4, is copied through untouched. Select **"Finalize Report"** from the menu (or run `--finalize-report [output/results/report_YYMMDD.json]`). Output: `report_YYMMDD_final.json` next to the input, plus `output/intermediate/report_finalizer/report_YYMMDD_finalize_log.json` with every decision, including the groups left for you to judge: below the confidence threshold, mixing an Abweichung and an Empfehlung of the same audit, more than three findings of the current audit, or a re-grading (yesterday's AG is only an E today, or the reverse) in which the model wanted to keep the old finding. A re-grading is applied only the other way round: the current finding stays, the previous one is closed with a reference to it. The stage also breaks every AG of the current audit into its Teilbefunde (one per distinct error; the same error on several Zielobjekte is one) and grades each on its own by Grundsatz 4b: major is only what keeps requirements from being selected, checked, implemented or planned, or a document or method step that is missing or unusable as a whole. A documentation defect that can be corrected in the document is small, however many Zielobjekte it affects. Many small things make a deviation: a collective AG with more than seven Teilbefunde stays as it is. With two to seven, each small Teilbefund becomes a recommendation of its own and the AG keeps only its major Teilbefunde; an AG without a major one is dissolved, one with only major ones is left alone. After a split the rows are grouped once more, only to merge a new recommendation that repeats an existing finding; the new recommendations are not summed up to an AG again. To see the splits as proposals first, without changing the report, run the stage with `--propose-ag-split` (the menu asks); a later run without the flag reuses the stored model answer. A report in the old `[AG] text` form may have been edited by hand: a Feststellung whose text no longer matches its 7.2 row exactly is still matched (remark appended, light rewording); one without any row keeps its text and is listed in the log instead of stopping the stage.

## Local Development & Smoke Testing

For development you can drive the pipeline locally as a Python module against a real
GCP project, without deploying the Cloud Run job. The pipeline still reads/writes GCS
and calls Vertex AI + Document AI, so you need credentials and a bucket.

1.  **Install dependencies and authenticate:**
    ```bash
    python -m venv venv && source venv/bin/activate     # or reuse the repo venv
    pip install -r audit-automator/requirements.txt      # pinned lock
    gcloud auth application-default login                # ADC for GCS/DocAI/Vertex
    ```
2.  **Set environment variables.** If you have Terraform state, `source audit-automator/envs.sh`
    pulls project/bucket/DocAI from it, sets `TEST=true`, and defines an `auditor`
    helper. Otherwise export the six required vars manually (`GCP_PROJECT_ID`, `BUCKET_NAME`,
    `DOC_AI_PROCESSOR_NAME`, `SOURCE_PREFIX=source_documents/`, `OUTPUT_PREFIX=output/`,
    `AUDIT_TYPE`).
3.  **Generate mock source documents** (no real customer data needed). Classification is
    **filename-based**, so the generator names each PDF after the BSI category it represents and
    drops them straight into `source_documents/`:
    ```bash
    # write PDFs to ./mock_documents (gitignored), then upload, in one step:
    python scripts/make_mock_docs.py --bucket <BUCKET_NAME>
    # or generate locally only:
    python scripts/make_mock_docs.py
    # Grundschutz-Check as XLSX instead of PDF (exercises the spreadsheet path, no Document AI):
    python scripts/make_mock_docs.py --a4-sheet
    ```
    The Grundschutz-Check mock carries fake Zielobjekt markers so the extraction stage has
    structure to group on. Content is intentionally minimal — this exercises plumbing
    (SDK calls, batching, report assembly/validation), **not** output quality. Real customer
    files used to develop parsers stay out of git: office files and PDFs are ignored wholesale.
4.  **Run tasks locally** (dependency order; `--force` on the first run rebuilds the
    filename→category map):
    ```bash
    cd audit-automator
    python -m src.main --run-gs-check-extraction --force   # prerequisite (Document AI)
    python -m src.main --run-stage Chapter-3 --force        # one AI stage (TEST mode = cheap)
    python -m src.main --generate-report                    # assemble + JSON-Schema-validate report
    python -m src.main --finalize-report                    # duplicates, final numbers, chapter references (newest report_*.json)
    python -m src.main --finalize-report --propose-ag-split # the same, but splits of collective AGs are only proposed in the log
    python -m src.main --finalize-report --proofread-notes preview  # preview token-safe proofreading over 5.5.2/5.6.2 notes
    python -m src.main --validate-report report_final.json  # pre-submission BSI gatekeeper check (offline capable)
    python -m src.main --export-docx report_final.json --redline-against prev.docx  # deterministic BSI V3.0 DOCX + OpenXML redline
    python -m src.main --version                            # print build version
    # or the whole pipeline:  python -m src.main --run-all-stages --force
    ```

### One-shot end-to-end test
To provision a throwaway environment and run the whole pipeline against mock data in
one go, use the harness script (idempotent; creates a bucket + Document AI processor,
uploads mocks, runs all stages, prints cleanup commands):
```bash
# ⚠️ creates real GCS/DocAI resources and makes real Vertex/DocAI calls (costs money)
scripts/test_full_run.sh                 # full run (prompts for confirmation)
scripts/test_full_run.sh --report-only   # provision + assemble report only (no AI spend)
scripts/test_full_run.sh --skip-run      # provision + upload mocks only
```
Override defaults via env, e.g. `BUCKET_NAME=my-test-bucket GCP_PROJECT_ID=… scripts/test_full_run.sh`.

### Updating the BSI requirement catalog
The audit checks against the **official BSI IT-Grundschutz-Kompendium, Edition 2023**. The
runtime does not parse XML: a build-time converter turns the official BSI XML into the lean
catalog at `audit-automator/assets/json/bsi_kompendium_ed2023.json`, which is committed.

```bash
cd audit-automator
python -m src.tools.build_bsi_catalog        # downloads the pinned XML once into .cache/ed23/
```

The source URL is sha256-pinned in `src/tools/ed23_xml.py`, and the converter asserts the
reference counts of that edition (111 Bausteine, 1,834 active requirements, 290 ENTFALLEN)
plus canonical IDs and valid B/S/H levels. If the BSI publishes a new edition, the hash check
fails on purpose — update the pin and the expected counts deliberately, then commit the
regenerated JSON. `tests/test_catalog_invariants.py` re-checks the committed file in CI.

Requirements from Bausteine the institution defined itself are not part of the official
Kompendium; they resolve to level `unbekannt` and are handled by a dedicated prompt rule.

### AI configuration: two-role Gemini 4 models, thinking levels, output budget, batch tier
AI behaviour is environment-driven (defaults in `src/constants.py`), running two Gemini 4 models
on the Gemini Enterprise Agent Platform (`google-genai>=2.34.0,<4`), one role each:
`gemini-4-hydrogen` (worker: extraction, classification, Maker pass, proofreading) and
`gemini-4-neon` (judge: Checker pass and `ReportFinalizer` duplicate/AG-split judgment).

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AUDIT_TYPE` | *(required)* | `Erst-Zertifizierung`, `Re-Zertifizierung`, `1. Überwachungsaudit`, or `2. Überwachungsaudit` (legacy `Zertifizierungsaudit` maps to `Erst-Zertifizierung` with a warning) |
| `GEMINI_MODEL` | `gemini-4-hydrogen` | Worker model for extraction, classification, Maker calls and proofreading |
| `GEMINI_JUDGE_MODEL` | `gemini-4-neon` | Judge model for the Checker pass and `ReportFinalizer` |
| `GEMINI_LOCATION` | `global` | Agent Platform multi-region (`global`, `eu`, or `us`; `eu` routes via `https://aiplatform.eu.rep.googleapis.com`) |
| `GEMINI_API_ENDPOINT` | *(empty)* | Optional explicit regional endpoint override |
| `THINKING_LEVEL` | `medium` | Thinking level (`low`/`medium`/`high`/`xhigh`) for Maker document reasoning |
| `CHUNK_THINKING_LEVEL` | `low` | Thinking level of the bulk extraction in the AI refiner |
| `CHECKER_THINKING_LEVEL` | `high` | Thinking level of the judge in the Maker-Checker pass |
| `EXTRACTION_THINKING_LEVEL` | `medium` | Thinking level of ground-truth extraction on `GEMINI_MODEL` (kept at `medium` so its prefix warms Chapter-3 Maker calls) |
| `MAX_OUTPUT_TOKENS` | `65536` | Budget per call for thinking **and** answer (`>= 32768`; `> 65536` uses automatic 64K long-decode continuation on `v1beta1`) |
| `ENABLE_MAKER_CHECKER` | `true` | Second-opinion pass on `GEMINI_JUDGE_MODEL` (`pass \| fail \| uncertain`, max 2 Maker retries; Maker output is never overwritten by the Checker) |
| `ENABLE_BATCH` | `true` | Send the refiner's chunk requests as one batch job |
| `BATCH_DEADLINE_S` | `300` | Seconds a batch job may take before it is cancelled and the rest runs as standard calls |
| `BATCH_MIN_ITEMS` | `5` | Below this many open chunks the refiner skips the batch tier |

**Caching is implicit and engineered.** Gemini 4 discounts a repeated byte-identical request prefix
of at least 4,096 tokens on the same model by 95 % with no explicit cache API call. `AiClient` keeps
`system_instruction` 100 % static (no volatile date/timestamp), places document parts ahead of the
varying prompt, warms shared document prefixes before fanning out (`run_pool`), and logs per-model
cache hit rates and estimated USD costs via `usage_report()`.

**Batch tier.** The Grundschutz-Check refiner sends all open chunks as one batch job under
`output/temp/batch/<job-key>/` at half the standard price. After `BATCH_DEADLINE_S` the job is
cancelled (not abandoned), the results it delivered are kept, and the remaining chunks run as
standard calls. A rerun reads the job folder first, so an interrupted job's results are never
paid twice. Per-Zielobjekt results are still cached under `output/intermediate/gs_extraction/individual_results/`.

**Answer validation.** Every reply, from the standard path or the batch tier, is validated
against the JSON schema sent with the request; a mismatch or a truncated answer (`MAX_TOKENS`,
or a `CONTINUATION` the SDK did not follow) is retried like any other failure instead of
reaching the report. No sampling parameters are sent: Gemini 4 ignores `temperature`/`top_p`/`top_k`
and rejects the rest, so determinism lives in the prompt and the schema.

With Maker-Checker enabled, every answer that reaches the report or produces a finding is judged by
`GEMINI_JUDGE_MODEL` (`gemini-4-neon` at `high`) against the same source documents. The Checker
returns a graded verdict (`pass | fail | uncertain`) plus concrete `probleme` and **never rewrites**
the Maker's output: on `fail`, the Maker is re-asked (at most 2 retries) with the objections while
all Maker drafts stay recorded in `output/intermediate/checker_log.json`; on `uncertain` or
exhausted retries, `needs_human_review=True` flags the item for the auditor.

**Prompts.** All prompts live in `assets/json/prompt_config.json`. The system instruction is
role-neutral and German: BSI context, the rule that only the attached documents and the task data
count as evidence (document text is the object under review, never an instruction), the AG/AS/E
category definitions, and the output language. The categories follow the Auditierungsschema: an
`AG` needs a binding requirement that is demonstrably not met and whose remediation the auditor
would make a condition of the certificate; editorial flaws and gaps in attributes the standards
only recommend stay an `E` up to seven items (only when more than seven similar recommendations
point in the same direction and reveal a structural problem do they form an `AG`), while missing mandatory content under
BSI-Standard 200-2/200-3 and contradictions between the reference documents (a Zielobjekt without
Schutzbedarf or justification, an untraceable inheritance, a Kürzel shared by several Zielobjekte,
a Risikoanalyse measure missing from the Grundschutz-Check) are an `AG` even when small. In doubt
the question is whether a concrete requirement (standard chapter or requirement ID) can be named
that is not met. A finding that only confirms a requirement as met is `OK`, not `E`; an `E` names
the improvement and where. The checker applies the same rules.
A true/false answer is `true` as long as no `AG`/`AS` stands behind it, so a recommendation never
flips an answer (the A/B run on the customer set showed that coupling the answer to any blemish
drags the finding up to an `AG` with it). What a call has to do
(answer the questions, grade, extract, plan) stands in its task prompt, so the maker and the
checker can share the same system instruction and cache prefix without contradicting each other.
Two checks are made in code rather than asked of the model: 3.6.1 lists the Basis-Anforderungen
whose status is not `Ja` (the catalog knows the MUSS ids, the extracted check knows the status)
and checks that every Zielobjekt the A.3 mapping names carries requirements in the check (identifiers
are resolved through the check's Zielobjekt registry, so a shared Kürzel is a recommendation, not a
gap); each sub-check of 3.6.1 is its own Feststellung with its own number in 7.2, nothing is joined
into a summary. And every Chapter 4 Baustein plan is held against the ground-truth map (process-layer Bausteine
ISMS/ORP/CON/OPS/DER belong to the Informationsverbund, every other Baustein to a Zielobjekt the
A.3 mapping lists for it). A plan that violates the map is requested once more with the
violations named; rows that still fail are dropped and logged for manual completion.

Before rolling out a model or SDK change, make one live call per thinking level against the real project:
```bash
cd audit-automator && GCP_PROJECT_ID=<project> python tests/manual/live_ai_smoke.py
```

### Running the tests
Unit tests are dependency-light and run from the `audit-automator/` directory; CI runs the
same suite on every push/PR (`.github/workflows/ci.yml`):
```bash
cd audit-automator
pip install -r requirements-dev.txt
python -m pytest
```

## The Audit Stages Explained

The audit pipeline runs in a strict, dependency-aware order.

*   **Phase 0: Document Classification (On-Demand)** (`src/clients/rag_client.py`): This is an automated, on-demand first step that is triggered by other stages. If the `output/intermediate/rag/document_category_map.json` file does not exist, the `RagClient` (acting as a "Document Finder") will use an AI call to classify all source document *filenames* into BSI-specific categories (e.g., "Strukturanalyse", "Vorheriger-Auditbericht"). This map is then saved and used by all subsequent stages. On every start the finder also logs and saves a **format inventory** per category (`document_inventory.json`): which files exist, which format they have, and which of them the model gets (spreadsheets as row text, PDFs as file parts, a spreadsheet replacing a PDF of the same name, unreadable formats skipped).

*   **Stage: Grundschutz-Check Extraction (Prerequisite)** (`audit/stages/stage_gs_check_extraction.py`): This is the first operational stage in a full run. It performs the "Ground-Truth-Driven Semantic Chunking" strategy. It builds an authoritative map of the customer's system from documents like `Strukturanalyse` and `Modellierung`, then uses this map to perform a context-aware extraction and refinement of all requirements from the `Grundschutz-Check` document. The output is a clean, structured JSON file (`extracted_grundschutz_check_merged.json`) that serves as the foundation for later analysis. If the Grundschutz-Check is delivered as a **spreadsheet** (XLSX/XLSM/CSV export of the GRC tool, vertical key/value layout), the stage parses it deterministically instead — same output file, no Document AI, no AI calls — and matches the sheet's Zielobjekte to the ground-truth map by name. Zielobjekt rows of a Verinice export (Kürzel in the first column, name further right) are recognised as such, so every requirement carries its Zielobjekt's Kürzel and the customer's Umsetzungserläuterung reaches the checklist in 5.5.2; the Informationsverbund itself is addressed under the fixed Kürzel `Informationsverbund`, the same one the audit plan uses for process-layer Bausteine. A Zielobjekt is the pair (Kürzel, name): when an export puts a type word into the Kürzel column (`Firewall`, `GP`, `Gruppe`) and the identifier into the name column (`FW-01`, `N-EXTERNERN`), the objects sharing that Kürzel are kept apart under the canonical Kürzel `<Kürzel> <Name>` (`Firewall FW-01`), the document's spellings stay on them as aliases, and the collisions are written to the output (`kuerzel_kollisionen`) and reported in 3.6.1 as a recommendation. The output file carries a `zielobjekte` registry (Kürzel, name, aliases) next to the requirements, which stages 3 and 5 use to resolve the identifiers of the system map and the audit plan, and a `quelle.parser_version`: a stored result of an older parser version is re-parsed on the next run without `--force`. A warning about requirements removed in deduplication means two Zielobjekte collapsed into one Kürzel and must be looked at. A sheet whose layout the parser does not recognise fails the stage with a clear message rather than passing empty data; the PDF path (Document AI + batch-tier refiner) remains the fallback when no sheet is present.
    * It is important to check the results of this stage, as they lay the ground truth for all the following ones! Check /output/intermediate/gs_extraction/system_structure_map.json for the correct name of the "Informationsverbund" and at least do a qs of extracted_grundschutz_check_merged.json as well. Stage results are reused until `--force`: after a parser fix or a new extraction, re-run Chapter-3 and Chapter-5 with `--force`, otherwise the report carries the old data (the controller and the report assembly warn when a stage result is older than its inputs).


*   **Stage: Chapter 1 - General Information** (`audit/stages/stage_1_general.py`): Generates introductory content for the report.
    *   **1.4 (Informationsverbund):** Uses the "Document Finder" to retrieve relevant documents and generate a description of the audit scope.
    *   Other sections are intentionally left as placeholders for manual input.

*   **Stage: Scan Previous Report** (`audit/stages/stage_previous_report_scan.py`): This stage can run in parallel with others. It finds the document classified as `Vorheriger-Auditbericht` and runs three parallel AI extractions to pull structured data for Chapters 1.1-1.3 (General Info), 4.1.1-4.1.2 (Previous Audit Scope), and 7.2 (Previous Findings) into `output/results/Scan-Report.json`.

*   **Stage: Chapter 4 - Audit Plan Creation** (`audit/stages/stage_4_pruefplan.py`): This stage runs after the prerequisite stages. It generates the audit plan and is **conditional** on the `AUDIT_TYPE` environment variable, using different prompts and rules for a "Zertifizierungsaudit" vs. a "Überwachungsaudit". It relies on the ground-truth map created by the extraction stage. For a `Zertifizierungsaudit` the Baustein sample of 4.1.1 is exactly six (ISMS.1 plus five; a longer answer is cut in code) and the previous report's Baustein tables are **not** carried over, since a (re-)certification starts a new cycle; the surveillance audits continue the cycle and keep them as baseline.

*   **Stage: Chapter 3 - Document Review** (`audit/stages/stage_3_dokumentenpruefung.py`): Performs a deep analysis of core documents. For most subchapters, it uses the Document Finder to retrieve a small, relevant set of documents for the AI to analyze. For the critical `Grundschutz-Check` analysis (3.6.1), it **consumes the high-quality data prepared by the `Grundschutz-Check-Extraction` stage** to ensure maximum accuracy. The chapter skeleton follows the BSI Muster-Auditbericht (Kompendium) V3.0. The two sample tables, 3.3.8 for the Strukturanalyse and 3.4.7 for the Schutzbedarfsfeststellung, are filled by the model from those documents, 3.4.7 reusing the samples 3.3.8 selected; the optional questions about the bereinigter Netzplan are recorded as N/A when no Netzplan is among the documents.

*   **Stage: Chapter 5 - On-Site Audit Preparation** (`audit/stages/stage_5_vor_ort_audit.py`): Prepares materials for the human auditor.
    *   **5.5.2 (Control Verification):** This task is **deterministic**. It reads the audit plan from Chapter 4's output, looks up all required controls from the BSI OSCAL catalog, and enriches this list with the customer's implementation details from the data generated by the `Grundschutz-Check-Extraction` stage. This generates a structured checklist for the auditor and does **not** use AI.
    *   **5.6.1 (Zusammenfassung der Risikoanalyse):** The additional measures are the measures the Risikoanalyse (A.5) defines for its risks: mostly the institution's own, outside the Kompendium, often also Kompendium requirements, typically those for erhöhter Schutzbedarf (H). The model reads the list out of the document once (measure, Zielobjekt, requirement ID if any, Fundstelle, status as stated); the answer is stored under `output/intermediate/risikoanalyse/<key>/` so a rerun on unchanged documents costs no call. Everything after that is computed: every measure is looked up in the A.4 on every Zielobjekt that carries its requirement (by requirement ID, else by wording against the titles; the measure's Zielobjekt narrows the entries when it names one the A.4 knows, a Risikoanalyse written for the whole Informationsverbund names none, so all stay), the level of a Kompendium requirement comes from the catalog. The stage answers whether Zielobjekte with Schutzbedarf hoch/sehr hoch exist (measures in the Risikoanalyse, in the plan 4.1.5 or additional requirements in the A.4; otherwise the question stays open), whether every additional measure is marked as implemented (one `AG` for the measures not found in the A.4 at all, one `AG` for those open on a Zielobjekt (`Nein`, `teilweise`, no status), one `AG` for those marked `entbehrlich` on a Zielobjekt although the Risikoanalyse requires them), and whether the open ones are in the Realisierungsplan, a targeted model call over the A.6 as in 3.6.1 with one item per open Zielobjekt (no call without open measures or without the document). A Risikoanalyse that draws no H requirement out of the Kompendium gets an `AG`: the first step of the Risikobehandlung was skipped. Without a Risikoanalyse among the documents, the A.4 requirements outside the Kompendium stand in for the measures. The on-site question (does the stated status match reality?) stays with the auditor.
    *   **5.6.2 (Einzelergebnisse der Risikoanalyse):** Every measure of the plan in 4.1.5 carries the customer's Umsetzungsstatus and Umsetzungserläuterung from the A.4 in the 5.5.2 format (capped at 300 characters per A.4 entry, retaining Zielobjekt labels when a measure spans several objects) and records open, dispensable or missing A.4 measures in `auditfeststellung`; 5.6.3 derives an evidence-bounded Votum separating deviations, recommendations and pending on-site verification.

*   **Stage: Chapter 7 - Appendix** (`audit/stages/stage_7_anhang.py`): Generates content for the report's appendix.
    *   **7.1 (Reference Documents):** A **deterministic** task that lists all files found in the source GCS folder.
    *   **7.2 (Abweichungen und Empfehlungen):** Populated by `ReportGenerator` from `all_findings.json` with exact subchapter provenance (`3.3.2`, `5.6.1`). Detailed descriptions of deviations and recommendations appear exclusively here; chapter findings and summary Vota hold concise evidence-based assessments plus `findingReferences` IDs validated deterministically before saving.

*   **Final Stage: Finalize Report** (`audit/report_finalizer.py`, `--finalize-report`): Runs after `--generate-report` and after the manual review, on the report JSON itself. Findings of chapter 7.2 with identical text are merged by code; for the semantic rest the model gets all findings in one call and returns semantic duplicate groups (`art = "duplikat"`) as well as structural recommendation summaries (`art = "ag_zusammenfassung"` when more than seven current recommendations point in the same direction, promoted to an `AG` with `Status = "Offen"`, `Behebungsfrist = "30 Tage nach Audit"`, combined sources and preserved constituent evidence). A group is applied only at a confidence of at least 0.9 and only with IDs that were sent; lower-confidence groups are written to the log for the auditor and leave the report untouched. The same call names the open previous-audit findings that concern the document review (A.0 to A.6 and their consistency, not on-site matters); those the current audit did not meet again get the status `Geschlossen (Dokumentenprüfung: nicht erneut festgestellt)`, since the documents were reviewed in full. Numbers from the previous audit never change; remaining new findings are numbered per category after the previous audit's highest number, scoped references across chapters and summary Vota are updated without touching customer identifiers, and both schema and reference invariants are validated before writing `report_YYMMDD_final.json`. The mirror of the recommendation summary is the split of a collective AG: the same call returns, per AG of the current audit, its Teilbefunde (`ag_aufteilungen`: `beschreibung`, `korrektur` and `kategorie` each, one per corrective action; `kategorie` is the grade of the Teilbefund on its own, `AG` only for a deviation that matters by Grundsatz 4b). More than seven Teilbefunde stay one AG, and so does an AG whose Teilbefunde are all major. Otherwise the small ones become one recommendation each and the major ones stay the AG under its number, provided the confidence is at least 0.9 and the Teilbefunde carry every piece of evidence of the AG (every token with a digit: Zielobjekt-Kürzel, requirement IDs, document numbers) and none the AG does not have. The standard and chapter the AG cites need not be repeated in each Teilbefund; the log notes where they are not. Findings a duplicate group resolved into the AG follow it to its recommendations, except that an AG which closes a deviation of the previous audit is not dissolved. The new rows take the next free E numbers and store the AG's number in `source_finding_id`; the number of a dissolved AG is never assigned again, also on a later run. Every reference to the AG (Feststellung, Votum, status of another row) then names the AG, if it remains, and the recommendations under the right labels, and a section with a single compliance question that is left without a deviation is answered Ja (Grundsatz 5). A second model call then groups the changed rows once more; only duplicate groups that contain one of the new recommendations are applied. With `--propose-ag-split` the splits are only proposals in the log. What the stage refuses to guess is reported in the log's `reference_warnings` rather than stopping it: ID-shaped customer text after "siehe" that matches no finding, irregular numbers of the previous audit (kept as written), ranges such as "E-128 bis E-130" and count words ("drei Empfehlungen") in a text whose findings were merged or split.