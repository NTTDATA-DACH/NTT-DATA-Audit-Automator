"""Tests for deterministic Chapter 7 reference binding, scoping, and fallback assessments."""
import copy
import json

import pytest

from src.audit.report_references import (
    centralize_findings,
    fallback_assessment,
    validate_report_references,
)

DETAIL = "Der Netzplan enthält mehrfach vergebene Zielobjektkennungen."
ASSESSMENT = "Die Standorte sind vollständig dokumentiert."


def report():
    with open("assets/json/master_report_template.json", encoding="utf-8") as stream:
        data = json.load(stream)
    tables = data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    tables["geringfuegigeAbweichungen"]["table"]["rows"] = [
        {"Nummer": "AG-01", "Beschreibung der Abweichung": DETAIL, "Quelle (Kapitel)": "3.3.2"},
    ]
    return data


def section(data):
    return data["bsiAuditReport"]["dokumentenpruefung"]["modellierungDesInformationsverbundesA3"]


@pytest.mark.parametrize("audit_type", ["Zertifizierungsaudit", "1. Überwachungsaudit", "2. Überwachungsaudit"])
def test_balanced_assessments_and_summary_references_for_all_types(audit_type):
    data = report()
    data["bsiAuditReport"]["allgemeines"]["audittyp"]["content"] = audit_type
    section(data)["content"] = [
        {"type": "question", "answer": True},
        {"type": "finding", "findingText": f"[AG] {DETAIL}", "assessment": ASSESSMENT},
    ]
    data["bsiAuditReport"]["gesamtvotum"]["gesamteinschaetzung"] = DETAIL
    centralize_findings(data)
    validate_report_references(data)
    item = section(data)["content"][1]
    assert ASSESSMENT in item["findingText"]
    assert item["findingReferences"] == ["AG-01"]
    assert "Abweichungen" in item["findingText"]
    assert "AG-01" in data["bsiAuditReport"]["gesamtvotum"]["gesamteinschaetzung"]
    outside = copy.deepcopy(data["bsiAuditReport"])
    del outside["anhang"]
    assert DETAIL not in json.dumps(outside)


def test_customer_identifiers_in_tables_and_checklists_never_fail_validation():
    """Customer room IDs ('Raum E-02'), product names ('M365 E-5', 'AS-400'), ISMS groups
    ('AG-Sicherheit') and Chapter 7.1 filenames are not Chapter 7 finding references."""
    data = report()
    data["bsiAuditReport"]["dokumentenpruefung"]["strukturanalyseA1"]["stichprobenDokuStrukturanalyse"]["table"]["rows"] = [
        {"Nr.": "1", "Bezeichnung": "Raum E-12 / AS-400", "Beschreibung": "Serverraum E-02, M365 E-5, AG-ISMS"}
    ]
    data["bsiAuditReport"]["erstellungEinesPruefplans"]["auditplanung"]["auswahlStandorte"]["table"]["rows"] = [
        {"Standort": "Gebäude E-02", "Begründung für die Auswahl": "Zentrales System AS-400"}
    ]
    data["bsiAuditReport"]["vorOrtAudit"]["verifikationDesITGrundschutzChecks"]["einzelergebnisse"]["bausteinPruefungen"][0]["anforderungen"][0].update({
        "dokuAntragsteller": "Umsetzungsstatus: Ja\n\nBetrieb in Raum E-02 durch AG-Sicherheit auf AS-400 mit M365 E-3.",
        "auditfeststellung": "Vor Ort in Raum E-02 bei der AG-Informationssicherheit geprüft.",
    })
    data["bsiAuditReport"]["anhang"]["referenzdokumente"]["table"]["rows"] = [
        {"Nummer": "A.0", "Kurzbezeichnung": "AG-ISMS-Leitlinie_E-02.pdf", "Dateiname / Verweis": "AG-ISMS.pdf"}
    ]
    section(data)["content"] = [
        {"type": "question", "answer": True},
        {
            "type": "finding",
            "findingText": "Die AG-Informationssicherheit prüft Raum E-02 und die AS-400 quartalsweise. Abweichungen: siehe Kapitel 7.2 (AG-01).",
            "findingReferences": ["AG-01"],
        },
    ]
    validate_report_references(data)


def test_fallback_assessment_ignores_dates_and_factual_questions_and_handles_all_false():
    # 3.1: 3 True compliance questions + 1 ISO date question -> 3 von 3 (not 3 von 4!)
    ch31 = [
        {"type": "question", "questionText": "Überarbeitet?", "answer": True},
        {"type": "question", "questionText": "Neu erstellt?", "answer": True},
        {"type": "question", "questionText": "Innerhalb 12 Monate?", "answer": True},
        {"type": "question", "answerType": "date", "questionText": "Datum der letzten Änderung", "answer": "2026-09-01"},
    ]
    assert fallback_assessment(ch31) == "3 von 3 Prüfkriterien sind anhand der vorliegenden Nachweise bestätigt."

    # 3.4.1: 1 True compliance question + 1 False factual question -> 1 von 1
    ch341 = [
        {"type": "question", "questionText": "Ist die Definition plausibel?", "answer": True},
        {"type": "question", "questionText": "Wurden mehr als drei Schutzbedarfskategorien definiert?", "answer": False},
    ]
    assert fallback_assessment(ch341) == "1 von 1 Prüfkriterien sind anhand der vorliegenden Nachweise bestätigt."

    # All-False compliance block is never empty.
    all_false = [{"type": "question", "questionText": "Ist das Kriterium erfüllt?", "answer": False}]
    assert "nicht erfüllt" in fallback_assessment(all_false)

    # Insufficient evidence (None) is explicitly flagged.
    partial = [
        {"type": "question", "questionText": "A?", "answer": True},
        {"type": "question", "questionText": "B?", "answer": None},
    ]
    text = fallback_assessment(partial)
    assert "1 von 2" in text and "Nachweise nicht aus" in text


def test_multiple_findings_in_one_section_collapse_without_repeating_fallback_assessment():
    data = report()
    data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["empfehlungen"]["table"]["rows"] = [
        {"Nummer": "E-01", "Beschreibung der Empfehlung": "Kürzel vereinheitlichen.", "Quelle (Kapitel)": "3.6.1"},
    ]
    sec = data["bsiAuditReport"]["dokumentenpruefung"]["itGrundschutzCheckA4"]["detailsZumItGrundschutzCheck"]
    sec["content"] = [
        {"type": "question", "questionText": "Q1?", "answer": True},
        {"type": "question", "questionText": "Q2?", "answer": False},
        {"type": "finding", "label": "Feststellung 1:", "findingText": f"[AG] {DETAIL}"},
        {"type": "finding", "label": "Feststellung 2:", "findingText": "[E] Kürzel vereinheitlichen."},
    ]
    centralize_findings(data)
    validate_report_references(data)
    finding_items = [i for i in sec["content"] if i.get("type") == "finding"]
    assert len(finding_items) == 1
    assert finding_items[0]["findingReferences"] == ["AG-01", "E-01"]
    assert finding_items[0]["findingText"].count("1 von 2 Prüfkriterien") == 1


@pytest.mark.parametrize("invalid", ["AG-99", "AS-01", "E-01"])
def test_missing_or_wrong_category_references_fail(invalid):
    data = report()
    section(data)["content"] = [{"type": "finding", "findingText": f"Siehe {invalid}."}]
    with pytest.raises(ValueError, match="Missing Chapter 7 ID"):
        validate_report_references(data)


def test_duplicate_ids_including_zero_padding_fail():
    data = report()
    rows = data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"]
    rows.append(dict(rows[0], Nummer="AG-1"))
    with pytest.raises(ValueError, match="Duplicate Chapter 7 ID"):
        validate_report_references(data)


def test_category_mismatch_in_table_fails():
    data = report()
    data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"][0]["Nummer"] = "AS-01"
    with pytest.raises(ValueError, match="Invalid Chapter 7 ID"):
        validate_report_references(data)


def test_wrong_existing_target_and_duplicate_metadata_fail():
    data = report()
    for refs in [["AG-02"], ["AG-01", "AG-01"]]:
        section(data)["content"] = [{"type": "finding", "findingText": "Siehe AG-01.", "findingReferences": refs}]
        with pytest.raises(ValueError, match="Inconsistent finding references"):
            validate_report_references(data)


@pytest.mark.parametrize("chapter", ["voraudit", "dokumentenpruefung"])
def test_repeated_detail_outside_chapter_seven_fails(chapter):
    data = report()
    data["bsiAuditReport"][chapter]["content"] = [{"type": "prose", "text": f"Ergebnis: {DETAIL} Siehe AG-01."}]
    with pytest.raises(ValueError, match="Duplicated Chapter 7 description"):
        validate_report_references(data)


def test_unresolved_legacy_finding_fails_instead_of_inventing_id():
    data = report()
    section(data)["content"] = [{"type": "finding", "findingText": "[AS] Andere Abweichung."}]
    with pytest.raises(ValueError, match="no Chapter 7 target"):
        centralize_findings(data)


@pytest.mark.parametrize("text", ["Siehe AG-missing.", "[E-invalid] Empfehlung", "Siehe AS-1x."])
def test_malformed_reference_tokens_fail(text):
    data = report()
    section(data)["content"] = [{"type": "finding", "findingText": text}]
    with pytest.raises(ValueError, match="Invalid reference"):
        validate_report_references(data)


def test_chapter_seven_status_references_are_validated_too():
    data = report()
    data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"][0]["Status"] = "Geschlossen, siehe AG-99"
    with pytest.raises(ValueError, match="Missing Chapter 7 ID"):
        validate_report_references(data)
