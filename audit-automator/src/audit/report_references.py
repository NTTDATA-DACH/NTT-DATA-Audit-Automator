# src/audit/report_references.py
"""Deterministic Chapter 7 reference binding, centralization, and report validation.

Detailed deviation and recommendation descriptions live exclusively in Chapter 7.2.
Sections outside Chapter 7 carry concise evidence-based assessments plus structured
`findingReferences` pointing to Chapter 7.2 IDs. Validation and ID renumbering are
strictly scoped to reference-bearing report fields so customer text, asset identifiers
('Raum E-02', 'AS-400', 'M365 E-5'), group names ('AG-ISMS') and document filenames in
Chapter 7.1 are never rewritten or falsely rejected.
"""
import re
from typing import Any, Dict, Iterable, List, Optional

FINDINGS_TABLES = {
    "AS": "schwerwiegendeAbweichungen",
    "AG": "geringfuegigeAbweichungen",
    "E": "empfehlungen",
}
DESCRIPTION_COLUMNS = ("Beschreibung der Abweichung", "Beschreibung der Empfehlung")

ID_RE = re.compile(r"(?<![\w-])(?:AG|AS|E)-\d+(?![\w-])")
# Embedded references inside Chapter 7.2 descriptions ("siehe AG-190", "vgl. E-02"), avoiding
# false matches on customer room/system identifiers mentioned in a finding's evidence text.
CHAPTER_7_EMBEDDED_REF_RE = re.compile(
    r"(?i:(?<=\bsiehe\s)|(?<=\bvgl\.\s)|(?<=\bvgl\s))(?P<id>(?:AG|AS|E)-\d+)(?![\w-])"
)
# Explicit Chapter 7 reference clauses inside prose / assessment text, keeping customer asset
# or room tokens ("Raum E-02", "AS-400", "M365 E-5") in the surrounding prose untouched.
PROSE_REF_CLAUSE_RE = re.compile(
    r"^\s*\[(?P<lead>(?:AG|AS|E)-\d+)\]"
    r"|(?i:\b(?:Abweichungen|Empfehlungen):\s*(?:siehe\s+Kapitel\s+7(?:\.2)?\s*\((?P<parens>[^)]*)\)|(?P<labelled>(?:(?:AG|AS|E)-\d+(?:\s*(?:,|und|sowie|/)\s*)?)+)))"
    r"|(?i:\bsiehe\s+Kapitel\s+7(?:\.2)?\s*\((?P<kparens>[^)]*)\))"
    r"|(?i:\b(?:siehe|vgl\.?)\s+(?P<inline>(?:(?:AG|AS|E)-\d+(?:\s*(?:,|und|sowie|/)\s*)?)+))"
)
LEGACY_RE = re.compile(r"^\[(AG|AS|E)\]\s*(.*)$", re.DOTALL)

_BRACKETED_TOKEN_RE = re.compile(r"\[(?:AG|AS|E)-[^\]]*\]")
_DIGIT_SUFFIX_INVALID_RE = re.compile(r"(?<![\w-])(?:AG|AS|E)-\d+[A-Za-z_][\w-]*(?![\w-])")
_CONTEXT_INVALID_RE = re.compile(
    r"(?i:(?:\bsiehe|\bvgl\.?|Abweichungen:|Empfehlungen:)\s*(?:Kapitel\s+7(?:\.2)?\s*\()?\s*)"
    r"((?:AG|AS|E)-[A-Za-z_][\w-]*)(?![\w-])"
)

# Pure factual questions (Grundsatz 5) where 'Nein' is a normal factual answer rather than a
# failed compliance criterion.
_FACTUAL_QUESTION_SNIPPETS = (
    "mehr als drei schutzbedarfskategorien",
    "gibt es benutzerdefinierte bausteine",
    "gab es im vorhergehenden audit",
    "liegen änderungen am informationsverbund vor",
    "erfordern die änderungen am informationsverbund eine rezertifizierung",
    "wurde ein voraudit durchgeführt",
    "zielobjekte mit einem schutzbedarf 'hoch' oder 'sehr hoch'",
)


def canonical_id(value: str) -> str:
    category, number = value.split("-", 1)
    return f"{category}-{int(number)}"


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", str(text or "").casefold()))


def extract_prose_reference_ids(text: str) -> List[str]:
    """Extract Chapter 7 IDs only from explicit reference clauses, ignoring asset/room tokens."""
    found: List[str] = []
    for match in PROSE_REF_CLAUSE_RE.finditer(str(text or "")):
        segment = next((v for v in match.groups() if v is not None), "")
        for token in ID_RE.findall(segment):
            if token not in found:
                found.append(token)
    return found


def remap_prose_reference_ids(text: str, replacer) -> str:
    """Apply `replacer(id_str) -> new_id_str` only inside explicit reference clauses of `text`."""
    def replace_clause(match: re.Match) -> str:
        clause = match.group(0)
        mapped: List[str] = []

        def sub_one(id_match: re.Match) -> str:
            new_val = replacer(id_match.group(0))
            mapped.append(new_val)
            return new_val

        rewritten = ID_RE.sub(sub_one, clause)
        # Deduplicate parenthesised lists when several E IDs fold into one AG-01.
        if match.group("parens") is not None or match.group("kparens") is not None:
            unique = list(dict.fromkeys(mapped))
            rewritten = re.sub(r"\([^)]*\)", f"({', '.join(unique)})", rewritten, count=1)
        return rewritten

    return PROSE_REF_CLAUSE_RE.sub(replace_clause, str(text or ""))


def malformed_reference_tokens(text: str) -> List[str]:
    """Tokens in a reference-bearing field that look like broken Chapter 7 IDs."""
    bad: List[str] = []
    for token in _BRACKETED_TOKEN_RE.findall(text):
        if not ID_RE.fullmatch(token.strip("[]").strip()):
            bad.append(token)
    for token in _DIGIT_SUFFIX_INVALID_RE.findall(text):
        if token not in bad:
            bad.append(token)
    for match in _CONTEXT_INVALID_RE.finditer(text):
        token = match.group(1)
        if not ID_RE.fullmatch(token) and token not in bad:
            bad.append(token)
    return bad


def finding_entries(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Map canonical Chapter 7.2 ID -> row; raise on malformed or duplicate IDs."""
    entries: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    for category, table in FINDINGS_TABLES.items():
        for row in tables.get(table, {}).get("table", {}).get("rows", []):
            value = row.get("Nummer")
            if not isinstance(value, str) or not ID_RE.fullmatch(value.strip()) or not value.strip().startswith(category + "-"):
                errors.append(f"Invalid Chapter 7 ID {value!r} in {table}")
                continue
            key = canonical_id(value.strip())
            if key in entries:
                errors.append(f"Duplicate Chapter 7 ID: {value}")
            entries[key] = row
    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))
    return entries


def is_compliance_question(item: Dict[str, Any]) -> bool:
    """True for boolean compliance questions; False for date fields and pure factual questions."""
    if not isinstance(item, dict) or item.get("type") != "question":
        return False
    if item.get("answerType") == "date":
        return False
    q_text = str(item.get("questionText") or "").strip().lower()
    return not any(snippet in q_text for snippet in _FACTUAL_QUESTION_SNIPPETS)


def fallback_assessment(content: list) -> str:
    """Evidence-bounded fallback assessment derived only from compliance questions."""
    questions = [item for item in (content or []) if is_compliance_question(item)]
    answers = [item.get("answer") for item in questions]
    positive = sum(answer is True for answer in answers)
    negative = sum(answer is False for answer in answers)
    parts: List[str] = []
    if positive:
        parts.append(f"{positive} von {len(answers)} Prüfkriterien sind anhand der vorliegenden Nachweise bestätigt.")
    elif answers and negative == len(answers):
        parts.append("Die geprüften Kriterien sind anhand der vorliegenden Nachweise nicht erfüllt.")
    if not answers or any(answer is None for answer in answers):
        parts.append("Für eine vollständige Bewertung reichen die vorliegenden Nachweise nicht aus.")
    return " ".join(parts)


def reference_text(ids: Iterable[str]) -> str:
    unique_ids = list(dict.fromkeys(ids))
    deviations = [value for value in unique_ids if not value.startswith("E-")]
    recommendations = [value for value in unique_ids if value.startswith("E-")]
    parts: List[str] = []
    if deviations:
        parts.append(f"Abweichungen: siehe Kapitel 7.2 ({', '.join(deviations)}).")
    elif recommendations:
        parts.append("Diese Feststellung ist eine Empfehlung, keine Abweichung.")
    if recommendations:
        parts.append(f"Empfehlungen: siehe Kapitel 7.2 ({', '.join(recommendations)}).")
    return " ".join(parts)


def summary_reference_text(ids: Iterable[str]) -> str:
    """Reference suffix for summary Vota (without 'Diese Feststellung ist ...' wording)."""
    unique_ids = list(dict.fromkeys(ids))
    deviations = [value for value in unique_ids if not value.startswith("E-")]
    recommendations = [value for value in unique_ids if value.startswith("E-")]
    parts: List[str] = []
    if deviations:
        parts.append(f"Abweichungen: siehe Kapitel 7.2 ({', '.join(deviations)}).")
    if recommendations:
        parts.append(f"Empfehlungen: siehe Kapitel 7.2 ({', '.join(recommendations)}).")
    return " ".join(parts)


def update_reference_text(text: str, ids: List[str], *, summary: bool = False) -> str:
    """Refresh generated category labels when findings are regraded or consolidated."""
    pattern = r"(?:Abweichungen|Empfehlungen): siehe Kapitel 7\.2 \([^)]*\)\."
    if re.search(pattern, text):
        base = re.sub(pattern, "", text)
        base = base.replace("Diese Feststellung ist eine Empfehlung, keine Abweichung.", "").strip()
        suffix = summary_reference_text(ids) if summary else reference_text(ids)
        return " ".join(filter(None, (base, suffix)))
    return text


def is_reference_prose_item(chapter: str, item: Dict[str, Any]) -> bool:
    """True when a prose content item carries audit conclusions/references rather than metadata."""
    if chapter in ("titlePage", "allgemeines", "erstellungEinesPruefplans", "anhang"):
        return False
    label = str(item.get("label") or "").strip().lower()
    if label.startswith("datum der letzten managementbewertung"):
        return False
    return True


def attach_summary_references(item: Dict[str, Any], ids: List[str]) -> None:
    """Attach scoped Chapter 7 IDs to a summary prose item and ensure they appear in its text."""
    unique_ids = list(dict.fromkeys(i for i in ids if i))
    if not unique_ids:
        return
    text = str(item.get("text") or "").strip()
    if not text:
        return
    visible = extract_prose_reference_ids(text)
    missing = [i for i in unique_ids if i not in visible]
    if missing:
        suffix = summary_reference_text(missing)
        text = f"{text} {suffix}".strip()
    all_refs = list(dict.fromkeys([*extract_prose_reference_ids(text), *unique_ids]))
    still_missing = [i for i in all_refs if i not in extract_prose_reference_ids(text)]
    if still_missing:
        text = f"{text} {summary_reference_text(still_missing)}".strip()
    item["text"] = text
    item["findingReferences"] = list(dict.fromkeys(extract_prose_reference_ids(text)))


def centralize_findings(report: Dict[str, Any]) -> None:
    """Resolve legacy category/text findings, collapse multi-finding slots, and strip detail outside Chapter 7."""
    entries = finding_entries(report)
    descriptions = []
    for row in entries.values():
        description = next((str(row[column]) for column in DESCRIPTION_COLUMNS if row.get(column)), "")
        descriptions.append((row["Nummer"], description))

    def replace_copied_detail(text: str) -> str:
        for value, description in sorted(descriptions, key=lambda pair: len(pair[1]), reverse=True):
            if not description:
                continue
            if normalized(text) == normalized(description):
                text = f"siehe Kapitel 7.2 ({value})"
                continue
            if len(normalized(description)) >= 20:
                pattern = r"\s+".join(re.escape(part) for part in description.split())
                text = re.sub(pattern, f"siehe Kapitel 7.2 ({value})", text, flags=re.IGNORECASE)
            # Also replace verbatim long sentences (>= 40 chars normalised) copied by summary calls.
            for sentence in re.split(r"(?<=[.!?])\s+", description):
                if len(normalized(sentence)) >= 40:
                    sent_pattern = r"\s+".join(re.escape(part) for part in sentence.split())
                    text = re.sub(sent_pattern, f"siehe Kapitel 7.2 ({value}).", text, flags=re.IGNORECASE)
        return text

    def resolve_finding_item(node: Dict[str, Any], content: list) -> None:
        text = node.get("findingText")
        match = LEGACY_RE.match(text) if isinstance(text, str) else None
        if match:
            category, description = match.groups()
            targets = [
                value for value, detail in descriptions
                if value.startswith(category + "-") and normalized(detail) == normalized(description)
            ]
            if not targets:
                raise ValueError(f"Report reference validation failed: no Chapter 7 target for {text!r}")
            assessment = node.pop("assessment", "") or fallback_assessment(content)
            node["findingReferences"] = list(dict.fromkeys(targets))
            node["findingText"] = " ".join(filter(None, (assessment, reference_text(node["findingReferences"]))))
        elif "findingReferences" in node and isinstance(text, str):
            node.pop("assessment", None)
            node["findingText"] = replace_copied_detail(text)

    def collapse_content_findings(content: list) -> None:
        resolved_indices = [
            idx for idx, item in enumerate(content)
            if isinstance(item, dict) and item.get("type") == "finding" and item.get("findingReferences")
        ]
        if len(resolved_indices) <= 1:
            return
        combined_refs: List[str] = []
        assessments: List[str] = []
        pattern = r"(?:Abweichungen|Empfehlungen): siehe Kapitel 7\.2 \([^)]*\)\."
        for idx in resolved_indices:
            item = content[idx]
            for ref in item.get("findingReferences") or []:
                if ref not in combined_refs:
                    combined_refs.append(ref)
            raw = re.sub(pattern, "", str(item.get("findingText") or ""))
            raw = raw.replace("Diese Feststellung ist eine Empfehlung, keine Abweichung.", "").strip()
            if raw and raw not in assessments:
                assessments.append(raw)
        assessment = " ".join(assessments) or fallback_assessment(content)
        primary = dict(content[resolved_indices[0]])
        primary["label"] = "Feststellung:"
        primary["findingReferences"] = combined_refs
        primary["findingText"] = " ".join(filter(None, (assessment, reference_text(combined_refs))))
        first_idx = resolved_indices[0]
        drop = set(resolved_indices[1:])
        content[:] = [
            (primary if idx == first_idx else item)
            for idx, item in enumerate(content)
            if idx not in drop
        ]

    def walk(node: Any, chapter: str, content: Optional[list] = None) -> None:
        if isinstance(node, dict):
            local_content = node.get("content") if isinstance(node.get("content"), list) else content
            if isinstance(node.get("findingText"), str):
                resolve_finding_item(node, local_content or [])
            elif node.get("type") == "prose" and isinstance(node.get("text"), str) and is_reference_prose_item(chapter, node):
                node["text"] = replace_copied_detail(node["text"])
                if "findingReferences" in node:
                    refs = list(dict.fromkeys([*node["findingReferences"], *extract_prose_reference_ids(node["text"])]))
                    attach_summary_references(node, refs)
            if chapter == "gesamtvotum" and isinstance(node.get("gesamteinschaetzung"), str):
                node["gesamteinschaetzung"] = replace_copied_detail(node["gesamteinschaetzung"])
            for key, value in list(node.items()):
                if key in ("table", "dokuAntragsteller"):
                    continue
                walk(value, chapter, local_content)
            if isinstance(node.get("content"), list):
                collapse_content_findings(node["content"])
        elif isinstance(node, list):
            for item in node:
                walk(item, chapter, content)

    root = report["bsiAuditReport"]
    for chapter, content in root.items():
        if chapter not in ("titlePage", "allgemeines", "erstellungEinesPruefplans", "anhang"):
            walk(content, chapter)


def validate_report_references(
    report: Dict[str, Any],
    expected_section_refs: Optional[Dict[str, List[str]]] = None,
) -> None:
    """Deterministically verify Chapter 7 ID uniqueness, reference integrity, and detail exclusivity."""
    entries = finding_entries(report)
    errors: List[str] = []
    descriptions = set()
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]

    for table in FINDINGS_TABLES.values():
        rows = tables.get(table, {}).get("table", {}).get("rows", [])
        for idx, row in enumerate(rows):
            row_path = f"bsiAuditReport.anhang.abweichungenUndEmpfehlungen.{table}.table.rows[{idx}]"
            status_text = row.get("Status")
            if isinstance(status_text, str):
                for bad in malformed_reference_tokens(status_text):
                    errors.append(f"Invalid reference {bad} at {row_path}.Status")
                for ref in ID_RE.findall(status_text):
                    if canonical_id(ref) not in entries:
                        errors.append(f"Missing Chapter 7 ID {ref} at {row_path}.Status")
            for column in DESCRIPTION_COLUMNS:
                if row.get(column):
                    detail = str(row[column])
                    descriptions.add(normalized(detail))
                    descriptions.update(
                        normalized(sentence) for sentence in re.split(r"[.!?]\s+", detail)
                        if len(normalized(sentence)) >= 40
                    )
                    for match in CHAPTER_7_EMBEDDED_REF_RE.finditer(detail):
                        ref = match.group("id")
                        if canonical_id(ref) not in entries:
                            errors.append(f"Missing Chapter 7 ID {ref} at {row_path}.{column}")

    def check_no_duplicated_detail(text: str, path: str) -> None:
        norm = normalized(text)
        if any(detail == norm or (len(detail) >= 20 and f" {detail} " in f" {norm} ")
               for detail in descriptions if detail):
            errors.append(f"Duplicated Chapter 7 description at {path}")

    def check_reference_string(text: str, path: str, *, prose_clauses_only: bool = True, summary: bool = False) -> None:
        for token in malformed_reference_tokens(text):
            errors.append(f"Invalid reference {token} at {path}")
        found_ids = extract_prose_reference_ids(text) if prose_clauses_only else ID_RE.findall(text)
        for value in found_ids:
            if canonical_id(value) not in entries:
                errors.append(f"Missing Chapter 7 ID {value} at {path}")
        if prose_clauses_only and found_ids and all(canonical_id(v) in entries for v in found_ids):
            canonical_refs = list(dict.fromkeys(entries[canonical_id(v)]["Nummer"] for v in found_ids))
            if update_reference_text(text, canonical_refs, summary=summary) != text:
                errors.append(f"Inconsistent reference categories at {path}")
        if LEGACY_RE.match(text):
            errors.append(f"Unresolved finding at {path}")
        check_no_duplicated_detail(text, path)

    def check_structured_references(node: Dict[str, Any], text_field: str, path: str, *, summary: bool) -> None:
        refs = node["findingReferences"]
        text = str(node.get(text_field, ""))
        visible = extract_prose_reference_ids(text)
        if (not isinstance(refs, list)
                or any(not isinstance(ref, str) or not ID_RE.fullmatch(ref) for ref in refs)
                or len(refs) != len(set(refs))
                or {canonical_id(r) for r in refs} != {canonical_id(v) for v in visible}):
            errors.append(f"Inconsistent finding references at {path}")
            return
        canonical_refs = [entries[canonical_id(r)]["Nummer"] for r in refs if canonical_id(r) in entries]
        if len(canonical_refs) == len(refs) and update_reference_text(text, canonical_refs, summary=summary) != text:
            errors.append(f"Inconsistent reference categories at {path}")

    def walk(node: Any, path: str, chapter: str) -> None:
        if isinstance(node, dict):
            for key in DESCRIPTION_COLUMNS:
                if key in node:
                    errors.append(f"Detailed description field outside Chapter 7 at {path}.{key}")

            if isinstance(node.get("findingText"), str):
                check_reference_string(node["findingText"], f"{path}.findingText", prose_clauses_only=True, summary=False)
                if "findingReferences" in node:
                    check_structured_references(node, "findingText", path, summary=False)
                return

            if node.get("type") == "prose" and isinstance(node.get("text"), str):
                if is_reference_prose_item(chapter, node):
                    check_reference_string(node["text"], f"{path}.text", prose_clauses_only=True, summary=True)
                    if "findingReferences" in node:
                        check_structured_references(node, "text", path, summary=True)
                return

            if "findingReferences" in node:
                errors.append(f"Inconsistent finding references at {path}")

            for key, value in node.items():
                if key == "table":
                    continue
                field_path = f"{path}.{key}"
                if key == "gesamteinschaetzung" and isinstance(value, str):
                    check_reference_string(value, field_path, prose_clauses_only=True, summary=True)
                elif key == "abweichungen" and isinstance(value, str):
                    check_reference_string(value, field_path, prose_clauses_only=False, summary=False)
                elif key == "auditfeststellung" and isinstance(value, str):
                    check_no_duplicated_detail(value, field_path)
                elif isinstance(value, (dict, list)):
                    walk(value, field_path, chapter)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                if isinstance(value, (dict, list)):
                    walk(value, f"{path}[{index}]", chapter)

    for chapter, content in report["bsiAuditReport"].items():
        if chapter in ("titlePage", "allgemeines", "erstellungEinesPruefplans", "anhang"):
            continue
        walk(content, f"bsiAuditReport.{chapter}", chapter)

    if expected_section_refs:
        for target_path, expected_ids in expected_section_refs.items():
            if not expected_ids:
                continue
            container = _get_by_path(report, f"{target_path}.content")
            if not isinstance(container, list):
                continue
            collected: List[str] = []
            for item in container:
                if isinstance(item, dict):
                    for ref in item.get("findingReferences") or []:
                        if isinstance(ref, str) and ID_RE.fullmatch(ref):
                            collected.append(canonical_id(ref))
            expected_canonical = {canonical_id(i) for i in expected_ids if ID_RE.fullmatch(i)}
            if not expected_canonical.issubset(set(collected)):
                missing = sorted(expected_canonical - set(collected))
                errors.append(f"Missing expected section references {missing} at {target_path}")

    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))


def _get_by_path(data: Dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current
