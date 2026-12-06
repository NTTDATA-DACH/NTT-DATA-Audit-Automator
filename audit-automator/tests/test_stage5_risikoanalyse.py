"""Tests for chapter 5.6 (Risikoanalyse A.5) of the on-site checklist.

The additional measures are the measures the Risikoanalyse defines: the model reads them out
of the document (one cached call), code looks every one of them up in the extracted A.4, by
requirement ID or by wording, and answers 5.6.1 from the result; 5.6.2 shows the customer's
Umsetzungsstatus next to every planned measure. Offline: the runner is built with __new__,
model, document finder and bucket are fakes, the catalog is the real one (so 'RA.1.A1' is
unknown, 'ISMS.1.A1' is a B and 'SYS.1.1.A30' an H requirement).
"""
import asyncio
import json

import pytest

pytest.importorskip("google.cloud.storage")

from google.cloud.exceptions import NotFound

from src.audit.stages.control_catalog import ControlCatalog
from src.audit.stages.gs_extraction.zielobjekt_index import ZielobjektIndex
from src.audit.stages.stage_5_vor_ort_audit import Chapter5Runner
from src.constants import PROMPT_CONFIG_PATH


class _FakeRagClient:
    def __init__(self, uris_by_category=None):
        self._uris = uris_by_category or {}

    def get_gcs_uris_for_categories(self, categories):
        return [u for c in (categories or []) for u in self._uris.get(c, [])]


class _FakeAiClient:
    """Answers the measure extraction with `massnahmen` and every targeted question with yes."""
    model = "fake-model"

    def __init__(self, massnahmen=None, answer=True):
        self.requests = []
        self._massnahmen = massnahmen or []
        self._answer = answer

    async def generate_checked_json_response(self, prompt, json_schema, gcs_uris=None, request_context_log="", thinking_level=None):
        self.requests.append({"prompt": prompt, "uris": gcs_uris, "log": request_context_log})
        if "Massnahmen" in request_context_log:
            return {"massnahmen": self._massnahmen}
        return {"answers": [self._answer], "finding": {"category": "OK", "description": "ok"}}


class _FakeGcs:
    """An in-memory bucket: the extraction cache lives here."""

    def __init__(self):
        self.files = {}

    def read_json(self, path):
        if path not in self.files:
            raise NotFound(path)
        return self.files[path]

    def write_json(self, data, path):
        self.files[path] = data


@pytest.fixture(scope="module")
def catalog():
    return ControlCatalog()


def _runner(catalog, rag_client=None, ai_client=None):
    runner = Chapter5Runner.__new__(Chapter5Runner)
    runner.control_catalog = catalog
    runner.rag_client = rag_client
    runner.ai_client = ai_client
    runner.gcs_client = _FakeGcs()
    with open(PROMPT_CONFIG_PATH, encoding="utf-8") as f:
        runner.prompt_config = json.load(f)
    return runner


def _entry(control_id, kuerzel, status, titel="Zusätzliche Härtung", erlaeuterung="x"):
    return (control_id, kuerzel), {
        "id": control_id, "zielobjekt_kuerzel": kuerzel, "titel": titel,
        "umsetzungsstatus": status, "umsetzungserlaeuterung": erlaeuterung,
    }


def _measure(bezeichnung, zielobjekt="SVR-01", anforderung_id="", fundstelle="Kap. 6, Tabelle 3", status=""):
    return {"bezeichnung": bezeichnung, "zielobjekt": zielobjekt, "anforderung_id": anforderung_id,
            "fundstelle": fundstelle, "umsetzungsstatus_laut_dokument": status}


def _chapter_4(*measures):
    rows = [{"Maßnahme": m, "Risikoanalyse": "RA 2026", "Zielobjekt": z, "Begründung zur Auswahl": "…"} for m, z in measures]
    return {"auswahlMassnahmenAusRisikoanalyse": {"rows": rows}}


RA_DOCS = {"Risikoanalyse": ["gs://b/a5.pdf"], "Realisierungsplan": ["gs://b/a6.pdf"]}


def _run(runner, chapter_4, extracted):
    async def go():
        massnahmen = await runner._risikoanalyse_massnahmen()
        rows = runner._generate_risikoanalyse_checklist(chapter_4, extracted, massnahmen or [])
        block = await runner._generate_risikoanalyse_zusammenfassung(chapter_4, extracted, massnahmen)
        return block["zusammenfassungDerRisikoanalyse"], rows["risikoanalyseA5"]["einzelergebnisseDerRisikoanalyse"]["massnahmenPruefungen"]
    return asyncio.run(go())


def _findings(block):
    return block.get("findings") or [block["finding"]]


# ---------------------------------------------------------------- extraction
def test_measures_are_read_once_and_validated(catalog):
    ai = _FakeAiClient([
        _measure("Datenbankverschlüsselung", anforderung_id="SYS.1.1.A30 (H)"),
        _measure("DDoS-Abwehr", "WEB-01", anforderung_id="nicht im Kompendium"),
        {"bezeichnung": "   ", "zielobjekt": "x", "anforderung_id": "", "fundstelle": "", "umsetzungsstatus_laut_dokument": ""},
    ])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)

    first = asyncio.run(runner._risikoanalyse_massnahmen())
    second = asyncio.run(runner._risikoanalyse_massnahmen())

    assert [m["anforderung_id"] for m in first] == ["SYS.1.1.A30", ""]
    assert [m["level"] for m in first] == ["H", None]
    assert second == first
    assert len([r for r in ai.requests if "Massnahmen" in r["log"]]) == 1, "the second run must come from the cache"
    assert ai.requests[0]["uris"] == ["gs://b/a5.pdf"]
    assert len(runner.gcs_client.files) == 1


def test_without_a_risikoanalyse_nothing_is_read(catalog):
    ai = _FakeAiClient([_measure("x")])
    runner = _runner(catalog, _FakeRagClient({"Realisierungsplan": ["gs://b/a6.pdf"]}), ai)
    assert asyncio.run(runner._risikoanalyse_massnahmen()) is None
    assert ai.requests == []


# ---------------------------------------------------------------- 5.6.1
def test_all_measures_implemented_answers_q1_q3_q4_yes_without_a_targeted_call(catalog):
    ai = _FakeAiClient([
        _measure("Datenbankverschlüsselung", anforderung_id="SYS.1.1.A30"),   # an H requirement of the Kompendium
        _measure("Zusätzliche Härtung"),                                        # the institution's own, found by wording
    ])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    extracted = dict([
        _entry("SYS.1.1.A30", "SVR-01", "Ja", titel="Einsatz von Verschlüsselung"),
        _entry("RA.1.A1", "SVR-01", "Ja"),
        _entry("ISMS.1.A1", "SVR-01", "Nein", titel="Übernahme der Gesamtverantwortung"),  # not a measure of the Risikoanalyse
    ])

    block, _ = _run(runner, _chapter_4(), extracted)

    assert block["answers"] == [True, None, True, True]
    assert _findings(block)[0]["category"] == "OK"
    assert [r["log"] for r in ai.requests] == ["5.6-Risikoanalyse-Massnahmen"]


def test_open_and_missing_measures_are_findings_and_the_open_ones_go_to_the_a6_check(catalog):
    ai = _FakeAiClient([
        _measure("Datenbankverschlüsselung", anforderung_id="SYS.1.1.A30"),
        _measure("Zusätzliche Härtung"),
        _measure("DDoS-Abwehr", "WEB-01", fundstelle="Kap. 6.2"),
        _measure("Sandbox", "MAIL-01", anforderung_id="RA.1.A4"),
    ])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    extracted = dict([
        _entry("SYS.1.1.A30", "SVR-01", "teilweise", titel="Einsatz von Verschlüsselung"),
        _entry("RA.1.A1", "SVR-01", "Nein"),
        _entry("RA.1.A4", "MAIL-01", "entbehrlich", titel="Sandbox"),
    ])

    block, _ = _run(runner, _chapter_4(), extracted)

    assert block["answers"][0] is True
    assert block["answers"][2] is False
    assert block["answers"][3] is True          # the model confirmed the A.6 entries
    texts = [f["description"] for f in _findings(block)]
    missing = next(t for t in texts if "nicht auffindbar" in t)
    assert "DDoS-Abwehr (WEB-01)" in missing and "1 zusätzliche" in missing
    open_ = next(t for t in texts if "nicht als umgesetzt gekennzeichnet" in t)
    assert "Datenbankverschlüsselung (SVR-01: teilweise)" in open_
    assert "Zusätzliche Härtung (SVR-01: Nein)" in open_
    assert "Sandbox" not in open_
    # 'entbehrlich' contradicts the Risikoanalyse and is its own Feststellung.
    dispensable = next(t for t in texts if "als 'entbehrlich' gekennzeichnet" in t)
    assert "Sandbox (MAIL-01: entbehrlich)" in dispensable
    assert all(f["category"] == "AG" for f in _findings(block))
    # Only Nein/teilweise go to the Realisierungsplan; entbehrlich is not open.
    q4 = [r for r in ai.requests if r["log"] == "5.6.1-Q4"]
    assert len(q4) == 1 and q4[0]["uris"] == ["gs://b/a6.pdf"]
    assert "SYS.1.1.A30" in q4[0]["prompt"] and "RA.1.A1" in q4[0]["prompt"] and "RA.1.A4" not in q4[0]["prompt"]
    assert "Realisierungsplan (A.6)" in q4[0]["prompt"]


def test_a_risikoanalyse_without_an_h_requirement_is_a_finding(catalog):
    ai = _FakeAiClient([_measure("Zusätzliche Härtung"), _measure("Sandbox", anforderung_id="ISMS.1.A1")])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    extracted = dict([_entry("RA.1.A1", "SVR-01", "Ja"), _entry("ISMS.1.A1", "SVR-01", "Ja", titel="Sandbox")])

    block, _ = _run(runner, _chapter_4(), extracted)

    assert block["answers"][2] is True
    h = [f for f in _findings(block) if "erhöhtem Schutzbedarf (H)" in f["description"]]
    assert len(h) == 1 and h[0]["category"] == "AG"
    assert "2 zusätzliche Maßnahmen" in h[0]["description"]


def test_open_measures_without_a_realisierungsplan_are_a_finding_not_a_model_call(catalog):
    ai = _FakeAiClient([_measure("Zusätzliche Härtung", anforderung_id="RA.1.A1")])
    runner = _runner(catalog, _FakeRagClient({"Risikoanalyse": ["gs://b/a5.pdf"]}), ai)

    block, _ = _run(runner, _chapter_4(), dict([_entry("RA.1.A1", "SVR-01", "Nein")]))

    assert block["answers"][3] is False
    assert any("Realisierungsplan (A.6) wurde nicht gefunden" in f["description"] for f in _findings(block))
    assert [r["log"] for r in ai.requests] == ["5.6-Risikoanalyse-Massnahmen"]


def test_without_a_risikoanalyse_the_a4_requirements_outside_the_kompendium_stand_in(catalog):
    """No document: the consolidated measures in the A.4 are all there is. Nothing is
    'missing' then, and the H check cannot be made."""
    runner = _runner(catalog)
    extracted = dict([_entry("RA.1.A1", "SVR-01", "Nein"), _entry("RA.1.A2", "SVR-01", "Ja"), _entry("ISMS.1.A1", "SVR-01", "Nein")])

    block, _ = _run(runner, _chapter_4(), extracted)

    assert block["answers"] == [True, None, False, False]
    texts = [f["description"] for f in _findings(block)]
    assert any("Zusätzliche Härtung (SVR-01: Nein)" in t for t in texts)
    assert not any("nicht auffindbar" in t or "erhöhtem Schutzbedarf (H)" in t for t in texts)


def test_planned_measures_with_no_evidence_anywhere_are_a_finding(catalog):
    runner = _runner(catalog)
    block, _ = _run(runner, _chapter_4(("DDoS-Abwehr", "WEB-01")), {})
    assert block["answers"][0] is True and block["answers"][2] is False
    assert any("weder die Risikoanalyse noch der IT-Grundschutz-Check" in f["description"] for f in _findings(block))


def test_no_evidence_leaves_the_schutzbedarf_question_open(catalog):
    runner = _runner(catalog)
    block, _ = _run(runner, _chapter_4(), dict([_entry("ISMS.1.A1", "SVR-01", "Ja")]))
    assert block["answers"] == [None, None, None, True]
    assert _findings(block)[0]["category"] == "OK"


# ---------------------------------------------------------------- 5.6.2
def test_planned_measure_rows_carry_the_a4_status(catalog):
    ai = _FakeAiClient([
        _measure("Verschlüsselung der Datenbank", "SVR-01", anforderung_id="SYS.1.1.A30", fundstelle="Kap. 6.1"),
        _measure("DDoS-Abwehr", "WEB-01", fundstelle="Kap. 6.2"),
    ])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    extracted = dict([
        _entry("SYS.1.1.A30", "SVR-01", "teilweise", titel="Einsatz von Verschlüsselung", erlaeuterung="Nur Backups verschlüsselt."),
        _entry("RA.1.A3", "APP-02", "Nein", titel="Härtung der Applikation"),
    ])
    plan = _chapter_4(
        ("Verschlüsselung der Datenbank", "SVR-01"),   # via the Risikoanalyse measure → its requirement ID
        ("Härtung der Applikation", "APP-02"),          # via the A.4 title
        ("DDoS-Abwehr", "WEB-01"),                      # in the Risikoanalyse, not in the A.4
        ("Unbekannte Maßnahme", "X"),
    )

    _, rows = _run(runner, plan, extracted)

    assert [r["bewertung"] for r in rows] == ["Teilweise umgesetzt", "Nicht umgesetzt", "", ""]
    assert "nicht als umgesetzt gekennzeichnet" in rows[0]["auditfeststellung"]
    assert "Verschlüsselung der Datenbank" in rows[0]["auditfeststellung"]
    assert "nicht als umgesetzt gekennzeichnet" in rows[1]["auditfeststellung"]
    assert "nicht auffindbar" in rows[2]["auditfeststellung"]
    assert rows[3]["auditfeststellung"] == ""
    assert rows[0]["dokuAntragsteller"] == "Umsetzungsstatus: teilweise\n\nNur Backups verschlüsselt."
    assert rows[0]["massnahme"] == "Verschlüsselung der Datenbank"   # the plan's wording is kept
    assert rows[2]["dokuAntragsteller"].startswith("In der Risikoanalyse als Maßnahme enthalten (Kap. 6.2).")
    assert "Keine Angabe" in rows[3]["dokuAntragsteller"]
    assert all(r["abweichungen"] == "" for r in rows)


def test_a4_documentation_matches_552_and_is_limited_to_300_characters_with_ellipsis(catalog):
    runner = _runner(catalog)
    extracted = dict([
        _entry("RA.1.A3", "APP-02", "Nein", titel="Härtung", erlaeuterung="x" * 500),
    ])
    _, rows = _run(runner, _chapter_4(("Härtung der Applikation", "APP-02")), extracted)
    documentation = rows[0]["dokuAntragsteller"]
    assert len(documentation) == 300
    assert documentation.startswith("Umsetzungsstatus: Nein\n\n")
    assert documentation.endswith("…")

    # Multi-object entries share the 300-char cell budget while keeping every Zielobjekt label.
    multi = dict([
        _entry("RA.1.A3", "SVR-01", "Ja", titel="Härtung", erlaeuterung="a" * 300),
        _entry("RA.1.A3", "SVR-02", "teilweise", titel="Härtung", erlaeuterung="b" * 300),
    ])
    _, multi_rows = _run(runner, _chapter_4(("Härtung", "Gesamt")), multi)
    assert len(multi_rows[0]["dokuAntragsteller"]) <= 300
    assert "SVR-01" in multi_rows[0]["dokuAntragsteller"] and "SVR-02" in multi_rows[0]["dokuAntragsteller"]


def test_missing_measure_with_quoted_id_and_empty_fundstelle_still_sets_auditfeststellung(catalog):
    """Issue #37: _planned_measure must not skip Risikoanalyse lookup when a requirement ID is quoted."""
    ai = _FakeAiClient([_measure("Sandbox", "MAIL-01", anforderung_id="RA.1.A99", fundstelle="")])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    _, rows = _run(runner, _chapter_4(("RA.1.A99 Sandbox", "MAIL-01")), {})
    assert "nicht auffindbar" in rows[0]["auditfeststellung"]
    assert "RA.1.A99 Sandbox" in rows[0]["auditfeststellung"]


def test_risikoanalyse_votum_distinguishes_deviations_recommendations_and_pending_checks():
    assert "Abweichungen festgestellt" in Chapter5Runner._risikoanalyse_votum({
        "answers": [True, None, False, True],
        "findings": [{"category": "AG", "description": "Offen."}],
    })
    rec_only = Chapter5Runner._risikoanalyse_votum({
        "answers": [True, None, True, True],
        "findings": [{"category": "E", "description": "Empfehlung."}],
    })
    assert "keine Abweichungen, jedoch Empfehlungen" in rec_only
    assert "steht noch aus" in rec_only

    unassessed = Chapter5Runner._risikoanalyse_votum({
        "answers": [None, None, None, True],
        "finding": {"category": "OK", "description": "Keine."},
    })
    assert "keine Abweichungen festgestellt" not in unassessed
    assert "reichen die Nachweise" in unassessed

    assert Chapter5Runner._risikoanalyse_votum({
        "answers": [True, True, True, True],
        "finding": {"category": "OK", "description": "Keine."},
    }) == "Bei der Prüfung der Risikoanalyse wurden keine Abweichungen festgestellt."


def test_a_quoted_requirement_id_wins_and_the_zielobjekt_breaks_ties(catalog):
    runner = _runner(catalog)
    runner._zielobjekt_index = ZielobjektIndex([
        {"kuerzel": "SVR-01", "name": "Datenbankserver"}, {"kuerzel": "SVR-02", "name": "Testserver"},
    ])
    extracted = dict([
        _entry("RA.1.A2", "SVR-01", "Ja", titel="Verschlüsselung"),
        _entry("RA.1.A2", "SVR-02", "Nein", titel="Verschlüsselung"),
    ])
    plan = _chapter_4(("RA.1.A2 Verschlüsselung", "Datenbankserver"), ("Verschlüsselung", "SVR-02"), ("Verschlüsselung", "Mail-Gateway"))

    _, rows = _run(runner, plan, extracted)

    # Row 1: ID quoted, Zielobjekt named by its name; row 2: title match narrowed by Kürzel;
    # row 3: the Zielobjekt resolves neither, so the one requirement is shown on both objects.
    assert [r["bewertung"] for r in rows] == ["Umgesetzt", "Nicht umgesetzt", "Teilweise umgesetzt"]
    assert rows[2]["dokuAntragsteller"] == (
        "Zielobjekt SVR-01 — Umsetzungsstatus: Ja\n\nx\n\n"
        "Zielobjekt SVR-02 — Umsetzungsstatus: Nein\n\nx"
    )


# ---------------------------------------------------------------- Verbund-level Risikoanalyse
def test_a_measure_for_the_whole_verbund_is_checked_on_every_zielobjekt_that_carries_it(catalog):
    """The real Risikoanalyse names the Informationsverbund for every measure. SYS.1.1.A30 then
    applies to each server with that Baustein; the A.4 holds one status per server."""
    ai = _FakeAiClient([_measure("SYS.1.1.A30 Einsatz von Verschlüsselung", zielobjekt="Hauptsitz", anforderung_id="SYS.1.1.A30")])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    extracted = dict([
        _entry("SYS.1.1.A30", "SVR-01", "Ja", titel="Einsatz von Verschlüsselung"),
        _entry("SYS.1.1.A30", "SVR-02", "teilweise", titel="Einsatz von Verschlüsselung", erlaeuterung="Nur Backups."),
        _entry("SYS.1.1.A30", "SVR-03", "Ja", titel="Einsatz von Verschlüsselung"),
    ])

    block, rows = _run(runner, _chapter_4(("SYS.1.1.A30 Einsatz von Verschlüsselung", "Hauptsitz")), extracted)

    assert block["answers"][2] is False
    texts = [f["description"] for f in _findings(block)]
    assert not any("nicht auffindbar" in t for t in texts)
    open_ = next(t for t in texts if "nicht als umgesetzt gekennzeichnet" in t)
    assert "1 zusätzliche" in open_ and "(SVR-02: teilweise)" in open_ and "SVR-01" not in open_
    # Only the open server goes to the A.6 check, with its Zielobjekt.
    q4 = [r for r in ai.requests if r["log"] == "5.6.1-Q4"]
    assert len(q4) == 1 and "SVR-02" in q4[0]["prompt"] and "SVR-01" not in q4[0]["prompt"]
    # 5.6.2 names every Zielobjekt with its status (same status and explanation: one block)
    # and the aggregated verdict.
    assert rows[0]["bewertung"] == "Teilweise umgesetzt"
    assert rows[0]["dokuAntragsteller"] == (
        "Zielobjekte SVR-01, SVR-03 — Umsetzungsstatus: Ja\n\nx\n\n"
        "Zielobjekt SVR-02 — Umsetzungsstatus: teilweise\n\nNur Backups."
    )


def test_a_measure_implemented_on_every_zielobjekt_is_fine(catalog):
    ai = _FakeAiClient([_measure("SYS.1.1.A30 Einsatz von Verschlüsselung", zielobjekt="Hauptsitz", anforderung_id="SYS.1.1.A30")])
    runner = _runner(catalog, _FakeRagClient(RA_DOCS), ai)
    extracted = dict([_entry("SYS.1.1.A30", "SVR-01", "Ja"), _entry("SYS.1.1.A30", "SVR-02", "Ja")])

    block, rows = _run(runner, _chapter_4(("SYS.1.1.A30 Einsatz von Verschlüsselung", "Hauptsitz")), extracted)

    assert block["answers"] == [True, None, True, True]
    assert _findings(block)[0]["category"] == "OK"
    assert rows[0]["bewertung"] == "Umgesetzt"


def test_wording_matches_on_different_requirements_stay_unmatched(catalog):
    runner = _runner(catalog)
    extracted = dict([
        _entry("RA.1.A1", "SVR-01", "Ja", titel="Verschlüsselung"),
        _entry("RA.2.A1", "SVR-02", "Nein", titel="Verschlüsselung"),
    ])
    _, rows = _run(runner, _chapter_4(("Verschlüsselung", "Mail-Gateway")), extracted)
    assert rows[0]["bewertung"] == ""


def test_a_measure_on_many_zielobjekte_keeps_every_zielobjekt_and_status_in_the_cell(catalog):
    """Review finding: with five or more Zielobjekte the cell was cut inside the first headers,
    so the statuses and most Zielobjekte were missing."""
    runner = _runner(catalog)
    extracted = dict(
        _entry("RA.1.A3", f"SVR-{n:02d}", "teilweise" if n == 8 else "Ja", titel="Härtung",
               erlaeuterung=f"Härtung nach Richtlinie, Nachweis {n}: " + "y" * 200)
        for n in range(1, 11)
    )
    _, rows = _run(runner, _chapter_4(("Härtung", "Gesamt")), extracted)
    cell = rows[0]["dokuAntragsteller"]
    for n in range(1, 11):
        status = "teilweise" if n == 8 else "Ja"
        assert f"Zielobjekt SVR-{n:02d} — Umsetzungsstatus: {status}" in cell
    assert "…" not in cell.split("Umsetzungsstatus")[0]
