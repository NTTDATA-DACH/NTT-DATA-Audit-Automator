"""Offline contracts for separate section assessments and Chapter-7 details."""

import json
from pathlib import Path

import pytest
from jsonschema import Draft7Validator, ValidationError


ASSETS = Path(__file__).resolve().parents[1] / "assets"
SCHEMAS = ASSETS / "schemas"
FINDING_SCHEMAS = [
    *(f"generic_{number}_question_schema.json" for number in range(6)),
    "generic_summary_schema.json",
    "stage_1_2_geltungsbereich_schema.json",
    "stage_1_4_informationsverbund_schema.json",
    "stage_3_1_aktualitaet_schema.json",
    "stage_3_2_sicherheitsleitlinie_schema.json",
    "stage_3_3_1_informationsverbund_schema.json",
    "stage_3_3_2_netzplan_schema.json",
    "stage_3_3_3_geschaeftsprozesse_schema.json",
    "stage_3_3_8_stichproben_strukturanalyse_schema.json",
    "stage_3_4_1_schutzbedarfskategorien_schema.json",
    "stage_3_4_7_stichproben_schutzbedarf_schema.json",
    "stage_3_5_1_modellierungsdetails_schema.json",
    "stage_3_7_risikoanalyse_schema.json",
]


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.fixture(params=FINDING_SCHEMAS)
def finding_schema(request):
    schema = _load(SCHEMAS / request.param)
    Draft7Validator.check_schema(schema)
    return schema["properties"]["finding"]


@pytest.mark.parametrize("category", ["OK", "AG", "AS", "E"])
def test_legacy_findings_and_assessed_findings_are_valid(finding_schema, category):
    validator = Draft7Validator(finding_schema)
    detail = "Belegte Feststellung aus A.1, Abschnitt 2."
    finding = {"category": category, "description": detail}
    validator.validate(finding)
    finding["assessment"] = "Die vorgelegte Strukturanalyse ist nachvollziehbar."
    validator.validate(finding)
    assert finding["description"] == detail
    assert finding_schema["required"] == ["category", "description"]
    assert finding_schema["properties"]["description"]["type"] == "string"
    assert set(finding_schema["properties"]["category"]["enum"]) == {"OK", "AG", "AS", "E"}


@pytest.mark.parametrize("value", [None, True, 7, [], {}])
def test_assessment_must_be_a_string(finding_schema, value):
    finding = {"category": "OK", "description": "A.1, Abschnitt 2.", "assessment": value}
    with pytest.raises(ValidationError):
        Draft7Validator(finding_schema).validate(finding)


@pytest.mark.parametrize("missing", ["category", "description"])
def test_assessment_does_not_replace_existing_required_fields(finding_schema, missing):
    finding = {"category": "OK", "description": "A.1, Abschnitt 2.", "assessment": "Belegt."}
    del finding[missing]
    with pytest.raises(ValidationError):
        Draft7Validator(finding_schema).validate(finding)


def test_assessment_is_only_added_to_stage_and_generic_findings():
    found = set()
    for path in sorted(SCHEMAS.glob("*_schema.json")):
        if not path.name.startswith(("stage_", "generic_")):
            continue
        schema = _load(path)
        if "finding" in schema.get("properties", {}):
            found.add(path.name)
            assert "assessment" in schema["properties"]["finding"]["properties"]
        else:
            # Extraction tasks, sampling selections and votum-only summaries stay unchanged.
            assert '"assessment"' not in path.read_text(encoding="utf-8")
    assert found == set(FINDING_SCHEMAS)


def test_schema_guidance_keeps_detail_out_of_the_assessment(finding_schema):
    guidance = finding_schema["properties"]["assessment"]["description"]
    for rule in (
        "Concise, natural German",
        "positive results only where evidenced",
        "distinguish proven deviations from insufficient evidence",
        "Do not repeat detailed deficiencies or remedies",
        "retain those with evidence in description exclusively for Chapter 7",
    ):
        assert rule in guidance


def test_shared_prompt_requests_assessment_only_when_supported():
    system = _load(ASSETS / "json" / "prompt_config.json")["system_message"]
    for rule in (
        "Wenn das Schema in 'finding' das Feld 'assessment' unterstützt, liefere dort",
        "knappe, natürlich formulierte, evidenzbasierte Bewertung",
        "positive Prüfergebnisse nur, wenn sie durch die Quellen belegt sind",
        "fehlende Nachweise allein sind kein Beweis einer Nichterfüllung",
        "Wiederhole in 'assessment' keine detaillierten Mängelbeschreibungen oder Abhilfemaßnahmen",
        "Behalte 'category' und 'description' bei",
        "ausschließlich für Kapitel 7",
        "Füge 'assessment' nicht hinzu, wenn das Schema es nicht unterstützt",
    ):
        assert rule in system


def test_summary_guidance_uses_only_available_finding_ids_without_detail_repetition():
    config = _load(ASSETS / "json" / "prompt_config.json")
    system = config["system_message"]
    summary = config["stages"]["Chapter-3"]["generic_summary"]["prompt"]
    assert "für Abweichungen und Empfehlungen nur auf deren vorhandene Feststellungs-IDs" in system
    assert "Erfinde niemals Feststellungs-IDs" in system
    assert "verwechsle sie nicht mit Anforderungs-IDs oder Zielobjekt-Kürzeln" in system
    for rule in (
        "Gesamtbewertung in wenigen Sätzen",
        "positive Prüfergebnisse nur, soweit belegt",
        "nachgewiesene Abweichungen und unzureichende Evidenz klar unterscheiden",
        "nur über vorhandene Feststellungs-IDs, sofern in den Eingabedaten verfügbar",
        "erfinde keine IDs",
        "Ohne IDs genügt der Gesamtstatus",
        "Wiederhole keine detaillierten Mängel oder Abhilfemaßnahmen aus Kapitel 7",
        "nie strenger als die Einzelfeststellungen",
    ):
        assert rule in summary
    rendered = summary.format(summary_topic="Strukturanalyse", previous_findings="[]")
    assert "Strukturanalyse" in rendered and "[]" in rendered
