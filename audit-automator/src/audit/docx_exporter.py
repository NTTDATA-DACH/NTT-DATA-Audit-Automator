# src/audit/docx_exporter.py
"""Deterministic OpenXML exporter and revision-redline generator for BSI audit reports (V 3.0).

Reads a validated `bsiAuditReport` JSON dictionary and populates the official sanitized blank
BSI Musterauditbericht V 3.0 template (`assets/templates/Muster_Auditbericht_Kompendium_V3.0.docx`)
directly at the OpenXML layer using only Python's standard library (`zipfile`, `xml.etree`).

Data flow:
  1. `export_report_to_docx` runs `validate_bsi_report(report, strict=not allow_incomplete)` first,
     refusing broken submissions unless `--allow-incomplete` is explicitly requested for drafts.
  2. Every `<w:sdt>` text/dropdown field, `<w14:checkbox>` control (both `w14:checked/@w14:val` and
     the visible `☒`/`☐` glyph), and plain-glyph `☐Ja☐Nein` row (Tables 50/51) is populated
     deterministically; dynamic tables (1.1, 1.3, 3.3.8, 3.4.7, 4.1.1–4.1.5, 5.4, 5.5.2, 5.6.2,
     7.1, 7.2) clone or trim template rows/tables to match the JSON data, and the template's
     trailing `Anhang zum Auditbericht` instruction manual is stripped while keeping `<w:sectPr>`.
  3. `generate_redline_docx` diffs two `.docx` files paragraph-by-paragraph and cell-by-cell at
     word granularity, emitting Word-native `<w:ins>` / `<w:del>` (`<w:delText>`) markup and
     enabling `<w:trackRevisions/>` in `word/settings.xml`.

Invariants & Idempotency:
  - Input JSON and template file are never mutated; outputs are written atomically via same-folder
    temp files + `os.replace`, and ZIP entry timestamps are pinned so two runs on the same JSON
    yield byte-identical `.docx` archives.
"""
import copy
import difflib
import io
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Union
import xml.etree.ElementTree as ET
import zipfile

from src.assets_loader import resolve_asset_path
from src.audit.report_references import FINDINGS_TABLES
from src.audit.report_validator import validate_bsi_report
from src.constants import INFORMATIONSVERBUND_KUERZEL

DEFAULT_BSI_TEMPLATE_ASSET = "assets/templates/Muster_Auditbericht_Kompendium_V3.0.docx"
FIXED_ZIP_TIMESTAMP = (2026, 1, 1, 0, 0, 0)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W14_NS = "http://schemas.microsoft.com/office/word/2010/wordml"
NS = {"w": W_NS, "w14": W14_NS}

CHECKED_GLYPH = "☒"
UNCHECKED_GLYPH = "☐"
PLACEHOLDER_TEXTS = frozenset({
    "Klicken Sie hier, um Text einzugeben.",
    "Wählen Sie ein Element aus.",
})

AUDIT_TYPE_TO_BSI_DROPDOWN = {
    "Erstzertifizierungsaudit": "Erstzertifizierungsaudit",
    "Erst-Zertifizierung": "Erstzertifizierungsaudit",
    "Zertifizierungsaudit": "Erstzertifizierungsaudit",
    "Rezertifizierungsaudit": "Rezertifizierungsaudit",
    "Re-Zertifizierung": "Rezertifizierungsaudit",
    "1. Überwachungsaudit": "1. Überwachungsaudit",
    "2. Überwachungsaudit": "2. Überwachungsaudit",
}

BEWERTUNG_TO_BSI_DROPDOWN = {
    "Umgesetzt": "umgesetzt",
    "umgesetzt": "umgesetzt",
    "Teilweise umgesetzt": "teilweise",
    "teilweise": "teilweise",
    "Nicht umgesetzt": "nicht umgesetzt",
    "nicht umgesetzt": "nicht umgesetzt",
    "Entbehrlich": "entbehrlich",
    "entbehrlich": "entbehrlich",
}

_BSI_DOC_ID_RE = re.compile(r"\b(A\.\d+(?:\.\d+)?)\b", re.IGNORECASE)
_WORD_SPLIT_RE = re.compile(r"\S+|\s+")


def _qn(ns: str, local: str) -> str:
    return f"{{{ns}}}{local}"


# ---------------------------------------------------------------------- public entry points

def export_report_to_docx(
    report: Dict[str, Any],
    output_path: Union[str, Path],
    *,
    template_path: Optional[Union[str, Path]] = None,
    allow_incomplete: bool = False,
    strip_ausfuellhilfe: bool = True,
) -> Path:
    """Populate the BSI V 3.0 `.docx` template from `report` and write atomically to `output_path`."""
    docx_bytes = render_report_docx_bytes(
        report,
        template_path=template_path,
        allow_incomplete=allow_incomplete,
        strip_ausfuellhilfe=strip_ausfuellhilfe,
    )
    out = Path(output_path)
    _atomic_write_bytes(out, docx_bytes)
    logging.info(f"Exported BSI DOCX report ({len(docx_bytes):,} bytes) to {out}")
    return out


def render_report_docx_bytes(
    report: Dict[str, Any],
    *,
    template_path: Optional[Union[str, Path]] = None,
    allow_incomplete: bool = False,
    strip_ausfuellhilfe: bool = True,
) -> bytes:
    """Render `report` into in-memory `.docx` bytes against the BSI V 3.0 template."""
    assert isinstance(report, dict) and isinstance(report.get("bsiAuditReport"), dict), (
        "render_report_docx_bytes requires a report dict with 'bsiAuditReport'"
    )
    validation = validate_bsi_report(report, strict=not allow_incomplete)
    if not validation.ok:
        logging.warning(
            f"Exporting draft DOCX with {len(validation.blockers)} unresolved blocker(s) (--allow-incomplete)."
        )

    tpl = Path(template_path) if template_path is not None else resolve_asset_path(DEFAULT_BSI_TEMPLATE_ASSET)
    raw_entries = _read_zip_entries(tpl)
    _register_all_namespaces(raw_entries["word/document.xml"])

    doc_root = ET.fromstring(raw_entries["word/document.xml"])
    body = doc_root.find("w:body", NS)
    assert body is not None, "Template word/document.xml has no w:body"

    root_data = report["bsiAuditReport"]
    _populate_headers(raw_entries, root_data)
    _populate_body_paragraphs(body, root_data)
    _populate_all_tables(body, root_data)
    if strip_ausfuellhilfe:
        _strip_ausfuellhilfe_appendix(body)
    _clear_remaining_placeholders(doc_root)
    _sanitize_cloned_ids(doc_root)

    raw_entries["word/document.xml"] = _serialize_xml(doc_root)
    if "word/settings.xml" in raw_entries:
        raw_entries["word/settings.xml"] = _enable_update_fields(raw_entries["word/settings.xml"])

    return _pack_zip_entries(raw_entries)


def generate_redline_docx(
    old_docx: Union[str, Path, bytes],
    new_docx: Union[str, Path, bytes],
    output_path: Union[str, Path],
    *,
    author: str = "Audit Automator",
    timestamp: str = "2026-01-01T00:00:00Z",
) -> Dict[str, int]:
    """Produce a Word Track-Changes (`<w:ins>`/`<w:del>`) redline comparing `old_docx` -> `new_docx`."""
    old_entries = _read_zip_entries(old_docx)
    new_entries = _read_zip_entries(new_docx)
    _register_all_namespaces(new_entries["word/document.xml"])

    old_doc = ET.fromstring(old_entries["word/document.xml"])
    new_doc = ET.fromstring(new_entries["word/document.xml"])
    old_body = old_doc.find("w:body", NS)
    new_body = new_doc.find("w:body", NS)
    assert old_body is not None and new_body is not None

    stats = _apply_body_redline(old_body, new_body, author=author, timestamp=timestamp)
    _sanitize_cloned_ids(new_doc)
    new_entries["word/document.xml"] = _serialize_xml(new_doc)
    if "word/settings.xml" in new_entries:
        new_entries["word/settings.xml"] = _enable_track_revisions(new_entries["word/settings.xml"])

    out = Path(output_path)
    _atomic_write_bytes(out, _pack_zip_entries(new_entries))
    logging.info(
        f"Generated OpenXML redline {out}: {stats['insertions']} insertion(s), {stats['deletions']} deletion(s)."
    )
    return stats


def format_plan_zielobjekt(kuerzel: Any, name: Any) -> str:
    """Format 5-column JSON plan fields (`Zielobjekt-Kürzel`, `Zielobjekt-Name`) into BSI V 3.0's
    single `Zielobjekt` column with a guaranteed separator and without Informationsverbund duplication."""
    k = " ".join(str(kuerzel or "").split())
    n = " ".join(str(name or "").split())
    if not k:
        return n
    if not n or k.casefold() == n.casefold() or k == INFORMATIONSVERBUND_KUERZEL:
        return n or k
    if re.search(rf"(?<![\w-]){re.escape(k)}(?![\w-])", n):
        return n
    return f"{k} {n}"


# ---------------------------------------------------------------------- body & header mapping

def _populate_headers(entries: Dict[str, bytes], root_data: Dict[str, Any]) -> None:
    cert_id = str(root_data.get("titlePage", {}).get("certificationID") or "").strip()
    short_id = re.sub(r"^\s*BSI-IGZ-?", "", cert_id, flags=re.IGNORECASE).strip()
    if not short_id:
        return
    for name in ("word/header2.xml", "word/header3.xml"):
        if name not in entries:
            continue
        _register_all_namespaces(entries[name])
        h_root = ET.fromstring(entries[name])
        sdts = h_root.findall(".//w:sdt", NS)
        if sdts:
            _set_sdt_text(sdts[0], short_id)
            entries[name] = _serialize_xml(h_root)


def _populate_body_paragraphs(body: ET.Element, root_data: Dict[str, Any]) -> None:
    title_page = root_data.get("titlePage") or {}
    allg = root_data.get("allgemeines") or {}
    iv_content = allg.get("informationsverbund", {}).get("content") or []
    kurzbez = str(iv_content[0].get("text") or "") if len(iv_content) >= 1 and isinstance(iv_content[0], dict) else ""
    kurzbeschr = str(iv_content[1].get("text") or "") if len(iv_content) >= 2 and isinstance(iv_content[1], dict) else ""

    institution = str(title_page.get("auditedInstitution") or "").strip()
    if not institution:
        k_rows = allg.get("auditierteInstitution", {}).get("kontaktinformationenAntragsteller", {}).get("table", {}).get("rows") or []
        if k_rows and isinstance(k_rows[0], dict):
            institution = str(k_rows[0].get("Institution") or "").strip()

    cert_id = re.sub(r"^\s*BSI-IGZ-?", "", str(title_page.get("certificationID") or ""), flags=re.IGNORECASE).strip()
    raw_audit_type = str(allg.get("audittyp", {}).get("content") or "").strip()
    bsi_audit_type = AUDIT_TYPE_TO_BSI_DROPDOWN.get(raw_audit_type, raw_audit_type)

    inhalt_ref = ""
    for item in allg.get("inhaltlicheGrundlagen", {}).get("content") or []:
        if isinstance(item, dict) and item.get("type") == "prose":
            inhalt_ref = str(item.get("text") or "").strip()

    tool_items = allg.get("toolbasierteUnterstuetzung", {}).get("content") or []
    tool_vals = [str(it.get("text") or "") for it in tool_items if isinstance(it, dict)]

    planung = root_data.get("erstellungEinesPruefplans", {}).get("auditplanung") or {}
    cnt_mod = planung.get("anzahlModellierteBausteine")
    cnt_prf = planung.get("anzahlZuPruefendeBausteine")
    ext_ref_list = str(root_data.get("anhang", {}).get("referenzdokumente", {}).get("externeListeDateiname") or "entfällt (siehe Tabelle 70)")

    tool_idx = 0
    for child in body:
        if child.tag != _qn(W_NS, "p"):
            continue
        sdts = child.findall(".//w:sdt", NS)
        if not sdts:
            continue
        full = _text_of(child)
        if full.startswith("Auditierte Institution:") and institution:
            _set_sdt_text(sdts[0], institution)
        elif full.startswith("Zertifizierungskennung:") and cert_id:
            _set_sdt_text(sdts[0], cert_id)
        elif full.startswith("Kurzbezeichnung:"):
            _set_sdt_text(sdts[0], kurzbez)
        elif full.startswith("Kurzbeschreibung:"):
            _set_sdt_text(sdts[0], kurzbeschr)
        elif "durchgeführten Audit um ein" in full and bsi_audit_type:
            _set_sdt_text(sdts[0], bsi_audit_type)
        elif full.startswith("Verweis der Liste für Referenzdokumente:"):
            _set_sdt_text(sdts[0], inhalt_ref or "Siehe Anhang 7.1")
        elif full.startswith(("Tool:", "Version:", "Stand des IT-Grundschutz-Kompendiums:")):
            if tool_idx < len(tool_vals) and tool_vals[tool_idx]:
                _set_sdt_text(sdts[0], tool_vals[tool_idx])
            tool_idx += 1
        elif "Im Informationsverbund werden" in full and cnt_mod not in (None, ""):
            _set_sdt_text(sdts[0], str(cnt_mod))
        elif "Während der Zertifikatslaufzeit müssen" in full and cnt_prf not in (None, ""):
            _set_sdt_text(sdts[0], str(cnt_prf))
        elif "Dateiname der externen Liste der Referenzdokumente" in full:
            _set_sdt_text(sdts[0], ext_ref_list)


def _populate_all_tables(body: ET.Element, root_data: Dict[str, Any]) -> None:
    tables = body.findall("w:tbl", NS)
    assert len(tables) >= 73, f"Expected BSI V 3.0 template with >= 73 tables, found {len(tables)}"

    allg = root_data.get("allgemeines") or {}
    doku = root_data.get("dokumentenpruefung") or {}
    ch4 = root_data.get("erstellungEinesPruefplans", {}).get("auditplanung") or {}
    voa = root_data.get("vorOrtAudit") or {}
    gv = root_data.get("gesamtvotum") or {}
    anh = root_data.get("anhang") or {}

    # 1.1 Versionshistorie (TBL #0)
    _fill_grid_table(
        tables[0],
        allg.get("versionshistorie", {}).get("table", {}).get("rows") or [],
        ["Datum", "Version", "Verfasser", "Bemerkungen"],
    )

    # 1.2 & 1.3 Vertical card tables (TBL #1..#6) — collect references now, clone extra cards at the end
    _fill_card_table(tables[1], _first_row(allg, "auditierteInstitution", "kontaktinformationenAntragsteller"))
    _fill_card_table(tables[2], _first_row(allg, "auditierteInstitution", "ansprechpartnerZertifizierung"))
    card_table_specs = [
        (tables[3], _all_rows(allg, "auditteam", "auditteamleiter")),
        (tables[4], _all_rows(allg, "auditteam", "auditor")),
        (tables[5], _all_rows(allg, "auditteam", "fachexperte")),
        (tables[6], _all_rows(allg, "auditteam", "berater")),
    ]

    # 1.6 Auditprojektierung (TBL #7 + #8), 1.7 Absprachen (TBL #9), 1.8 Formale Grundlagen (TBL #10)
    _fill_keyed_two_col_or_phase_table(
        tables[7],
        allg.get("auditprojektierung", {}).get("table", {}).get("rows") or [],
        key_col="Audit-Phasen",
        val_cols=["Datum / Zeitraum", "Aufwand (in PT)"],
    )
    _fill_single_prose_table(tables[8], allg.get("auditprojektierung", {}).get("content") or [])
    _fill_grid_table(
        tables[9],
        allg.get("absprachen", {}).get("table", {}).get("rows") or [],
        ["Absprache zu", "Angabe von Datum, Beteiligten, Art usw."],
    )
    _fill_keyed_two_col_or_phase_table(
        tables[10],
        allg.get("formaleGrundlagen", {}).get("table", {}).get("rows") or [],
        key_col="Bezeichnung",
        val_cols=["Version / Edition, Datum"],
    )

    # Chapter 2 Voraudit (TBL #11)
    _fill_question_section_table(tables[11], root_data.get("voraudit") or {}, skip_after_first_false=True)

    # Chapter 3 Dokumentenprüfung (TBL #12..#43)
    sa = doku.get("strukturanalyseA1") or {}
    sb = doku.get("schutzbedarfsfeststellungA2") or {}
    md = doku.get("modellierungDesInformationsverbundesA3") or {}
    gc = doku.get("itGrundschutzCheckA4") or {}
    ra = doku.get("risikoanalyseA5") or {}
    rp = doku.get("realisierungsplanA6") or {}

    ch3_skip_tables = {15, 37, 41}
    ch3_question_tables = [
        (12, doku.get("aktualitaetDerReferenzdokumente")),
        (13, doku.get("sicherheitsleitlinieUndRichtlinienInA0")),
        (14, sa.get("definitionDesInformationsverbundes")),
        (15, sa.get("bereinigterNetzplan")),
        (16, sa.get("listeDerGeschaeftsprozesse")),
        (17, sa.get("listeDerAnwendungen")),
        (18, sa.get("listeDerItSysteme")),
        (19, sa.get("listeDerRaeumeGebaeudeStandorte")),
        (20, sa.get("listeDerKommunikationsverbindungen")),
        (22, sa.get("stichprobenDokuStrukturanalyse")),
        (23, sa.get("listeDerDienstleister")),
        (24, sa.get("ergebnisDerStrukturanalyse")),
        (25, sb.get("definitionDerSchutzbedarfskategorien")),
        (26, sb.get("schutzbedarfGeschaeftsprozesse")),
        (27, sb.get("schutzbedarfAnwendungen")),
        (28, sb.get("schutzbedarfItSysteme")),
        (29, sb.get("schutzbedarfRaeume")),
        (30, sb.get("schutzbedarfKommunikationsverbindungen")),
        (32, sb.get("ergebnisDerSchutzbedarfsfeststellung")),
        (33, md),
        (34, md.get("modellierungsdetails")),
        (35, md.get("ergebnisDerModellierung")),
        (36, gc.get("detailsZumItGrundschutzCheck")),
        (37, gc.get("benutzerdefinierteBausteine")),
        (38, gc.get("ergebnisItGrundschutzCheck")),
        (39, ra),
        (40, ra.get("ergebnisRisikoanalyse") or ra.get("risikoanalyse")),
        (41, rp),
        (42, rp.get("realisierungsplan")),
        (43, doku.get("ergebnisDerDokumentenpruefung")),
    ]
    for idx, sec in ch3_question_tables:
        if isinstance(sec, dict):
            _fill_question_section_table(tables[idx], sec, skip_after_first_false=(idx in ch3_skip_tables))

    # 3.3.8 Stichproben Strukturanalyse (TBL #21) & 3.4.7 Stichproben Schutzbedarf (TBL #31)
    _fill_sample_table(
        tables[21],
        (sa.get("stichprobenDokuStrukturanalyse") or {}).get("table", {}).get("rows") or [],
        text_cols=["Nr.", "Bezeichnung", "Beschreibung", "Anzahl"],
        yn_cols=["Enthält alle Informationen", "Enthält alle Zuordnungen"],
    )
    _fill_sample_table(
        tables[31],
        (sb.get("stichprobenDokuSchutzbedarf") or {}).get("table", {}).get("rows") or [],
        text_cols=["Nr.", "Bezeichnung", "Beschreibung"],
        yn_cols=["Ableitung des Schutzbedarfs nachvollziehbar", "Verknüpfungen zu Zielobjekten nachvollziehbar"],
    )

    # Chapter 4 Prüfplan (TBL #44..#48)
    for idx, key in (
        (44, "auswahlBausteineErstRezertifizierung"),
        (45, "auswahlBausteine1Ueberwachungsaudit"),
        (46, "auswahlBausteine2Ueberwachungsaudit"),
    ):
        plan_rows = [
            {
                "Schicht": r.get("Schicht", ""),
                "Baustein": r.get("Baustein", ""),
                "Zielobjekt": r.get("Zielobjekt") or format_plan_zielobjekt(r.get("Zielobjekt-Kürzel"), r.get("Zielobjekt-Name")),
                "Begründung zur Auswahl": r.get("Begründung zur Auswahl", ""),
            }
            for r in (ch4.get(key, {}).get("table", {}).get("rows") or [])
            if isinstance(r, dict)
        ]
        _fill_grid_table(tables[idx], plan_rows, ["Schicht", "Baustein", "Zielobjekt", "Begründung zur Auswahl"])

    _fill_grid_table(
        tables[47],
        ch4.get("auswahlStandorte", {}).get("table", {}).get("rows") or [],
        ["Standort", "Erst- bzw. Rezertifizierung", "1. Überwachungsaudit", "2. Überwachungsaudit", "Begründung für die Auswahl"],
    )
    _fill_grid_table(
        tables[48],
        ch4.get("auswahlMassnahmenAusRisikoanalyse", {}).get("table", {}).get("rows") or [],
        ["Maßnahme", "Risikoanalyse", "Zielobjekt", "Begründung zur Auswahl"],
    )

    # Chapter 5.1–5.5.1, 5.5.3, 5.6.1, 5.6.3, Chapter 6, Chapter 7.1 & 7.2
    _fill_question_section_table(tables[49], voa.get("wirksamkeitSicherheitsmanagementsystem") or {})
    _fill_question_section_table(tables[50], voa.get("aenderungenAmInformationsverbund") or {}, skip_after_first_false=True)
    _fill_question_section_table(tables[51], voa.get("behebungAbweichungen") or {}, skip_after_first_false=True)

    s54 = voa.get("einhaltungAuflagen") or {}
    _fill_question_section_table(tables[52], s54)
    q54_first = next((i for i in (s54.get("content") or []) if isinstance(i, dict) and i.get("type") == "question"), None)
    auflagen_active = bool(q54_first and q54_first.get("answer") is True)
    auflagen_rows = [
        {
            "Nr.": r.get("Nummer") or r.get("Nr.") or "",
            "Beschreibung der Auflage": r.get("Beschreibung der Auflage") or "",
            "Auflage erteilt am": r.get("Auflage erteilt am") or "",
        }
        for r in (s54.get("table", {}).get("rows") or [])
        if isinstance(r, dict)
    ] if auflagen_active else []
    _fill_grid_table(tables[53], auflagen_rows, ["Nr.", "Beschreibung der Auflage", "Auflage erteilt am"])
    if auflagen_active:
        _fill_question_section_table(tables[54], s54.get("bearbeitungAuflagen") or {})

    s55 = voa.get("verifikationDesITGrundschutzChecks") or {}
    _fill_question_section_table(tables[55], s55.get("zusammenfassung") or {})
    _fill_question_section_table(tables[61], s55.get("ergebnis") or {})

    s56 = voa.get("risikoanalyseA5") or {}
    _fill_question_section_table(tables[62], s56.get("zusammenfassungDerRisikoanalyse") or {}, skip_after_first_false=True)
    _fill_question_section_table(tables[68], s56.get("ergebnisDerRisikoanalyse") or {})

    # Chapter 6 Gesamtvotum (TBL #69 & #70)
    _set_first_sdt_in(tables[69], str(gv.get("gesamteinschaetzung") or ""))
    votum_obj = gv.get("votum") or {}
    if votum_obj.get("entspricht") is True:
        _set_first_sdt_in(tables[70], "erfüllt.")
    elif votum_obj.get("entspricht") is False:
        _set_first_sdt_in(tables[70], "nicht erfüllt.")
    votum_datum = str(votum_obj.get("datum") or "").strip()
    if votum_datum:
        _set_votum_date_in_table_70(tables[70], votum_datum)

    # Chapter 7.1 Referenzdokumente (TBL #71) & Chapter 7.2 Abweichungen/Empfehlungen (TBL #72)
    _fill_referenzdokumente_table(tables[71], anh.get("referenzdokumente", {}).get("table", {}).get("rows") or [])
    _fill_findings_table_72(tables[72], anh.get("abweichungenUndEmpfehlungen") or {})

    # Dynamic multi-table blocks in 5.5.2 (TBL #56..#60), 5.6.2 (TBL #63..#67), and 1.3 cards (TBL #3..#6)
    # Run AFTER fixed table index lookups so cloning/removing tables cannot shift indices!
    _populate_massnahmen_blocks(
        body,
        tables[63:68],
        s56.get("einzelergebnisseDerRisikoanalyse", {}).get("massnahmenPruefungen") or [],
    )
    _populate_baustein_blocks(
        body,
        tables[56:61],
        s55.get("einzelergebnisse", {}).get("bausteinPruefungen") or [],
    )
    for card_tbl, card_rows in reversed(card_table_specs):
        _fill_card_table_list(body, card_tbl, card_rows)


# ---------------------------------------------------------------------- table helpers

def _all_rows(parent: Dict[str, Any], *keys: str) -> List[Dict[str, Any]]:
    cur: Any = parent
    for k in keys:
        cur = (cur or {}).get(k) if isinstance(cur, dict) else {}
    rows = (cur or {}).get("table", {}).get("rows") if isinstance(cur, dict) else None
    return [r for r in (rows or []) if isinstance(r, dict)]


def _first_row(parent: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    rows = _all_rows(parent, *keys)
    return rows[0] if rows else {}


def _fill_card_table_list(body: ET.Element, tbl: ET.Element, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    proto = copy.deepcopy(tbl)
    _fill_card_table(tbl, rows[0])
    if len(rows) == 1:
        return
    children = list(body)
    insert_at = children.index(tbl) + 1
    if insert_at < len(children) and children[insert_at].tag == _qn(W_NS, "p") and _text_of(children[insert_at]).startswith("Tabelle "):
        insert_at += 1
    for extra_row in rows[1:]:
        body.insert(insert_at, ET.Element(_qn(W_NS, "p")))
        insert_at += 1
        cloned = copy.deepcopy(proto)
        _fill_card_table(cloned, extra_row)
        body.insert(insert_at, cloned)
        insert_at += 1


def _set_votum_date_in_table_70(tbl: ET.Element, datum_text: str) -> None:
    for p in tbl.findall(".//w:p", NS):
        txt = _text_of(p)
        if "___" in txt:
            for t in p.iter(_qn(W_NS, "t")):
                if t.text and "___" in t.text:
                    t.text = f"{datum_text}   {t.text[min(len(t.text) - 1, len(datum_text) + 3):]}"
                    return


def _fill_card_table(tbl: ET.Element, row_data: Dict[str, Any]) -> None:
    if not row_data:
        return
    normalized_data = {_norm_label(k): str(v or "") for k, v in row_data.items()}
    for tr in tbl.findall("w:tr", NS):
        cells = _all_row_cells(tr)
        label = _norm_label(_text_of(cells[0])) if cells else _norm_label(_text_of(tr))
        sdts = tr.findall(".//w:sdt", NS)
        if not sdts:
            continue
        val = normalized_data.get(label)
        if val is None:
            val = next((v for k, v in normalized_data.items() if k and (k in label or label in k)), "")
        if val:
            if "zertifizierungsnummer" in label:
                val = re.sub(r"^\s*BSI-ZIG-?", "", val, flags=re.IGNORECASE).strip()
            _set_sdt_text(sdts[-1], val)


def _fill_keyed_two_col_or_phase_table(
    tbl: ET.Element,
    rows_data: List[Dict[str, Any]],
    *,
    key_col: str,
    val_cols: List[str],
) -> None:
    if not rows_data:
        return
    by_key = {_norm_label(r.get(key_col)): r for r in rows_data if isinstance(r, dict)}
    for tr in tbl.findall("w:tr", NS)[1:]:
        cells = _all_row_cells(tr)
        if not cells:
            continue
        row_label = _norm_label(_text_of(cells[0]))
        matched = by_key.get(row_label) or next(
            (r for k, r in by_key.items() if k and (k[:28] in row_label or row_label[:28] in k)),
            None,
        )
        if not matched:
            continue
        sdts = tr.findall(".//w:sdt", NS)
        for idx, col_name in enumerate(val_cols):
            val = str(matched.get(col_name) or "").strip()
            if not val:
                continue
            if idx < len(sdts):
                _set_sdt_text(sdts[idx], val)
            elif idx + 1 < len(cells):
                _set_cell_plain_text(cells[idx + 1], val)


def _fill_single_prose_table(tbl: ET.Element, content_items: List[Dict[str, Any]]) -> None:
    prose = next((str(i.get("text") or "") for i in content_items if isinstance(i, dict) and i.get("type") == "prose"), "")
    if prose:
        _set_first_sdt_in(tbl, prose)


def _fill_grid_table(tbl: ET.Element, rows_data: List[Dict[str, Any]], columns: List[str]) -> None:
    trs = tbl.findall("w:tr", NS)
    if len(trs) < 2:
        return
    proto = copy.deepcopy(trs[1])
    for tr in trs[1:]:
        tbl.remove(tr)

    if not rows_data:
        empty = copy.deepcopy(proto)
        for sdt in empty.findall(".//w:sdt", NS):
            _set_sdt_text(sdt, "")
        tbl.append(empty)
        return

    for row_obj in rows_data:
        if not isinstance(row_obj, dict):
            continue
        tr = copy.deepcopy(proto)
        sdts = tr.findall(".//w:sdt", NS)
        cells = _all_row_cells(tr)
        for c_idx, col_name in enumerate(columns):
            val = str(row_obj.get(col_name) or "")
            if c_idx < len(sdts):
                _set_sdt_text(sdts[c_idx], val)
            elif c_idx < len(cells):
                _set_cell_plain_text(cells[c_idx], val)
        tbl.append(tr)


def _fill_sample_table(
    tbl: ET.Element,
    rows_data: List[Dict[str, Any]],
    *,
    text_cols: List[str],
    yn_cols: List[str],
) -> None:
    trs = tbl.findall("w:tr", NS)
    if len(trs) < 2 or not rows_data:
        return
    proto = copy.deepcopy(trs[1])
    for tr in trs[1:]:
        tbl.remove(tr)

    for idx, row_obj in enumerate(rows_data, start=1):
        if not isinstance(row_obj, dict):
            continue
        tr = copy.deepcopy(proto)
        cells = _all_row_cells(tr)
        for c_idx, col_name in enumerate(text_cols):
            if c_idx >= len(cells):
                break
            raw = str(row_obj.get(col_name) or (str(idx) if col_name == "Nr." else ""))
            cell_sdts = cells[c_idx].findall(".//w:sdt", NS)
            if cell_sdts:
                _set_sdt_text(cell_sdts[0], raw)
            else:
                _set_cell_plain_text(cells[c_idx], raw)
        for y_offset, col_name in enumerate(yn_cols):
            cell_idx = len(text_cols) + y_offset
            if cell_idx < len(cells):
                _set_yes_no_cell(cells[cell_idx], _coerce_bool(row_obj.get(col_name)))
        tbl.append(tr)


def _fill_question_section_table(
    tbl: ET.Element,
    section: Dict[str, Any],
    *,
    skip_after_first_false: bool = False,
) -> None:
    content = section.get("content")
    if not isinstance(content, list) or not content:
        return

    questions = [it for it in content if isinstance(it, dict) and it.get("type") == "question"]
    findings = [it for it in content if isinstance(it, dict) and it.get("type") == "finding"]
    proses = [it for it in content if isinstance(it, dict) and it.get("type") == "prose"]

    combined_finding = "\n\n".join(
        str(f.get("findingText") or "").strip() for f in findings if str(f.get("findingText") or "").strip()
    )

    q_cursor = 0
    prose_cursor = 0
    gated_out = False
    trs = tbl.findall("w:tr", NS)
    # Single-row Votum table (e.g. TBL #24, #32, #35, #38, #40, #42, #61, #68)
    if len(trs) == 1 and not questions:
        text_val = (str(proses[0].get("text") or "") if proses else "") or combined_finding
        if text_val:
            _set_first_sdt_in(trs[0], text_val)
        return

    for tr in trs[1:]:
        row_txt = _text_of(tr)
        cells = _all_row_cells(tr)
        has_yn = bool(tr.findall(".//w14:checkbox", NS)) or ("Ja" in row_txt and "Nein" in row_txt and len(cells) >= 2)

        if has_yn and q_cursor < len(questions):
            q_item = questions[q_cursor]
            pos = q_cursor
            q_cursor += 1
            ans = None if gated_out else q_item.get("answer")
            if pos == 0 and skip_after_first_false and ans is False:
                gated_out = True
            if q_item.get("answerType") == "date":
                _set_first_sdt_in(tr, "" if gated_out else str(ans or ""))
            else:
                target_cell = cells[1] if len(cells) >= 2 else tr
                _set_yes_no_cell(target_cell, ans)
        elif row_txt.startswith("Feststellung:"):
            _set_first_sdt_in(tr, combined_finding)
        elif row_txt.startswith("Votum"):
            votum_text = str(proses[prose_cursor].get("text") or "") if prose_cursor < len(proses) else combined_finding
            prose_cursor += 1
            _set_first_sdt_in(tr, votum_text)
        elif q_cursor < len(questions) and questions[q_cursor].get("answerType") == "date":
            _set_first_sdt_in(tr, "" if gated_out else str(questions[q_cursor].get("answer") or ""))
            q_cursor += 1
        elif prose_cursor < len(proses):
            _set_first_sdt_in(tr, str(proses[prose_cursor].get("text") or ""))
            prose_cursor += 1


def _remove_table_range_including_trailing_caption(
    body: ET.Element,
    template_tables: Sequence[ET.Element],
) -> int:
    body_children = list(body)
    first_pos = body_children.index(template_tables[0])
    last_pos = body_children.index(template_tables[-1])
    end_excl = last_pos + 1
    if (
        end_excl < len(body_children)
        and body_children[end_excl].tag == _qn(W_NS, "p")
        and _text_of(body_children[end_excl]).startswith("Tabelle ")
    ):
        end_excl += 1
    for elem in body_children[first_pos:end_excl]:
        body.remove(elem)
    return first_pos


def _populate_baustein_blocks(
    body: ET.Element,
    template_tables: Sequence[ET.Element],
    pruefungen: List[Dict[str, Any]],
) -> None:
    if not template_tables:
        return
    proto_tbl = copy.deepcopy(template_tables[0])
    first_pos = _remove_table_range_including_trailing_caption(body, template_tables)

    if not pruefungen:
        empty_tbl = copy.deepcopy(proto_tbl)
        _trim_baustein_anforderungen(empty_tbl, [])
        body.insert(first_pos, empty_tbl)
        return

    insert_at = first_pos
    for bp in pruefungen:
        if not isinstance(bp, dict):
            continue
        tbl = copy.deepcopy(proto_tbl)
        trs = tbl.findall("w:tr", NS)
        r0_sdts = trs[0].findall(".//w:sdt", NS)
        if len(r0_sdts) >= 2:
            _set_sdt_text(r0_sdts[0], str(bp.get("baustein") or ""))
            _set_sdt_text(r0_sdts[1], str(bp.get("bezogenAufZielobjekt") or ""))
        r1_sdts = trs[1].findall(".//w:sdt", NS)
        if len(r1_sdts) >= 3:
            _set_sdt_text(r1_sdts[0], str(bp.get("auditiertAm") or ""))
            _set_sdt_text(r1_sdts[1], str(bp.get("auditor") or ""))
            _set_sdt_text(r1_sdts[2], str(bp.get("befragtWurde") or ""))

        _trim_baustein_anforderungen(tbl, bp.get("anforderungen") or [])
        body.insert(insert_at, tbl)
        insert_at += 1
        spacer = ET.Element(_qn(W_NS, "p"))
        body.insert(insert_at, spacer)
        insert_at += 1


def _trim_baustein_anforderungen(tbl: ET.Element, anforderungen: List[Dict[str, Any]]) -> None:
    trs = tbl.findall("w:tr", NS)
    triplet = [copy.deepcopy(trs[2]), copy.deepcopy(trs[3]), copy.deepcopy(trs[4])]
    for tr in trs[2:]:
        tbl.remove(tr)

    items = [a for a in anforderungen if isinstance(a, dict)] or [{}]
    for anf in items:
        r_num, r_bew, r_pm = copy.deepcopy(triplet[0]), copy.deepcopy(triplet[1]), copy.deepcopy(triplet[2])
        s_num = r_num.findall(".//w:sdt", NS)
        if len(s_num) >= 2:
            _set_sdt_text(s_num[0], str(anf.get("nummer") or ""))
            _set_sdt_text(s_num[1], str(anf.get("anforderung") or ""))

        s_bew = r_bew.findall(".//w:sdt", NS)
        if len(s_bew) >= 2:
            raw_bew = str(anf.get("bewertung") or "").strip()
            _set_sdt_text(s_bew[0], BEWERTUNG_TO_BSI_DROPDOWN.get(raw_bew, raw_bew))
            _set_sdt_text(s_bew[1], str(anf.get("dokuAntragsteller") or ""))

        _fill_pruefmethode_and_notes_row(r_pm, anf)
        tbl.append(r_num)
        tbl.append(r_bew)
        tbl.append(r_pm)


def _populate_massnahmen_blocks(
    body: ET.Element,
    template_tables: Sequence[ET.Element],
    massnahmen: List[Dict[str, Any]],
) -> None:
    if not template_tables:
        return
    proto_tbl = copy.deepcopy(template_tables[0])
    first_pos = _remove_table_range_including_trailing_caption(body, template_tables)

    active = [m for m in massnahmen if isinstance(m, dict) and str(m.get("massnahme") or "").strip()]
    if not active:
        body.insert(first_pos, copy.deepcopy(proto_tbl))
        return

    insert_at = first_pos
    for idx, mp in enumerate(active, start=1):
        tbl = copy.deepcopy(proto_tbl)
        trs = tbl.findall("w:tr", NS)
        r0_sdts = trs[0].findall(".//w:sdt", NS)
        if len(r0_sdts) >= 2:
            _set_sdt_text(r0_sdts[0], str(mp.get("massnahme") or ""))
            _set_sdt_text(r0_sdts[1], str(mp.get("zielobjekt") or ""))
        r1_sdts = trs[1].findall(".//w:sdt", NS)
        if len(r1_sdts) >= 3:
            _set_sdt_text(r1_sdts[0], str(mp.get("auditiertAm") or ""))
            _set_sdt_text(r1_sdts[1], str(mp.get("auditor") or ""))
            _set_sdt_text(r1_sdts[2], str(mp.get("befragtWurde") or ""))
        r2_sdts = trs[2].findall(".//w:sdt", NS)
        if len(r2_sdts) >= 2:
            _set_sdt_text(r2_sdts[0], str(mp.get("nummer") or f"M-{idx:02d}"))
            _set_sdt_text(r2_sdts[1], str(mp.get("beschreibung") or mp.get("massnahme") or ""))
        r3_sdts = trs[3].findall(".//w:sdt", NS)
        if len(r3_sdts) >= 2:
            raw_bew = str(mp.get("bewertung") or "").strip()
            _set_sdt_text(r3_sdts[0], BEWERTUNG_TO_BSI_DROPDOWN.get(raw_bew, raw_bew))
            _set_sdt_text(r3_sdts[1], str(mp.get("dokuAntragsteller") or ""))
        _fill_pruefmethode_and_notes_row(trs[4], mp)

        body.insert(insert_at, tbl)
        insert_at += 1
        body.insert(insert_at, ET.Element(_qn(W_NS, "p")))
        insert_at += 1


def _fill_pruefmethode_and_notes_row(tr: ET.Element, item: Dict[str, Any]) -> None:
    pm = item.get("pruefmethode") if isinstance(item.get("pruefmethode"), dict) else {}
    sdts = tr.findall(".//w:sdt", NS)
    cb_sdts = [s for s in sdts if s.find(".//w14:checkbox", NS) is not None]
    text_sdts = [s for s in sdts if s.find(".//w14:checkbox", NS) is None]
    for method, cb_sdt in zip(("D", "I", "C", "S", "A", "B"), cb_sdts):
        _set_checkbox_sdt(cb_sdt, bool(pm.get(method)))
    if len(text_sdts) >= 1:
        _set_sdt_text(text_sdts[0], str(item.get("auditfeststellung") or ""))
    if len(text_sdts) >= 2:
        _set_sdt_text(text_sdts[1], str(item.get("abweichungen") or "keine"))


_CONSOLIDATED_BSI_CODE_FALLBACK = {
    "A.0": "A.0.1",
    "A.1": "A.1.1",
    "A.2": "A.2.1",
    "A.3": "A.3.1",
}


def _fill_referenzdokumente_table(tbl: ET.Element, rows_data: List[Dict[str, Any]]) -> None:
    if not rows_data:
        return
    trs = tbl.findall("w:tr", NS)
    by_code: Dict[str, ET.Element] = {}
    proto_data_row: Optional[ET.Element] = None
    for tr in trs[1:]:
        cells = _all_row_cells(tr)
        if len(cells) >= 2:
            code = _text_of(cells[0]).strip().upper()
            if code.startswith("A."):
                by_code[code] = tr
                if proto_data_row is None:
                    proto_data_row = copy.deepcopy(tr)

    overflow: List[Dict[str, Any]] = []
    used_codes = set()
    for row in rows_data:
        if not isinstance(row, dict):
            continue
        raw_nr = str(row.get("Nummer") or "").strip().upper()
        m = _BSI_DOC_ID_RE.search(raw_nr) or _BSI_DOC_ID_RE.search(str(row.get("Dateiname / Verweis") or ""))
        code = m.group(1).upper() if m else raw_nr
        target_code = code if code in by_code else _CONSOLIDATED_BSI_CODE_FALLBACK.get(code, code)
        target_tr = by_code.get(target_code) if target_code not in used_codes else None
        if target_tr is not None:
            used_codes.add(target_code)
            keep_code = (target_code == code)
            _populate_refdoc_row(target_tr, row, keep_template_code_and_title=keep_code)
        else:
            overflow.append(row)

    if proto_data_row is not None:
        for extra in overflow:
            tr = copy.deepcopy(proto_data_row)
            _populate_refdoc_row(tr, extra, keep_template_code_and_title=False)
            tbl.append(tr)


def _populate_refdoc_row(tr: ET.Element, row: Dict[str, Any], *, keep_template_code_and_title: bool) -> None:
    cells = _all_row_cells(tr)
    sdts = tr.findall(".//w:sdt", NS)
    filename = str(row.get("Dateiname / Verweis") or "")
    ver_date = str(row.get("Version, Datum") or "")
    changes = str(row.get("Relevante Änderungen") or "")
    if not keep_template_code_and_title and len(cells) >= 2:
        _set_cell_plain_text(cells[0], str(row.get("Nummer") or ""))
        _set_cell_plain_text(cells[1], str(row.get("Kurzbezeichnung") or ""))
    if len(sdts) >= 3:
        _set_sdt_text(sdts[0], filename)
        _set_sdt_text(sdts[1], ver_date)
        _set_sdt_text(sdts[2], changes)
    elif len(cells) >= 5:
        _set_cell_plain_text(cells[2], filename)
        _set_cell_plain_text(cells[3], ver_date)
        _set_cell_plain_text(cells[4], changes)


def _fill_findings_table_72(tbl: ET.Element, abw_und_empf: Dict[str, Any]) -> None:
    unified: List[Dict[str, str]] = []
    for category, table_key in (("AS", FINDINGS_TABLES["AS"]), ("AG", FINDINGS_TABLES["AG"]), ("E", FINDINGS_TABLES["E"])):
        desc_col = "Beschreibung der Empfehlung" if category == "E" else "Beschreibung der Abweichung"
        for row in abw_und_empf.get(table_key, {}).get("table", {}).get("rows") or []:
            if not isinstance(row, dict):
                continue
            nummer = str(row.get("Nummer") or "").strip()
            desc = str(row.get(desc_col) or row.get("Beschreibung der Abweichung") or row.get("Beschreibung der Empfehlung") or "").strip()
            quelle = str(row.get("Quelle (Kapitel)") or "").strip()
            if quelle and quelle not in desc:
                desc = f"[Quelle: {quelle}] {desc}"
            unified.append({
                "Typ und Nr.": nummer,
                "Abweichung / Empfehlung": desc,
                "Behebungsfrist / Nachweis": str(row.get("Behebungsfrist") or ""),
                "Status der Behebung": str(row.get("Status") or ""),
            })
    _fill_grid_table(
        tbl,
        unified,
        ["Typ und Nr.", "Abweichung / Empfehlung", "Behebungsfrist / Nachweis", "Status der Behebung"],
    )


_AUSFUELLHILFE_TOC_SNIPPETS = (
    "Anhang zum Auditbericht",
    "Versionshistorie des Musters",
    "Ausfüllhilfe für den Auditbericht",
    "Grundlagen für den Auditbericht",
    "Einzelergebnis Baustein ",
    "Einzelergebnis zusätzliche Maßnahme ",
)


def _strip_ausfuellhilfe_appendix(body: ET.Element) -> None:
    children = list(body)
    cut_from: Optional[int] = None
    for idx, child in enumerate(children):
        if child.tag == _qn(W_NS, "p") and _text_of(child) == "Anhang zum Auditbericht":
            cut_from = idx
            break
    if cut_from is not None:
        for elem in children[cut_from:]:
            if elem.tag == _qn(W_NS, "sectPr"):
                continue
            body.remove(elem)

    # Also remove stale cached TOC / Table-of-Tables entries pointing to the stripped appendix
    # so SharePoint / LibreOffice / QuickLook viewers never display Ausfüllhilfe lines.
    for container in [body, *body.findall(".//w:sdtContent", NS)]:
        for p in list(container.findall("w:p", NS)):
            txt = _text_of(p)
            if any(snippet in txt for snippet in _AUSFUELLHILFE_TOC_SNIPPETS):
                container.remove(p)


# ---------------------------------------------------------------------- SDT & checkbox primitives

def _all_row_cells(tr: ET.Element) -> List[ET.Element]:
    """Return every `<w:tc>` of a row in document order, including cells wrapped inside `<w:sdt>`."""
    cells: List[ET.Element] = []
    for child in tr:
        if child.tag == _qn(W_NS, "tc"):
            cells.append(child)
        elif child.tag == _qn(W_NS, "sdt"):
            sc = child.find("w:sdtContent", NS)
            if sc is not None:
                cells.extend(sc.findall("w:tc", NS))
    return cells


def _set_first_sdt_in(container: ET.Element, value: str) -> None:
    for sdt in container.findall(".//w:sdt", NS):
        if sdt.find(".//w14:checkbox", NS) is None:
            _set_sdt_text(sdt, value)
            return


def _set_sdt_text(sdt: ET.Element, value: str) -> None:
    sdt_pr = sdt.find("w:sdtPr", NS)
    if sdt_pr is not None:
        plc = sdt_pr.find("w:showingPlcHdr", NS)
        if plc is not None:
            sdt_pr.remove(plc)
    content = sdt.find("w:sdtContent", NS)
    if content is None:
        return

    # Cell-level SDT (`<w:sdtContent><w:tc><w:p>...`) vs inline/paragraph SDT
    tc = content.find("w:tc", NS)
    if tc is not None:
        _set_cell_plain_text(tc, value)
        return
    p = content.find("w:p", NS)
    if p is not None:
        _replace_runs_in_paragraph(p, value)
        return
    # Inline `<w:sdtContent><w:r>...`
    first_r_pr = _clean_run_props(content.find("w:r/w:rPr", NS))
    for child in list(content):
        content.remove(child)
    for run in _build_text_runs(value, first_r_pr):
        content.append(run)


def _set_cell_plain_text(tc: ET.Element, value: str) -> None:
    ps = tc.findall("w:p", NS)
    first_p = ps[0] if ps else ET.SubElement(tc, _qn(W_NS, "p"))
    for extra_p in ps[1:]:
        tc.remove(extra_p)
    _replace_runs_in_paragraph(first_p, value)


def _replace_runs_in_paragraph(p: ET.Element, value: str) -> None:
    first_r_pr = _clean_run_props(p.find("w:r/w:rPr", NS))
    keep_p_pr = p.find("w:pPr", NS)
    for child in list(p):
        if child is not keep_p_pr:
            p.remove(child)
    for run in _build_text_runs(value, first_r_pr):
        p.append(run)


def _clean_run_props(r_pr: Optional[ET.Element]) -> Optional[ET.Element]:
    if r_pr is None:
        return None
    cloned = copy.deepcopy(r_pr)
    for style in cloned.findall("w:rStyle", NS):
        if style.attrib.get(_qn(W_NS, "val")) == "Platzhaltertext":
            cloned.remove(style)
    return cloned if len(cloned) > 0 else None


def _build_text_runs(value: str, r_pr: Optional[ET.Element]) -> List[ET.Element]:
    lines = str(value or "").split("\n")
    runs: List[ET.Element] = []
    for idx, line in enumerate(lines):
        r = ET.Element(_qn(W_NS, "r"))
        if r_pr is not None:
            r.append(copy.deepcopy(r_pr))
        if idx > 0:
            ET.SubElement(r, _qn(W_NS, "br"))
        t = ET.SubElement(r, _qn(W_NS, "t"))
        if line.startswith(" ") or line.endswith(" ") or "  " in line:
            t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        t.text = line
        runs.append(r)
    return runs


def _set_checkbox_sdt(sdt: ET.Element, checked: bool) -> None:
    cb = sdt.find(".//w14:checkbox/w14:checked", NS)
    if cb is not None:
        cb.set(_qn(W14_NS, "val"), "1" if checked else "0")
    for t in sdt.findall(".//w:sdtContent//w:t", NS):
        t.text = CHECKED_GLYPH if checked else UNCHECKED_GLYPH
        break


def _set_yes_no_cell(container: ET.Element, answer: Optional[bool]) -> None:
    cb_sdts = [s for s in container.findall(".//w:sdt", NS) if s.find(".//w14:checkbox", NS) is not None]
    if len(cb_sdts) >= 2:
        _set_checkbox_sdt(cb_sdts[0], answer is True)
        _set_checkbox_sdt(cb_sdts[1], answer is False)
        return

    # Plain-glyph fallback for template rows without `<w14:checkbox>` (e.g. TBL #49 rows 6–9, TBL #50 row 6)
    glyph_nodes = [t for t in container.iter(_qn(W_NS, "t")) if (t.text or "") in (UNCHECKED_GLYPH, CHECKED_GLYPH)]
    if len(glyph_nodes) >= 2:
        glyph_nodes[0].text = CHECKED_GLYPH if answer is True else UNCHECKED_GLYPH
        glyph_nodes[1].text = CHECKED_GLYPH if answer is False else UNCHECKED_GLYPH


def _coerce_bool(val: Any) -> Optional[bool]:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("ja", "true", "1", "yes"):
        return True
    if s in ("nein", "false", "0", "no"):
        return False
    return None


def _text_of(elem: ET.Element) -> str:
    return "".join(t.text or "" for t in elem.iter(_qn(W_NS, "t"))).strip()


def _diff_text_of(elem: ET.Element) -> str:
    """Paragraph/SDT text preserving `<w:br/>` line breaks so multi-line diffs never glue lines."""
    parts: List[str] = []
    for node in elem.iter():
        if node.tag == _qn(W_NS, "t") and node.text:
            parts.append(node.text)
        elif node.tag == _qn(W_NS, "br"):
            parts.append("\n")
    return "".join(parts).strip()


def _norm_label(text: Any) -> str:
    return re.sub(r"[^0-9a-zäöüß]+", " ", str(text or "").casefold()).strip()


def _clear_remaining_placeholders(doc_root: ET.Element) -> None:
    """Clear unpopulated leaf template placeholder SDTs ('Klicken Sie hier...', 'Wählen Sie ein Element aus.')."""
    for sdt in doc_root.findall(".//w:sdt", NS):
        if sdt.find(".//w14:checkbox", NS) is not None or sdt.findall(".//w:sdt", NS):
            continue
        txt = _text_of(sdt)
        if txt in PLACEHOLDER_TEXTS or "Klicken Sie hier, um Text einzugeben." in txt or "Wählen Sie ein Element aus." in txt:
            _set_sdt_text(sdt, "")


def _sanitize_cloned_ids(doc_root: ET.Element) -> None:
    """Assign unique `<w:sdtPr>/<w:id>` and deduplicate `w14:paraId` (< 0x7FFFFFFF) across cloned nodes."""
    next_sdt_id = 100_001
    for sdt_pr in doc_root.findall(".//w:sdtPr", NS):
        id_el = sdt_pr.find("w:id", NS)
        if id_el is None:
            id_el = ET.SubElement(sdt_pr, _qn(W_NS, "id"))
        id_el.set(_qn(W_NS, "val"), str(next_sdt_id))
        next_sdt_id += 1

    para_id_attr = _qn(W14_NS, "paraId")
    seen_para_ids = set()
    next_para = 0x0010_0001
    for el in doc_root.iter():
        val = el.attrib.get(para_id_attr)
        if not val:
            continue
        if val in seen_para_ids:
            while f"{next_para:08X}" in seen_para_ids:
                next_para += 1
            fresh = f"{next_para:08X}"
            el.set(para_id_attr, fresh)
            seen_para_ids.add(fresh)
            next_para += 1
        else:
            seen_para_ids.add(val)


# ---------------------------------------------------------------------- OpenXML Redline Engine

def _apply_body_redline(
    old_body: ET.Element,
    new_body: ET.Element,
    *,
    author: str,
    timestamp: str,
) -> Dict[str, int]:
    rev_counter = [1]
    stats = {"insertions": 0, "deletions": 0}

    old_paras = _collect_comparable_paragraphs(old_body)
    new_paras = _collect_comparable_paragraphs(new_body)

    old_texts = [_diff_text_of(p) for p in old_paras]
    new_texts = [_diff_text_of(p) for p in new_paras]

    matcher = difflib.SequenceMatcher(a=old_texts, b=new_texts, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if tag == "replace" and (i2 - i1) == (j2 - j1):
            for old_p, new_p in zip(old_paras[i1:i2], new_paras[j1:j2]):
                _rewrite_paragraph_with_word_diff(old_p, new_p, rev_counter, stats, author, timestamp)
        elif tag == "replace":
            pair_len = min(i2 - i1, j2 - j1)
            for k in range(pair_len):
                _rewrite_paragraph_with_word_diff(
                    old_paras[i1 + k], new_paras[j1 + k], rev_counter, stats, author, timestamp
                )
            for extra_new in new_paras[j1 + pair_len : j2]:
                _mark_entire_paragraph_inserted(extra_new, rev_counter, stats, author, timestamp)
            if (i2 - i1) > pair_len:
                anchor = new_paras[j2 - 1] if j2 > 0 and (j2 - 1) < len(new_paras) else (new_paras[0] if new_paras else None)
                _attach_deleted_paragraphs(
                    old_paras[i1 + pair_len : i2], anchor, new_body, rev_counter, stats, author, timestamp
                )
        elif tag == "insert":
            for extra_new in new_paras[j1:j2]:
                _mark_entire_paragraph_inserted(extra_new, rev_counter, stats, author, timestamp)
        elif tag == "delete":
            anchor = new_paras[j1 - 1] if j1 > 0 and (j1 - 1) < len(new_paras) else (new_paras[0] if new_paras else None)
            _attach_deleted_paragraphs(old_paras[i1:i2], anchor, new_body, rev_counter, stats, author, timestamp)

    return stats


def _attach_deleted_paragraphs(
    deleted_old_paras: Sequence[ET.Element],
    anchor_p: Optional[ET.Element],
    new_body: ET.Element,
    rev_counter: List[int],
    stats: Dict[str, int],
    author: str,
    timestamp: str,
) -> None:
    deleted_lines = [t for t in (_diff_text_of(p) for p in deleted_old_paras) if t]
    if not deleted_lines:
        return
    combined = "\n".join(deleted_lines)
    if anchor_p is not None and not anchor_p.findall("w:sdt", NS):
        r_pr = _clean_run_props(anchor_p.find(".//w:r/w:rPr", NS))
        anchor_p.append(_make_del_element(f"\n{combined}", r_pr, rev_counter, author, timestamp))
        stats["deletions"] += len(deleted_lines)
        return
    del_p = ET.Element(_qn(W_NS, "p"))
    del_p.append(_make_del_element(combined, None, rev_counter, author, timestamp))
    sect_pr = new_body.find("w:sectPr", NS)
    if sect_pr is not None:
        idx = list(new_body).index(sect_pr)
        new_body.insert(idx, del_p)
    else:
        new_body.append(del_p)
    stats["deletions"] += len(deleted_lines)


def _collect_comparable_paragraphs(body: ET.Element) -> List[ET.Element]:
    return [
        p for p in body.iter(_qn(W_NS, "p"))
        if p.find(".//w14:checkbox", NS) is None and _diff_text_of(p)
    ]


def _rewrite_paragraph_with_word_diff(
    old_p: ET.Element,
    new_p: ET.Element,
    rev_counter: List[int],
    stats: Dict[str, int],
    author: str,
    timestamp: str,
) -> None:
    old_txt = _diff_text_of(old_p)
    new_txt = _diff_text_of(new_p)
    if old_txt == new_txt:
        return
    target = new_p
    sdts = new_p.findall("w:sdt", NS)
    if len(sdts) == 1 and sdts[0].find("w:sdtContent", NS) is not None:
        old_sdts = old_p.findall("w:sdt", NS)
        if len(old_sdts) == 1:
            old_txt = _diff_text_of(old_sdts[0])
            new_txt = _diff_text_of(sdts[0])
            if old_txt == new_txt:
                return
            target = sdts[0].find("w:sdtContent", NS)

    r_pr = _clean_run_props(target.find(".//w:r/w:rPr", NS))
    p_pr = target.find("w:pPr", NS) if target.tag == _qn(W_NS, "p") else None
    for child in list(target):
        if child is not p_pr:
            target.remove(child)

    old_tokens = _WORD_SPLIT_RE.findall(old_txt)
    new_tokens = _WORD_SPLIT_RE.findall(new_txt)
    sm = difflib.SequenceMatcher(a=old_tokens, b=new_tokens, autojunk=False)
    for op, a1, a2, b1, b2 in sm.get_opcodes():
        if op == "equal":
            for run in _build_text_runs("".join(old_tokens[a1:a2]), r_pr):
                target.append(run)
        else:
            if a2 > a1:
                target.append(_make_del_element("".join(old_tokens[a1:a2]), r_pr, rev_counter, author, timestamp))
                stats["deletions"] += 1
            if b2 > b1:
                target.append(_make_ins_element("".join(new_tokens[b1:b2]), r_pr, rev_counter, author, timestamp))
                stats["insertions"] += 1


def _mark_entire_paragraph_inserted(
    p: ET.Element,
    rev_counter: List[int],
    stats: Dict[str, int],
    author: str,
    timestamp: str,
) -> None:
    txt = _diff_text_of(p)
    if not txt or p.findall(".//w:sdt", NS):
        return
    r_pr = _clean_run_props(p.find("w:r/w:rPr", NS))
    p_pr = p.find("w:pPr", NS)
    for child in list(p):
        if child is not p_pr:
            p.remove(child)
    p.append(_make_ins_element(txt, r_pr, rev_counter, author, timestamp))
    stats["insertions"] += 1


def _make_ins_element(
    text: str,
    r_pr: Optional[ET.Element],
    rev_counter: List[int],
    author: str,
    timestamp: str,
) -> ET.Element:
    ins = ET.Element(_qn(W_NS, "ins"), {
        _qn(W_NS, "id"): str(rev_counter[0]),
        _qn(W_NS, "author"): author,
        _qn(W_NS, "date"): timestamp,
    })
    rev_counter[0] += 1
    for run in _build_text_runs(text, r_pr):
        ins.append(run)
    return ins


def _make_del_element(
    text: str,
    r_pr: Optional[ET.Element],
    rev_counter: List[int],
    author: str,
    timestamp: str,
) -> ET.Element:
    dele = ET.Element(_qn(W_NS, "del"), {
        _qn(W_NS, "id"): str(rev_counter[0]),
        _qn(W_NS, "author"): author,
        _qn(W_NS, "date"): timestamp,
    })
    rev_counter[0] += 1
    lines = str(text or "").split("\n")
    for idx, line in enumerate(lines):
        r = ET.SubElement(dele, _qn(W_NS, "r"))
        if r_pr is not None:
            r.append(copy.deepcopy(r_pr))
        if idx > 0:
            ET.SubElement(r, _qn(W_NS, "br"))
        dt = ET.SubElement(r, _qn(W_NS, "delText"))
        if line.startswith(" ") or line.endswith(" ") or "  " in line:
            dt.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        dt.text = line
    return dele


# ---------------------------------------------------------------------- XML / ZIP plumbing

MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
_SETTINGS_TAIL_LOCAL_NAMES = frozenset({
    "hdrShapeDefaults", "footnotePr", "endnotePr", "compat", "docVars",
    "rsids", "mathPr", "themeFontLang", "clrSchemeMapping", "docId",
})


def _register_all_namespaces(xml_bytes: bytes) -> None:
    for _, (prefix, uri) in ET.iterparse(io.BytesIO(xml_bytes), events=("start-ns",)):
        ET.register_namespace(prefix, uri)


def _serialize_xml(root: ET.Element) -> bytes:
    """Serialize `root` while ensuring `mc:Ignorable` lists only bound `xmlns:*` prefixes."""
    raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    ignorable_key = _qn(MC_NS, "Ignorable")
    if ignorable_key in root.attrib:
        bound = set(re.findall(r"\bxmlns:([A-Za-z0-9_.-]+)=", raw.decode("utf-8", errors="ignore")))
        kept = [p for p in root.attrib[ignorable_key].split() if p in bound]
        if kept:
            root.set(ignorable_key, " ".join(kept))
        else:
            del root.attrib[ignorable_key]
        raw = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return raw


def _insert_settings_child_in_schema_order(root: ET.Element, elem: ET.Element, *, before_update_fields: bool = False) -> None:
    tail_names = set(_SETTINGS_TAIL_LOCAL_NAMES)
    if before_update_fields:
        tail_names.add("updateFields")
    for idx, child in enumerate(list(root)):
        local = child.tag.split("}")[-1]
        if local in tail_names:
            root.insert(idx, elem)
            return
    root.append(elem)


def _enable_update_fields(settings_xml: bytes) -> bytes:
    _register_all_namespaces(settings_xml)
    root = ET.fromstring(settings_xml)
    if root.find("w:updateFields", NS) is None:
        uf = ET.Element(_qn(W_NS, "updateFields"))
        uf.set(_qn(W_NS, "val"), "true")
        _insert_settings_child_in_schema_order(root, uf)
    return _serialize_xml(root)


def _enable_track_revisions(settings_xml: bytes) -> bytes:
    _register_all_namespaces(settings_xml)
    root = ET.fromstring(settings_xml)
    if root.find("w:trackRevisions", NS) is None:
        tr = ET.Element(_qn(W_NS, "trackRevisions"))
        _insert_settings_child_in_schema_order(root, tr, before_update_fields=True)
    return _serialize_xml(root)


def _read_zip_entries(source: Union[str, Path, bytes]) -> Dict[str, bytes]:
    buf = io.BytesIO(source) if isinstance(source, bytes) else source
    with zipfile.ZipFile(buf, "r") as zf:
        return {name: zf.read(name) for name in zf.namelist()}


def _pack_zip_entries(entries: Dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(entries):
            zi = zipfile.ZipInfo(name, date_time=FIXED_ZIP_TIMESTAMP)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(zi, entries[name])
    return out.getvalue()


def _atomic_write_bytes(target: Path, payload: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp_docx_", suffix=".docx")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        Path(tmp_name).unlink(missing_ok=True)
        raise
