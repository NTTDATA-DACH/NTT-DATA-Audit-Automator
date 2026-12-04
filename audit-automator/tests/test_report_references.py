import copy
import json

import pytest

from src.audit.report_references import centralize_findings, validate_report_references


DETAIL = "Der Netzplan enthält mehrfach vergebene Zielobjektkennungen."
ASSESSMENT = "Die Standorte sind vollständig dokumentiert."


def report():
    with open("assets/json/master_report_template.json", encoding="utf-8") as stream:
        data = json.load(stream)
    tables = data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    tables["geringfuegigeAbweichungen"]["table"]["rows"] = [
        {"Nummer": "AG-01", "Beschreibung der Abweichung": DETAIL, "Quelle (Kapitel)": "3"},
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
    data["bsiAuditReport"]["gesamtvotum"]["content"] = [{"type": "prose", "text": DETAIL}]
    centralize_findings(data)
    validate_report_references(data)
    item = section(data)["content"][1]
    assert ASSESSMENT in item["findingText"]
    assert item["findingReferences"] == ["AG-01"]
    assert "Abweichungen" in item["findingText"]
    outside = copy.deepcopy(data["bsiAuditReport"])
    del outside["anhang"]
    assert DETAIL not in json.dumps(outside)


def test_insufficient_evidence_does_not_attest_compliance():
    data = report()
    section(data)["content"] = [
        {"type": "question", "answer": True},
        {"type": "question", "answer": None},
        {"type": "finding", "findingText": f"[AG] {DETAIL}"},
    ]
    centralize_findings(data)
    text = section(data)["content"][-1]["findingText"]
    assert "1 von 2" in text
    assert "Nachweise nicht aus" in text
    assert "Keine Abweichungen" not in text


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
        section(data)["content"] = [{"findingText": "Siehe AG-01.", "findingReferences": refs}]
        with pytest.raises(ValueError, match="Inconsistent finding references"):
            validate_report_references(data)


@pytest.mark.parametrize("chapter", ["gesamtvotum", "voraudit", "dokumentenpruefung"])
def test_repeated_detail_outside_chapter_seven_fails(chapter):
    data = report()
    data["bsiAuditReport"][chapter]["content"] = [{"type": "prose", "text": f"Ergebnis: {DETAIL} Siehe AG-01."}]
    with pytest.raises(ValueError, match="Duplicated Chapter 7 description"):
        validate_report_references(data)


def test_unresolved_legacy_finding_fails_instead_of_inventing_id():
    data = report()
    section(data)["content"] = [{"findingText": "[AS] Andere Abweichung."}]
    with pytest.raises(ValueError, match="no Chapter 7 target"):
        centralize_findings(data)


@pytest.mark.parametrize("text", ["Siehe AG-missing.", "[E-invalid] Empfehlung", "Siehe AS-1x."])
def test_malformed_reference_tokens_fail(text):
    data = report()
    section(data)["content"] = [{"findingText": text}]
    with pytest.raises(ValueError, match="Invalid reference"):
        validate_report_references(data)


def test_chapter_seven_status_references_are_validated_too():
    data = report()
    data["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"][0]["Status"] = "Geschlossen, siehe AG-99"
    with pytest.raises(ValueError, match="Missing Chapter 7 ID"):
        validate_report_references(data)
