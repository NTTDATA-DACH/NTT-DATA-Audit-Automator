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
from src.constants import ALL_FINDINGS_PATH, RESULTS_BASE, STAGE_RESULTS_PATH, REPORT_SCHEMA_PATH
from src.audit.staleness import stale_inputs
from src.audit.finding_sources import feststellung_reference

class ReportGenerator:
    """Assembles the final audit report from individual stage stubs."""
    LOCAL_MASTER_TEMPLATE_PATH = "assets/json/master_report_template.json"
    STAGES_TO_AGGREGATE = ["Scan-Report", "Chapter-1", "Chapter-3", "Chapter-4", "Chapter-5", "Chapter-7"]
    # The AUDIT_TYPE value of a (re-)certification audit; the same name keys Chapter4Runner.BAUSTEIN_SECTIONS.
    CERTIFICATION_AUDIT_TYPE = "Zertifizierungsaudit"
    # (stage, source_key) -> the stored findings of that section, in order; filled from the
    # central findings file by assemble_report so the Feststellungen can name their numbers.
    _finding_index: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}

    def __init__(self, config: AppConfig, gcs_client: GcsClient):
        self.config = config
        self.gcs_client = gcs_client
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

    async def assemble_report(self) -> None:
        """
        Main method to assemble the final report.
        """
        report = self._load_local_report_template()
        all_findings = self._load_all_findings()
        self._finding_index = self._index_findings(all_findings)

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
        self._populate_chapter_7_findings(report, all_findings)

        # Fast structural gate, then full JSON Schema validation (see the two
        # helpers below). Either failing means the report is not saved.
        if not self._is_report_structurally_valid(report):
            logging.error("CRITICAL: Assembled report is malformed (missing 'bsiAuditReport' root). Report will not be saved.")
            return
        if not self._validate_report_against_schema(report):
            logging.error("CRITICAL: Assembled report failed schema validation. Report will not be saved.")
            return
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
        base_path = "bsiAuditReport.dokumentenpruefung"
        key_to_path_map = {
            "aktualitaetDerReferenzdokumente": f"{base_path}.aktualitaetDerReferenzdokumente",
            "sicherheitsleitlinieUndRichtlinienInA0": f"{base_path}.sicherheitsleitlinieUndRichtlinienInA0",
            "definitionDesInformationsverbundes": f"{base_path}.strukturanalyseA1.definitionDesInformationsverbundes",
            "bereinigterNetzplan": f"{base_path}.strukturanalyseA1.bereinigterNetzplan",
            "listeDerGeschaeftsprozesse": f"{base_path}.strukturanalyseA1.listeDerGeschaeftsprozesse",
            "listeDerAnwendungen": f"{base_path}.strukturanalyseA1.listeDerAnwendungen",
            "listeDerItSysteme": f"{base_path}.strukturanalyseA1.listeDerItSysteme",
            "listeDerRaeumeGebaeudeStandorte": f"{base_path}.strukturanalyseA1.listeDerRaeumeGebaeudeStandorte",
            "listeDerKommunikationsverbindungen": f"{base_path}.strukturanalyseA1.listeDerKommunikationsverbindungen",
            "stichprobenDokuStrukturanalyse": f"{base_path}.strukturanalyseA1.stichprobenDokuStrukturanalyse",
            "listeDerDienstleister": f"{base_path}.strukturanalyseA1.listeDerDienstleister",
            "ergebnisDerStrukturanalyse": f"{base_path}.strukturanalyseA1.ergebnisDerStrukturanalyse",
            "definitionDerSchutzbedarfskategorien": f"{base_path}.schutzbedarfsfeststellungA2.definitionDerSchutzbedarfskategorien",
            "schutzbedarfGeschaeftsprozesse": f"{base_path}.schutzbedarfsfeststellungA2.schutzbedarfGeschaeftsprozesse",
            "schutzbedarfAnwendungen": f"{base_path}.schutzbedarfsfeststellungA2.schutzbedarfAnwendungen",
            "schutzbedarfItSysteme": f"{base_path}.schutzbedarfsfeststellungA2.schutzbedarfItSysteme",
            "schutzbedarfRaeume": f"{base_path}.schutzbedarfsfeststellungA2.schutzbedarfRaeume",
            "schutzbedarfKommunikationsverbindungen": f"{base_path}.schutzbedarfsfeststellungA2.schutzbedarfKommunikationsverbindungen",
            "stichprobenDokuSchutzbedarf": f"{base_path}.schutzbedarfsfeststellungA2.stichprobenDokuSchutzbedarf",
            "ergebnisDerSchutzbedarfsfeststellung": f"{base_path}.schutzbedarfsfeststellungA2.ergebnisDerSchutzbedarfsfeststellung",
            "modellierungDesInformationsverbundesA3": f"{base_path}.modellierungDesInformationsverbundesA3",
            "modellierungsdetails": f"{base_path}.modellierungDesInformationsverbundesA3.modellierungsdetails",
            "ergebnisDerModellierung": f"{base_path}.modellierungDesInformationsverbundesA3.ergebnisDerModellierung",
            "detailsZumItGrundschutzCheck": f"{base_path}.itGrundschutzCheckA4.detailsZumItGrundschutzCheck",
            "benutzerdefinierteBausteine": f"{base_path}.itGrundschutzCheckA4.benutzerdefinierteBausteine",
            "ergebnisItGrundschutzCheck": f"{base_path}.itGrundschutzCheckA4.ergebnisItGrundschutzCheck",
            "risikoanalyseA5": f"{base_path}.risikoanalyseA5",
            "risikoanalyse": f"{base_path}.risikoanalyseA5.risikoanalyse",
            "realisierungsplanA6": f"{base_path}.realisierungsplanA6",
            "realisierungsplan": f"{base_path}.realisierungsplanA6.realisierungsplan",
            "ergebnisDerDokumentenpruefung": f"{base_path}.ergebnisDerDokumentenpruefung",
        }

        for subchapter_key, result in stage_data.items():
            if not isinstance(result, dict): continue
            
            target_path = key_to_path_map.get(subchapter_key)
            if not target_path: continue

            self._apply_findings_and_answers(report, target_path, result, source=("Chapter-3", subchapter_key))

            if "votum" in result:
                content_list = self._ensure_list_path_exists(report, f"{target_path}.content")
                if content_list:
                    for item in content_list:
                        if item.get("type") == "prose": item["text"] = result.get("votum", ""); break
            
            if "table" in result and isinstance(result.get("table"), dict):
                self._set_value_by_path(report, f"{target_path}.table.rows", result['table'].get('rows', []))

    def _apply_findings_and_answers(self, report: dict, target_path: str, result: Dict[str, Any],
                                    source: Optional[Tuple[str, str]] = None) -> None:
        """Writes a stage's Feststellungen and Ja/Nein answers into a section's `content` list.

        Chapters 3 and 5 answer question blocks the same way (a list of answers in the order
        of the Muster's questions, plus `finding` or `findings`), so one writer serves both.
        `source` is the (stage, key path) the controller recorded the section's findings under.
        """
        texts = self._feststellung_texts(result, source)
        if texts:
            # No padding: a section without a Feststellung slot (3.4.7 in the Muster) must not
            # grow an empty prose item; its finding still reaches chapter 7.2.
            finding_list = self._ensure_list_path_exists(report, f"{target_path}.content", min_length=0)
            if finding_list:
                self._write_finding_items(finding_list, texts)

        if "answers" in result:
            answers = result.get("answers", [])
            content_list = self._ensure_list_path_exists(report, f"{target_path}.content", len(answers))
            if content_list:
                answer_idx = 0
                for item in content_list:
                    if item.get("type") == "question":
                        if answer_idx < len(answers):
                            item["answer"] = answers[answer_idx]; answer_idx += 1

    @staticmethod
    def _finding_text(finding: Dict[str, Any]) -> str:
        return f"[{finding.get('category')}] {finding.get('description')}"

    def _feststellung_texts(self, result: Dict[str, Any], source: Optional[Tuple[str, str]]) -> List[str]:
        """The texts of a section's Feststellung items.

        A finding that reached chapter 7.2 is named there in full; its Feststellung carries
        only the number and a short title ("[AG-3] Netzplan unvollständig"). The numbers are
        taken from the central findings file in the order the controller collected them
        (`finding` first, then `findings`, OK ones skipped). A finding the file does not hold
        under the same description (an older file, a hand-edited stage result) keeps the
        full "[AG] text", which the final stage still matches by its text.
        """
        section = []
        if isinstance(result.get('finding'), dict):
            section.append((result['finding'], result['finding'].get('category') != 'OK'))
        section.extend(
            (f, bool(f.get('category')) and f.get('category') != 'OK')
            for f in result.get('findings') or [] if isinstance(f, dict)
        )
        stored = list(self._finding_index.get(source, [])) if source else []
        texts = []
        for finding, numbered in section:
            if numbered and stored and stored[0].get('id') and stored[0].get('description') == finding.get('description'):
                texts.append(feststellung_reference(stored.pop(0)['id'], finding))
            else:
                texts.append(self._finding_text(finding))
        return texts

    def _load_all_findings(self) -> Optional[List[Dict[str, Any]]]:
        """The central findings file, or None when there is none."""
        try:
            return self.gcs_client.read_json(ALL_FINDINGS_PATH)
        except NotFound:
            logging.warning("Central findings file not found. Chapter 7.2 will be empty.")
            return None

    @staticmethod
    def _index_findings(all_findings: Optional[List[Dict[str, Any]]]) -> Dict[Tuple[str, str], List[Dict[str, Any]]]:
        index: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for finding in all_findings or []:
            if isinstance(finding, dict) and finding.get('stage') and 'source_key' in finding:
                index.setdefault((finding['stage'], finding['source_key']), []).append(finding)
        return index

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

    def _populate_chapter_7_findings(self, report: dict, all_findings: Optional[List[Dict[str, Any]]]) -> None:
        """
        Populates the findings tables in Chapter 7.2 from the central findings file,
        ensuring the findings are sorted numerically by their ID.
        """
        logging.info("Populating Chapter 7.2 with collected findings...")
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
            target_path = key_to_path_map.get(key)
            if not target_path: continue
            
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

        if "risikoanalyseA5" in stage_data:
            data = stage_data["risikoanalyseA5"]
            path = "bsiAuditReport.vorOrtAudit.risikoanalyseA5.einzelergebnisseDerRisikoanalyse.massnahmenPruefungen"
            self._set_value_by_path(report, path, data.get("einzelergebnisseDerRisikoanalyse", {}).get("massnahmenPruefungen", []))
            # 5.6.1: the answers computed from the A.4 and their Feststellungen.
            if isinstance(data.get("zusammenfassungDerRisikoanalyse"), dict):
                self._apply_findings_and_answers(
                    report, "bsiAuditReport.vorOrtAudit.risikoanalyseA5.zusammenfassungDerRisikoanalyse",
                    data["zusammenfassungDerRisikoanalyse"],
                    source=("Chapter-5", "risikoanalyseA5.zusammenfassungDerRisikoanalyse"),
                )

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
        if self.config.audit_type == self.CERTIFICATION_AUDIT_TYPE:
            logging.info("Zertifizierungsaudit: the previous report's Baustein tables (4.1.1-4.1.3) are not carried over.")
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