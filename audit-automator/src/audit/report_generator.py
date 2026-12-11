# src/audit/report_generator.py
import logging
import json
import asyncio
from google.cloud.exceptions import NotFound
from jsonschema import validate, ValidationError, SchemaError
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime

from src.assets_loader import load_asset_json
from src.config import AppConfig
from src.clients.gcs_client import GcsClient
from src.constants import (
    ALL_FINDINGS_PATH,
    CERTIFICATION_AUDIT_TYPES,
    CHECKER_LOG_PATH,
    REPORT_SCHEMA_PATH,
    RESULTS_BASE,
    STAGE_RESULTS_PATH,
)
from src.audit.staleness import stale_inputs
from src.audit.finding_sources import CHAPTER_3_SUMMARY_SCOPES, format_finding_description
from src.audit.report_references import (
    attach_summary_references,
    centralize_findings,
    fallback_assessment,
    finding_entries,
    normalized,
    reference_text,
    validate_report_references,
)

class ReportGenerator:
    """Assembles the final audit report from individual stage stubs."""
    LOCAL_MASTER_TEMPLATE_PATH = "assets/json/master_report_template.json"
    STAGES_TO_AGGREGATE = ["Scan-Report", "Chapter-1", "Chapter-3", "Chapter-4", "Chapter-5", "Chapter-7"]
    # The AUDIT_TYPE value of a (re-)certification audit; the same name keys Chapter4Runner.BAUSTEIN_SECTIONS.
    CERTIFICATION_AUDIT_TYPE = "Zertifizierungsaudit"

    CHAPTER_3_KEY_TO_PATH = {
        "aktualitaetDerReferenzdokumente": "bsiAuditReport.dokumentenpruefung.aktualitaetDerReferenzdokumente",
        "sicherheitsleitlinieUndRichtlinienInA0": "bsiAuditReport.dokumentenpruefung.sicherheitsleitlinieUndRichtlinienInA0",
        "definitionDesInformationsverbundes": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.definitionDesInformationsverbundes",
        "bereinigterNetzplan": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.bereinigterNetzplan",
        "listeDerGeschaeftsprozesse": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.listeDerGeschaeftsprozesse",
        "listeDerAnwendungen": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.listeDerAnwendungen",
        "listeDerItSysteme": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.listeDerItSysteme",
        "listeDerRaeumeGebaeudeStandorte": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.listeDerRaeumeGebaeudeStandorte",
        "listeDerKommunikationsverbindungen": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.listeDerKommunikationsverbindungen",
        "stichprobenDokuStrukturanalyse": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.stichprobenDokuStrukturanalyse",
        "listeDerDienstleister": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.listeDerDienstleister",
        "ergebnisDerStrukturanalyse": "bsiAuditReport.dokumentenpruefung.strukturanalyseA1.ergebnisDerStrukturanalyse",
        "definitionDerSchutzbedarfskategorien": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.definitionDerSchutzbedarfskategorien",
        "schutzbedarfGeschaeftsprozesse": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.schutzbedarfGeschaeftsprozesse",
        "schutzbedarfAnwendungen": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.schutzbedarfAnwendungen",
        "schutzbedarfItSysteme": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.schutzbedarfItSysteme",
        "schutzbedarfRaeume": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.schutzbedarfRaeume",
        "schutzbedarfKommunikationsverbindungen": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.schutzbedarfKommunikationsverbindungen",
        "stichprobenDokuSchutzbedarf": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.stichprobenDokuSchutzbedarf",
        "ergebnisDerSchutzbedarfsfeststellung": "bsiAuditReport.dokumentenpruefung.schutzbedarfsfeststellungA2.ergebnisDerSchutzbedarfsfeststellung",
        "modellierungDesInformationsverbundesA3": "bsiAuditReport.dokumentenpruefung.modellierungDesInformationsverbundesA3",
        "modellierungsdetails": "bsiAuditReport.dokumentenpruefung.modellierungDesInformationsverbundesA3.modellierungsdetails",
        "ergebnisDerModellierung": "bsiAuditReport.dokumentenpruefung.modellierungDesInformationsverbundesA3.ergebnisDerModellierung",
        "detailsZumItGrundschutzCheck": "bsiAuditReport.dokumentenpruefung.itGrundschutzCheckA4.detailsZumItGrundschutzCheck",
        "benutzerdefinierteBausteine": "bsiAuditReport.dokumentenpruefung.itGrundschutzCheckA4.benutzerdefinierteBausteine",
        "ergebnisItGrundschutzCheck": "bsiAuditReport.dokumentenpruefung.itGrundschutzCheckA4.ergebnisItGrundschutzCheck",
        "risikoanalyseA5": "bsiAuditReport.dokumentenpruefung.risikoanalyseA5",
        "risikoanalyse": "bsiAuditReport.dokumentenpruefung.risikoanalyseA5.risikoanalyse",
        "realisierungsplanA6": "bsiAuditReport.dokumentenpruefung.realisierungsplanA6",
        "realisierungsplan": "bsiAuditReport.dokumentenpruefung.realisierungsplanA6.realisierungsplan",
        "ergebnisDerDokumentenpruefung": "bsiAuditReport.dokumentenpruefung.ergebnisDerDokumentenpruefung",
    }

    def __init__(self, config: AppConfig, gcs_client: GcsClient):
        self.config = config
        self.gcs_client = gcs_client
        self._finding_index: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        logging.info("Report Generator initialized.")

    def _set_value_by_path(self, report: Dict, path: str, value: Any):
        """
        Safely sets a value in a nested dictionary using a dot-separated path.
        This is more robust than sequential `get` calls.
        """
        keys = path.split('.')
        current_level = report
        for i, key in enumerate(keys[:-1]):
            if not isinstance(current_level, dict):
                logging.warning(f"Path part '{key}' is not a dict in path '{path}'. Cannot set value.")
                return
            if key not in current_level:
                # Create missing dictionary keys if they don't exist
                current_level[key] = {}
            current_level = current_level[key]
        
        if isinstance(current_level, dict):
            current_level[keys[-1]] = value
        else:
            logging.warning(f"Target for path '{path}' is not a dictionary. Cannot set final key '{keys[-1]}'.")

    def _ensure_list_path_exists(self, report: Dict, path: str, min_length: int = 1, default_item: Dict = None) -> List:
        """
        Ensures a list at a given path exists and has a minimum length, padding it if necessary.
        Returns the list object for modification.
        """
        if default_item is None:
            default_item = {"type": "prose", "text": ""}

        keys = path.split('.')
        current_level = report
        for key in keys:
            if not isinstance(current_level, dict):
                logging.warning(f"Path part is not a dict in path '{path}' at key '{key}'. Cannot ensure list path.")
                return []
            if key not in current_level:
                current_level[key] = [] if key == keys[-1] else {}
            current_level = current_level[key]

        if not isinstance(current_level, list):
            logging.warning(f"Target for path '{path}' is not a list. Cannot pad.")
            return []
        
        while len(current_level) < min_length:
            current_level.append(default_item.copy())
            
        return current_level

    def _load_local_report_template(self) -> dict:
        """
        Loads the pristine report template from the local assets folder and
        injects initial configuration like the audit type.
        """
        logging.info(f"Loading pristine report template from local asset: {self.LOCAL_MASTER_TEMPLATE_PATH}")
        try:
            report = load_asset_json(self.LOCAL_MASTER_TEMPLATE_PATH)

            # Inject dynamic configuration into the fresh template
            self._set_value_by_path(report, 'bsiAuditReport.allgemeines.audittyp.content', self.config.audit_type)
            
            logging.info("Successfully loaded and configured local report template.")
            return report
        except Exception as e:
            logging.error(f"FATAL: Could not load the master report template from {self.LOCAL_MASTER_TEMPLATE_PATH}. Error: {e}")
            raise

    def _populate_chapter_1(self, report: dict, stage_data: dict) -> None:
        """Populates the 'Allgemeines' (Chapter 1) of the report defensively."""
        # Populate 1.4 Informationsverbund
        informationsverbund_data = stage_data.get('informationsverbund', {})
        if informationsverbund_data:
            path_prefix = 'bsiAuditReport.allgemeines.informationsverbund.content'
            content_list = self._ensure_list_path_exists(report, path_prefix, min_length=2)
            if content_list:
                content_list[0]['text'] = informationsverbund_data.get('kurzbezeichnung', '')
                content_list[1]['text'] = informationsverbund_data.get('kurzbeschreibung', '')

        # Populate 1.5 Audittyp
        audittyp_content = stage_data.get('audittyp', {}).get('content', self.config.audit_type)
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.audittyp.content', audittyp_content)

        # Populate 1.10 Toolbasierte Audit-Unterstützung when stage supplied tool metadata
        tool_meta = stage_data.get('toolbasierteUnterstuetzung')
        if isinstance(tool_meta, dict):
            tool_list = self._ensure_list_path_exists(
                report, 'bsiAuditReport.allgemeines.toolbasierteUnterstuetzung.content', min_length=3
            )
            if len(tool_list) >= 3:
                if tool_meta.get('tool'):
                    tool_list[0]['text'] = tool_meta['tool']
                if tool_meta.get('version'):
                    tool_list[1]['text'] = tool_meta['version']
                if tool_meta.get('kompendiumStand'):
                    tool_list[2]['text'] = tool_meta['kompendiumStand']

        # Populate 5.2 cycle-synthesis hint when available and 5.2 Feststellung is still blank
        synthese = stage_data.get('aenderungenSynthese')
        if isinstance(synthese, dict) and synthese.get('hinweis'):
            c52 = self._ensure_list_path_exists(
                report, 'bsiAuditReport.vorOrtAudit.aenderungenAmInformationsverbund.content', min_length=0
            )
            questions52 = [i for i in c52 if isinstance(i, dict) and i.get('type') == 'question']
            if synthese.get('scope_unchanged') is True and questions52 and questions52[0].get('answer') is None:
                questions52[0]['answer'] = False
            for item in c52:
                if isinstance(item, dict) and item.get('type') == 'finding' and not str(item.get('findingText') or '').strip():
                    item['findingText'] = synthese['hinweis']
                    break

    async def assemble_report(self) -> None:
        """
        Main method to assemble the final report.
        """
        report = self._load_local_report_template()

        stage_read_tasks = [self.gcs_client.read_json_async(STAGE_RESULTS_PATH.format(stage_name=s)) for s in self.STAGES_TO_AGGREGATE]
        stage_results = await asyncio.gather(*stage_read_tasks, return_exceptions=True)
        
        stage_data_map = {}
        for i, result in enumerate(stage_results):
            stage_name = self.STAGES_TO_AGGREGATE[i]
            if isinstance(result, Exception):
                logging.warning(f"Result for stage '{stage_name}' not found or failed to load. Skipping. Error: {result}")
            # Add a check to ensure stage_data is a dictionary before processing.
            elif not result or not isinstance(result, dict):
                logging.warning(f"Result for stage '{stage_name}' is empty or not a dictionary. Skipping.")
            else:
                stage_data_map[stage_name] = result
                stale_inputs(self.gcs_client, stage_name, STAGE_RESULTS_PATH.format(stage_name=stage_name))

        # The order of population matters. Populate from Scan-Report first as a baseline.
        if "Scan-Report" in stage_data_map:
            self._populate_from_scan_report(report, stage_data_map["Scan-Report"])

        # Then, let the other stages overwrite with fresher, generated data.
        for stage_name, stage_data in stage_data_map.items():
            if stage_name != "Scan-Report": # Avoid running it twice
                self._populate_report(report, stage_name, stage_data)
        
        # Populate the final aggregated findings last.
        all_findings = self._load_all_findings()
        self._finding_index = self._index_findings(all_findings)
        self._populate_chapter_7_findings(report, all_findings)
        self._attach_checker_warnings(report)

        # Fast structural gate, then full JSON Schema validation (see the two
        # helpers below). Either failing means the report is not saved.
        if not self._is_report_structurally_valid(report):
            logging.error("CRITICAL: Assembled report is malformed (missing 'bsiAuditReport' root). Report will not be saved.")
            return
        if not self._validate_report_against_schema(report):
            logging.error("CRITICAL: Assembled report failed schema validation. Report will not be saved.")
            return
        # Not final yet: the finalizer assigns the final numbers, so an irregular number is
        # reported here and does not cost the whole report.
        expected_refs = self._bind_provenance_references(report)
        centralize_findings(report, final=False)
        validate_report_references(report, expected_section_refs=expected_refs, final=False)
        logging.info("Final report passed structural and schema validation.")

        today = datetime.now()
        date_str = today.strftime("%y%m%d")
        # Written next to the stage results it was assembled from, using the same
        # constant those are read with (config.output_prefix would split the tree).
        final_report_path = f"{RESULTS_BASE}/report_{date_str}.json"
        await self.gcs_client.write_json_async(report, final_report_path)
        logging.info(f"Saving final report to {final_report_path}")

    @staticmethod
    def _is_report_structurally_valid(report) -> bool:
        """Cheap, honest structural check on the assembled report (MAX-1).

        The previous implementation passed the *data template*
        (master_report_template.json) to jsonschema.validate as if it were a
        schema; because the template's keys are not JSON-Schema keywords, that
        check was a silent no-op that accepted any input (including None / a
        bare list). Until a real report JSON Schema exists, just confirm the
        report is a dict carrying the expected 'bsiAuditReport' root.
        """
        return isinstance(report, dict) and "bsiAuditReport" in report

    @staticmethod
    def _validate_report_against_schema(report) -> bool:
        """Validate the assembled report against the real report JSON Schema.

        Restores genuine validation (the former check passed the *data template*
        to jsonschema.validate, which was a silent no-op — see MAX-1). Returns
        True only if the report conforms.

        - ValidationError -> the report is malformed; log and reject.
        - SchemaError     -> our schema asset itself is broken; this is a code/asset
          bug, so log it loudly and reject rather than saving an unvalidated report.
        """
        try:
            schema = load_asset_json(REPORT_SCHEMA_PATH)
        except (OSError, json.JSONDecodeError) as e:
            logging.error(f"Could not load report schema '{REPORT_SCHEMA_PATH}': {e}")
            return False

        try:
            validate(instance=report, schema=schema)
            return True
        except ValidationError as e:
            location = " -> ".join(str(p) for p in e.absolute_path) or "<root>"
            logging.error(f"Report schema validation failed at '{location}': {e.message}")
            return False
        except SchemaError as e:
            logging.critical(f"Report schema '{REPORT_SCHEMA_PATH}' is itself invalid: {e.message}")
            return False

    def _populate_chapter_3(self, report: dict, stage_data: dict) -> None:
        """Populates Chapter 3 (Dokumentenprüfung) content into the report."""
        key_to_path_map = self.CHAPTER_3_KEY_TO_PATH

        for subchapter_key, result in stage_data.items():
            if not isinstance(result, dict): continue
            
            target_path = key_to_path_map.get(subchapter_key)
            if not target_path: continue

            self._apply_findings_and_answers(report, target_path, result)

            if "votum" in result:
                content_list = self._ensure_list_path_exists(report, f"{target_path}.content")
                if content_list:
                    for item in content_list:
                        if item.get("type") == "prose": item["text"] = result.get("votum", ""); break
            
            if "table" in result and isinstance(result.get("table"), dict):
                self._set_value_by_path(report, f"{target_path}.table.rows", result['table'].get('rows', []))

    def _apply_findings_and_answers(self, report: dict, target_path: str, result: Dict[str, Any]) -> None:
        """Writes a stage's Feststellungen and Ja/Nein answers into a section's `content` list.

        Chapters 3 and 5 answer question blocks the same way (a list of answers in the order
        of the Muster's questions, plus `finding` or `findings`), so one writer serves both.
        """
        atomic = [
            f for f in (result.get("findings") or [])
            if isinstance(f, dict) and f.get("category") and f.get("category") != "OK"
        ] if isinstance(result.get("findings"), list) else []
        structured: List[Dict[str, Any]] = []
        if atomic:
            structured = atomic
        elif isinstance(result.get("finding"), dict):
            structured = [result["finding"]]

        section_summary = str(
            result.get("section_summary")
            or (result.get("finding", {}).get("assessment") if isinstance(result.get("finding"), dict) else "")
            or ""
        ).strip()

        texts = [self._finding_text(f) for f in structured]
        if texts:
            # No padding: a section without a Feststellung slot (3.4.7 in the Muster) must not
            # grow an empty prose item; its finding still reaches chapter 7.2.
            finding_list = self._ensure_list_path_exists(report, f"{target_path}.content", min_length=0)
            if finding_list:
                self._write_finding_items(finding_list, texts)
                for idx, (item, finding) in enumerate(zip((i for i in finding_list if i.get("type") == "finding"), structured)):
                    assessment = str(finding.get("assessment") or (section_summary if idx == 0 else "") or "").strip()
                    if assessment:
                        if finding.get("category") == "OK":
                            item["findingText"] = assessment
                        else:
                            item["assessment"] = assessment
        elif section_summary:
            finding_list = self._ensure_list_path_exists(report, f"{target_path}.content", min_length=0)
            for item in finding_list:
                if item.get("type") == "finding":
                    item["findingText"] = section_summary
                    break

        if "answers" in result:
            answers = result.get("answers", [])
            content_list = self._ensure_list_path_exists(report, f"{target_path}.content", len(answers))
            if content_list:
                answer_idx = 0
                for item in content_list:
                    if item.get("type") == "question":
                        if answer_idx < len(answers):
                            item["answer"] = answers[answer_idx]; answer_idx += 1

    def _load_all_findings(self) -> Optional[List[Dict[str, Any]]]:
        """Reads the central findings file if present."""
        try:
            return self.gcs_client.read_json(ALL_FINDINGS_PATH)
        except NotFound:
            logging.warning("Central findings file not found. Chapter 7.2 will be empty.")
            return None

    def _attach_checker_warnings(self, report: Dict[str, Any]) -> None:
        """Propagate `needs_human_review=True` verdicts from `checker_log.json` onto `bsiAuditReport`."""
        try:
            if not hasattr(self.gcs_client, "read_json"):
                return
            entries = self.gcs_client.read_json(CHECKER_LOG_PATH)
            flagged = [e for e in (entries or []) if isinstance(e, dict) and e.get("needs_human_review")]
            if flagged:
                report["bsiAuditReport"]["checkerWarnings"] = flagged
        except Exception:
            return

    @staticmethod
    def _index_findings(all_findings: Optional[List[Dict[str, Any]]]) -> Dict[Tuple[str, str], List[Dict[str, Any]]]:
        index: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for finding in all_findings or []:
            if isinstance(finding, dict) and finding.get("stage") and "source_key" in finding and finding.get("id"):
                index.setdefault((str(finding["stage"]), str(finding["source_key"])), []).append(finding)
        return index

    def _bind_provenance_references(self, report: Dict[str, Any]) -> Dict[str, List[str]]:
        """Bind Chapter 7 IDs deterministically to originating sections and summary Vota
        whenever `(stage, source_key)` provenance is recorded in `all_findings.json`."""
        expected: Dict[str, List[str]] = {}
        finding_index = getattr(self, "_finding_index", None) or {}
        if not finding_index:
            return expected

        section_Bindings = [
            *(("Chapter-3", key, path) for key, path in self.CHAPTER_3_KEY_TO_PATH.items() if key not in CHAPTER_3_SUMMARY_SCOPES),
            ("Chapter-5", "risikoanalyseA5.zusammenfassungDerRisikoanalyse", "bsiAuditReport.vorOrtAudit.risikoanalyseA5.zusammenfassungDerRisikoanalyse"),
        ]
        for stage_name, src_key, target_path in section_Bindings:
            stored = list(finding_index.get((stage_name, src_key), []))
            if not stored:
                continue
            content = self._ensure_list_path_exists(report, f"{target_path}.content", min_length=0)
            finding_items = [i for i in content if isinstance(i, dict) and i.get("type") == "finding"]
            if not finding_items:
                # Sections without a Feststellung slot (e.g. 3.4.7) surface their IDs in the enclosing summary.
                continue
            bound_ids: List[str] = []
            remaining = list(stored)
            for item in finding_items:
                text = str(item.get("findingText") or "")
                if not text.startswith("[") or text.startswith("[OK]"):
                    continue
                cat, _, desc = text[1:].partition("]")
                cat, desc = cat.strip(), desc.strip()
                match_idx = next(
                    (idx for idx, s in enumerate(remaining)
                     if s.get("category") == cat and normalized(s.get("description", "")) == normalized(desc)),
                    None,
                )
                if match_idx is None:
                    continue
                matched = remaining.pop(match_idx)
                fid = str(matched["id"])
                assessment = str(item.pop("assessment", "") or "").strip() or fallback_assessment(content)
                item["findingReferences"] = [fid]
                item["findingText"] = " ".join(filter(None, (assessment, reference_text([fid]))))
                bound_ids.append(fid)
            if bound_ids:
                expected[target_path] = bound_ids

        # Bind summary Vota (Chapter 3 summaries + Chapter 5.6.3) to all IDs in their subtree.
        summary_bindings: List[Tuple[str, List[Tuple[str, str]]]] = [
            *(
                (self.CHAPTER_3_KEY_TO_PATH[summary_key], [("Chapter-3", k) for k in scoped_keys])
                for summary_key, scoped_keys in CHAPTER_3_SUMMARY_SCOPES.items()
            ),
            (
                "bsiAuditReport.vorOrtAudit.risikoanalyseA5.ergebnisDerRisikoanalyse",
                [("Chapter-5", "risikoanalyseA5.zusammenfassungDerRisikoanalyse")],
            ),
        ]
        known_ids = set(finding_entries(report, final=False))
        # Bind Chapter 1.4 (`informationsverbund`) findings onto `1.4 content[1]` so they never orphan.
        ch1_iv_findings = [
            str(entry["id"])
            for entry in finding_index.get(("Chapter-1", "informationsverbund"), [])
            if entry.get("id")
        ]
        if ch1_iv_findings:
            iv_content = self._ensure_list_path_exists(
                report, "bsiAuditReport.allgemeines.informationsverbund.content", min_length=2
            )
            if len(iv_content) >= 2 and isinstance(iv_content[1], dict):
                attach_summary_references(iv_content[1], ch1_iv_findings, known_ids)

        for summary_path, sources in summary_bindings:
            scoped_ids: List[str] = []
            for src in sources:
                for entry in finding_index.get(src, []):
                    fid = str(entry.get("id") or "")
                    if fid and fid not in scoped_ids:
                        scoped_ids.append(fid)
            if not scoped_ids:
                continue
            content = self._ensure_list_path_exists(report, f"{summary_path}.content", min_length=0)
            prose_item = next((i for i in content if isinstance(i, dict) and i.get("type") == "prose" and str(i.get("text") or "").strip()), None)
            if prose_item is not None:
                attach_summary_references(prose_item, scoped_ids, known_ids)
                expected[summary_path] = list(prose_item.get("findingReferences") or [])

        return expected

    @staticmethod
    def _finding_text(finding: Dict[str, Any]) -> str:
        return f"[{finding.get('category')}] {format_finding_description(finding)}"

    @staticmethod
    def _write_finding_items(content_list: List[Dict[str, Any]], texts: List[str]) -> None:
        """Fills the section's Feststellung slot. Several findings get one item each, in place
        of the single template item, so every deficiency keeps its own number in chapter 7.2 and
        the final stage can reference each one. A section without a slot gets no item."""
        slot = next((i for i, item in enumerate(content_list) if item.get("type") == "finding"), None)
        if slot is None:
            return
        template = content_list[slot]
        items = []
        for number, text in enumerate(texts, start=1):
            item = dict(template)
            item["findingText"] = text
            if len(texts) > 1:
                item["label"] = f"Feststellung {number}:"
            items.append(item)
        content_list[slot:slot + 1] = items

    def _populate_chapter_7_findings(self, report: dict, all_findings: Optional[List[Dict[str, Any]]] = None) -> None:
        """
        Populates the findings tables in Chapter 7.2 from the central findings file,
        ensuring the findings are sorted numerically by their ID.
        """
        logging.info("Populating Chapter 7.2 with collected findings...")
        if all_findings is None:
            all_findings = self._load_all_findings()
        if all_findings is None:
            return

        # Use clean local lists for collection
        ag_table_rows, as_table_rows, e_table_rows = [], [], []

        for finding in all_findings:
            category = finding.get('category')
            row_data = {
                "Nummer": finding.get('id', 'N/A'),
                "Quelle (Kapitel)": finding.get('source_chapter', 'N/A')
            }
            if category == 'AG':
                row_data["Beschreibung der Abweichung"] = finding.get('description', 'N/A')                
                if finding.get('status') is not None:
                    row_data["Status"] = finding.get('status', 'Unbekannt')
                    row_data["Behebungsfrist"] = finding.get('behebungsfrist', 'N/A')
                else:
                    row_data["Status"] = "Offen"
                    row_data["Behebungsfrist"] = "30 Tage nach Audit"
                ag_table_rows.append(row_data)
            elif category == 'AS':
                row_data["Beschreibung der Abweichung"] = finding.get('description', 'N/A')                
                if finding.get('status') is not None:
                    row_data["Status"] = finding.get('status', 'Unbekannt')
                    row_data["Behebungsfrist"] = finding.get('behebungsfrist', 'N/A')
                else:
                    row_data["Status"] = "Offen"
                    row_data["Behebungsfrist"] = "Bis zum Abschluss des Audit"
                as_table_rows.append(row_data)
            elif category == 'E':
                row_data["Beschreibung der Empfehlung"] = finding.get('description', 'N/A')                
                if finding.get('status') is not None:
                    row_data["Status"] = finding.get('status', 'Unbekannt')
                    row_data["Behebungsfrist"] = finding.get('behebungsfrist', 'N/A')
                else:
                    row_data["Status"] = "Zur Umsetzung empfohlen"
                    row_data["Behebungsfrist"] = "N/A"
                e_table_rows.append(row_data)

        # --- FIX (Task J): Sort findings numerically by ID ---
        def sort_key(finding_dict: Dict[str, Any]) -> int:
            """Extracts the integer part of a finding ID for sorting."""
            try:
                # 'AG-12' -> '12' -> 12
                return int(finding_dict.get("Nummer", "0").split('-')[-1])
            except (ValueError, IndexError):
                return 0  # Fallback for malformed IDs

        ag_table_rows.sort(key=sort_key)
        as_table_rows.sort(key=sort_key)
        e_table_rows.sort(key=sort_key)
        logging.info("Sorted all findings tables numerically by ID.")
        # --- End of FIX ---

        # Now, set the sorted lists into the report dictionary
        self._set_value_by_path(report, 'bsiAuditReport.anhang.abweichungenUndEmpfehlungen.geringfuegigeAbweichungen.table.rows', ag_table_rows)
        self._set_value_by_path(report, 'bsiAuditReport.anhang.abweichungenUndEmpfehlungen.schwerwiegendeAbweichungen.table.rows', as_table_rows)
        self._set_value_by_path(report, 'bsiAuditReport.anhang.abweichungenUndEmpfehlungen.empfehlungen.table.rows', e_table_rows)

        logging.info(f"Populated Chapter 7.2 with {len(all_findings)} total findings.")

    def _populate_chapter_4(self, report: dict, stage_data: dict) -> None:
        """Populates Chapter 4 (Prüfplan) content into the report."""
        base_path = "bsiAuditReport.erstellungEinesPruefplans.auditplanung"
        # This map now consistently points to the 'rows' property inside a 'table' object.
        key_to_path_map = {
            "auswahlBausteineErstRezertifizierung": f"{base_path}.auswahlBausteineErstRezertifizierung.table.rows",
            "auswahlBausteine1Ueberwachungsaudit": f"{base_path}.auswahlBausteine1Ueberwachungsaudit.table.rows",
            "auswahlBausteine2Ueberwachungsaudit": f"{base_path}.auswahlBausteine2Ueberwachungsaudit.table.rows",
            "auswahlStandorte": f"{base_path}.auswahlStandorte.table.rows",
            "auswahlMassnahmenAusRisikoanalyse": f"{base_path}.auswahlMassnahmenAusRisikoanalyse.table.rows"
        }

        for key, data in stage_data.items():
            if key in ("anzahlModellierteBausteine", "anzahlZuPruefendeBausteine") and isinstance(data, int):
                self._set_value_by_path(report, f"{base_path}.{key}", data)
                continue
            target_path = key_to_path_map.get(key)
            if not target_path or not isinstance(data, dict): continue
            
            # Non-destructive update: Only write to the report if the stage data
            # for this section is non-empty. This preserves the baseline from Scan-Report.
            rows_data = data.get('rows', [])
            if rows_data:
                self._set_value_by_path(report, target_path, rows_data)


    def _populate_chapter_5(self, report: dict, stage_data: dict) -> None:
        """Populates Chapter 5 (Vor-Ort-Audit) content into the report."""
        if "verifikationDesITGrundschutzChecks" in stage_data:
            data = stage_data["verifikationDesITGrundschutzChecks"]
            path = "bsiAuditReport.vorOrtAudit.verifikationDesITGrundschutzChecks.einzelergebnisse.bausteinPruefungen"
            self._set_value_by_path(report, path, data.get("einzelergebnisse", {}).get("bausteinPruefungen", []))

        if stage_data.get("datumLetzteManagementbewertung"):
            c51 = self._ensure_list_path_exists(
                report,
                "bsiAuditReport.vorOrtAudit.wirksamkeitSicherheitsmanagementsystem.content",
                min_length=0,
            )
            for item in c51:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "prose"
                    and "managementbewertung" in str(item.get("label") or "").lower()
                    and not str(item.get("text") or "").strip()
                ):
                    item["text"] = str(stage_data["datumLetzteManagementbewertung"]).strip()
                    break

        if "risikoanalyseA5" in stage_data:
            data = stage_data["risikoanalyseA5"]
            path = "bsiAuditReport.vorOrtAudit.risikoanalyseA5.einzelergebnisseDerRisikoanalyse.massnahmenPruefungen"
            self._set_value_by_path(report, path, data.get("einzelergebnisseDerRisikoanalyse", {}).get("massnahmenPruefungen", []))
            # 5.6.1: the answers computed from the A.4 and their Feststellungen.
            if isinstance(data.get("zusammenfassungDerRisikoanalyse"), dict):
                self._apply_findings_and_answers(
                    report, "bsiAuditReport.vorOrtAudit.risikoanalyseA5.zusammenfassungDerRisikoanalyse",
                    data["zusammenfassungDerRisikoanalyse"],
                )
            ergebnis = data.get("ergebnisDerRisikoanalyse")
            if isinstance(ergebnis, dict) and "votum" in ergebnis:
                content = self._ensure_list_path_exists(
                    report, "bsiAuditReport.vorOrtAudit.risikoanalyseA5.ergebnisDerRisikoanalyse.content",
                    min_length=0,
                )
                for item in content:
                    if item.get("type") == "prose":
                        item["text"] = ergebnis["votum"]
                        break

    def _populate_chapter_7(self, report: dict, stage_data: dict) -> None:
        """Populates Chapter 7 (Anhang) content into the report."""
        ref_docs_data = stage_data.get('referenzdokumente', {})
        if isinstance(ref_docs_data.get('table'), dict):
            path = "bsiAuditReport.anhang.referenzdokumente.table.rows"
            self._set_value_by_path(report, path, ref_docs_data['table'].get('rows', []))

    def _populate_from_scan_report(self, report: dict, stage_data: dict) -> None:
        """Populates the report with baseline data from a scanned previous report."""
        logging.info("Populating baseline data from Scan-Report stage...")

        # 1. Populate Chapter 1 tables
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.versionshistorie.table.rows', stage_data.get('versionshistorie', {}).get('table', {}).get('rows', []))
        
        audit_institution_data = stage_data.get('auditierteInstitution', {})
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.auditierteInstitution.kontaktinformationenAntragsteller.table.rows', audit_institution_data.get('kontaktinformationenAntragsteller', {}).get('table', {}).get('rows', []))
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.auditierteInstitution.ansprechpartnerZertifizierung.table.rows', audit_institution_data.get('ansprechpartnerZertifizierung', {}).get('table', {}).get('rows', []))
        
        auditteam_data = stage_data.get('auditteam', {})
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.auditteam.auditteamleiter.table.rows', auditteam_data.get('auditteamleiter', {}).get('table', {}).get('rows', []))
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.auditteam.auditor.table.rows', auditteam_data.get('auditor', {}).get('table', {}).get('rows', []))
        self._set_value_by_path(report, 'bsiAuditReport.allgemeines.auditteam.fachexperte.table.rows', auditteam_data.get('fachexperte', {}).get('table', {}).get('rows', []))
        
        # 2. Populate Chapter 4 tables as a fallback/baseline. The Baustein tables of the
        # previous report belong to its certification cycle: a surveillance audit continues
        # that cycle and shows them, a (re-)certification audit starts a new one and plans
        # 4.1.1 itself, with 4.1.2/4.1.3 left empty until the surveillance audits happen.
        if stage_data.get("vorzertifikatGueltigBis"):
            self._set_value_by_path(
                report,
                "bsiAuditReport.allgemeines.auditprojektierung.vorzertifikatGueltigBis",
                str(stage_data["vorzertifikatGueltigBis"]).strip(),
            )
        prev_iv = stage_data.get("informationsverbund")
        if isinstance(prev_iv, dict):
            iv_list = self._ensure_list_path_exists(
                report, "bsiAuditReport.allgemeines.informationsverbund.content", min_length=2
            )
            if len(iv_list) >= 2:
                iv_list[0]["text"] = str(prev_iv.get("kurzbezeichnung") or "")
                iv_list[1]["text"] = str(prev_iv.get("kurzbeschreibung") or "")

        if self.config.audit_type in CERTIFICATION_AUDIT_TYPES:
            logging.info(f"{self.config.audit_type}: the previous report's Baustein tables (4.1.1-4.1.3) are not carried over.")
        else:
            self._set_value_by_path(report, 'bsiAuditReport.erstellungEinesPruefplans.auditplanung.auswahlBausteineErstRezertifizierung.table.rows', stage_data.get('auswahlBausteineErstRezertifizierung', {}).get('table', {}).get('rows', []))
            self._set_value_by_path(report, 'bsiAuditReport.erstellungEinesPruefplans.auditplanung.auswahlBausteine1Ueberwachungsaudit.table.rows', stage_data.get('auswahlBausteine1Ueberwachungsaudit', {}).get('table', {}).get('rows', []))
        self._set_value_by_path(report, 'bsiAuditReport.erstellungEinesPruefplans.auditplanung.auswahlStandorte.table.rows', stage_data.get('auswahlStandorte', {}).get('table', {}).get('rows', []))

        # 3. Populate 5.4 'Einhaltung der Auflagen' from the previous report's Auflagen. The
        # key is only present when the scan ran the extraction, so an older Scan-Report
        # result leaves the section untouched instead of wrongly attesting 'keine Auflagen'.
        if 'auflagen' in stage_data:
            auflagen_rows = stage_data.get('auflagen', {}).get('table', {}).get('rows', [])
            self._set_value_by_path(report, 'bsiAuditReport.vorOrtAudit.einhaltungAuflagen.table.rows', auflagen_rows)
            content = report.get('bsiAuditReport', {}).get('vorOrtAudit', {}).get('einhaltungAuflagen', {}).get('content', [])
            for item in content:
                if item.get('type') == 'question' and 'Auflagen' in str(item.get('questionText', '')):
                    item['answer'] = bool(auflagen_rows)
            logging.info(f"Populated 5.4 with {len(auflagen_rows)} Auflage(n) from the previous report.")


    def _populate_report(self, report: dict, stage_name: str, stage_data: dict) -> None:
        """Router function to call the correct population logic for a given stage."""
        logging.info(f"Populating report with data from stage: {stage_name}")
        population_map = {
            "Chapter-1": self._populate_chapter_1,
            "Chapter-3": self._populate_chapter_3,
            "Chapter-4": self._populate_chapter_4,
            "Chapter-5": self._populate_chapter_5,
            "Chapter-7": self._populate_chapter_7,
        }
        
        populate_func = population_map.get(stage_name)
        if populate_func:
            populate_func(report, stage_data)
        else:
            logging.warning(f"No population logic defined for stage: {stage_name}")