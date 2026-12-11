"""Regression suite for ERR-001 through ERR-012 documented in ERRATA.md.

All fixtures and identifiers are synthetic and customer-neutral. Every test runs
offline without GCP credentials or live model calls.
"""
import asyncio
import copy
import datetime
import io
import pathlib
import tempfile
import types
import zipfile

import pytest

from src.assets_loader import load_asset_json
from src.audit.controller import AuditController
from src.audit.docx_exporter import (
    export_report_to_docx,
    format_plan_zielobjekt,
    generate_redline_docx,
    render_report_docx_bytes,
)
from src.audit.report_finalizer import ReportFinalizer
from src.audit.report_validator import (
    ReportValidationError,
    enrich_on_site_consistency,
    proofread_onsite_notes,
    validate_bsi_report,
)
from src.audit.stages.control_catalog import ControlCatalog
from src.audit.stages.gs_extraction.anforderung_fields import (
    normalize_anforderungen,
    normalize_baustein_id,
    normalize_bsi_id_lead,
)
from src.audit.stages.gs_extraction.ground_truth_mapper import GroundTruthMapper
from src.audit.stages.gs_extraction.sheet_parser import SHEET_PARSER_VERSION, parse_rows
from src.audit.stages.stage_1_general import Chapter1Runner, clamp_scope_description
from src.audit.stages.stage_4_pruefplan import Chapter4Runner
from src.audit.stages.stage_5_vor_ort_audit import Chapter5Runner
from src.audit.stages.stage_7_anhang import Chapter7Runner, deduplicate_reference_blobs
from src.clients.ai_client import AiClient
from src.config import normalize_audit_type
from src.constants import AUDIT_TYPE_ERST, AUDIT_TYPE_RE, BUILD_VERSION, SCOPE_MAX_CHARS


def _make_valid_minimal_report():
    """Construct a fully populated, valid synthetic report that passes `validate_bsi_report` with 0 blockers."""
    report = load_asset_json("assets/json/master_report_template.json")
    root = report["bsiAuditReport"]
    root["titlePage"]["auditedInstitution"] = "Musterorganisation GmbH"
    root["titlePage"]["certificationID"] = "BSI-IGZ-9999"
    root["allgemeines"]["informationsverbund"]["content"][0]["text"] = "IV-Muster"
    root["allgemeines"]["informationsverbund"]["content"][1]["text"] = (
        "Der Informationsverbund umfasst die zentralen IT-Services am Standort Musterstadt."
    )
    root["allgemeines"]["audittyp"]["content"] = AUDIT_TYPE_RE

    # Answer all questions cleanly: gate out optional blocks and mark compliance questions True.
    root["voraudit"]["content"][0]["answer"] = False

    def answer_all_true(node):
        if isinstance(node, dict):
            if isinstance(node.get("content"), list):
                for item in node["content"]:
                    if isinstance(item, dict) and item.get("type") == "question":
                        if item.get("answerType") == "date":
                            item["answer"] = "2026-09-01"
                        elif "beeinträchtigt" in str(item.get("questionText") or "").lower():
                            item["answer"] = False
                        else:
                            item["answer"] = True
            for k, v in node.items():
                if k not in ("content", "table") and isinstance(v, dict):
                    answer_all_true(v)

    answer_all_true(root["dokumentenpruefung"])
    answer_all_true(root["vorOrtAudit"])

    # Set Managementbewertung date in 5.1
    for item in root["vorOrtAudit"]["wirksamkeitSicherheitsmanagementsystem"]["content"]:
        if item.get("type") == "prose" and "managementbewertung" in item.get("label", "").lower():
            item["text"] = "05.02.2026"

    # Populate 4.1 counts and one clean 5.5.2 & 5.6.2 row
    root["erstellungEinesPruefplans"]["auditplanung"]["anzahlModellierteBausteine"] = 24
    root["erstellungEinesPruefplans"]["auditplanung"]["anzahlZuPruefendeBausteine"] = 12
    root["vorOrtAudit"]["verifikationDesITGrundschutzChecks"]["einzelergebnisse"]["bausteinPruefungen"] = [{
        "subchapterNumber": "5.5.2.1",
        "title": "Prüfung für Baustein: ISMS.1 Sicherheitsmanagement",
        "baustein": "ISMS.1 Sicherheitsmanagement",
        "bezogenAufZielobjekt": "Gesamter Informationsverbund",
        "auditiertAm": "10.11.2026",
        "auditor": "Max Mustermann",
        "befragtWurde": "ISB",
        "anforderungen": [{
            "nummer": "ISMS.1.A1",
            "anforderung": "Übernahme der Gesamtverantwortung (B)",
            "bewertung": "Umgesetzt",
            "dokuAntragsteller": "Umsetzungsstatus: Ja\n\nLeitlinie freigegeben.",
            "pruefmethode": {"D": True, "I": True, "C": False, "S": False, "A": False, "B": False},
            "auditfeststellung": "Leitlinie v2.0 vom 01.02.2026 eingesehen und im Interview bestätigt.",
            "abweichungen": "",
        }],
    }]
    root["vorOrtAudit"]["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"] = []
    root["gesamtvotum"]["gesamteinschaetzung"] = (
        "Das Managementsystem für Informationssicherheit ist wirksam implementiert und erfüllt die Vorgaben."
    )
    root["gesamtvotum"]["votum"]["entspricht"] = True
    root["gesamtvotum"]["votum"]["datum"] = "2026-11-15"
    return report


def test_err_001_scope_clamp_and_previous_report_anchor():
    overlong = ("Satz eins mit wichtigen Details zum Geltungsbereich in Musterstadt. " * 20).strip()
    assert len(overlong) > SCOPE_MAX_CHARS
    clamped = clamp_scope_description(overlong)
    assert len(clamped) <= SCOPE_MAX_CHARS
    assert clamped.endswith(".")

    anchor_text = "Der Informationsverbund umfasst den Betrieb der Plattform am Standort Musterstadt."
    fake_ai = types.SimpleNamespace(
        generate_checked_json_response=lambda **kw: asyncio.sleep(
            0,
            result={
                "kurzbezeichnung": "IV Plattform",
                "kurzbeschreibung": overlong,
                "finding": {
                    "category": "OK",
                    "description": "Laut Änderungszusammenstellung liegen keine Änderungen am Geltungsbereich vor.",
                },
            },
        )
    )
    fake_rag = types.SimpleNamespace(
        get_gcs_uris_for_categories=lambda cats: (
            ["gs://b/aenderungen.pdf"] if "Aenderungszusammenstellung" in cats else ["gs://b/a1.pdf"]
        )
    )
    fake_gcs = types.SimpleNamespace(
        read_json=lambda path: {
            "informationsverbund": {
                "kurzbezeichnung": "IV Plattform",
                "kurzbeschreibung": anchor_text,
            }
        }
    )
    cfg = types.SimpleNamespace(audit_type=AUDIT_TYPE_RE)
    runner = Chapter1Runner(cfg, fake_ai, fake_rag, gcs_client=fake_gcs)
    res = asyncio.run(runner.run())
    assert res["informationsverbund"]["kurzbeschreibung"] == anchor_text
    assert res["aenderungenSynthese"]["scope_unchanged"] is True


def test_err_002_audit_type_distinction_and_chapter1_defaults(caplog):
    assert normalize_audit_type("Re-Zertifizierung") == AUDIT_TYPE_RE
    assert normalize_audit_type("Erst-Zertifizierung") == AUDIT_TYPE_ERST
    assert normalize_audit_type("Rezertifizierungsaudit") == AUDIT_TYPE_RE
    mapped = normalize_audit_type("Zertifizierungsaudit")
    assert mapped == AUDIT_TYPE_ERST
    assert any("does not distinguish" in rec.message for rec in caplog.records)

    tpl = load_asset_json("assets/json/master_report_template.json")["bsiAuditReport"]["allgemeines"]
    fg_rows = tpl["formaleGrundlagen"]["table"]["rows"]
    assert len(fg_rows) == 6
    assert all(str(r.get("Version / Edition, Datum") or "").strip() for r in fg_rows)
    tool_items = tpl["toolbasierteUnterstuetzung"]["content"]
    assert BUILD_VERSION in tool_items[1]["text"]
    assert tool_items[2]["text"] == "Edition 2023"


def test_err_003_multi_question_demotion_and_atomic_findings():
    # 1. Atomic `findings[]` takes precedence over companion `finding` in AuditController (no double-count).
    ctrl = AuditController.__new__(AuditController)
    stage_payload = {
        "definitionDesInformationsverbundes": {
            "answers": [True, True, True],
            "section_summary": "Alle Zielobjekte sind erfasst; zwei formale Ergänzungen werden empfohlen.",
            "finding": {"category": "E", "description": "Sammelhinweis"},
            "findings": [
                {"category": "E", "description": "Spalte Ansprechpartner ergänzen.", "source_ref": "A.1, S. 4"},
                {"category": "E", "description": "Legende im Dokumentkopf ergänzen.", "source_ref": "A.1, S. 2"},
            ],
        }
    }
    collected = ctrl._collect_stage_findings("Chapter-3", stage_payload)
    assert len(collected) == 2
    assert all(f["category"] == "E" for f in collected)
    assert "A.1, S. 4" in collected[0]["description"]

    # 2. ReportFinalizer flips ALL failed compliance answers to True when an AG in a 3-question section dissolves into Es.
    rep = _make_valid_minimal_report()
    sec_331 = rep["bsiAuditReport"]["dokumentenpruefung"]["strukturanalyseA1"]["definitionDesInformationsverbundes"]
    sec_331["content"][0]["answer"] = False
    sec_331["content"][1]["answer"] = False
    sec_331["content"][2]["answer"] = True
    sec_331["content"][3]["findingReferences"] = ["AG-1"]
    sec_331["content"][3]["findingText"] = "Abgrenzung lückenhaft. Abweichungen: siehe Kapitel 7.2 (AG-1)."
    rep["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"] = [{
        "Nummer": "AG-1",
        "Beschreibung der Abweichung": "In A.1 fehlt Attribut 1 bei SRV-01 und Attribut 2 bei APP-02.",
        "Quelle (Kapitel)": "3.3.1",
        "Behebungsfrist": "30 Tage nach Audit",
        "Status": "Offen",
    }]

    class _SplitAi:
        model = "gemini-4-hydrogen"
        judge_model = "gemini-4-neon"
        checker_enabled = False
        checker_prompt_template = ""
        checker_log = []

        def _resolve_thinking_level(self, level=None, model=None):
            return "high"

        async def generate_checked_json_response(self, **kw):
            if kw.get("request_context_log", "").endswith("duplikate") and len(self.calls) == 0:
                self.calls.append(1)
                return {
                    "gruppen": [],
                    "dokumentenpruefung_ids": [],
                    "ag_aufteilungen": [{
                        "id": "AG-1",
                        "konfidenz": 0.95,
                        "begruendung": "Zwei kleine Dokumentationsmängel",
                        "teilbefunde": [
                            {"beschreibung": "In A.1 fehlt Attribut 1 bei SRV-01.", "korrektur": "Attribut ergänzen.", "kategorie": "E"},
                            {"beschreibung": "In A.1 fehlt Attribut 2 bei APP-02.", "korrektur": "Attribut ergänzen.", "kategorie": "E"},
                        ],
                    }],
                }
            return {"gruppen": [], "dokumentenpruefung_ids": [], "ag_aufteilungen": []}

    ai = _SplitAi()
    ai.calls = []
    fake_gcs = types.SimpleNamespace(
        read_json_async=lambda p: asyncio.sleep(0, result= (_ for _ in ()).throw( Exception("miss") )),
        write_json_async=lambda data, p: asyncio.sleep(0),
    )
    from google.cloud.exceptions import NotFound
    fake_gcs.read_json_async = lambda p: (_ for _ in ()).throw(NotFound(p))

    finalizer = ReportFinalizer(types.SimpleNamespace(bucket_name="b"), fake_gcs, ai)
    finalized, _log = asyncio.run(finalizer.finalize(rep))
    qs = [i for i in sec_331["content"] if i.get("type") == "question"]
    assert [q["answer"] for q in qs] == [True, True, True]
    assert validate_bsi_report(finalized).ok


def test_err_004_ambiguous_completeness_wording_blocked():
    rep = _make_valid_minimal_report()
    sec = rep["bsiAuditReport"]["dokumentenpruefung"]["strukturanalyseA1"]["listeDerAnwendungen"]
    sec["content"][1]["findingText"] = "Die wesentlichen Anwendungen sind in Tabelle A.1.4 erfasst."
    res = validate_bsi_report(rep)
    assert any(i.code == "AMBIGUOUS_COMPLETENESS_WORDING" and i.subchapter == "3.3.4" for i in res.blockers)


def test_err_005_spaced_baustein_and_requirement_ids_normalized():
    assert SHEET_PARSER_VERSION >= 5
    assert normalize_baustein_id("OPS. 2 . 3 Outsourcing") == "OPS.2.3"
    assert normalize_bsi_id_lead("OPS. 2 . 3 . A1 Vertrag") == "OPS.2.3.A1 Vertrag"

    parsed = parse_rows([
        ["SRV-01 Fileserver"],
        ["OPS. 2 . 3 Outsourcing-Nutzung"],
        ["OPS. 2 . 3 . A1", "Sicherheitsanforderungen"],
        ["Umsetzungsstatus:", "Ja"],
    ])
    assert parsed["anforderungen"][0]["id"] == "OPS.2.3.A1"

    normed = normalize_anforderungen([{"id": "SYS. 1 . 1 . A3", "umsetzungsstatus": "Ja"}])
    assert normed[0]["id"] == "SYS.1.1.A3"

    mapper = GroundTruthMapper.__new__(GroundTruthMapper)
    structured = mapper._structure_mappings([{"baustein_id": "OPS. 2 . 3", "zielobjekt_kuerzel": "Informationsverbund"}])
    assert structured == {"OPS.2.3": ["Informationsverbund"]}


def test_err_006_three_year_plan_counts_stage5_filter_and_zielobjekt_format():
    gt = {
        "zielobjekte": [{"kuerzel": "AE-002", "name": "Services"}],
        "baustein_to_zielobjekt_mapping": {f"APP.3.{i}": ["AE-002"] for i in range(1, 15)},
    }
    agg = {
        "auswahlBausteineErstRezertifizierung": {"rows": [{"Baustein": "ISMS.1"}] * 6},
        "auswahlBausteine1Ueberwachungsaudit": {"rows": [{"Baustein": "ISMS.1"}] * 4},
        "auswahlBausteine2Ueberwachungsaudit": {"rows": [{"Baustein": "ISMS.1"}] * 4},
    }
    mod_cnt, prf_cnt = Chapter4Runner.compute_baustein_counts(gt, agg)
    assert mod_cnt == 14
    assert prf_cnt == 14

    # Stage 5 must pick ONLY 4.1.1 (6 rows -> here 1 row) on Re-Zertifizierung, ignoring 4.1.2 and 4.1.3!
    s5 = Chapter5Runner.__new__(Chapter5Runner)
    s5.config = types.SimpleNamespace(audit_type=AUDIT_TYPE_RE)
    s5.control_catalog = ControlCatalog()
    ch4_full = {
        "auswahlBausteineErstRezertifizierung": {
            "rows": [{"Baustein": "ISMS.1 Sicherheitsmanagement", "Zielobjekt-Name": "Verbund", "Zielobjekt-Kürzel": "Informationsverbund"}]
        },
        "auswahlBausteine1Ueberwachungsaudit": {
            "rows": [{"Baustein": "ORP.4 Identitätsmanagement", "Zielobjekt-Name": "Verbund", "Zielobjekt-Kürzel": "Informationsverbund"}]
        },
        "auswahlBausteine2Ueberwachungsaudit": {
            "rows": [{"Baustein": "CON.3 Datensicherung", "Zielobjekt-Name": "Verbund", "Zielobjekt-Kürzel": "Informationsverbund"}]
        },
    }
    checklist = s5._generate_control_checklist(ch4_full, {}, lead_auditor="Erika Musterfrau")
    bps = checklist["verifikationDesITGrundschutzChecks"]["einzelergebnisse"]["bausteinPruefungen"]
    assert len(bps) == 1
    assert bps[0]["baustein"].startswith("ISMS.1")
    assert bps[0]["auditor"] == "Erika Musterfrau"

    assert format_plan_zielobjekt("AE-002", "Services") == "AE-002 Services"
    assert format_plan_zielobjekt("Informationsverbund", "Gesamter Informationsverbund") == "Gesamter Informationsverbund"


def test_err_007_management_review_date_prefill_and_validation():
    extracted = {
        ("ISMS.1.A12", "Informationsverbund"): {
            "umsetzungsstatus": "Ja",
            "umsetzungserlaeuterung": "Managementbewertung wurde am 05.02.2026 durch die Leitung freigegeben.",
        }
    }
    assert Chapter5Runner._extract_management_review_date(extracted) == "05.02.2026"

    rep = _make_valid_minimal_report()
    for item in rep["bsiAuditReport"]["vorOrtAudit"]["wirksamkeitSicherheitsmanagementsystem"]["content"]:
        if item.get("type") == "prose":
            item["text"] = "Wurde im Februar durchgeführt"
    res = validate_bsi_report(rep)
    assert any(i.code == "INVALID_MANAGEMENT_REVIEW_DATE" for i in res.blockers)


def test_err_008_onsite_checklist_consistency_and_mirroring():
    rep = _make_valid_minimal_report()
    # Add Lead Auditor in 1.3 and an ORP.4.A21 entry in 5.5.2 + cross-ref stub in 5.6.2
    rep["bsiAuditReport"]["allgemeines"]["auditteam"]["auditteamleiter"]["table"]["rows"] = [
        {"Name": "Max Mustermann", "Institution": "Prüfstelle"}
    ]
    bp = rep["bsiAuditReport"]["vorOrtAudit"]["verifikationDesITGrundschutzChecks"]["einzelergebnisse"]["bausteinPruefungen"][0]
    bp["auditor"] = ""
    bp["anforderungen"].append({
        "nummer": "ORP.4.A21",
        "anforderung": "Kontrolle der Vergabe von Berechtigungen (H)",
        "bewertung": "Umgesetzt",
        "dokuAntragsteller": "Umsetzungsstatus: Ja\n\nJährliches Rezertifizierungsverfahren.",
        "pruefmethode": {"D": True, "I": False, "C": True, "S": False, "A": False, "B": False},
        "auditfeststellung": "Stichprobe vom 12.10.2026 (Ticket #4412) geprüft.",
        "abweichungen": "",
    })
    rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"] = [{
        "massnahme": "ORP.4.A21 Kontrolle der Vergabe von Berechtigungen",
        "zielobjekt": "Gesamter Informationsverbund",
        "bewertung": "Umgesetzt",
        "dokuAntragsteller": "Umsetzungsstatus: Ja\n\nJährliches Verfahren.",
        "pruefmethode": {"D": False, "I": False, "C": False, "S": False, "A": False, "B": False},
        "auditfeststellung": "Im Baustein nachgewiesen",
        "abweichungen": "",
    }]
    # Before enrichment: missing auditor + unresolved cross-ref stub are blockers.
    pre = validate_bsi_report(rep)
    codes = {i.code for i in pre.blockers}
    assert "MISSING_AUDITOR" in codes and "UNRESOLVED_CROSS_REF" in codes

    # Enrichment resolves both deterministically (prefilling auditor on both 5.5.2 and 5.6.2) and is idempotent.
    counts1 = enrich_on_site_consistency(rep)
    assert counts1["auditor_prefilled"] == 2
    assert counts1["mirrored_552_to_562"] == 1
    counts2 = enrich_on_site_consistency(rep)
    assert counts2 == {"auditor_prefilled": 0, "mirrored_552_to_562": 0, "derived_561_q2": 0}
    assert validate_bsi_report(rep).ok

    # Conflict check: `Umgesetzt` alongside `AG-1` and A.5 `Nicht umgesetzt` with `E-1` must both block.
    rep["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"] = [
        {"Nummer": "AG-1", "Beschreibung der Abweichung": "Mangel.", "Quelle (Kapitel)": "5.5.2", "Behebungsfrist": "30 Tage", "Status": "Offen"}
    ]
    rep["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["empfehlungen"]["table"]["rows"] = [
        {"Nummer": "E-1", "Beschreibung der Empfehlung": "Hinweis.", "Quelle (Kapitel)": "5.6.2", "Behebungsfrist": "N/A", "Status": "Offen"}
    ]
    bp["anforderungen"][0]["abweichungen"] = "AG-1"
    mp = rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"][0]
    mp["bewertung"] = "Nicht umgesetzt"
    mp["abweichungen"] = "E-1"
    conflict_codes = {i.code for i in validate_bsi_report(rep).blockers}
    assert "BEWERTUNG_DEVIATION_CONFLICT" in conflict_codes
    assert "RISK_MEASURE_DOWNGRADED_TO_E" in conflict_codes


def test_err_009_unanswered_561_q2_derivation_and_chapter6_sentence_gate():
    rep = _make_valid_minimal_report()
    s561 = rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["zusammenfassungDerRisikoanalyse"]["content"]
    s561[1]["answer"] = None
    rep["bsiAuditReport"]["gesamtvotum"]["gesamteinschaetzung"] = (
        "Das ISMS ist wirksam eingerichtet. Auch das Audit"
    )
    res = validate_bsi_report(rep)
    codes = {i.code for i in res.blockers}
    assert "UNANSWERED_QUESTION" in codes
    assert "INCOMPLETE_GESAMTEINSCHAETZUNG" in codes

    # Once 5.6.2 is verified on-site with a divergence (`Ja` -> `Teilweise umgesetzt`) and carries an AG,
    # 5.6.1 Q2 derives `False` AND `validate_bsi_report` accepts the 5.6.2 AG as backing 5.6.1 Q2!
    rep["bsiAuditReport"]["gesamtvotum"]["gesamteinschaetzung"] = (
        "Das ISMS ist wirksam eingerichtet und erfüllt die Anforderungen."
    )
    rep["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"] = [{
        "Nummer": "AG-01",
        "Beschreibung der Abweichung": "Maßnahme nur teilweise umgesetzt.",
        "Quelle (Kapitel)": "5.6.2",
        "Behebungsfrist": "30 Tage nach Audit",
        "Status": "Offen",
    }]
    rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"] = [{
        "massnahme": "APP.5.2.A17 Verschlüsselung",
        "zielobjekt": "AE-002",
        "auditiertAm": "10.11.2026",
        "auditor": "Max Mustermann",
        "befragtWurde": "IT-Leitung",
        "bewertung": "Teilweise umgesetzt",
        "dokuAntragsteller": "Umsetzungsstatus: Ja\n\nAktiviert.",
        "pruefmethode": {"D": True, "I": False, "C": True, "S": False, "A": False, "B": False},
        "auditfeststellung": "Nur für externes Gateway aktiviert.",
        "abweichungen": "AG-01",
    }]
    derived = enrich_on_site_consistency(rep)
    assert derived["derived_561_q2"] == 1
    assert s561[1]["answer"] is False
    assert validate_bsi_report(rep).ok


def test_err_010_chapter_7_1_dedup_metadata_and_previous_diff():
    b_xlsx = types.SimpleNamespace(name="source/A.1_Strukturanalyse_v2.1_15.09.2026.xlsx", updated=datetime.datetime(2026, 11, 1))
    b_pdf_twin = types.SimpleNamespace(name="source/A.1_Strukturanalyse_v2.1_15.09.2026.xlsx.pdf", updated=datetime.datetime(2026, 11, 1))
    b_prev_rep = types.SimpleNamespace(name="source/Vorheriger_Auditbericht_2025.pdf", updated=datetime.datetime(2026, 11, 1))
    cat_map = {
        b_xlsx.name: "Strukturanalyse",
        b_pdf_twin.name: "Strukturanalyse",
        b_prev_rep.name: "Vorheriger-Auditbericht",
    }
    deduped = deduplicate_reference_blobs([b_xlsx, b_pdf_twin, b_prev_rep], cat_map)
    assert [b.name for b in deduped] == [b_xlsx.name]

    fake_gcs = types.SimpleNamespace(
        list_files=lambda: [b_xlsx, b_pdf_twin, b_prev_rep],
        read_json=lambda p: (
            {"document_map": [{"filename": k, "category": v} for k, v in cat_map.items()]}
            if "document_category_map" in p
            else {"previous_referenzdokumente": [{"nummer": "A.1", "dateiname": "A.1_Strukturanalyse.xlsx", "version_datum": "Version 1.0, 01.09.2025"}]}
        ),
        download_blob_as_bytes=lambda b: (_ for _ in ()).throw(RuntimeError("use filename fallback")),
    )
    r7 = Chapter7Runner(types.SimpleNamespace(audit_type=AUDIT_TYPE_RE), fake_gcs)
    rows = asyncio.run(r7.run())["referenzdokumente"]["table"]["rows"]
    assert len(rows) == 1
    assert rows[0]["Nummer"] == "A.1"
    assert rows[0]["Version, Datum"] == "Version 2.1, 15.09.2026"
    assert "Aktualisiert gegenüber Vorbericht" in rows[0]["Relevante Änderungen"]
    assert "Initial eingereicht" not in rows[0]["Relevante Änderungen"]


def test_err_011_docx_exporter_handles_mixed_checkboxes_cell_sdts_and_redline():
    rep = _make_valid_minimal_report()
    rep["bsiAuditReport"]["allgemeines"]["auditierteInstitution"]["kontaktinformationenAntragsteller"]["table"]["rows"] = [{
        "Institution": "Musterorganisation GmbH",
        "Straße / Hausnummer": "Musterweg 1",
        "PLZ / Ort": "12345 Musterstadt",
        "E-Mail": "isms@example.invalid",
    }]
    #Strict gate passes on complete report:
    docx_1 = render_report_docx_bytes(rep, allow_incomplete=False)
    docx_2 = render_report_docx_bytes(rep, allow_incomplete=False)
    assert docx_1 == docx_2

    with zipfile.ZipFile(io.BytesIO(docx_1)) as zf:
        xml_text = zf.read("word/document.xml").decode("utf-8")
        assert "Musterweg 1" in xml_text  # cell-level SDT inside TBL #1
        assert "Rezertifizierungsaudit" in xml_text
        assert "Version 2.4" in xml_text  # Chapter 1.8 prefilled
        assert "Ausfüllhilfe für den Auditbericht" not in xml_text

    # Strict gate refuses broken report without `--allow-incomplete`:
    broken = copy.deepcopy(rep)
    broken["bsiAuditReport"]["gesamtvotum"]["gesamteinschaetzung"] = "Unvollständiger Satz ohne Punkt"
    with pytest.raises(ReportValidationError):
        render_report_docx_bytes(broken, allow_incomplete=False)

    # Redline generator emits valid OpenXML `<w:ins>` / `<w:del>` + `trackRevisions`:
    updated = copy.deepcopy(rep)
    updated["bsiAuditReport"]["gesamtvotum"]["gesamteinschaetzung"] = (
        "Das Managementsystem für Informationssicherheit erfüllt sämtliche geprüften Anforderungen."
    )
    with tempfile.TemporaryDirectory() as td:
        out_new = pathlib.Path(td) / "v2.docx"
        out_red = pathlib.Path(td) / "v2_Redline.docx"
        export_report_to_docx(updated, out_new)
        stats = generate_redline_docx(docx_1, out_new, out_red)
        assert stats["insertions"] >= 1 and stats["deletions"] >= 1


def test_err_012_static_system_prompt_warm_pool_and_immutable_checker():
    # 1. Warm-then-fan-out pool runs item 0 before opening concurrent workers and preserves input order.
    order = []

    async def worker(n):
        order.append(("start", n))
        await asyncio.sleep(0.01 if n == 1 else 0)
        order.append(("end", n))
        return n * 10

    res = asyncio.run(AiClient.run_pool([0, 1, 2], worker))
    assert res == [0, 10, 20]
    assert order[:2] == [("start", 0), ("end", 0)]  # item 0 finished completely before 1 and 2 started!

    # 2. Token-safe proofreading rejects hallucinated identifier changes (`E2-RL04` -> `ES-RL04`).
    rep = _make_valid_minimal_report()
    anf = rep["bsiAuditReport"]["vorOrtAudit"]["verifikationDesITGrundschutzChecks"]["einzelergebnisse"]["bausteinPruefungen"][0]["anforderungen"][0]
    anf["auditfeststellung"] = "Richtlinie E2-RL04 wurde gezeugt und treieben gelebt."

    fake_ai = types.SimpleNamespace(
        generate_json_response=lambda **kw: asyncio.sleep(
            0,
            result={"items": [{"index": 0, "corrected": "Richtlinie ES-RL04 wurde gezeigt und aktiv gelebt."}]},
        )
    )
    pr_rejected = asyncio.run(proofread_onsite_notes(rep, fake_ai, apply=True))
    assert pr_rejected["rejected"] == 1
    assert pr_rejected["changed"] == 0
    assert "E2-RL04" in anf["auditfeststellung"]

    fake_ai_clean = types.SimpleNamespace(
        generate_json_response=lambda **kw: asyncio.sleep(
            0,
            result={"items": [{"index": 0, "corrected": "Richtlinie E2-RL04 wurde gezeigt und aktiv gelebt."}]},
        )
    )
    pr_accepted = asyncio.run(proofread_onsite_notes(rep, fake_ai_clean, apply=True))
    assert pr_accepted["changed"] == 1
    assert anf["auditfeststellung"] == "Richtlinie E2-RL04 wurde gezeigt und aktiv gelebt."


def test_rd_high_1_generate_report_with_atomic_findings_and_source_ref():
    """End-to-end: AuditController -> ReportGenerator.assemble_report() succeeds when atomic `findings[]` carry `source_ref` and `title`, and binds Chapter 1.4 findings without orphaning."""
    import json as _json
    from google.cloud.exceptions import NotFound
    from src.audit.report_generator import ReportGenerator
    from src.constants import ALL_FINDINGS_PATH, RESULTS_BASE, STAGE_RESULTS_PATH

    store = {}

    class _MemGcs:
        def blob_exists(self, p):
            return p in store

        def read_json(self, p):
            if p not in store:
                raise NotFound(p)
            return _json.loads(store[p])

        async def read_json_async(self, p):
            return self.read_json(p)

        def write_json(self, d, p):
            store[p] = _json.dumps(d, ensure_ascii=False)

        async def write_json_async(self, d, p):
            self.write_json(d, p)

    gcs = _MemGcs()
    ctrl = AuditController(
        config=types.SimpleNamespace(audit_type=AUDIT_TYPE_RE),
        gcs_client=gcs,
        ai_client=types.SimpleNamespace(checker_log=[], usage_summary=lambda: ""),
        rag_client=None,
    )
    ch1_out = {
        "informationsverbund": {
            "kurzbezeichnung": "IV Test",
            "kurzbeschreibung": "Geltungsbereich Musterstadt.",
            "findings": [{"category": "E", "title": "Abgrenzung", "description": "Nebensatz präzisieren.", "source_ref": "A.1.1, S. 2"}],
        },
        "audittyp": {"content": AUDIT_TYPE_RE},
    }
    ch3_out = {
        "definitionDesInformationsverbundes": {
            "answers": [True, True, True],
            "section_summary": "Alle Zielobjekte sind vollständig erfasst.",
            "findings": [
                {"category": "E", "title": "Spalte", "description": "Ansprechpartner ergänzen.", "source_ref": "A.1, Tab. 3"},
                {"category": "E", "description": "Versionsstand nachtragen.", "source_ref": "A.1, S. 1"},
            ],
        }
    }
    store[STAGE_RESULTS_PATH.format(stage_name="Chapter-1")] = _json.dumps(ch1_out)
    store[STAGE_RESULTS_PATH.format(stage_name="Chapter-3")] = _json.dumps(ch3_out)
    ctrl._save_stage_findings("Chapter-1", ctrl._collect_stage_findings("Chapter-1", ch1_out))
    ctrl._save_stage_findings("Chapter-3", ctrl._collect_stage_findings("Chapter-3", ch3_out))
    assert len(_json.loads(store[ALL_FINDINGS_PATH])) == 3

    gen = ReportGenerator(types.SimpleNamespace(audit_type=AUDIT_TYPE_RE), gcs)
    asyncio.run(gen.assemble_report())
    saved_reports = [k for k in store if k.startswith(f"{RESULTS_BASE}/report_")]
    assert len(saved_reports) == 1
    assembled = _json.loads(store[saved_reports[0]])
    # Chapter 1.4 finding `E-1` is bound to 1.4 content[1] and Chapter 3.3.1 findings `E-2, E-3` are bound to 3.3.1: zero orphans!
    issues = validate_bsi_report(assembled).blockers
    assert not any(i.code in ("ORPHAN_CURRENT_FINDING", "DANGLING_FINDING_REF") for i in issues)


def test_rd_high_2_scan_report_runs_before_chapter1_and_chapter7():
    from src.audit.staleness import STAGE_INPUTS
    from src.constants import STAGE_RESULTS_PATH

    scan_path = STAGE_RESULTS_PATH.format(stage_name="Scan-Report")
    assert scan_path in STAGE_INPUTS["Chapter-1"]
    assert scan_path in STAGE_INPUTS["Chapter-5"]
    assert scan_path in STAGE_INPUTS["Chapter-7"]

    events = []
    ctrl = AuditController.__new__(AuditController)

    async def fake_single(stage_name, force_overwrite=False):
        events.append(("start", stage_name))
        await asyncio.sleep(0.005 if stage_name == "Scan-Report" else 0)
        events.append(("end", stage_name))
        return {}

    ctrl.run_single_stage = fake_single
    asyncio.run(ctrl.run_all_stages(force_overwrite=True))
    scan_end = events.index(("end", "Scan-Report"))
    assert events.index(("start", "Chapter-1")) > scan_end
    assert events.index(("start", "Chapter-7")) > scan_end
    assert events.index(("start", "Chapter-5")) > events.index(("end", "Chapter-4"))


def test_rd_high_3_4_and_med_1_openxml_schema_order_unique_ids_and_redline_deletes():
    import re as _re
    import xml.etree.ElementTree as ET

    rep1 = _make_valid_minimal_report()
    rep1["bsiAuditReport"]["allgemeines"]["auditteam"]["auditor"]["table"]["rows"] = [
        {"Name": "Auditor Eins", "Institution": "Prüfstelle A"},
        {"Name": "Auditor Zwei", "Institution": "Prüfstelle B"},
    ]
    rep1["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["empfehlungen"]["table"]["rows"] = [
        {"Nummer": "E-01", "Beschreibung der Empfehlung": "Zeile A\nZeile B", "Quelle (Kapitel)": "3.3.1", "Behebungsfrist": "N/A", "Status": "Offen"}
    ]
    rep1["bsiAuditReport"]["dokumentenpruefung"]["strukturanalyseA1"]["definitionDesInformationsverbundes"]["content"][3]["findingReferences"] = ["E-01"]
    rep1["bsiAuditReport"]["dokumentenpruefung"]["strukturanalyseA1"]["definitionDesInformationsverbundes"]["content"][3]["findingText"] = "Hinweis. Empfehlungen: siehe Kapitel 7.2 (E-01)."

    b1 = render_report_docx_bytes(rep1, allow_incomplete=False)
    with zipfile.ZipFile(io.BytesIO(b1)) as z:
        for entry in ("word/document.xml", "word/settings.xml", "word/header2.xml", "word/header3.xml"):
            xml = z.read(entry).decode("utf-8")
            bound = set(_re.findall(r"\bxmlns:([A-Za-z0-9_.-]+)=", xml))
            for m in _re.finditer(r':Ignorable="([^"]*)"', xml):
                assert all(pfx in bound for pfx in m.group(1).split())

        doc_el = ET.fromstring(z.read("word/document.xml"))
        visible_text = "".join(
            t.text or "" for t in doc_el.iter("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t")
        )
        assert visible_text.count("Klicken Sie hier") == 0
        assert visible_text.count("Wählen Sie ein Element aus.") == 0
        assert visible_text.count("Einzelergebnis Baustein 5") == 0
        assert visible_text.count("Auditor Eins") == 1 and visible_text.count("Auditor Zwei") == 1
        assert visible_text.count("2026-11-15") == 1
        sdt_ids = [
            el.attrib.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val")
            for el in doc_el.findall(".//{http://schemas.openxmlformats.org/wordprocessingml/2006/main}sdtPr/{http://schemas.openxmlformats.org/wordprocessingml/2006/main}id")
        ]
        assert len(sdt_ids) == len(set(sdt_ids))
        set_el = ET.fromstring(z.read("word/settings.xml"))
        locals_order = [c.tag.split("}")[-1] for c in set_el]
        assert locals_order.index("updateFields") < locals_order.index("compat")

    rep2 = _make_valid_minimal_report()
    b2 = render_report_docx_bytes(rep2, allow_incomplete=False)
    with tempfile.TemporaryDirectory() as td:
        red = pathlib.Path(td) / "redline.docx"
        stats = generate_redline_docx(b1, b2, red)
        assert stats["deletions"] >= 1
        with zipfile.ZipFile(red) as zr:
            rset = ET.fromstring(zr.read("word/settings.xml"))
            rlocals = [c.tag.split("}")[-1] for c in rset]
            assert rlocals.index("trackRevisions") < rlocals.index("compat")
            rxml = zr.read("word/document.xml").decode("utf-8")
            assert "Zeile A" in rxml and "Zeile B" in rxml and "br" in rxml


def test_rd_high_5_6_and_med_2_3_cross_zo_guard_53_previous_and_checker_blocker():
    rep = _make_valid_minimal_report()
    # 1. Cross-Zielobjekt guard: SRV-01 in 5.5.2 must NEVER mirror onto SRV-99 in 5.6.2!
    bp = rep["bsiAuditReport"]["vorOrtAudit"]["verifikationDesITGrundschutzChecks"]["einzelergebnisse"]["bausteinPruefungen"][0]
    bp["bezogenAufZielobjekt"] = "Fileserver"
    bp["zielobjektKuerzel"] = "SRV-01"
    bp["anforderungen"][0]["nummer"] = "SYS.1.1.A10"
    bp["anforderungen"][0]["auditfeststellung"] = "Auf SRV-01 geprüft."

    rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"] = [{
        "massnahme": "SYS.1.1.A10 Protokollierung",
        "zielobjekt": "SRV-99 Datenbankserver",
        "bewertung": "Umgesetzt",
        "dokuAntragsteller": "Zielobjekt SRV-01 — Umsetzungsstatus: Ja\n\nOK\n\nZielobjekt SRV-99 — Umsetzungsstatus: Nein\n\nOffen",
        "pruefmethode": {"D": True, "I": False, "C": False, "S": False, "A": False, "B": False},
        "auditfeststellung": "",
        "abweichungen": "",
    }]
    counts = enrich_on_site_consistency(rep)
    assert counts["mirrored_552_to_562"] == 0
    mp = rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"][0]
    assert mp["auditfeststellung"] == ""

    # 2. Multi-status dokuAntragsteller (`Ja` + `Nein` -> expected `Teilweise umgesetzt`) + 5.6.2 MISSING_AUDITOR
    mp["auditfeststellung"] = "Vor Ort geprüft."
    mp["bewertung"] = "Teilweise umgesetzt"
    mp["auditor"] = ""
    codes = {i.code for i in validate_bsi_report(rep).blockers}
    assert "MISSING_AUDITOR" in codes
    mp["auditor"] = "Max Mustermann"
    assert enrich_on_site_consistency(rep)["derived_561_q2"] == 0  # already answered in minimal report
    rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["zusammenfassungDerRisikoanalyse"]["content"][1]["answer"] = None
    enrich_on_site_consistency(rep)
    assert rep["bsiAuditReport"]["vorOrtAudit"]["risikoanalyseA5"]["zusammenfassungDerRisikoanalyse"]["content"][1]["answer"] is True

    # 3. Chapter 5.3 with open previous `E` (`Q3 = False`) and open previous `AG` (`Q2 = False`) passes validation!
    rep["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"] = [{
        "Nummer": "AG-85",
        "Beschreibung der Abweichung": "Altlast.",
        "Quelle (Kapitel)": "Previous Audit (3.3)",
        "Behebungsfrist": "30 Tage",
        "Status": "Offen",
    }]
    s53 = rep["bsiAuditReport"]["vorOrtAudit"]["behebungAbweichungen"]["content"]
    s53[0]["answer"] = True
    s53[1]["answer"] = False
    s53[2]["answer"] = False
    s53[3]["findingText"] = "Noch offene Abweichungen des vorherigen Audits: AG-85 (Offen). Abweichungen: siehe Kapitel 7.2 (AG-85)."
    assert validate_bsi_report(rep).ok

    # 4. Duplicate Chapter 7.2 ID and failed Checker `needs_human_review` block submission!
    rep["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]["geringfuegigeAbweichungen"]["table"]["rows"].append({
        "Nummer": "AG-85",
        "Beschreibung der Abweichung": "Kollision.",
        "Quelle (Kapitel)": "Previous Audit (3.4)",
        "Behebungsfrist": "30 Tage",
        "Status": "Offen",
    })
    rep["bsiAuditReport"]["checkerWarnings"] = [{
        "stage": "Chapter-3",
        "task": "Chapter-3: leitlinie",
        "verdict": "fail",
        "probleme": ["Unbelegte Behauptung"],
        "needs_human_review": True,
    }]
    final_codes = {i.code for i in validate_bsi_report(rep).blockers}
    assert "DUPLICATE_CHAPTER7_ID" in final_codes
    assert "CHECKER_HUMAN_REVIEW_REQUIRED" in final_codes

    # 5. HTML editor uses safe DOM creation without innerHTML JSON interpolation.
    editor_html = (pathlib.Path(__file__).resolve().parents[2] / "report_editor.html").read_text(encoding="utf-8")
    assert "chapterDiv.innerHTML +=" not in editor_html
    assert "sectionDiv.innerHTML +=" not in editor_html
    assert "finding-${rawId}" in editor_html

