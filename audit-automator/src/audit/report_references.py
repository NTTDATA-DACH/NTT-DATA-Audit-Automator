# src/audit/report_references.py
"""Deterministic Chapter 7 reference binding, centralization, and report validation.

Detailed deviation and recommendation descriptions live exclusively in Chapter 7.2.
Sections outside Chapter 7 carry concise evidence-based assessments plus structured
`findingReferences` pointing to Chapter 7.2 IDs. Validation and ID renumbering are
strictly scoped to reference-bearing report fields so customer text, asset identifiers
('Raum E-02', 'AS-400', 'M365 E-5'), group names ('AG-ISMS') and document filenames in
Chapter 7.1 are never rewritten or falsely rejected.
"""
import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

FINDINGS_TABLES = {
    "AS": "schwerwiegendeAbweichungen",
    "AG": "geringfuegigeAbweichungen",
    "E": "empfehlungen",
}
DESCRIPTION_COLUMNS = ("Beschreibung der Abweichung", "Beschreibung der Empfehlung")
PREVIOUS_SOURCE_PREFIX = "Previous Audit"

ID_RE = re.compile(r"(?<![\w-])(?:AG|AS|E)-\d+(?![\w-])")
# Embedded references inside Chapter 7.2 descriptions ("siehe AG-190", "vgl. E-02"), avoiding
# false matches on customer room/system identifiers mentioned in a finding's evidence text.
CHAPTER_7_EMBEDDED_REF_RE = re.compile(
    r"(?i:(?<=\bsiehe\s)|(?<=\bvgl\.\s)|(?<=\bvgl\s))(?P<id>(?:AG|AS|E)-\d+)(?![\w-])"
)
# Reference clauses inside prose / assessment text. Two kinds:
#   * explicit ('lead', 'parens', 'kparens'): a "[AG-1]" prefix or a "Kapitel 7.2 (...)" clause.
#     Only the pipeline and the editor write these, so every ID in them must exist.
#   * loose ('labelled', 'inline'): "siehe AG-3", "Abweichungen: AG-1, AG-2". Free text can read
#     the same way ("siehe E-02 im Gebäudeplan"), so an ID here counts as a reference only when
#     Chapter 7.2 holds it; anything else is customer text and stays untouched.
PROSE_REF_CLAUSE_RE = re.compile(
    r"^\s*\[(?P<lead>(?:AG|AS|E)-\d+)\]"
    r"|(?i:\b(?:Abweichungen|Empfehlungen):\s*(?:siehe\s+Kapitel\s+7(?:\.2)?\s*\((?P<parens>[^)]*)\)|(?P<labelled>(?:(?:AG|AS|E)-\d+(?![\w-])(?:\s*(?:,|und|sowie|/)\s*)?)+)))"
    r"|(?i:\bsiehe\s+Kapitel\s+7(?:\.2)?\s*\((?P<kparens>[^)]*)\))"
    r"|(?i:\b(?:siehe|vgl\.?)\s+(?P<inline>(?:(?:AG|AS|E)-\d+(?![\w-])(?:\s*(?:,|und|sowie|/)\s*)?)+))"
)
_EXPLICIT_GROUPS = ("lead", "parens", "kparens")
LEGACY_RE = re.compile(r"^\[(AG|AS|E)\]\s*(.*)$", re.DOTALL)

GENERATED_CLAUSE_RE = re.compile(r"(Abweichungen|Empfehlungen): siehe Kapitel 7\.2 \(([^)]*)\)\.")
RECOMMENDATION_ONLY_SENTENCE = "Diese Feststellung ist eine Empfehlung, keine Abweichung."
# A broken ID is only an error where an ID has to stand: inside a "Kapitel 7.2 (...)" clause or
# as the "[...]" prefix of a Feststellung. Words such as "E-Mail-Richtlinie", "AG-ISMS" or
# "Raum E-02a" anywhere else are ordinary text.
_CLAUSE_PARENS_RE = re.compile(r"(?i:\bsiehe\s+Kapitel\s+7(?:\.2)?\s*)\(([^)]*)\)")
_CLAUSE_SEPARATOR_RE = re.compile(r"\s*(?:,|;|/|\bund\b|\bsowie\b)\s*")
_LEADING_BRACKET_RE = re.compile(r"^\s*\[((?:AG|AS|E)-[^\]\s]*)\]")
# "E-128 bis E-130", "AG-3 – AG-7": a range names findings it does not list, so it cannot be
# checked or renumbered ID by ID.
FINDING_RANGE_RE = re.compile(r"(?<![\w-])(?:AG|AS|E)-\d+\s*(?:bis|–|—)\s*(?:AG|AS|E)-\d+(?![\w-])")
# The status the finalizer writes when a newer finding supersedes one of the previous audit.
_CLOSED_BY_STATUS_RE = re.compile(r"^\s*Geschlossen, siehe ((?:(?:AG|AS|E)-\d+(?:,\s*)?)+)\s*$")

# Pure factual questions (Grundsatz 5) where 'Nein' is a normal factual answer rather than a
# failed compliance criterion.
_FACTUAL_QUESTION_SNIPPETS = (
    "mehr als drei schutzbedarfskategorien",
    "gibt es benutzerdefinierte bausteine",
    "wurden benutzerdefinierte bausteine erstellt",
    "gab es im vorhergehenden audit",
    "liegen änderungen am informationsverbund vor",
    "erfordern die änderungen am informationsverbund eine rezertifizierung",
    "wurde ein voraudit durchgeführt",
    "zielobjekte mit einem schutzbedarf 'hoch' oder 'sehr hoch'",
    'zielobjekte mit einem schutzbedarf "hoch" oder "sehr hoch"',
    "zielobjekte mit einem schutzbedarf „hoch“ oder „sehr hoch“",
    "bewertung des isms mit hilfe eines reifegradmodells",
    "wurden alle empfehlungen angemessen berücksichtigt",
)

# Compliance questions with inverted polarity ('Nein' = compliant, 'Ja' = deviation).
_INVERTED_COMPLIANCE_SNIPPETS = (
    "sicherheit des informationsverbundes beeinträchtigt",
)


def canonical_id(value: str) -> str:
    category, number = value.split("-", 1)
    return f"{category}-{int(number)}"


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", str(text or "").casefold()))


def detail_fragments(description: str) -> List[str]:
    """Normalised texts of a Chapter 7.2 description that must not reappear outside Chapter 7:
    the whole description and each of its longer sentences. `centralize_findings` replaces
    exactly these and `validate_report_references` rejects exactly these."""
    fragments = [normalized(description)]
    fragments.extend(
        fragment for fragment in (normalized(sentence) for sentence in re.split(r"[.!?]\s+", str(description or "")))
        if len(fragment) >= 40
    )
    return list(dict.fromkeys(fragment for fragment in fragments if fragment))


def replace_word_sequence(text: str, fragment: str, replacement: str) -> str:
    """Replace every occurrence of the normalised word sequence `fragment` in `text`.

    Matching is on words only, as `normalized` sees them, so a copy that differs in
    punctuation, case or spacing is found as well. The punctuation around a match stays, so
    the replacement reads right in the middle of a sentence and at its end."""
    needle = fragment.split()
    if not needle:
        return text
    words = [(match.start(), match.end(), match.group().casefold()) for match in re.finditer(r"\w+", text)]
    # casefold can lengthen a word ('ß' -> 'ss') but never splits one, so positions stay aligned.
    tokens = [word for _, _, word in words]
    out: List[str] = []
    cursor, index = 0, 0
    while index <= len(tokens) - len(needle):
        if tokens[index:index + len(needle)] == needle:
            start, end = words[index][0], words[index + len(needle) - 1][1]
            out.append(text[cursor:start])
            out.append(replacement)
            cursor = end
            index += len(needle)
        else:
            index += 1
    out.append(text[cursor:])
    return "".join(out)


def iter_prose_references(text: str) -> Iterable[Tuple[str, bool]]:
    """(ID, explicit) for every ID-shaped token in a reference clause of `text`, in text order.
    `explicit` is False for the loose forms ('siehe AG-3'), see PROSE_REF_CLAUSE_RE."""
    for match in PROSE_REF_CLAUSE_RE.finditer(str(text or "")):
        name, segment = next(((k, v) for k, v in match.groupdict().items() if v is not None), ("", ""))
        for token in ID_RE.findall(segment):
            yield token, name in _EXPLICIT_GROUPS


def extract_prose_reference_ids(text: str, known: Optional[Iterable[str]] = None) -> List[str]:
    """Chapter 7 IDs referenced by `text`, ignoring asset/room tokens in the surrounding prose.

    With `known` (canonical IDs of Chapter 7.2) a loose mention counts only when that ID
    exists; IDs in explicit clauses always count, so a dangling one is still reported."""
    known_ids = None if known is None else set(known)
    found: List[str] = []
    for token, explicit in iter_prose_references(text):
        if not explicit and known_ids is not None and canonical_id(token) not in known_ids:
            continue
        if token not in found:
            found.append(token)
    return found


def remap_prose_reference_ids(text: str, replacer: Callable[[str, bool], str]) -> str:
    """Apply `replacer(id, explicit) -> new text` inside the reference clauses of `text`.

    The replacer may return several IDs joined by ', ' (a finding split into several) or the
    ID itself to leave a loose mention alone."""
    def replace_clause(match: re.Match) -> str:
        clause = match.group(0)
        explicit = any(match.group(name) is not None for name in _EXPLICIT_GROUPS)
        mapped: List[str] = []

        def sub_one(id_match: re.Match) -> str:
            new_val = replacer(id_match.group(0), explicit)
            mapped.extend(part for part in new_val.split(", ") if part)
            return new_val

        rewritten = ID_RE.sub(sub_one, clause)
        # Deduplicate parenthesised lists when several IDs fold into one.
        if match.group("parens") is not None or match.group("kparens") is not None:
            unique = list(dict.fromkeys(mapped))
            rewritten = re.sub(r"\([^)]*\)", f"({', '.join(unique)})", rewritten, count=1)
        return rewritten

    return PROSE_REF_CLAUSE_RE.sub(replace_clause, str(text or ""))


def malformed_reference_tokens(text: str) -> List[str]:
    """Broken Chapter 7 IDs where an ID has to stand: in a 'Kapitel 7.2 (...)' clause or as
    the '[...]' prefix of a Feststellung."""
    bad: List[str] = []
    lead = _LEADING_BRACKET_RE.match(text)
    if lead and not ID_RE.fullmatch(lead.group(1)):
        bad.append(f"[{lead.group(1)}]")
    for match in _CLAUSE_PARENS_RE.finditer(text):
        for token in _CLAUSE_SEPARATOR_RE.split(match.group(1).strip()):
            if token and not ID_RE.fullmatch(token) and token not in bad:
                bad.append(token)
    return bad


def reference_wording_is_consistent(text: str, known: Optional[Iterable[str]] = None) -> bool:
    """The generated clauses name each ID under the right label: deviations under
    'Abweichungen:', recommendations under 'Empfehlungen:', and the 'keine Abweichung'
    sentence only where no deviation is referenced. Order and spacing do not matter."""
    for label, ids in GENERATED_CLAUSE_RE.findall(text):
        for token in ID_RE.findall(ids):
            if (label == "Empfehlungen") != token.startswith("E-"):
                return False
    if RECOMMENDATION_ONLY_SENTENCE in text:
        return all(token.startswith("E-") for token in extract_prose_reference_ids(text, known))
    return True


def is_previous_row(row: Dict[str, Any]) -> bool:
    return str(row.get("Quelle (Kapitel)") or "").startswith(PREVIOUS_SOURCE_PREFIX)


def finding_entries(report: Dict[str, Any], *, final: bool = True,
                    warnings: Optional[List[str]] = None) -> Dict[str, Dict[str, Any]]:
    """Map canonical Chapter 7.2 ID -> row.

    Numbers of the previous audit are taken as the scan read them ('AG 3', 'AG-2024-03'):
    they are assigned and must never change, so an unusual one is kept under its own text and
    only reported. A row of the current audit needs a regular number once the report is final;
    before that (`final=False`: assembly, or the finalizer's input) a missing or irregular one
    is reported as well, because the finalizer numbers these rows. The same number twice
    within one audit always fails, since references to it would be ambiguous.
    """
    entries: Dict[str, Dict[str, Any]] = {}
    origin_of: Dict[str, bool] = {}
    errors: List[str] = []
    notes: List[str] = []
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    for category, table in FINDINGS_TABLES.items():
        for row in tables.get(table, {}).get("table", {}).get("rows", []):
            value = row.get("Nummer")
            previous = is_previous_row(row)
            text = value.strip() if isinstance(value, str) else ""
            regular = bool(ID_RE.fullmatch(text)) and text.startswith(category + "-")
            if not regular:
                message = f"Invalid Chapter 7 ID {value!r} in {table}"
                if final and not previous:
                    errors.append(message)
                    continue
                notes.append(message)
                if not text:
                    continue
            # An irregular number cannot be referenced; its key only keeps the row apart.
            key = canonical_id(text) if regular else f"{table}:{text}"
            if key in entries:
                message = f"Duplicate Chapter 7 ID: {value}"
                if final or origin_of[key] == previous:
                    errors.append(message)
                else:
                    notes.append(message)
                continue
            entries[key] = row
            origin_of[key] = previous
    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))
    for note in notes:
        logging.warning(f"Chapter 7.2: {note} (kept as written).")
    if warnings is not None:
        warnings.extend(notes)
    return entries


def is_compliance_question(item: Dict[str, Any]) -> bool:
    """True for boolean compliance questions; False for date fields and pure factual questions."""
    if not isinstance(item, dict) or item.get("type") != "question":
        return False
    if item.get("answerType") == "date":
        return False
    q_text = str(item.get("questionText") or "").strip().lower()
    return not any(snippet in q_text for snippet in _FACTUAL_QUESTION_SNIPPETS)


def is_inverted_compliance_question(item: Dict[str, Any]) -> bool:
    """True when 'Nein' (False) is the compliant answer and 'Ja' (True) states an impairment."""
    if not isinstance(item, dict) or item.get("type") != "question":
        return False
    q_text = str(item.get("questionText") or "").strip().lower()
    return any(snippet in q_text for snippet in _INVERTED_COMPLIANCE_SNIPPETS)


def compliance_answer_passed(item: Dict[str, Any]) -> Optional[bool]:
    """Normalized compliance outcome of a question: True = met, False = violated, None = open."""
    answer = item.get("answer")
    if answer is None or not isinstance(answer, bool):
        return None
    return (not answer) if is_inverted_compliance_question(item) else answer


def fallback_assessment(content: list) -> str:
    """Evidence-bounded fallback assessment derived only from compliance questions."""
    questions = [item for item in (content or []) if is_compliance_question(item)]
    outcomes = [compliance_answer_passed(item) for item in questions]
    positive = sum(outcome is True for outcome in outcomes)
    negative = sum(outcome is False for outcome in outcomes)
    parts: List[str] = []
    if positive:
        parts.append(f"{positive} von {len(outcomes)} Prüfkriterien sind anhand der vorliegenden Nachweise bestätigt.")
    elif outcomes and negative == len(outcomes):
        parts.append("Die geprüften Kriterien sind anhand der vorliegenden Nachweise nicht erfüllt.")
    if not outcomes or any(outcome is None for outcome in outcomes):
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
        parts.append(RECOMMENDATION_ONLY_SENTENCE)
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
    if GENERATED_CLAUSE_RE.search(text):
        suffix = summary_reference_text(ids) if summary else reference_text(ids)
        return " ".join(filter(None, (strip_generated_wording(text), suffix)))
    return text


def strip_generated_wording(text: str) -> str:
    """`text` without the generated reference clauses; paragraphs of the text are kept."""
    base = GENERATED_CLAUSE_RE.sub("", text).replace(RECOMMENDATION_ONLY_SENTENCE, "")
    return re.sub(r"[ \t]{2,}", " ", base).strip()


def is_reference_prose_item(chapter: str, item: Dict[str, Any]) -> bool:
    """True when a prose content item carries audit conclusions/references rather than metadata."""
    if chapter in ("titlePage", "erstellungEinesPruefplans", "anhang"):
        return False
    if chapter == "allgemeines":
        return "findingReferences" in item
    label = str(item.get("label") or "").strip().lower()
    if label.startswith("datum der letzten managementbewertung"):
        return False
    return True


def attach_summary_references(item: Dict[str, Any], ids: List[str],
                              known: Optional[Iterable[str]] = None) -> None:
    """Attach scoped Chapter 7 IDs to a summary prose item and ensure they appear in its text."""
    known_ids = None if known is None else set(known)
    unique_ids = list(dict.fromkeys(i for i in ids if i))
    if not unique_ids:
        return
    text = str(item.get("text") or "").strip()
    if not text:
        return
    visible = {canonical_id(i) for i in extract_prose_reference_ids(text, known_ids)}
    missing = [i for i in unique_ids if canonical_id(i) not in visible]
    if missing:
        text = f"{text} {summary_reference_text(missing)}".strip()
    item["text"] = text
    item["findingReferences"] = extract_prose_reference_ids(text, known_ids)


def centralize_findings(report: Dict[str, Any], *, final: bool = True, strict: bool = True) -> List[str]:
    """Resolve legacy category/text findings, collapse multi-finding slots, and strip detail outside Chapter 7.

    A legacy '[AG] text' item without a Chapter 7.2 row fails with `strict`; otherwise it is
    left as written and its path returned, so the auditor can resolve it by hand.
    """
    entries = finding_entries(report, final=final)
    known = set(entries)
    descriptions = []
    for row in entries.values():
        description = next((str(row[column]) for column in DESCRIPTION_COLUMNS if row.get(column)), "")
        number = str(row.get("Nummer") or "").strip()
        if ID_RE.fullmatch(number):
            descriptions.append((number, description))
    unresolved: List[str] = []

    def replace_copied_detail(text: str) -> str:
        for value, description in sorted(descriptions, key=lambda pair: len(pair[1]), reverse=True):
            whole, *sentences = detail_fragments(description) or [""]
            if not whole:
                continue
            if normalized(text) == whole:
                return f"siehe Kapitel 7.2 ({value})."
            if len(whole) >= 20:
                text = replace_word_sequence(text, whole, f"siehe Kapitel 7.2 ({value})")
            for sentence in sentences:
                text = replace_word_sequence(text, sentence, f"siehe Kapitel 7.2 ({value})")
        return text

    def resolve_finding_item(node: Dict[str, Any], content: list, path: str) -> None:
        text = node.get("findingText")
        match = LEGACY_RE.match(text) if isinstance(text, str) else None
        if match:
            category, description = match.groups()
            targets = [
                value for value, detail in descriptions
                if value.startswith(category + "-") and normalized(detail) == normalized(description)
            ]
            if not targets:
                if strict:
                    raise ValueError(f"Report reference validation failed: no Chapter 7 target for {text!r}")
                unresolved.append(f"{path}.findingText")
                return
            assessment = replace_copied_detail(str(node.pop("assessment", "") or "").strip()) or fallback_assessment(content)
            node["findingReferences"] = list(dict.fromkeys(targets))
            node["findingText"] = " ".join(filter(None, (assessment, reference_text(node["findingReferences"]))))
        elif isinstance(text, str):
            node.pop("assessment", None)
            node["findingText"] = replace_copied_detail(text)
            if "findingReferences" in node and isinstance(node["findingReferences"], list):
                # A copied sentence became a reference; the structured list has to carry it too.
                visible = extract_prose_reference_ids(node["findingText"], known)
                listed = {canonical_id(ref) for ref in node["findingReferences"] if isinstance(ref, str) and ID_RE.fullmatch(ref)}
                node["findingReferences"] = [
                    *node["findingReferences"],
                    *(ref for ref in visible if canonical_id(ref) not in listed),
                ]

    def collapse_content_findings(content: list) -> None:
        resolved_indices = [
            idx for idx, item in enumerate(content)
            if isinstance(item, dict) and item.get("type") == "finding" and item.get("findingReferences")
        ]
        if len(resolved_indices) <= 1:
            return
        combined_refs: List[str] = []
        assessments: List[str] = []
        for idx in resolved_indices:
            item = content[idx]
            for ref in item.get("findingReferences") or []:
                if ref not in combined_refs:
                    combined_refs.append(ref)
            raw = strip_generated_wording(str(item.get("findingText") or ""))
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

    def walk(node: Any, chapter: str, path: str, content: Optional[list] = None) -> None:
        if isinstance(node, dict):
            local_content = node.get("content") if isinstance(node.get("content"), list) else content
            if isinstance(node.get("findingText"), str):
                resolve_finding_item(node, local_content or [], path)
            elif node.get("type") == "prose" and isinstance(node.get("text"), str) and is_reference_prose_item(chapter, node):
                node["text"] = replace_copied_detail(node["text"])
                if "findingReferences" in node:
                    refs = list(dict.fromkeys([*node["findingReferences"], *extract_prose_reference_ids(node["text"], known)]))
                    attach_summary_references(node, refs, known)
            if isinstance(node.get("gesamteinschaetzung"), str):
                node["gesamteinschaetzung"] = replace_copied_detail(node["gesamteinschaetzung"])
            for key, value in list(node.items()):
                if key in ("table", "dokuAntragsteller"):
                    continue
                walk(value, chapter, f"{path}.{key}", local_content)
            if isinstance(node.get("content"), list):
                collapse_content_findings(node["content"])
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, chapter, f"{path}[{index}]", content)

    root = report["bsiAuditReport"]
    for chapter, content in root.items():
        if chapter not in ("titlePage", "allgemeines", "erstellungEinesPruefplans", "anhang", "checkerWarnings"):
            walk(content, chapter, f"bsiAuditReport.{chapter}")
    iv_sec = root.get("allgemeines", {}).get("informationsverbund")
    if isinstance(iv_sec, dict):
        walk(iv_sec, "allgemeines", "bsiAuditReport.allgemeines.informationsverbund")
    return unresolved


def validate_report_references(
    report: Dict[str, Any],
    expected_section_refs: Optional[Dict[str, List[str]]] = None,
    *,
    final: bool = True,
    allow_unresolved: bool = False,
) -> List[str]:
    """Deterministically verify Chapter 7 ID uniqueness, reference integrity, and detail exclusivity.

    Raises on what would leave the report inconsistent: a broken or dangling ID where the
    pipeline writes IDs (structured `findingReferences`, 'Kapitel 7.2 (...)' clauses, a
    'Geschlossen, siehe <ID>' status), a wrong category label, a Chapter 7 description
    repeated in the texts the pipeline writes. Returns the warnings instead: ID-shaped
    tokens in free text that match no finding ('siehe E-02 im Gebäudeplan'), irregular
    numbers of the previous audit, and with `allow_unresolved` the legacy Feststellungen
    still waiting for a number.
    """
    warnings: List[str] = []
    entries = finding_entries(report, final=final, warnings=warnings)
    known = set(entries)
    errors: List[str] = []
    descriptions = set()
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]

    for table in FINDINGS_TABLES.values():
        rows = tables.get(table, {}).get("table", {}).get("rows", [])
        for idx, row in enumerate(rows):
            row_path = f"bsiAuditReport.anhang.abweichungenUndEmpfehlungen.{table}.table.rows[{idx}]"
            status_text = row.get("Status")
            if isinstance(status_text, str):
                closed_by = _CLOSED_BY_STATUS_RE.match(status_text)
                for ref in ID_RE.findall(status_text):
                    if canonical_id(ref) in known:
                        continue
                    message = f"Missing Chapter 7 ID {ref} at {row_path}.Status"
                    if closed_by and ref in ID_RE.findall(closed_by.group(1)):
                        errors.append(message)
                    else:
                        warnings.append(message)
            for column in DESCRIPTION_COLUMNS:
                if row.get(column):
                    detail = str(row[column])
                    descriptions.update(detail_fragments(detail))
                    for match in CHAPTER_7_EMBEDDED_REF_RE.finditer(detail):
                        ref = match.group("id")
                        if canonical_id(ref) not in known:
                            warnings.append(f"Missing Chapter 7 ID {ref} at {row_path}.{column}")

    def repeats_chapter_7(text: str) -> bool:
        norm = normalized(text)
        return any(detail == norm or (len(detail) >= 20 and f" {detail} " in f" {norm} ")
                   for detail in descriptions)

    def check_reference_string(text: str, path: str) -> None:
        lead = PROSE_REF_CLAUSE_RE.match(text)
        lead_id = lead.group("lead") if lead else None
        if LEGACY_RE.match(text) or (allow_unresolved and lead_id and canonical_id(lead_id) not in known):
            # A Feststellung in the old '[AG] text' form that no Chapter 7.2 row could be
            # matched to: it keeps its text until the auditor resolves it.
            message = f"Unresolved finding at {path}"
            (warnings if allow_unresolved else errors).append(message)
            if allow_unresolved:
                return
        for token in malformed_reference_tokens(text):
            errors.append(f"Invalid reference {token} at {path}")
        for value, explicit in dict.fromkeys(iter_prose_references(text)):
            if canonical_id(value) not in known:
                (errors if explicit else warnings).append(f"Missing Chapter 7 ID {value} at {path}")
        for span in FINDING_RANGE_RE.findall(text):
            warnings.append(f"Range of findings '{span}' at {path}: its ends are not renumbered together, check by hand")
        if not reference_wording_is_consistent(text, known):
            errors.append(f"Inconsistent reference categories at {path}")
        if repeats_chapter_7(text):
            errors.append(f"Duplicated Chapter 7 description at {path}")

    def check_structured_references(node: Dict[str, Any], text_field: str, path: str) -> None:
        refs = node["findingReferences"]
        visible = extract_prose_reference_ids(str(node.get(text_field, "")), known)
        if (not isinstance(refs, list)
                or any(not isinstance(ref, str) or not ID_RE.fullmatch(ref) for ref in refs)
                or len(refs) != len(set(refs))
                or {canonical_id(r) for r in refs} != {canonical_id(v) for v in visible}):
            errors.append(f"Inconsistent finding references at {path}")

    def walk(node: Any, path: str, chapter: str) -> None:
        if isinstance(node, dict):
            for key in DESCRIPTION_COLUMNS:
                if key in node:
                    errors.append(f"Detailed description field outside Chapter 7 at {path}.{key}")

            if isinstance(node.get("findingText"), str):
                check_reference_string(node["findingText"], f"{path}.findingText")
                if "findingReferences" in node:
                    check_structured_references(node, "findingText", path)
                return

            if node.get("type") == "prose" and isinstance(node.get("text"), str):
                if is_reference_prose_item(chapter, node):
                    check_reference_string(node["text"], f"{path}.text")
                    if "findingReferences" in node:
                        check_structured_references(node, "text", path)
                return

            if "findingReferences" in node:
                errors.append(f"Inconsistent finding references at {path}")

            for key, value in node.items():
                if key == "table":
                    continue
                field_path = f"{path}.{key}"
                if key == "gesamteinschaetzung" and isinstance(value, str):
                    check_reference_string(value, field_path)
                elif key == "abweichungen" and isinstance(value, str):
                    # The auditor's own field in 5.5.2/5.6.2: an ID once the editor has moved the
                    # text to 7.2, free text before that. Nothing here is rewritten by the pipeline.
                    for ref in ID_RE.findall(value):
                        if canonical_id(ref) not in known:
                            warnings.append(f"Missing Chapter 7 ID {ref} at {field_path}")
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
    for warning in warnings:
        logging.warning(f"Report references: {warning}")
    return warnings


def _get_by_path(data: Dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current
