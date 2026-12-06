### **Code Architecture (Revised)**

The application is designed to be **modular, scalable, and auditable**, separating concerns into distinct clients, processors, and controllers. This architecture promotes clarity and maintainability.

```
bsi-audit-automator/
│
├── src/
│   ├── clients/
│   │   ├── gcs_client.py       # Handles all Google Cloud Storage interactions.
│   │   ├── rag_client.py       # Manages the document category map (Document Finder) and the per-category format inventory.
│   │   ├── spreadsheet.py      # Reads XLSX/XLSM/CSV into rows; renders a sheet as row text for the model.
│   │   └── ai_client.py        # Handles all Vertex AI Gemini API interactions.
│   │
│   ├── audit/
│   │   ├── controller.py       # Orchestrates all audit stages, manages state, and collects findings.
│   │   ├── finding_sources.py  # Subchapter provenance ("Quelle (Kapitel)") and Chapter-3 summary scopes.
│   │   ├── report_generator.py # Assembles the final report from stage outputs and collected findings.
│   │   ├── report_finalizer.py # Final stage over the (edited) report: duplicate findings, rule of seven (>7 E -> AG; small Teilbefunde of a collective AG with 2-7 -> E, major ones stay AG), final numbers, chapter references.
│   │   ├── report_references.py # Centralizes finding details in Chapter 7.2 and deterministically validates scoped references.
│   │   ├── staleness.py        # Warns when a reused stage result is older than the intermediate files it was computed from.
│   │   └── stages/             # Contains the specific business logic for each audit stage/chapter.
│   │       ├── control_catalog.py # Query layer over the official BSI Kompendium catalog.
│   │       ├── stage_gs_check_extraction.py # Dedicated stage for Grundschutz-Check processing.
│   │       ├── gs_extraction/  # Sub-pipeline of that stage (ground truth, Document AI, grouping, refiner,
│   │       │                   # sheet_parser.py: the deterministic path for an A.4 delivered as spreadsheet,
│   │       │                   # zielobjekt_index.py: resolves Kürzel, names and aliases of Zielobjekte to one canonical Kürzel,
│   │       │                   # anforderung_fields.py: normalised Umsetzungsstatus and Prüfdatum for stages 3 and 5).
│   │       ├── stage_previous_report_scan.py
│   │       ├── stage_1_general.py
│   │       ├── stage_3_dokumentenpruefung.py
│   │       ├── stage_4_pruefplan.py
│   │       ├── stage_5_vor_ort_audit.py
│   │       ├── stage_7_anhang.py
│   │       └── targeted_questions.py # Shared by stages 3 and 5: records a targeted model answer, packs the Feststellungen of a question block.
│   │   └── async_utils.py      # gather_resilient: concurrency that drops failures instead of the run.
│   │
│   ├── tools/                  # Build-time only, never imported at runtime.
│   │   ├── ed23_xml.py         # Pinned download + parser for the official BSI XML-Kompendium.
│   │   ├── sentence_split.py   # German sentence splitter used by that parser.
│   │   └── build_bsi_catalog.py # Converts the XML into the committed catalog JSON.
│   │
│   ├── assets_loader.py        # Cached reader for the JSON assets (prompts, schemas, template).
│   ├── config.py               # Loads, validates, and provides application configuration from env variables.
│   ├── constants.py            # Model IDs, AI switches and every GCS/asset path.
│   ├── logging_setup.py        # Configures application-wide logging.
│   └── main.py                 # Main entry point with CLI argument parsing.
│
├── assets/                     # External, non-code assets for the AI.
│   ├── json/                   # JSON Schemas, the BSI Kompendium catalog, and the master report template.
│
└── ... (Other project files: Dockerfile, requirements.txt, scripts/, terraform/, etc.)
```

**Module Descriptions:**

*   **`src/main.py`**: The application's entry point. It parses command-line arguments (`--run-gs-check-extraction`, `--run-all-stages`, etc.) to determine which part of the pipeline to execute.
*   **`src/clients/`**: This directory contains thin clients responsible for communicating with external GCP services, encapsulating all API-specific logic.
    *   **`gcs_client.py`**: Handles all Google Cloud Storage I/O.
    *   **`ai_client.py`**: The single entry point for every Gemini call on the Gemini Enterprise Agent Platform (formerly Vertex AI). One model, `gemini-4-argon`; it handles the generation config (thinking level, output budget with long-decode continuation, JSON schema, no sampling parameters), asynchronous parallel requests, the transient-only retry policy, schema-enforced JSON generation and token accounting. Every reply — standard or batch — is validated against the schema that was sent and a truncated answer (`MAX_TOKENS`, a surviving `CONTINUATION`) is retried, never passed on; checker verdicts carry the stage that produced them (a contextvar set by the controller), so the QS trail stays correct under parallel stages. Caching is **implicit**: the persona and the source documents go first and the varying prompt last, so a repeated prefix is discounted by the API with no cache to manage. `generate_json_batch` is the **batch tier**: it writes the requests as JSONL to GCS, runs one batch job with a 300 s deadline, cancels on the deadline and returns what was delivered, keyed by content so a rerun reuses it. `generate_checked_json_response` adds the **maker/checker** pass: the same model at the checker thinking level (`high`) re-judges the answer against the same source documents and may replace it with a corrected one; every verdict is recorded for the controller to persist.
    *   **`rag_client.py`**: The "Document Finder". It manages a map of document filenames to BSI categories, creating this map on-demand if it doesn't exist, reconciling a cached map with the bucket on every start (vanished files are dropped, new uploads classified), and providing GCS URIs of relevant documents for analysis tasks. A category without documents yields no URIs — never the whole corpus — so the "document missing" guards of the stages hold. It decides per file what the model gets (`select_model_documents`: spreadsheets as row text, a spreadsheet replacing a PDF of the same name, unreadable formats skipped) and writes that decision per category to `document_inventory.json`.
    *   **`spreadsheet.py`**: Row reader for XLSX/XLSM/CSV (German Excel CSV defaults included) and the `render_sheet_text` used by `ai_client.py` to attach a spreadsheet as a text part.
*   **`src/audit/controller.py`**: The main orchestrator of the audit. It defines the sequence of stages to run (starting with the extraction stage), manages resumability, and acts as the **central collector for all audit findings**.
*   **`src/audit/stages/`**: Each module in this directory contains the business logic for a specific part of the audit.
    *   `stage_gs_check_extraction.py`: A dedicated pre-processing stage. It implements the "Ground-Truth-Driven Semantic Chunking" strategy to create authoritative intermediate files (`system_structure_map.json` and `extracted_grundschutz_check_merged.json`) that are consumed by other stages. The spreadsheet path writes a `zielobjekte` registry into the extraction: Zielobjekte sharing a document Kürzel get the canonical Kürzel `<Kürzel> <Name>`, and `gs_extraction/zielobjekt_index.py` resolves any spelling (Kürzel, name, alias) to it for the coverage check in 3.6.1 and the lookups in 5.5.2.
    *   `control_catalog.py`: The query layer over `assets/json/bsi_kompendium_ed2023.json` — the official BSI IT-Grundschutz-Kompendium, Edition 2023, generated from the sha256-pinned BSI XML by `src/tools/build_bsi_catalog.py`. It answers "which requirements does this Baustein have", "what level (B/S/H) is this requirement" and "which are the Basis-Anforderungen (MUSS)". Requirements marked ENTFALLEN are never handed out, and Bausteine the institution defined itself are not in the catalog.
    *   The other `stage_X_...py` modules define the AI prompts, select appropriate schemas, call the `ai_client`, and return structured results. They rely on the `rag_client` for document context and, where applicable, the outputs from the extraction stage.
*   **`src/audit/report_generator.py`**: This module is responsible for the final, deterministic assembly of the report. It populates the `master_report_template.json` by merging in the JSON results from each stage file and reading `all_findings.json` to populate the categorized tables in Chapter 7.2 with exact subchapter provenance (`3.3.2`, `5.6.1`). Detailed finding descriptions stay exclusively in Chapter 7.2; chapter findings and summary Vota carry concise assessments plus structured `findingReferences` verified by `report_references.py`.
*   **`src/audit/report_finalizer.py`**: The last stage, run on the assembled and hand-edited report JSON rather than on the stage results, so the auditor's edits (and the audit plan in chapter 4) survive. It collects the findings of chapter 7.2, merges rows with identical text in code, asks the model once for semantic duplicate groups and qualifying structural recommendation summaries (> 7 current recommendations pointing in the same direction, promoted to an `AG` with `Status = "Offen"`, `Behebungsfrist = "30 Tage nach Audit"`, merged sources, and preserved constituent evidence), closes superseded or unrefound document-review findings of the previous audit, renumbers remaining new findings after the previous audit's numbers, updates scoped references across the chapters without touching customer asset/room identifiers, validates schema and reference invariants, and writes `report_<date>_final.json` plus a decision log under `output/intermediate/report_finalizer/`. The same model call breaks each AG of the current audit into Teilbefunde and grades each on its own (Grundsatz 4b: AG only for what matters); code applies the rule of seven in the other direction (more than seven stay one collective AG; with two to seven the small Teilbefunde become recommendations and the major ones stay the AG), checks that the split neither loses nor invents evidence, records the AG's number as `source_finding_id` on the new rows, never reassigns the number of a dissolved AG, and moves every reference. After a split, a second call groups the changed rows again; only duplicates of the new recommendations are applied, they are not summed up to an AG again. `--propose-ag-split` turns the splits into proposals in the log. `src/audit/report_references.py` holds the shared reference rules: an ID is an error only where the pipeline writes IDs (structured `findingReferences`, "Kapitel 7.2 (...)" clauses); ID-shaped tokens in free text are warnings and are never rewritten unless Chapter 7.2 holds that number.