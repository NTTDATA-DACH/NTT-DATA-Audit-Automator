"""Offline contracts for separate section assessments, rule 4b >7 threshold, and Chapter-7 details."""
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
    assert finding_schema["required"] == ["category", "description"]


@pytest.mark.parametrize("value", [None, True, 7, [], {}])
def test_assessment_must_be_a_string(finding_schema, value):
    finding = {"category": "OK", "description": "A.1, Abschnitt 2.", "assessment": value}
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
            assert '"assessment"' not in path.read_text(encoding="utf-8")
    assert found == set(FINDING_SCHEMAS)


def test_prompts_align_rule_4b_more_than_seven_and_assessment_separation():
    config = _load(ASSETS / "json" / "prompt_config.json")
    system = config["system_message"]
    checker = config["checker"]["prompt"]
    summary = config["stages"]["Chapter-3"]["generic_summary"]["prompt"]
    ag_group = config["stages"]["Finalize-Report"]["duplikate"]["ag_zusammenfassung"]

    split = config["stages"]["Finalize-Report"]["duplikate"]["ag_aufteilung"]
    # Many small defects make a deviation: the count decides, in a finding and across sections.
    assert "Viele kleine Mängel ergeben eine Abweichung" in system
    assert "Bis zu sieben Punkte bleiben ein 'E'; mehr als sieben Punkte, die ein strukturelles Problem erkennen lassen, sind zusammen ein 'AG'" in system
    assert "fasst die Abschlussstufe mehr als sieben gleichgerichtete Empfehlungen zu einem 'AG' zusammen" in system
    assert "Bis zu sieben kleine Mängel in einer Feststellung bleiben 'E', mehr als sieben" in checker
    # Grundsatz 4b holds for what matters only: the defect keeps requirements from being selected,
    # checked, implemented or planned. Neither the number of Zielobjekte nor their protection
    # need makes a documentation defect a deviation.
    wesentlich = "Anforderungen nicht ausgewählt, nicht geprüft, nicht umgesetzt oder nicht eingeplant werden"
    assert "sind nur dann für sich ein 'AG', wenn sie wesentlich sind" in system and wesentlich in system
    assert "auch wenn sie einzeln klein wirken" not in system and "wenn sie systematisch auftreten" not in system
    small = "auch wenn er mehrere Zielobjekte oder Zielobjekte mit hohem Schutzbedarf betrifft"
    assert "Kleines ist ein 'E', auch wenn es mehrere Zielobjekte oder Zielobjekte mit hohem Schutzbedarf betrifft" in system
    assert small in checker and small in split and wesentlich in split
    assert "Derselbe Fehler an mehreren Zielobjekten ist ein Teilbefund" in split
    assert "Fasse verschiedene Fehler nicht unter einem Oberbegriff zusammen" in split
    assert "mehr als sieben Empfehlungen ('E', also mindestens acht)" in ag_group
    assert "Wenn das Schema in 'finding' das Feld 'assessment' unterstützt" in system
    assert "Wiederhole niemals wörtliche Sätze, detaillierte Mängelbeschreibungen" in summary
