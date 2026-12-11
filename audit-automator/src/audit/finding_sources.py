# src/audit/finding_sources.py
"""Provenance of audit findings: subchapter numbers and summary scopes.

Every titled section in `master_report_template.json` is numbered by its position among
its titled siblings, matching the Muster-Auditbericht numbering. Recording `(stage, source_key)`
and the derived `source_chapter` ('3.3.2', '3.6.1', '5.6.1') on each finding in
`all_findings.json` gives Chapter 7.2 exact subchapter provenance and lets `ReportGenerator`
deterministically bind section findings and summary Vota to their Chapter 7 IDs.
"""
from functools import lru_cache
from typing import Any, Dict, Iterable, Tuple

from src.assets_loader import load_asset_json

TEMPLATE_PATH = "assets/json/master_report_template.json"

# Chapter-3 summary task key -> the Chapter-3 section keys whose findings it summarises.
CHAPTER_3_SUMMARY_SCOPES: Dict[str, Tuple[str, ...]] = {
    "ergebnisDerStrukturanalyse": (
        "definitionDesInformationsverbundes",
        "bereinigterNetzplan",
        "listeDerGeschaeftsprozesse",
        "listeDerAnwendungen",
        "listeDerItSysteme",
        "listeDerRaeumeGebaeudeStandorte",
        "listeDerKommunikationsverbindungen",
        "stichprobenDokuStrukturanalyse",
        "listeDerDienstleister",
    ),
    "ergebnisDerSchutzbedarfsfeststellung": (
        "definitionDerSchutzbedarfskategorien",
        "schutzbedarfGeschaeftsprozesse",
        "schutzbedarfAnwendungen",
        "schutzbedarfItSysteme",
        "schutzbedarfRaeume",
        "schutzbedarfKommunikationsverbindungen",
        "stichprobenDokuSchutzbedarf",
    ),
    "ergebnisDerModellierung": (
        "modellierungDesInformationsverbundesA3",
        "modellierungsdetails",
    ),
    "ergebnisItGrundschutzCheck": (
        "detailsZumItGrundschutzCheck",
        "benutzerdefinierteBausteine",
    ),
    "risikoanalyse": (
        "risikoanalyseA5",
    ),
    "realisierungsplan": (
        "realisierungsplanA6",
    ),
    "ergebnisDerDokumentenpruefung": (
        "aktualitaetDerReferenzdokumente",
        "sicherheitsleitlinieUndRichtlinienInA0",
        "definitionDesInformationsverbundes",
        "bereinigterNetzplan",
        "listeDerGeschaeftsprozesse",
        "listeDerAnwendungen",
        "listeDerItSysteme",
        "listeDerRaeumeGebaeudeStandorte",
        "listeDerKommunikationsverbindungen",
        "stichprobenDokuStrukturanalyse",
        "listeDerDienstleister",
        "definitionDerSchutzbedarfskategorien",
        "schutzbedarfGeschaeftsprozesse",
        "schutzbedarfAnwendungen",
        "schutzbedarfItSysteme",
        "schutzbedarfRaeume",
        "schutzbedarfKommunikationsverbindungen",
        "stichprobenDokuSchutzbedarf",
        "modellierungDesInformationsverbundesA3",
        "modellierungsdetails",
        "detailsZumItGrundschutzCheck",
        "benutzerdefinierteBausteine",
        "risikoanalyseA5",
        "realisierungsplanA6",
    ),
}


@lru_cache(maxsize=None)
def _chapter_sections() -> Dict[str, Dict[str, str]]:
    """Chapter number -> {section key -> subchapter number} over that chapter's subtree."""
    root = load_asset_json(TEMPLATE_PATH)["bsiAuditReport"]
    chapters: Dict[str, Dict[str, str]] = {}

    def walk(node: Dict[str, Any], prefix: str, index: Dict[str, str]) -> None:
        number = 0
        for key, child in node.items():
            if isinstance(child, dict) and "title" in child:
                number += 1
                child_number = str(child.get("subchapterNumber") or f"{prefix}.{number}")
                index.setdefault(key, child_number)
                walk(child, child_number, index)

    chapter = 0
    for child in root.values():
        if isinstance(child, dict) and "title" in child:
            chapter += 1
            raw_num = str(child.get("chapterNumber") or str(chapter)).rstrip(".")
            index: Dict[str, str] = {}
            walk(child, raw_num, index)
            chapters[raw_num] = index
    return chapters


def section_number(stage_name: str, key_path: Iterable[str]) -> str:
    """The subchapter a finding stems from: '3.3.2' for Chapter-3's 'bereinigterNetzplan'."""
    chapter = stage_name.replace("Chapter-", "")
    sections = _chapter_sections().get(chapter, {})
    for key in reversed(list(key_path)):
        if key in sections:
            return sections[key]
    return chapter


def source_key(key_path: Iterable[str]) -> str:
    """The dotted key path of a section in its stage result, as stored with the finding."""
    return ".".join(key_path)


def format_finding_description(finding: Dict[str, Any]) -> str:
    """Canonical Chapter 7.2 description string, folding in optional `title` and `source_ref` once.

    Shared by `AuditController._process_new_finding` and `ReportGenerator._finding_text` so
    `all_findings.json` and section-level provenance binding always compare identical strings.
    """
    description = str(finding.get("description") or "").strip()
    title = str(finding.get("title") or "").strip()
    source_ref = str(finding.get("source_ref") or "").strip()
    if title and title.casefold() not in description.casefold():
        description = f"{title}: {description}" if description else title
    if source_ref and source_ref not in description:
        description = f"{description} (Fundstelle: {source_ref})" if description else f"Fundstelle: {source_ref}"
    return description
