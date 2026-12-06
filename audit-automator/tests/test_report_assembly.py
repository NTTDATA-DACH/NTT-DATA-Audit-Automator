"""Tests for the report structural check that hid MAX-1 (MAX-9).

ReportGenerator._is_report_structurally_valid is the cheap replacement for the
old no-op template-as-schema validation. It is a staticmethod, tested directly.
Importing report_generator needs google-cloud-storage + jsonschema; skip if absent.
"""
import pytest

pytest.importorskip("google.cloud.storage")

from src.audit.report_generator import ReportGenerator

valid = ReportGenerator._is_report_structurally_valid


def test_accepts_report_with_bsiauditreport_root():
    assert valid({"bsiAuditReport": {"allgemeines": {}}}) is True


def test_rejects_dict_missing_root():
    # This is exactly what the old no-op validation let through.
    assert valid({"somethingElse": 1}) is False


def test_rejects_non_dict_inputs():
    assert valid(None) is False
    assert valid([{"bsiAuditReport": {}}]) is False
    assert valid("bsiAuditReport") is False


# --- Full JSON Schema validation (the real check that replaced the MAX-1 no-op) ---
# These rely on the schema + template assets, so run from the audit-automator/ dir.
import json

schema_validate = ReportGenerator._validate_report_against_schema


def _load_template():
    with open("assets/json/master_report_template.json", "r", encoding="utf-8") as f:
        return json.load(f)


def _generator(audit_type):
    import types
    generator = ReportGenerator.__new__(ReportGenerator)
    generator.config = types.SimpleNamespace(audit_type=audit_type)
    return generator


SCAN = {
    "auswahlBausteineErstRezertifizierung": {"table": {"rows": [{"Baustein": "ISMS.1"}]}},
    "auswahlBausteine1Ueberwachungsaudit": {"table": {"rows": [{"Baustein": "ORP.4"}]}},
    "auswahlStandorte": {"table": {"rows": [{"Standort": "Musterstadt"}]}},
}


def _plan_tables(report):
    plan = report["bsiAuditReport"]["erstellungEinesPruefplans"]["auditplanung"]
    return {k: plan[k]["table"]["rows"] for k in SCAN}


def test_surveillance_audit_carries_the_previous_baustein_tables_over():
    report = _load_template()
    _generator("2. Überwachungsaudit")._populate_from_scan_report(report, SCAN)
    tables = _plan_tables(report)
    assert tables["auswahlBausteineErstRezertifizierung"] == [{"Baustein": "ISMS.1"}]
    assert tables["auswahlBausteine1Ueberwachungsaudit"] == [{"Baustein": "ORP.4"}]
    assert tables["auswahlStandorte"] == [{"Standort": "Musterstadt"}]


def test_certification_audit_leaves_the_previous_baustein_tables_out_but_keeps_the_sites():
    # A (re-)certification starts a new cycle: 4.1.1 is planned by Chapter-4, 4.1.2 stays
    # empty; the old cycle's samples would otherwise show up in the new report (issue #23).
    report = _load_template()
    before = _plan_tables(report)
    _generator("Zertifizierungsaudit")._populate_from_scan_report(report, SCAN)
    tables = _plan_tables(report)
    assert tables["auswahlBausteineErstRezertifizierung"] == before["auswahlBausteineErstRezertifizierung"]
    assert tables["auswahlBausteine1Ueberwachungsaudit"] == before["auswahlBausteine1Ueberwachungsaudit"]
    assert tables["auswahlStandorte"] == [{"Standort": "Musterstadt"}]


def test_real_template_passes_schema():
    # The canonical assembled-report skeleton must satisfy the schema.
    assert schema_validate(_load_template()) is True


def test_schema_rejects_missing_chapter():
    report = _load_template()
    del report["bsiAuditReport"]["anhang"]
    assert schema_validate(report) is False


def test_schema_rejects_non_dict_and_missing_root():
    assert schema_validate(None) is False
    assert schema_validate({"somethingElse": 1}) is False


def test_schema_rejects_findings_rows_not_an_array():
    # Guards the Chapter 7.2 findings path that hid MAX-1.
    report = _load_template()
    report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["empfehlungen"]["table"]["rows"] = "oops"
    assert schema_validate(report) is False


# --- Feststellung items: one per finding of a section ---
def _details_361(report):
    return report["bsiAuditReport"]["dokumentenpruefung"]["itGrundschutzCheckA4"]["detailsZumItGrundschutzCheck"]["content"]


def test_findings_list_expands_the_single_template_finding_item_in_place():
    report = _load_template()
    _generator("Zertifizierungsaudit")._populate_chapter_3(report, {"detailsZumItGrundschutzCheck": {
        "answers": [True, False, True, True, True],
        "findings": [{"category": "AG", "description": "Zielobjekte fehlen."}, {"category": "E", "description": "Kürzel nicht eindeutig."}],
    }})
    content = _details_361(report)
    assert [item["type"] for item in content] == ["question"] * 5 + ["finding", "finding"]
    assert [item["answer"] for item in content if item["type"] == "question"] == [True, False, True, True, True]
    findings = [item for item in content if item["type"] == "finding"]
    assert [item["findingText"] for item in findings] == ["[AG] Zielobjekte fehlen.", "[E] Kürzel nicht eindeutig."]
    assert [item["label"] for item in findings] == ["Feststellung 1:", "Feststellung 2:"]
    assert schema_validate(report) is True


def test_single_finding_keeps_the_template_label():
    report = _load_template()
    _generator("Zertifizierungsaudit")._populate_chapter_3(report, {"detailsZumItGrundschutzCheck": {
        "answers": [True] * 5, "finding": {"category": "OK", "description": "Alles gut."},
    }})
    findings = [item for item in _details_361(report) if item["type"] == "finding"]
    assert [(item["label"], item["findingText"]) for item in findings] == [("Feststellung:", "[OK] Alles gut.")]


def test_a_section_without_a_finding_slot_gets_no_item():
    content = [{"type": "question", "questionText": "?", "answer": None}, {"type": "prose", "text": ""}]
    ReportGenerator._write_finding_items(content, ["[AG] x"])
    assert [item["type"] for item in content] == ["question", "prose"]


# --- Chapter 5.6.1: answers and Feststellungen computed by the Chapter-5 stage ---
def test_chapter_5_writes_the_risikoanalyse_answers_and_findings():
    report = _load_template()
    _generator("Zertifizierungsaudit")._populate_chapter_5(report, {"risikoanalyseA5": {
        "einzelergebnisseDerRisikoanalyse": {"massnahmenPruefungen": [{"massnahme": "M", "zielobjekt": "Z", "bewertung": "Umgesetzt"}]},
        "zusammenfassungDerRisikoanalyse": {
            "answers": [True, None, False, True],
            "findings": [{"category": "AG", "description": "RA.1.A2 ist nur teilweise umgesetzt."}],
        },
        "ergebnisDerRisikoanalyse": {"votum": "Bei der Prüfung wurden Abweichungen festgestellt."},
    }})
    section = report["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]
    content = section["zusammenfassungDerRisikoanalyse"]["content"]
    assert [item["answer"] for item in content if item["type"] == "question"] == [True, None, False, True]
    assert [item["findingText"] for item in content if item["type"] == "finding"] == ["[AG] RA.1.A2 ist nur teilweise umgesetzt."]
    assert section["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"][0]["bewertung"] == "Umgesetzt"
    votum = section["ergebnisDerRisikoanalyse"]["content"][0]
    assert votum["label"] == "Votum Risikoanalyse:" and votum["text"] == "Bei der Prüfung wurden Abweichungen festgestellt."
    assert schema_validate(report) is True


def test_auflagen_from_the_scan_fill_5_4_and_answer_its_first_question():
    report = _load_template()
    scan = dict(SCAN)
    scan["auflagen"] = {"table": {"rows": [
        {"Nummer": "1", "Beschreibung der Auflage": "Härtungskonzept nachliefern", "Auflage erteilt am": "16.06.2020"},
    ]}}
    _generator("Zertifizierungsaudit")._populate_from_scan_report(report, scan)
    section = report["bsiAuditReport"]["vorOrtAudit"]["einhaltungAuflagen"]
    assert section["table"]["rows"][0]["Nummer"] == "1"
    assert [i["answer"] for i in section["content"] if i.get("type") == "question"] == [True]


def test_scan_without_auflagen_key_leaves_5_4_untouched():
    # An older Scan-Report result has no 'auflagen' key; attesting 'keine Auflagen' from
    # its absence would be wrong, so the section stays as the template delivers it.
    report = _load_template()
    before = json.dumps(report["bsiAuditReport"]["vorOrtAudit"]["einhaltungAuflagen"], sort_keys=True)
    _generator("Zertifizierungsaudit")._populate_from_scan_report(report, SCAN)
    after = json.dumps(report["bsiAuditReport"]["vorOrtAudit"]["einhaltungAuflagen"], sort_keys=True)
    assert before == after


def test_empty_auflagen_extraction_answers_no():
    report = _load_template()
    scan = dict(SCAN)
    scan["auflagen"] = {"table": {"rows": []}}
    _generator("Zertifizierungsaudit")._populate_from_scan_report(report, scan)
    section = report["bsiAuditReport"]["vorOrtAudit"]["einhaltungAuflagen"]
    assert [i["answer"] for i in section["content"] if i.get("type") == "question"] == [False]


@pytest.mark.parametrize("audit_type", ["Zertifizierungsaudit", "1. Überwachungsaudit", "2. Überwachungsaudit"])
@pytest.mark.parametrize("has_target", [True, False])
def test_assembly_binds_summary_and_section_references_and_validates(audit_type, has_target):
    import asyncio
    from src.constants import STAGE_RESULTS_PATH

    class Gcs:
        def __init__(self):
            self.written = []

        async def read_json_async(self, path):
            if path == STAGE_RESULTS_PATH.format(stage_name="Chapter-3"):
                return {
                    "detailsZumItGrundschutzCheck": {
                        "answers": [True, True, False, True, None],
                        "finding": {
                            "category": "AG",
                            "description": "Die Prüfung enthält veraltete Datumsangaben.",
                            # Trailing newline as models return it: must not fail the wording check.
                            "assessment": "Die Umsetzungsstände sind nachvollziehbar dokumentiert.\n",
                        },
                    },
                    "ergebnisItGrundschutzCheck": {
                        "votum": "Der Grundschutz-Check ist weitgehend nachvollziehbar, weist jedoch Mängel auf.",
                    },
                    "ergebnisDerDokumentenpruefung": {
                        "answers": [True],
                        "votum": "Die Dokumentenprüfung erlaubt die Fortführung des Audits.",
                    },
                }
            if path == STAGE_RESULTS_PATH.format(stage_name="Chapter-5"):
                return {
                    "risikoanalyseA5": {
                        "zusammenfassungDerRisikoanalyse": {
                            "answers": [True, None, False, True],
                            "findings": [{"category": "E", "description": "Begründung ergänzen."}],
                        },
                        "ergebnisDerRisikoanalyse": {
                            "votum": "Bei der Prüfung der zusätzlichen Maßnahmen wurden keine Abweichungen, jedoch Empfehlungen festgestellt.",
                        },
                    }
                }
            return {}

        def read_json(self, path):
            if not has_target:
                return []
            return [
                {
                    "id": "AG-01",
                    "category": "AG",
                    "description": "Die Prüfung enthält veraltete Datumsangaben.",
                    "source_chapter": "3.6.1",
                    "stage": "Chapter-3",
                    "source_key": "detailsZumItGrundschutzCheck",
                },
                {
                    "id": "E-01",
                    "category": "E",
                    "description": "Begründung ergänzen.",
                    "source_chapter": "5.6.1",
                    "stage": "Chapter-5",
                    "source_key": "risikoanalyseA5.zusammenfassungDerRisikoanalyse",
                },
            ]

        async def write_json_async(self, data, path):
            self.written.append(data)

    gcs = Gcs()
    generator = _generator(audit_type)
    generator.gcs_client = gcs
    if has_target:
        asyncio.run(generator.assemble_report())
        assert len(gcs.written) == 1
        saved = gcs.written[0]
        item = next(i for i in _details_361(saved) if i["type"] == "finding")
        assert "Umsetzungsstände sind nachvollziehbar" in item["findingText"]
        assert "veraltete Datumsangaben" not in item["findingText"]
        assert item["findingReferences"] == ["AG-01"]
        assert item["findingText"] == (
            "Die Umsetzungsstände sind nachvollziehbar dokumentiert. Abweichungen: siehe Kapitel 7.2 (AG-01)."
        )

        # Summary Vota receive scoped Chapter 7 IDs deterministically!
        sum_363 = saved["bsiAuditReport"]["dokumentenpruefung"]["itGrundschutzCheckA4"]["ergebnisItGrundschutzCheck"]["content"][0]
        assert sum_363["findingReferences"] == ["AG-01"] and "AG-01" in sum_363["text"]
        sum_39 = saved["bsiAuditReport"]["dokumentenpruefung"]["ergebnisDerDokumentenpruefung"]["content"][1]
        assert sum_39["findingReferences"] == ["AG-01"] and "AG-01" in sum_39["text"]
        sum_563 = saved["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["ergebnisDerRisikoanalyse"]["content"][0]
        assert sum_563["findingReferences"] == ["E-01"] and "Empfehlungen: siehe Kapitel 7.2 (E-01)." in sum_563["text"]
    else:
        with pytest.raises(ValueError, match="reference validation failed"):
            asyncio.run(generator.assemble_report())
        assert not gcs.written

