# src/audit/finding_sources.py
"""Where a finding comes from and how the chapters name it.

The full text of a finding lives in the tables of chapter 7.2 only. The Feststellung in the
chapter carries its number and a short title ("[AG-3] Netzplan unvollständig"), and the
table's "Quelle (Kapitel)" column names the exact subchapter ("3.3.2") instead of the stage.
The subchapter numbers follow the report template: every titled section is numbered by its
position among its titled siblings, which is how the Muster-Auditbericht numbers them.
"""
from functools import lru_cache
from typing import Any, Dict, Iterable, Optional

from src.assets_loader import load_asset_json
from src.tools.sentence_split import split_sentences

TEMPLATE_PATH = "assets/json/master_report_template.json"
# A derived short title is cut at a word boundary after this many characters.
SHORT_TITLE_MAX_CHARS = 100


@lru_cache(maxsize=None)
def _chapter_sections() -> Dict[str, Dict[str, str]]:
    """Chapter number -> {section key -> section number} over that chapter's subtree."""
    root = load_asset_json(TEMPLATE_PATH)["bsiAuditReport"]
    chapters: Dict[str, Dict[str, str]] = {}

    def walk(node: Dict[str, Any], prefix: str, index: Dict[str, str]) -> None:
        number = 0
        for key, child in node.items():
            if isinstance(child, dict) and "title" in child:
                number += 1
                child_number = f"{prefix}.{number}"
                index.setdefault(key, child_number)
                walk(child, child_number, index)

    chapter = 0
    for child in root.values():
        if isinstance(child, dict) and "title" in child:
            chapter += 1
            index: Dict[str, str] = {}
            walk(child, str(chapter), index)
            chapters[str(chapter)] = index
    return chapters


def section_number(stage_name: str, key_path: Iterable[str]) -> str:
    """The subchapter a finding stems from: '3.3.2' for Chapter-3's 'bereinigterNetzplan'.

    The deepest key of the finding's path in the stage result that names a section of the
    stage's chapter decides; without one, the chapter number itself is the source.
    """
    chapter = stage_name.replace("Chapter-", "")
    sections = _chapter_sections().get(chapter, {})
    for key in reversed(list(key_path)):
        if key in sections:
            return sections[key]
    return chapter


def short_title(finding: Dict[str, Any]) -> str:
    """The finding's short title, or its first sentence (cut to length) when it has none."""
    title = " ".join(str(finding.get("short_title") or "").split())
    if title:
        return title
    sentences = split_sentences(str(finding.get("description") or ""))
    text = sentences[0] if sentences else ""
    if len(text) <= SHORT_TITLE_MAX_CHARS:
        return text
    cut = text[:SHORT_TITLE_MAX_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{cut} …"


def source_key(key_path: Iterable[str]) -> str:
    """The dotted key path of a section in its stage result, as stored with the finding."""
    return ".".join(key_path)


def feststellung_reference(finding_id: Optional[str], finding: Dict[str, Any]) -> str:
    """'[AG-3] <short title>': what a chapter's Feststellung item says about a finding."""
    return f"[{finding_id}] {short_title(finding)}"
