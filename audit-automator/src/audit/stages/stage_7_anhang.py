# src/audit/stages/stage_7_anhang.py
"""Chapter 7.1 ('Referenzdokumente') deterministic builder with twin deduplication and metadata extraction.

Data flow:
  - Lists source blobs in GCS, filters out `Vorheriger-Auditbericht` (and `Zertifizierungsantrag`)
    via `document_category_map.json`, and collapses `.xlsx` + `.xlsx.pdf` export twins using the
    same `_stem` rule as `rag_client.select_model_documents` so each reference document appears once.
  - Extracts canonical BSI reference numbers (`A.0.1`..`A.6`), clean titles, and real document
    `Version, Datum` values from spreadsheet info headers (`read_sheet_rows`) or PDF first-page text
    (PyMuPDF) before falling back to filename patterns or explicit upload timestamps.
  - Compares against `Scan-Report.previous_referenzdokumente` (when a previous report was scanned)
    to populate genuine `Relevante Änderungen` instead of static boilerplate.
"""
import logging
import re
from typing import Any, Dict, List, Tuple

from google.cloud.exceptions import NotFound

from src.clients.gcs_client import GcsClient
from src.clients.rag_client import _format_of, _stem
from src.clients.spreadsheet import SHEET_SUFFIXES, cell_text, read_sheet_rows
from src.config import AppConfig
from src.constants import (
    AUDIT_TYPE_ERST,
    DOCUMENT_CATEGORY_MAP_PATH,
    STAGE_RESULTS_PATH,
)

_EXCLUDED_CATEGORIES = frozenset({"Vorheriger-Auditbericht", "Zertifizierungsantrag"})
_BSI_CODE_RE = re.compile(r"(?<![A-Za-z0-9])(A\.\d+(?:\.\d+)?)(?![0-9])", re.IGNORECASE)
_VERSION_IN_TEXT_RE = re.compile(
    r"(?:\bVersion|\bVer\.?|\bStand\s+Version|\bV)\s*[:.]?\s*(\d+(?:\.\d+){0,3}[A-Za-z]?)\b",
    re.IGNORECASE,
)
_FILENAME_VER_RE = re.compile(r"(?:[_\-\s]v|(?<![A-Za-z0-9])version[_\-\s]?)(\d+(?:\.\d+)+)(?![0-9])", re.IGNORECASE)
_DATE_IN_TEXT_RE = re.compile(r"(?<![0-9])(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})(?![0-9])")

_CATEGORY_DEFAULT_BSI_CODE = {
    "Sicherheitsleitlinie": ("A.0.1", "Leitlinie zur Informationssicherheit"),
    "Informationsverbund": ("A.1.1", "Abgrenzung des Informationsverbundes"),
    "Netzplan": ("A.1.2", "Bereinigter Netzplan"),
    "Strukturanalyse": ("A.1", "Strukturanalyse"),
    "Dienstleister-Liste": ("A.1.8", "Liste der externen Dienstleister"),
    "Schutzbedarfsfeststellung": ("A.2", "Schutzbedarfsfeststellung"),
    "Modellierung": ("A.3", "Modellierung des Informationsverbundes"),
    "Grundschutz-Check": ("A.4", "Ergebnis IT-Grundschutz-Check"),
    "Risikoanalyse": ("A.5", "Risikoanalyse"),
    "Realisierungsplan": ("A.6", "Realisierungsplan"),
}


def deduplicate_reference_blobs(blobs: List[Any], category_by_file: Dict[str, str]) -> List[Any]:
    """Filter out previous audit reports and collapse spreadsheet/PDF print twins (`foo.xlsx` + `foo.xlsx.pdf`)."""
    eligible = [
        b for b in blobs
        if category_by_file.get(b.name) not in _EXCLUDED_CATEGORIES
        and not _looks_like_previous_audit_report(b.name)
    ]
    sheet_stems = {_stem(b.name) for b in eligible if _format_of(b.name) == "sheet"}
    kept = []
    seen_stems = set()
    for blob in sorted(eligible, key=lambda b: b.name):
        fmt = _format_of(blob.name)
        stem = _stem(blob.name)
        if fmt == "pdf" and stem in sheet_stems:
            continue
        dedup_key = (stem, fmt)
        if dedup_key in seen_stems:
            continue
        seen_stems.add(dedup_key)
        kept.append(blob)
    return kept


def extract_version_and_date_from_text(text: str) -> Tuple[str, str]:
    """Extract `(version, date)` from document header text."""
    ver_m = _VERSION_IN_TEXT_RE.search(text or "")
    date_m = _DATE_IN_TEXT_RE.search(text or "")
    return (ver_m.group(1) if ver_m else "", date_m.group(1) if date_m else "")


def _looks_like_previous_audit_report(filename: str) -> bool:
    base = filename.rsplit("/", 1)[-1].lower()
    return "auditbericht" in base or "vorbericht" in base


def _clean_short_title(basename: str, bsi_code: str, default_title: str) -> str:
    stem = basename
    for suffix in (".xlsx.pdf", ".xlsm.pdf", ".xls.pdf", ".pdf", ".xlsx", ".xlsm", ".csv", ".docx"):
        if stem.lower().endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if bsi_code:
        stem = re.sub(rf"^\s*{re.escape(bsi_code)}[\s_\-:]*", "", stem, flags=re.IGNORECASE)
    stem = _FILENAME_VER_RE.sub("", stem)
    stem = re.sub(r"[_\-]+", " ", stem).strip()
    return stem or default_title or basename


class Chapter7Runner:
    """
    Handles generating the appendix for Chapter 7.
    - 7.1 is generated deterministically from deduplicated reference documents and header metadata.
    - 7.2 (Deviations) is populated by the ReportGenerator from the central findings file.
    """
    STAGE_NAME = "Chapter-7"

    def __init__(self, config: AppConfig, gcs_client: GcsClient):
        self.config = config
        self.gcs_client = gcs_client
        logging.info(f"Initialized runner for stage: {self.STAGE_NAME}")

    def _load_category_map(self) -> Dict[str, str]:
        try:
            data = self.gcs_client.read_json(DOCUMENT_CATEGORY_MAP_PATH)
            return {
                str(item["filename"]): str(item["category"])
                for item in (data or {}).get("document_map") or []
                if isinstance(item, dict) and item.get("filename") and item.get("category")
            }
        except Exception:
            return {}

    def _load_previous_refdocs(self) -> Tuple[bool, List[Dict[str, str]]]:
        try:
            scan = self.gcs_client.read_json(STAGE_RESULTS_PATH.format(stage_name="Scan-Report"))
            if not isinstance(scan, dict) or scan.get("status") == "skipped":
                return False, []
            rows = [r for r in (scan.get("previous_referenzdokumente") or []) if isinstance(r, dict)]
            return True, rows
        except NotFound:
            return False, []
        except Exception:
            return False, []

    def _inspect_blob_version_date(self, blob: Any) -> Tuple[str, str]:
        """Inspect first rows of a spreadsheet or page 1 of a PDF for `Version` and `Datum`."""
        name_lower = blob.name.lower()
        ver, dt = "", ""
        try:
            if name_lower.endswith(SHEET_SUFFIXES):
                raw = self.gcs_client.download_blob_as_bytes(blob)
                for sheet_rows in [r for _, r in read_sheet_rows(raw, blob.name)[:1]]:
                    for row in sheet_rows[:30]:
                        cells = [cell_text(c) for c in row if cell_text(c)]
                        if len(cells) >= 2:
                            k = cells[0].rstrip(":").strip().lower()
                            if k in ("version", "dokumentenversion", "ausgabe") and not ver:
                                ver = cells[1].strip()
                            elif k in ("datum", "stand", "freigabedatum") and not dt:
                                dt = cells[1].strip()
                        joined = " ".join(cells)
                        v2, d2 = extract_version_and_date_from_text(joined)
                        ver = ver or v2
                        dt = dt or d2
            elif name_lower.endswith(".pdf"):
                import fitz
                raw = self.gcs_client.download_blob_as_bytes(blob)
                with fitz.open(stream=raw, filetype="pdf") as pdf:
                    if len(pdf) > 0:
                        ver, dt = extract_version_and_date_from_text(pdf[0].get_text("text")[:3000])
        except Exception as exc:
            logging.debug(f"Chapter-7: header metadata inspection skipped for {blob.name}: {exc}")

        if not ver:
            m_v = _FILENAME_VER_RE.search(blob.name.rsplit("/", 1)[-1])
            if m_v:
                ver = m_v.group(1)
        if not dt:
            m_d = _DATE_IN_TEXT_RE.search(blob.name.rsplit("/", 1)[-1])
            if m_d:
                dt = m_d.group(1)
        return ver, dt

    @staticmethod
    def _format_version_date(ver: str, dt: str, blob: Any) -> str:
        parts = []
        if ver:
            parts.append(f"Version {ver}" if not ver.lower().startswith("v") else ver)
        if dt:
            parts.append(dt)
        if parts:
            return ", ".join(parts)
        if getattr(blob, "updated", None):
            return f"Upload {blob.updated.strftime('%d.%m.%Y')}"
        return "Nicht angegeben"

    @staticmethod
    def _describe_changes(
        bsi_code: str,
        basename: str,
        version_date: str,
        has_previous_report: bool,
        previous_rows: List[Dict[str, str]],
        audit_type: str,
    ) -> str:
        if not has_previous_report and audit_type == AUDIT_TYPE_ERST:
            return "Erstmalige Vorlage im Zertifizierungsaudit."
        if not previous_rows:
            return (
                "Aktuelle Prüfgrundlage des Audits (Versionsabgleich im Vor-Ort-Audit zu bestätigen)."
                if has_previous_report
                else "Erstmalige Vorlage für das Audit."
            )

        code_upper = bsi_code.upper()
        stem = _stem(basename)
        matched = next(
            (
                r for r in previous_rows
                if str(r.get("nummer") or "").strip().upper() == code_upper
                or (r.get("dateiname") and _stem(str(r["dateiname"])) == stem)
            ),
            None,
        )
        if matched is None:
            return "Neu gegenüber Vorbericht vorgelegt."
        prev_vd = str(matched.get("version_datum") or "").strip()
        if prev_vd and prev_vd == version_date:
            return "Unverändert gegenüber Vorbericht."
        if prev_vd and not version_date.startswith("Upload "):
            return f"Aktualisiert gegenüber Vorbericht (zuvor: {prev_vd})."
        return "Gegenüber Vorbericht fortgeschrieben."

    async def _generate_referenzdokumente_table(self) -> Dict[str, Any]:
        """Generates subchapter 7.1 (Referenzdokumente) without duplicates or upload-date boilerplate."""
        logging.info("Generating subchapter 7.1 (Referenzdokumente) from deduplicated GCS source documents.")
        try:
            category_by_file = self._load_category_map()
            has_prev, previous_rows = self._load_previous_refdocs()
            source_files = deduplicate_reference_blobs(list(self.gcs_client.list_files()), category_by_file)

            rows = []
            extra_counter = 0
            used_codes = set()
            for blob in source_files:
                basename = blob.name.rsplit("/", 1)[-1]
                cat = category_by_file.get(blob.name, "")
                code_match = _BSI_CODE_RE.search(basename)
                default_code, default_title = _CATEGORY_DEFAULT_BSI_CODE.get(cat, ("", ""))

                if code_match:
                    bsi_code = code_match.group(1).upper()
                elif default_code and default_code not in used_codes:
                    bsi_code = default_code
                else:
                    extra_counter += 1
                    bsi_code = f"D.{extra_counter:02d}"
                used_codes.add(bsi_code)

                ver, dt = self._inspect_blob_version_date(blob)
                version_date = self._format_version_date(ver, dt, blob)
                changes = self._describe_changes(
                    bsi_code, basename, version_date, has_prev, previous_rows, self.config.audit_type
                )
                rows.append({
                    "Nummer": bsi_code,
                    "Kurzbezeichnung": _clean_short_title(basename, bsi_code, default_title),
                    "Dateiname / Verweis": basename,
                    "Version, Datum": version_date,
                    "Relevante Änderungen": changes,
                })

            rows.sort(key=lambda r: (0 if r["Nummer"].startswith("A.") else 1, r["Nummer"]))
            return {"referenzdokumente": {"table": {"rows": rows}}}
        except Exception as e:
            logging.error(f"Failed to generate Referenzdokumente table: {e}", exc_info=True)
            return {"referenzdokumente": {"table": {"rows": []}}}

    async def run(self, force_overwrite: bool = False) -> dict:
        """Executes the generation logic for Chapter 7."""
        logging.info(f"Executing stage: {self.STAGE_NAME}")
        result = await self._generate_referenzdokumente_table()
        logging.info(f"Successfully generated data for stage {self.STAGE_NAME}")
        return result