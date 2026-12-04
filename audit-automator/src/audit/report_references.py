"""Deterministic Chapter 7 references and report-content validation."""
import re
from typing import Any, Dict


FINDINGS_TABLES = {
    "AS": "schwerwiegendeAbweichungen",
    "AG": "geringfuegigeAbweichungen",
    "E": "empfehlungen",
}
DESCRIPTION_COLUMNS = ("Beschreibung der Abweichung", "Beschreibung der Empfehlung")
ID_RE = re.compile(r"(?<![\w-])(?:AG|AS|E)-\d+(?![\w-])")
INVALID_ID_RE = re.compile(
    r"\[(?:AG|AS|E)-[^\]]*\]|(?<![\w-])(?:(?:AG|AS)-[\w-]+|E-(?:\d[\w-]*|[a-z0-9_]+|[A-Z0-9_]+))(?![\w-])"
)
LEGACY_RE = re.compile(r"^\[(AG|AS|E)\]\s*(.*)$", re.DOTALL)


def canonical_id(value: str) -> str:
    category, number = value.split("-")
    return f"{category}-{int(number)}"


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def finding_entries(report: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    entries = {}
    errors = []
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    for category, table in FINDINGS_TABLES.items():
        for row in tables[table]["table"]["rows"]:
            value = row.get("Nummer")
            if not isinstance(value, str) or not ID_RE.fullmatch(value) or not value.startswith(category + "-"):
                errors.append(f"Invalid Chapter 7 ID {value!r} in {table}")
                continue
            key = canonical_id(value)
            if key in entries:
                errors.append(f"Duplicate Chapter 7 ID: {value}")
            entries[key] = row
    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))
    return entries


def fallback_assessment(content: list) -> str:
    """Only attest what the recorded answers support, never infer compliance from silence."""
    answers = [item.get("answer") for item in content if item.get("type") == "question"]
    positive = sum(answer is True for answer in answers)
    parts = []
    if positive:
        parts.append(f"{positive} von {len(answers)} Prüfkriterien sind anhand der vorliegenden Nachweise bestätigt.")
    if not answers or any(answer is None for answer in answers):
        parts.append("Für eine vollständige Bewertung reichen die vorliegenden Nachweise nicht aus.")
    return " ".join(parts)


def reference_text(ids: list) -> str:
    deviations = [value for value in ids if not value.startswith("E-")]
    recommendations = [value for value in ids if value.startswith("E-")]
    parts = []
    if deviations:
        parts.append(f"Abweichungen: siehe Kapitel 7.2 ({', '.join(deviations)}).")
    else:
        if recommendations:
            parts.append("Diese Feststellung ist eine Empfehlung, keine Abweichung.")
    if recommendations:
        parts.append(f"Empfehlungen: siehe Kapitel 7.2 ({', '.join(recommendations)}).")
    return " ".join(parts)


def update_reference_text(text: str, ids: list) -> str:
    """Refresh generated category labels when a deviation is regraded as a recommendation."""
    pattern = r"(?:Abweichungen|Empfehlungen): siehe Kapitel 7\.2 \([^)]*\)\."
    if re.search(pattern, text):
        assessment = re.sub(pattern, "", text)
        assessment = assessment.replace("Diese Feststellung ist eine Empfehlung, keine Abweichung.", "").strip()
        return " ".join(filter(None, (assessment, reference_text(ids))))
    return text


def centralize_findings(report: Dict[str, Any]) -> None:
    """Resolve legacy category/text findings exactly, then remove detail outside Chapter 7."""
    entries = finding_entries(report)
    descriptions = []
    for row in entries.values():
        description = next((str(row[column]) for column in DESCRIPTION_COLUMNS if row.get(column)), "")
        descriptions.append((row["Nummer"], description))

    def walk(node: Any, content: list = None) -> None:
        if isinstance(node, dict):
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
                assessment = node.pop("assessment", "") or fallback_assessment(content or [])
                node["findingReferences"] = targets
                node["findingText"] = " ".join(filter(None, (assessment, reference_text(targets))))
            for key, value in list(node.items()):
                walk(value, node.get("content", content))
        elif isinstance(node, list):
            for item in node:
                walk(item, content)

    root = report["bsiAuditReport"]
    for chapter, content in root.items():
        if chapter != "anhang":
            walk(content)

    # Summary prose may contain verbatim copies of detail instead of structured findings.
    def replace(node: Any) -> Any:
        if isinstance(node, str):
            for value, description in sorted(descriptions, key=lambda pair: len(pair[1]), reverse=True):
                if description:
                    if normalized(node) == normalized(description):
                        node = f"siehe Kapitel 7.2 ({value})"
                        continue
                    if len(normalized(description)) < 20:
                        continue
                    pattern = r"\s+".join(re.escape(part) for part in description.split())
                    node = re.sub(pattern, f"siehe Kapitel 7.2 ({value})", node, flags=re.IGNORECASE)
            return node
        if isinstance(node, dict):
            for key in node:
                node[key] = replace(node[key])
        elif isinstance(node, list):
            for index in range(len(node)):
                node[index] = replace(node[index])
        return node

    for chapter in root:
        if chapter != "anhang":
            replace(root[chapter])


def validate_report_references(report: Dict[str, Any]) -> None:
    """Raise on invalid IDs, inconsistent structured targets, or repeated canonical detail."""
    entries = finding_entries(report)
    errors = []
    descriptions = set()
    for row in entries.values():
        for column in DESCRIPTION_COLUMNS:
            if row.get(column):
                detail = str(row[column])
                descriptions.add(normalized(detail))
                descriptions.update(
                    normalized(sentence) for sentence in re.split(r"[.!?]\s+", detail)
                    if len(normalized(sentence)) >= 40
                )

    def walk(node: Any, path: str, outside: bool) -> None:
        if isinstance(node, str):
            for token in INVALID_ID_RE.findall(node):
                if not ID_RE.fullmatch(token.strip("[]")):
                    errors.append(f"Invalid reference {token} at {path}")
            for value in ID_RE.findall(node):
                if canonical_id(value) not in entries:
                    errors.append(f"Missing Chapter 7 ID {value} at {path}")
            if outside:
                norm = normalized(node)
                if LEGACY_RE.match(node):
                    errors.append(f"Unresolved finding at {path}")
                if any(detail == norm or (len(detail) >= 20 and f" {detail} " in f" {norm} ")
                       for detail in descriptions):
                    errors.append(f"Duplicated Chapter 7 description at {path}")
        elif isinstance(node, dict):
            if "findingReferences" in node:
                refs = node["findingReferences"]
                visible = ID_RE.findall(str(node.get("findingText", "")))
                if (not isinstance(refs, list) or any(not isinstance(ref, str) or not ID_RE.fullmatch(ref) for ref in refs)
                        or len(refs) != len(set(refs)) or set(refs) != set(visible)):
                    errors.append(f"Inconsistent finding references at {path}")
                elif update_reference_text(str(node.get("findingText", "")), refs) != str(node.get("findingText", "")):
                    errors.append(f"Inconsistent reference categories at {path}")
            for key, value in node.items():
                if outside and key in DESCRIPTION_COLUMNS:
                    errors.append(f"Detailed description field outside Chapter 7 at {path}.{key}")
                walk(value, f"{path}.{key}", outside)
        elif isinstance(node, list):
            for index, value in enumerate(node):
                walk(value, f"{path}[{index}]", outside)

    for chapter, content in report["bsiAuditReport"].items():
        walk(content, f"bsiAuditReport.{chapter}", chapter != "anhang")
    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))
