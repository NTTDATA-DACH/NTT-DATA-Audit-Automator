"""
Centralized constants for file paths and output organization.
This ensures consistency across all stages and reduces magic strings.
"""
import os


def _env_bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("true", "1", "yes")


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value.isdigit() else default


# Visible build identifier surfaced on `--version`, in Chapter 1.10 and in `report_editor.html`.
BUILD_VERSION = "2026.12-rc1"

# Official BSI audit types (distinguishing initial certification from re-certification).
AUDIT_TYPE_ERST = "Erst-Zertifizierung"
AUDIT_TYPE_RE = "Re-Zertifizierung"
AUDIT_TYPE_1_UEA = "1. Überwachungsaudit"
AUDIT_TYPE_2_UEA = "2. Überwachungsaudit"

VALID_AUDIT_TYPES = (
    AUDIT_TYPE_ERST,
    AUDIT_TYPE_RE,
    AUDIT_TYPE_1_UEA,
    AUDIT_TYPE_2_UEA,
)
CERTIFICATION_AUDIT_TYPES = frozenset({
    AUDIT_TYPE_ERST,
    AUDIT_TYPE_RE,
    "Zertifizierungsaudit",
    "Erstzertifizierungsaudit",
    "Rezertifizierungsaudit",
})
AUDIT_TYPE_ALIASES = {
    "Erstzertifizierungsaudit": AUDIT_TYPE_ERST,
    "Rezertifizierungsaudit": AUDIT_TYPE_RE,
}

# BSI upper guideline for Chapter 1.4 Kurzbeschreibung (scope summary).
SCOPE_MAX_CHARS = 800

# Two Gemini 4 models on the Gemini Enterprise Agent Platform, one role each:
#   - GEMINI_MODEL ('gemini-4-hydrogen', $1.50/$7.50 per 1M): worker for extraction,
#     classification, the Maker pass, and proofreading.
#   - GEMINI_JUDGE_MODEL ('gemini-4-neon', $3.00/$15.00 per 1M): judge for the Checker pass
#     and ReportFinalizer duplicate/AG-split decisions.
# Location is 'global' | 'eu' | 'us' (never a single region); 'eu' routes via the EU endpoint.
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen")
GEMINI_JUDGE_MODEL = os.getenv("GEMINI_JUDGE_MODEL", "gemini-4-neon")
GEMINI_LOCATION = os.getenv("GEMINI_LOCATION", "global").strip().lower() or "global"
GEMINI_API_ENDPOINT = os.getenv("GEMINI_API_ENDPOINT", "").strip()

# Reasoning depth per call: low | medium | high | xhigh (Hydrogen and Neon default to 'high'
# on the server, so AiClient explicitly sends thinking_level on every single request).
THINKING_LEVEL = os.getenv("THINKING_LEVEL", "medium")
CHUNK_THINKING_LEVEL = os.getenv("CHUNK_THINKING_LEVEL", "low")
CHECKER_THINKING_LEVEL = os.getenv("CHECKER_THINKING_LEVEL", "high")
# Ground-truth extraction stays at 'medium' on Hydrogen so its A.1/A.3 prefix warms the cache
# for Chapter-3 Maker calls on the exact same model and thinking level.
EXTRACTION_THINKING_LEVEL = os.getenv("EXTRACTION_THINKING_LEVEL", "medium")

# Output budget per call: max_output_tokens counts thinking AND answer tokens. 65,536 is the API
# default; below 32,768 the model thinks the budget away and returns truncated JSON, so AiClient
# refuses such a value. Above 65,536 the SDK continues the answer in 64K hops (long decode); the
# 1,048,576-token window is shared by input, thinking and output.
MAX_OUTPUT_TOKENS = _env_int("MAX_OUTPUT_TOKENS", 65536)

# Maker/checker (Vier-Augen-Prinzip): every answer that ends up in the report or produces
# a finding is re-judged by a second, independent call against the same source documents.
# Roughly doubles the calls on those stages — set to "false" to fall back to single-pass.
ENABLE_MAKER_CHECKER = _env_bool("ENABLE_MAKER_CHECKER", True)

# Implicit caching on Gemini 4: a request whose prefix (static system_instruction, then the
# attached documents) repeats a recent request's prefix of >= 4,096 tokens on the same model
# is billed at 5 % for that part, with no explicit cache API call. AiClient keeps the system
# prompt 100 % static (no date/timestamp) and warms each prefix before fanning out.

# Batch tier: the AI refiner sends its chunk requests as one Vertex batch job (half price).
# A job that is not done after BATCH_DEADLINE_S is cancelled; what it delivered is kept and the
# remaining chunks run as standard calls. Below BATCH_MIN_ITEMS chunks the detour is not worth it.
ENABLE_BATCH = _env_bool("ENABLE_BATCH", True)
BATCH_DEADLINE_S = _env_int("BATCH_DEADLINE_S", 300)
BATCH_MIN_ITEMS = _env_int("BATCH_MIN_ITEMS", 5)

# Output organization structure:
# output/results/         -> Final stage outputs ready for report generation
# output/temp/           -> Temporary files (PDF chunks, intermediate processing)
# output/intermediary/   -> Idempotent saves with stage-specific subfolders

# =============================================================================
# RESULTS PATHS - Final stage outputs
# =============================================================================
RESULTS_BASE = "output/results"
STAGE_RESULTS_PATH = f"{RESULTS_BASE}/{{stage_name}}.json"  # Format with stage_name
ALL_FINDINGS_PATH = f"{RESULTS_BASE}/all_findings.json"
# The assembled report is written as results/report_<YYMMDD>.json (ReportGenerator);
# the date stamp is deliberate, so there is no single constant path for it. The final
# stage (ReportFinalizer) reads the newest of them and writes report_<YYMMDD>_final.json.
REPORT_FILE_PREFIX = "report_"
FINAL_REPORT_SUFFIX = "_final"

# =============================================================================
# TEMPORARY PATHS - Short-lived processing files
# =============================================================================
TEMP_BASE = "output/temp"
TEMP_PDF_CHUNKS_PREFIX = f"{TEMP_BASE}/pdf_chunks/"
# Vertex batch jobs: one folder per job key holding the request JSONL and the output files.
# A rerun reads the output folder first, so an interrupted job's results are not paid twice.
BATCH_PREFIX = f"{TEMP_BASE}/batch/"

# =============================================================================
# INTERMEDIARY PATHS - Idempotent saves organized by stage
# =============================================================================
INTERMEDIARY_BASE = "output/intermediate"

# Grundschutz-Check-Extraction stage paths
GS_EXTRACTION_BASE = f"{INTERMEDIARY_BASE}/gs_extraction"
GROUND_TRUTH_MAP_PATH = f"{GS_EXTRACTION_BASE}/system_structure_map.json"
GROUPED_BLOCKS_PATH = f"{GS_EXTRACTION_BASE}/zielobjekt_grouped_blocks.json"
EXTRACTED_CHECK_DATA_PATH = f"{GS_EXTRACTION_BASE}/extracted_grundschutz_check_merged.json"
INDIVIDUAL_RESULTS_PREFIX = f"{GS_EXTRACTION_BASE}/individual_results/"
FINAL_MERGED_LAYOUT_PATH = f"{GS_EXTRACTION_BASE}/merged_layout_parser_result.json"

# Document AI processing paths
DOC_AI_BASE = f"{INTERMEDIARY_BASE}/doc_ai"
DOC_AI_CHUNK_RESULTS_PREFIX = f"{DOC_AI_BASE}/chunk_results/"

# RAG Client paths
RAG_BASE = f"{INTERMEDIARY_BASE}/rag"
DOCUMENT_CATEGORY_MAP_PATH = f"{RAG_BASE}/document_category_map.json"
# Per category: every delivered file, its format, and whether/why it reaches the model.
DOCUMENT_INVENTORY_PATH = f"{RAG_BASE}/document_inventory.json"

# Maker/checker protocol: one entry per checked AI answer, so the QS trail of the audit
# shows what the second pass objected to and whether its correction was taken.
CHECKER_LOG_PATH = f"{INTERMEDIARY_BASE}/checker_log.json"

# Final stage over the assembled report: the model's duplicate groups are stored under a
# key over the findings and the prompt (a rerun on an unchanged report costs no call), and
# one log per report records every merge decision, including those not applied.
FINALIZER_BASE = f"{INTERMEDIARY_BASE}/report_finalizer"

# Chapter 5.6: the additional measures the model reads out of the Risikoanalyse, stored under a
# key over the documents and the prompt, so a rerun of Chapter-5 on unchanged input costs no call.
RISIKOANALYSE_MASSNAHMEN_BASE = f"{INTERMEDIARY_BASE}/risikoanalyse"
# A duplicate group is applied only when the model is at least this sure; groups below the
# threshold are logged for the auditor and leave the report untouched.
FINALIZER_CONFIDENCE_THRESHOLD = 0.9
# Many small things make a deviation; the rule of seven says how many. More than this many
# current recommendations pointing in the same direction (i.e. >= 8) become one structural AG
# in the finalizer; up to this count they remain individual E rows. And a collective AG of
# the current audit that bundles more than this many Teilbefunde stays one AG; with two to
# seven, its small Teilbefunde become single recommendations and only the major ones
# (Grundsatz 4b) stay the AG.
FINALIZER_RECOMMENDATION_AG_THRESHOLD = 7
# A semantic duplicate group may fold at most this many findings of the current audit into one.
# Larger groups are topic clusters ("everything about A.1") and are left for the auditor.
FINALIZER_MAX_NEW_PER_GROUP = 3

# =============================================================================
# ASSET PATHS
# =============================================================================
PROMPT_CONFIG_PATH = "assets/json/prompt_config.json"

# BSI IT-Grundschutz-Kompendium, Edition 2023. Generated from the sha256-pinned official
# BSI XML by `python -m src.tools.build_bsi_catalog`; see readme.md ("Katalog aktualisieren").
CONTROL_CATALOG_PATH = "assets/json/bsi_kompendium_ed2023.json"

# The Kürzel under which the audit plan (Chapter 4), the parsed Grundschutz-Check and the
# checklist (Chapter 5) address the Informationsverbund as a whole. Process-layer Bausteine
# (ISMS, ORP, CON, OPS, DER) apply to it, and GRC exports give it no Kürzel of its own, so the
# three must agree on this fixed one or the customer's explanations never reach 5.5.2.
INFORMATIONSVERBUND_KUERZEL = "Informationsverbund"

# JSON Schema for the fully-assembled audit report (used by ReportGenerator to
# validate the report before saving). Replaces the former no-op structural check.
REPORT_SCHEMA_PATH = "assets/schemas/master_report_schema.json"
