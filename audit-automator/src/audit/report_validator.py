# src/audit/report_validator.py
"""Pre-submission gatekeeper and deterministic on-site consistency helpers for BSI audit reports.

This module inspects a complete `bsiAuditReport` JSON dictionary and enforces the formal and
methodological invariants required by the BSI Musterauditbericht V 3.0 and the Auditierungsschema
before a report is exported to DOCX or handed over:
  - Checkbox completeness across Chapters 2, 3, and 5 (respecting conditional skip gates).
  - Normative question <-> finding-category coupling (`Nein` requires `AG`/`AS`; pure `E` forbids `Nein`).
  - Ban on ambiguous completeness relativizations ("die wesentlichen ...", "im Wesentlichen ...")
    in Chapter 3 structure, protection-need, and modelling assessments.
  - On-site checklist consistency in 5.5.2 and 5.6.2: non-empty auditor, Prüfmethode, and
    Auditfeststellung; no `Bewertung = Umgesetzt` alongside an `AG`/`AS`; no unresolved cross-
    references ("im Baustein nachgewiesen"); A.5 measures marked `Ja` in A.4 but `Nicht umgesetzt`
    on-site require an `AG`, never a bare `E`.
  - Required dates, formal foundations (1.8), certificate-expiry warning (1.6), and complete
    sentence termination in Chapter 6 (`gesamteinschaetzung` + `votum.entspricht`).
  - Bidirectional reference integrity between Chapters 1-6 and Chapter 7.2.

Data flow: `enrich_on_site_consistency(report)` deterministically mirrors 5.5.2 evidence into
matching 5.6.2 requirement rows and derives 5.6.1 Question 2 once all 5.6.2 rows carry an on-site
verdict; `validate_bsi_report(report, strict=...)` is pure and read-only, returning a structured
`ValidationReport` (or raising `ReportValidationError` when `strict=True`). `proofread_onsite_notes`
is an optional, switchable worker-model pass that polishes live on-site notes while asserting in
code that every evidence token (IDs, document codes, dates, numbers) stays untouched.

Idempotency: `validate_bsi_report` mutates nothing; `enrich_on_site_consistency` writes only into
blank or cross-reference-stub targets, so running it twice produces the exact same report state.
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
import difflib
import hashlib
import inspect
import json
import logging
import re
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from src.audit.report_references import (
    FINDINGS_TABLES,
    ID_RE,
    LEGACY_RE,
    canonical_id,
    compliance_answer_passed,
    extract_prose_reference_ids,
    is_compliance_question,
    is_previous_row,
    strip_generated_wording,
)
from src.constants import INFORMATIONSVERBUND_KUERZEL, VALID_AUDIT_TYPES

_REQUIREMENT_ID_RE = re.compile(r"\b([A-Z]{2,6}(?:\.\d+)+\.A\d+)\b")
_GERMAN_DATE_RE = re.compile(r"^\s*(\d{2})\.(\d{2})\.(\d{4})\s*$")
_ISO_DATE_RE = re.compile(r"^\s*(\d{4})-(\d{2})-(\d{2})\s*$")
_ANY_DATE_IN_TEXT_RE = re.compile(r"\b(\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2})\b")
_SENTENCE_END_RE = re.compile(r"[.!?»“)”]\s*$")
_EVIDENCE_TOKEN_RE = re.compile(r"[0-9A-Za-zÄÖÜäöüß][0-9A-Za-zÄÖÜäöüß._/\-]*")

# Ambiguous completeness phrases that trigger immediate BSI review queries in Chapter 3.
_AMBIGUOUS_COMPLETENESS_RE = re.compile(
    r"\b(?:im\s+wesentlichen|die\s+wesentlichen|wesentliche[nrsm]?\s+"
    r"(?:anwendungen|it-systeme|systeme|geschäftsprozesse|prozesse|kommunikationsverbindungen|"
    r"verbindungen|netzwerkbereiche|netzbereiche|komponenten|räume|gebäude|standorte|zielobjekte|"
    r"dienstleister|bausteine))\b",
    re.IGNORECASE,
)

# Cross-reference stubs in 5.6.2 that leave the cell without standalone evidence.
_CROSS_REF_STUB_RE = re.compile(
    r"\b(?:im\s+baustein\s+nachgewiesen|siehe\s+(?:baustein|kapitel\s+5\.5(?:\.2)?|5\.5\.2)|"
    r"bereits\s+im\s+baustein\s+geprüft)\b",
    re.IGNORECASE,
)

_PROOFREAD_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["index", "corrected"],
                "properties": {
                    "index": {"type": "integer"},
                    "corrected": {"type": "string"},
                },
            },
        }
    },
}

_PROOFREAD_PROMPT = (
    "Korrigiere ausschließlich Rechtschreib-, Tipp- und offensichtliche Grammatikfehler in den "
    "folgenden Vor-Ort-Prüfvermerken eines BSI-Auditberichts.\n"
    "STRENGE REGELN:\n"
    "1. Verändere NIEMALS Dokumentkennungen, Kürzel, Anforderungs-IDs, Versionsnummern, Daten oder Zahlen "
    "(z. B. 'E2-RL04', 'SRV-01', 'ISMS.1.A12', '05.02.2026').\n"
    "2. Füge KEINE neuen Fakten, Nachweise oder Bewertungen hinzu und lasse keine Informationen weg.\n"
    "3. Ist ein Eintrag sprachlich bereits in Ordnung, gib ihn exakt unverändert zurück.\n\n"
    "Einträge:\n{items_json}"
)


class ReportValidationError(ValueError):
    """Raised when `validate_bsi_report(..., strict=True)` finds at least one blocker."""

    def __init__(self, validation: "ValidationReport"):
        self.validation = validation
        summary = "; ".join(f"[{i.code}] {i.subchapter}: {i.message}" for i in validation.blockers[:10])
        more = f" (+{len(validation.blockers) - 10} weitere)" if len(validation.blockers) > 10 else ""
        super().__init__(f"BSI report validation failed with {len(validation.blockers)} blocker(s): {summary}{more}")


@dataclass(frozen=True)
class ValidationIssue:
    code: str
    severity: str  # "blocker" | "warning"
    subchapter: str
    path: str
    message: str

    def as_dict(self) -> Dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "subchapter": self.subchapter,
            "path": self.path,
            "message": self.message,
        }


@dataclass
class ValidationReport:
    issues: List[ValidationIssue] = field(default_factory=list)

    @property
    def blockers(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "blocker"]

    @property
    def warnings(self) -> List[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.blockers

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "blocker_count": len(self.blockers),
            "warning_count": len(self.warnings),
            "issues": [i.as_dict() for i in self.issues],
        }


# ---------------------------------------------------------------------- public entry points

def validate_bsi_report(
    report: Dict[str, Any],
    *,
    strict: bool = False,
    checker_entries: Optional[Iterable[Dict[str, Any]]] = None,
) -> ValidationReport:
    """Validate `report` against all BSI pre-submission invariants without mutating it."""
    assert isinstance(report, dict) and isinstance(report.get("bsiAuditReport"), dict), (
        "validate_bsi_report requires a dict with root key 'bsiAuditReport'"
    )
    root = report["bsiAuditReport"]
    issues: List[ValidationIssue] = []

    known_ids, current_ids, id_category = _collect_chapter_7_index(root, issues)
    referenced_ids: Set[str] = set()

    _check_chapter_1(root.get("allgemeines") or {}, known_ids, referenced_ids, issues)
    _check_voraudit(root.get("voraudit") or {}, known_ids, referenced_ids, issues)
    _check_chapter_3(root.get("dokumentenpruefung") or {}, known_ids, referenced_ids, issues)
    _check_chapter_4(root.get("erstellungEinesPruefplans") or {}, issues)
    _check_chapter_5(root.get("vorOrtAudit") or {}, known_ids, referenced_ids, id_category, issues)
    _check_chapter_6(root.get("gesamtvotum") or {}, known_ids, referenced_ids, issues)
    _check_orphan_findings(current_ids, referenced_ids, issues)
    _check_checker_warnings(
        list(checker_entries) if checker_entries is not None else list(root.get("checkerWarnings") or []),
        issues,
    )

    result = ValidationReport(issues=issues)
    if strict and not result.ok:
        raise ReportValidationError(result)
    return result


def enrich_on_site_consistency(report: Dict[str, Any]) -> Dict[str, int]:
    """Deterministically fill cross-section derivations in Chapter 5 without overwriting manual work.

    1. Prefills blank `auditor` fields in 5.5.2 and 5.6.2 from the Lead Auditor in Chapter 1.3.
    2. Mirrors 5.5.2 `auditfeststellung`, `pruefmethode`, `bewertung`, and `abweichungen` into
       5.6.2 when the same requirement ID is audited in 5.5.2 and the 5.6.2 note is empty or a
       bare cross-reference stub ("im Baustein nachgewiesen").
    3. Computes 5.6.1 Question 2 (`answers[1]`) when it is still `None` and every 5.6.2 row has
       an explicit on-site `bewertung` and `auditfeststellung`.
    """
    assert isinstance(report, dict) and isinstance(report.get("bsiAuditReport"), dict), (
        "enrich_on_site_consistency requires a dict with root key 'bsiAuditReport'"
    )
    root = report["bsiAuditReport"]
    voa = root.get("vorOrtAudit") or {}
    counts = {"auditor_prefilled": 0, "mirrored_552_to_562": 0, "derived_561_q2": 0}

    lead_auditor = _extract_lead_auditor_name(root.get("allgemeines") or {})
    bausteine = (
        voa.get("verifikationDesITGrundschutzChecks", {})
        .get("einzelergebnisse", {})
        .get("bausteinPruefungen")
        or []
    )
    massnahmen = (
        voa.get("risikoanalyseA5", {})
        .get("einzelergebnisseDerRisikoanalyse", {})
        .get("massnahmenPruefungen")
        or []
    )

    by_req: Dict[str, List[Dict[str, Any]]] = {}
    for bp in bausteine:
        if not isinstance(bp, dict):
            continue
        if lead_auditor and not str(bp.get("auditor") or "").strip():
            bp["auditor"] = lead_auditor
            counts["auditor_prefilled"] += 1
        for anf in bp.get("anforderungen") or []:
            if not isinstance(anf, dict):
                continue
            cid = str(anf.get("nummer") or "").strip()
            note = str(anf.get("auditfeststellung") or "").strip()
            if cid and note:
                by_req.setdefault(cid, []).append({"anf": anf, "bp": bp})

    for mp in massnahmen:
        if not isinstance(mp, dict):
            continue
        if lead_auditor and str(mp.get("massnahme") or "").strip() and not str(mp.get("auditor") or "").strip():
            mp["auditor"] = lead_auditor
            counts["auditor_prefilled"] += 1
        req_match = _REQUIREMENT_ID_RE.search(str(mp.get("massnahme") or ""))
        if not req_match:
            continue
        req_id = req_match.group(1)
        candidates = [
            entry for entry in by_req.get(req_id, ())
            if _zielobjekte_compatible(entry["bp"], mp.get("zielobjekt"))
        ]
        source = candidates[0] if len(candidates) == 1 else None
        if source is None:
            continue

        current_note = str(mp.get("auditfeststellung") or "").strip()
        if not current_note or _CROSS_REF_STUB_RE.search(current_note):
            src_anf = source["anf"]
            src_bp = source["bp"]
            baustein_label = str(src_bp.get("baustein") or req_id).split(" ")[0]
            mp["auditfeststellung"] = f"{src_anf['auditfeststellung'].strip()} (verifiziert in Baustein {baustein_label})"
            if not _has_checked_method(mp.get("pruefmethode")) and _has_checked_method(src_anf.get("pruefmethode")):
                mp["pruefmethode"] = dict(src_anf["pruefmethode"])
            if src_anf.get("bewertung") and src_anf.get("bewertung") != "N/A":
                mp["bewertung"] = src_anf["bewertung"]
            if not str(mp.get("abweichungen") or "").strip() and str(src_anf.get("abweichungen") or "").strip():
                mp["abweichungen"] = src_anf["abweichungen"]
            counts["mirrored_552_to_562"] += 1

    # Deterministically derive 5.6.1 Q2 once all 5.6.2 rows have been verified on site.
    zusammenfassung = (
        voa.get("risikoanalyseA5", {})
        .get("zusammenfassungDerRisikoanalyse", {})
        .get("content")
        or []
    )
    questions = [item for item in zusammenfassung if isinstance(item, dict) and item.get("type") == "question"]
    if len(questions) >= 2 and questions[0].get("answer") is True and questions[1].get("answer") is None and massnahmen:
        all_verified = all(
            isinstance(m, dict)
            and str(m.get("bewertung") or "").strip() in ("Umgesetzt", "Teilweise umgesetzt", "Nicht umgesetzt", "Entbehrlich")
            and bool(str(m.get("auditfeststellung") or "").strip())
            and _has_checked_method(m.get("pruefmethode"))
            for m in massnahmen
        )
        if all_verified:
            mismatch = any(_a4_disagrees_with_bewertung(m) for m in massnahmen)
            questions[1]["answer"] = not mismatch
            counts["derived_561_q2"] = 1

    return counts


async def proofread_onsite_notes(
    report: Dict[str, Any],
    ai_client: Any,
    *,
    apply: bool = False,
    gcs_client: Optional[Any] = None,
    cache_prefix: str = "output/intermediate/report_finalizer/proofread",
) -> Dict[str, Any]:
    """Optional worker-model proofreading pass over 5.5.2 and 5.6.2 `auditfeststellung` notes.

    Every suggested edit is checked deterministically in code: if any evidence token (identifier,
    document code, requirement ID, date, 4+ digit number) is dropped or added, that suggestion is
    rejected and logged. When `apply=False`, `report` is untouched and only the diff preview is
    returned.
    """
    assert isinstance(report, dict) and isinstance(report.get("bsiAuditReport"), dict)
    voa = report["bsiAuditReport"].get("vorOrtAudit") or {}
    targets: List[Tuple[str, Dict[str, Any], str]] = []

    bausteine = (
        voa.get("verifikationDesITGrundschutzChecks", {})
        .get("einzelergebnisse", {})
        .get("bausteinPruefungen")
        or []
    )
    for b_idx, bp in enumerate(bausteine):
        for a_idx, anf in enumerate(bp.get("anforderungen") or []):
            text = str(anf.get("auditfeststellung") or "").strip()
            if text:
                path = (
                    f"bsiAuditReport.vorOrtAudit.verifikationDesITGrundschutzChecks."
                    f"einzelergebnisse.bausteinPruefungen[{b_idx}].anforderungen[{a_idx}].auditfeststellung"
                )
                targets.append((path, anf, text))

    massnahmen = (
        voa.get("risikoanalyseA5", {})
        .get("einzelergebnisseDerRisikoanalyse", {})
        .get("massnahmenPruefungen")
        or []
    )
    for m_idx, mp in enumerate(massnahmen):
        text = str(mp.get("auditfeststellung") or "").strip()
        if text:
            path = (
                f"bsiAuditReport.vorOrtAudit.risikoanalyseA5."
                f"einzelergebnisseDerRisikoanalyse.massnahmenPruefungen[{m_idx}].auditfeststellung"
            )
            targets.append((path, mp, text))

    if not targets:
        return {"checked": 0, "changed": 0, "rejected": 0, "applied": apply, "diffs": []}

    payload_items = [{"index": idx, "text": text} for idx, (_, _, text) in enumerate(targets)]
    prompt = _PROOFREAD_PROMPT.replace("{items_json}", json.dumps(payload_items, ensure_ascii=False, indent=2))
    key_material = json.dumps(
        {
            "prompt": prompt,
            "schema": _PROOFREAD_SCHEMA,
            "model": getattr(ai_client, "model", ""),
            "thinking": "low",
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    cache_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:16]
    cache_path = f"{cache_prefix}/{cache_key}.json"

    response: Optional[Dict[str, Any]] = None
    if gcs_client is not None:
        read_async = getattr(gcs_client, "read_json_async", None)
        if callable(read_async):
            try:
                maybe = read_async(cache_path)
                response = await maybe if inspect.isawaitable(maybe) else maybe
            except Exception:
                response = None
        elif hasattr(gcs_client, "blob_exists") and gcs_client.blob_exists(cache_path):
            response = gcs_client.read_json(cache_path)

    if response is None:
        response = await ai_client.generate_json_response(
            prompt=prompt,
            json_schema=_PROOFREAD_SCHEMA,
            request_context_log="Finalize-Report: proofread_onsite_notes",
            thinking_level="low",
        )
        if gcs_client is not None:
            write_async = getattr(gcs_client, "write_json_async", None)
            if callable(write_async):
                maybe_w = write_async(response, cache_path)
                if inspect.isawaitable(maybe_w):
                    await maybe_w
            elif hasattr(gcs_client, "write_json"):
                gcs_client.write_json(response, cache_path)

    diffs: List[Dict[str, Any]] = []
    rejected = 0
    by_idx = {
        int(item["index"]): str(item["corrected"])
        for item in (response or {}).get("items") or []
        if isinstance(item, dict) and isinstance(item.get("index"), int) and isinstance(item.get("corrected"), str)
    }

    for idx, (path, holder, before) in enumerate(targets):
        after = by_idx.get(idx, before).strip()
        if not after or after == before:
            continue
        similarity = difflib.SequenceMatcher(a=before.casefold(), b=after.casefold()).ratio()
        if _evidence_token_counts(before) != _evidence_token_counts(after) or similarity < 0.70:
            rejected += 1
            logging.warning(f"Rejected proofread edit at {path}: evidence tokens or text similarity drifted.")
            continue
        diffs.append({"path": path, "before": before, "after": after})
        if apply:
            holder["auditfeststellung"] = after

    logging.info(
        f"Proofread on-site notes: {len(targets)} checked, {len(diffs)} edit(s) accepted "
        f"({'applied' if apply else 'preview only'}), {rejected} rejected for token drift."
    )
    return {"checked": len(targets), "changed": len(diffs), "rejected": rejected, "applied": apply, "diffs": diffs}


# ---------------------------------------------------------------------- internal checks

def _evidence_token_counts(text: str) -> Counter:
    """Multiset of identifier/date/number tokens AND uppercase security acronyms (`ISB`, `PKI`, `SIEM`)."""
    counts: Counter = Counter()
    for raw in _EVIDENCE_TOKEN_RE.findall(str(text or "")):
        stripped = raw.strip("._/-")
        if not stripped:
            continue
        if any(ch.isdigit() for ch in stripped):
            counts[stripped.casefold()] += 1
        elif len(stripped) >= 2 and stripped.isalpha() and stripped.isupper():
            counts[stripped] += 1
    return counts


_VERBUND_ALIASES = frozenset({
    "",
    "n/a",
    INFORMATIONSVERBUND_KUERZEL.lower(),
    "gesamter informationsverbund",
    "informationsverbund gesamt",
})


def _zielobjekte_compatible(bp: Dict[str, Any], mp_zielobjekt: Any) -> bool:
    """True only when a 5.5.2 Bausteinprüfung and a 5.6.2 Maßnahme refer to the same Zielobjekt
    (or one side applies to the whole Informationsverbund). Never mirrors across two distinct objects."""
    mp_norm = _norm_token(mp_zielobjekt)
    bp_name = _norm_token(bp.get("bezogenAufZielobjekt"))
    bp_kuerzel = _norm_token(bp.get("zielobjektKuerzel"))
    if mp_norm in _VERBUND_ALIASES or (bp_name in _VERBUND_ALIASES and bp_kuerzel in _VERBUND_ALIASES):
        return True
    if mp_norm in (bp_name, bp_kuerzel):
        return True
    if bp_kuerzel and bp_kuerzel not in _VERBUND_ALIASES:
        if re.search(rf"(?<![\w-]){re.escape(bp_kuerzel)}(?![\w-])", mp_norm):
            return True
    if mp_norm and re.search(rf"(?<![\w-]){re.escape(mp_norm)}(?![\w-])", bp_name):
        return True
    return False


def _norm_token(value: Any) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _has_checked_method(pruefmethode: Any) -> bool:
    return isinstance(pruefmethode, dict) and any(bool(v) for v in pruefmethode.values())


def _parse_any_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    m_de = _GERMAN_DATE_RE.match(text)
    if m_de:
        day, month, year = int(m_de.group(1)), int(m_de.group(2)), int(m_de.group(3))
        try:
            return date(year, month, day)
        except ValueError:
            return None
    m_iso = _ISO_DATE_RE.match(text)
    if m_iso:
        year, month, day = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
        try:
            return date(year, month, day)
        except ValueError:
            return None
    return None


def _extract_first_date(value: Any) -> Optional[date]:
    for match in _ANY_DATE_IN_TEXT_RE.finditer(str(value or "")):
        parsed = _parse_any_date(match.group(1))
        if parsed is not None:
            return parsed
    return None


def _extract_lead_auditor_name(allgemeines: Dict[str, Any]) -> str:
    rows = (
        allgemeines.get("auditteam", {})
        .get("auditteamleiter", {})
        .get("table", {})
        .get("rows")
        or []
    )
    for row in rows:
        if not isinstance(row, dict):
            continue
        if "Name" in row and str(row["Name"] or "").strip():
            return str(row["Name"]).strip()
        field_label = str(row.get("Feld") or row.get("Bezeichnung") or "").strip().lower()
        if field_label.startswith("name") and str(row.get("Wert") or "").strip():
            return str(row["Wert"]).strip()
    return ""


def _a4_statuses_from_doku(doku: Any) -> List[str]:
    mapping = {"ja": "Ja", "nein": "Nein", "teilweise": "teilweise", "entbehrlich": "entbehrlich"}
    return [
        mapping[m.lower()]
        for m in re.findall(r"Umsetzungsstatus:\s*(Ja|Nein|teilweise|entbehrlich)\b", str(doku or ""), re.IGNORECASE)
        if m.lower() in mapping
    ]


def _a4_status_from_doku(doku: Any) -> Optional[str]:
    statuses = _a4_statuses_from_doku(doku)
    if not statuses:
        return None
    unique = set(statuses)
    return next(iter(unique)) if len(unique) == 1 else "teilweise"


def _a4_disagrees_with_bewertung(massnahme_row: Dict[str, Any]) -> bool:
    a4_status = _a4_status_from_doku(massnahme_row.get("dokuAntragsteller"))
    bewertung = str(massnahme_row.get("bewertung") or "").strip()
    expected = {
        "Ja": "Umgesetzt",
        "Nein": "Nicht umgesetzt",
        "teilweise": "Teilweise umgesetzt",
        "entbehrlich": "Entbehrlich",
    }.get(a4_status or "")
    if expected is None or not bewertung or bewertung == "N/A":
        return False
    return bewertung != expected


def _collect_chapter_7_index(
    root: Dict[str, Any],
    issues: List[ValidationIssue],
) -> Tuple[Set[str], Set[str], Dict[str, str]]:
    known_ids: Set[str] = set()
    current_ids: Set[str] = set()
    id_category: Dict[str, str] = {}
    seen_by_origin: Set[Tuple[bool, str]] = set()
    tables = root.get("anhang", {}).get("abweichungenUndEmpfehlungen") or {}
    for category, table_key in FINDINGS_TABLES.items():
        rows = tables.get(table_key, {}).get("table", {}).get("rows") or []
        for r_idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            raw_id = str(row.get("Nummer") or "").strip()
            prev = is_previous_row(row)
            path = f"bsiAuditReport.anhang.abweichungenUndEmpfehlungen.{table_key}.table.rows[{r_idx}].Nummer"
            if not ID_RE.fullmatch(raw_id) or not raw_id.startswith(f"{category}-"):
                if not prev:
                    issues.append(ValidationIssue(
                        code="INVALID_CHAPTER7_ID",
                        severity="blocker",
                        subchapter="7.2",
                        path=path,
                        message=f"Ungültige oder fehlende Feststellungsnummer {raw_id!r} in Tabelle {table_key}.",
                    ))
                continue
            cid = canonical_id(raw_id)
            origin_key = (prev, cid)
            if origin_key in seen_by_origin or (cid in known_ids and id_category.get(cid) == category):
                issues.append(ValidationIssue(
                    code="DUPLICATE_CHAPTER7_ID",
                    severity="blocker",
                    subchapter="7.2",
                    path=path,
                    message=f"Doppelte Feststellungsnummer {raw_id} in Kapitel 7.2.",
                ))
            seen_by_origin.add(origin_key)
            known_ids.add(cid)
            id_category[cid] = category
            if not prev:
                current_ids.add(cid)
    return known_ids, current_ids, id_category


def _section_finding_refs(
    content: Iterable[Dict[str, Any]],
    known_ids: Set[str],
    referenced_ids: Set[str],
    subchapter: str,
    base_path: str,
    issues: List[ValidationIssue],
) -> Tuple[List[str], List[str]]:
    """Returns (canonical_refs, legacy_categories) for a section's `content` items."""
    refs: List[str] = []
    legacy_cats: List[str] = []
    for idx, item in enumerate(content):
        if not isinstance(item, dict):
            continue
        item_path = f"{base_path}.content[{idx}]"
        if item.get("type") == "finding":
            text = str(item.get("findingText") or "")
            legacy = LEGACY_RE.match(text)
            if legacy:
                legacy_cats.append(legacy.group(1))
            structured = item.get("findingReferences") or []
            tokens = list(dict.fromkeys([
                *(r for r in structured if isinstance(r, str) and ID_RE.fullmatch(r)),
                *extract_prose_reference_ids(text, known_ids),
            ]))
            for raw_ref in tokens:
                cid = canonical_id(raw_ref)
                referenced_ids.add(cid)
                if cid not in known_ids:
                    issues.append(ValidationIssue(
                        code="DANGLING_FINDING_REF",
                        severity="blocker",
                        subchapter=subchapter,
                        path=f"{item_path}.findingText",
                        message=f"Referenz {raw_ref} existiert nicht in Kapitel 7.2.",
                    ))
                elif cid not in refs:
                    refs.append(cid)
        elif item.get("type") == "prose":
            text = str(item.get("text") or "")
            structured = item.get("findingReferences") or []
            tokens = list(dict.fromkeys([
                *(r for r in structured if isinstance(r, str) and ID_RE.fullmatch(r)),
                *extract_prose_reference_ids(text, known_ids),
            ]))
            for raw_ref in tokens:
                cid = canonical_id(raw_ref)
                referenced_ids.add(cid)
                if cid not in known_ids:
                    issues.append(ValidationIssue(
                        code="DANGLING_FINDING_REF",
                        severity="blocker",
                        subchapter=subchapter,
                        path=f"{item_path}.text",
                        message=f"Referenz {raw_ref} im Votum/Freitext existiert nicht in Kapitel 7.2.",
                    ))
    return refs, legacy_cats


def _check_question_block(
    section: Dict[str, Any],
    path: str,
    known_ids: Set[str],
    referenced_ids: Set[str],
    issues: List[ValidationIssue],
    *,
    skip_after_first_false: bool = False,
    optional_question_indices: Tuple[int, ...] = (),
    check_completeness_wording: bool = False,
    extra_deviation_ids: Iterable[str] = (),
) -> None:
    content = section.get("content")
    if not isinstance(content, list):
        return
    sub = str(section.get("subchapterNumber") or section.get("chapterNumber") or path)
    refs, legacy_cats = _section_finding_refs(content, known_ids, referenced_ids, sub, path, issues)
    for extra in extra_deviation_ids:
        if extra not in refs:
            refs.append(extra)

    questions = [(idx, item) for idx, item in enumerate(content) if isinstance(item, dict) and item.get("type") == "question"]
    gated_out = False
    failed_compliance: List[str] = []
    all_compliance_passed = True
    has_compliance = False

    for q_pos, (c_idx, q_item) in enumerate(questions):
        if gated_out:
            break
        q_path = f"{path}.content[{c_idx}].answer"
        q_text = str(q_item.get("questionText") or "").strip()
        ans = q_item.get("answer")

        if q_pos == 0 and skip_after_first_false and ans is False:
            gated_out = True
            continue

        is_optional = (q_pos in optional_question_indices) or q_text.lower().startswith("optional:")
        if q_item.get("answerType") == "date":
            if not str(ans or "").strip():
                issues.append(ValidationIssue(
                    code="UNANSWERED_QUESTION",
                    severity="blocker",
                    subchapter=sub,
                    path=q_path,
                    message=f"Datumsfeld unbeantwortet: '{q_text[:80]}'.",
                ))
            elif _parse_any_date(ans) is None:
                issues.append(ValidationIssue(
                    code="INVALID_DATE_FORMAT",
                    severity="blocker",
                    subchapter=sub,
                    path=q_path,
                    message=f"Ungültiges Datumsformat {ans!r} (erwartet DD.MM.YYYY oder YYYY-MM-DD).",
                ))
            continue

        if ans is None:
            if not is_optional:
                issues.append(ValidationIssue(
                    code="UNANSWERED_QUESTION",
                    severity="blocker",
                    subchapter=sub,
                    path=q_path,
                    message=f"Pflichtfrage unbeantwortet (null): '{q_text[:90]}'.",
                ))
            if is_compliance_question(q_item):
                all_compliance_passed = False
            if q_pos == 0 and skip_after_first_false and is_optional:
                gated_out = True
            continue

        if is_compliance_question(q_item):
            has_compliance = True
            passed = compliance_answer_passed(q_item)
            if passed is False:
                failed_compliance.append(q_text)
                all_compliance_passed = False
            elif passed is not True:
                all_compliance_passed = False

    has_deviation = any(r.startswith(("AG-", "AS-")) for r in refs) or any(c in ("AG", "AS") for c in legacy_cats)
    only_recommendations = (bool(refs) or bool(legacy_cats)) and not has_deviation

    if failed_compliance and not has_deviation:
        rec_hint = f" (aktuell nur Empfehlungen: {', '.join(refs)})" if only_recommendations else " (keine Abweichung referenziert)"
        issues.append(ValidationIssue(
            code="NEIN_WITHOUT_DEVIATION",
            severity="blocker",
            subchapter=sub,
            path=f"{path}.content",
            message=(
                f"Normative Prüffrage mit Abweichung beantwortet{rec_hint}; "
                f"nach BSI-Auditierungsschema ist zwingend eine AG oder AS erforderlich."
            ),
        ))
    elif has_compliance and all_compliance_passed and has_deviation:
        issues.append(ValidationIssue(
            code="JA_WITH_DEVIATION",
            severity="warning",
            subchapter=sub,
            path=f"{path}.content",
            message="Alle Prüffragen stehen auf konform ('Ja'), obwohl eine Abweichung (AG/AS) referenziert wird.",
        ))

    if check_completeness_wording:
        for c_idx, item in enumerate(content):
            if not isinstance(item, dict):
                continue
            field_name = "findingText" if item.get("type") == "finding" else ("text" if item.get("type") == "prose" else None)
            if not field_name:
                continue
            val = str(item.get(field_name) or "")
            m = _AMBIGUOUS_COMPLETENESS_RE.search(val)
            if m:
                issues.append(ValidationIssue(
                    code="AMBIGUOUS_COMPLETENESS_WORDING",
                    severity="blocker",
                    subchapter=sub,
                    path=f"{path}.content[{c_idx}].{field_name}",
                    message=(
                        f"Mehrdeutige Vollständigkeits-Relativierung '{m.group(0)}' gefunden; "
                        "präzise benennen, ob Zielobjekte fehlen oder alle erfasst sind."
                    ),
                ))


def _check_chapter_1(
    allgemeines: Dict[str, Any],
    known_ids: Set[str],
    referenced_ids: Set[str],
    issues: List[ValidationIssue],
) -> None:
    # 1.4 <= 800 characters check + finding reference tracking
    iv_content = allgemeines.get("informationsverbund", {}).get("content") or []
    _section_finding_refs(
        iv_content,
        known_ids,
        referenced_ids,
        "1.4",
        "bsiAuditReport.allgemeines.informationsverbund",
        issues,
    )
    if len(iv_content) >= 2 and isinstance(iv_content[1], dict):
        kurzbeschreibung = strip_generated_wording(str(iv_content[1].get("text") or "").strip())
        if len(kurzbeschreibung) > 800:
            issues.append(ValidationIssue(
                code="SCOPE_DESCRIPTION_TOO_LONG",
                severity="warning",
                subchapter="1.4",
                path="bsiAuditReport.allgemeines.informationsverbund.content[1].text",
                message=f"Kurzbeschreibung des Informationsverbunds hat {len(kurzbeschreibung)} Zeichen (BSI-Richtwert <= 800 Zeichen).",
            ))

    # 1.5 Audittyp validity check
    audittyp = str(allgemeines.get("audittyp", {}).get("content") or "").strip()
    if audittyp not in VALID_AUDIT_TYPES and audittyp not in ("Erstzertifizierungsaudit", "Rezertifizierungsaudit"):
        issues.append(ValidationIssue(
            code="INVALID_AUDIT_TYPE",
            severity="blocker",
            subchapter="1.5",
            path="bsiAuditReport.allgemeines.audittyp.content",
            message=(
                f"Ungültiger oder mehrdeutiger Audittyp {audittyp!r} in Kapitel 1.5 "
                f"(zulässig: {', '.join(VALID_AUDIT_TYPES)})."
            ),
        ))

    # 1.6 Expiry check if previous certificate expiry date is present
    proj = allgemeines.get("auditprojektierung") or {}
    expiry = _parse_any_date(proj.get("vorzertifikatGueltigBis"))
    if expiry is not None:
        audit_date: Optional[date] = None
        for row in proj.get("table", {}).get("rows") or []:
            if isinstance(row, dict) and "vor-ort-audit" in str(row.get("Audit-Phasen") or "").lower():
                audit_date = _extract_first_date(row.get("Datum / Zeitraum"))
                break
        anmerkungen = ""
        for item in proj.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "prose":
                anmerkungen = str(item.get("text") or "").strip()
        if audit_date and audit_date > expiry and not anmerkungen:
            issues.append(ValidationIssue(
                code="EXPIRED_PREVIOUS_CERTIFICATE",
                severity="warning",
                subchapter="1.6",
                path="bsiAuditReport.allgemeines.auditprojektierung.content[0].text",
                message=(
                    f"Vorzertifikat gültig bis {expiry.strftime('%d.%m.%Y')} liegt vor dem Vor-Ort-Audit "
                    f"({audit_date.strftime('%d.%m.%Y')}), aber Anmerkungen zur Fristüberschreitung fehlen."
                ),
            ))

    # 1.8 Formale Grundlagen completeness
    fg_rows = allgemeines.get("formaleGrundlagen", {}).get("table", {}).get("rows") or []
    if not fg_rows:
        issues.append(ValidationIssue(
            code="EMPTY_FORMALE_GRUNDLAGEN",
            severity="blocker",
            subchapter="1.8",
            path="bsiAuditReport.allgemeines.formaleGrundlagen.table.rows",
            message="Tabelle 'Formale Grundlagen der Auditierung' (Kapitel 1.8) ist leer.",
        ))
    else:
        for idx, row in enumerate(fg_rows):
            if isinstance(row, dict) and not str(row.get("Version / Edition, Datum") or "").strip():
                issues.append(ValidationIssue(
                    code="EMPTY_FORMALE_GRUNDLAGEN",
                    severity="blocker",
                    subchapter="1.8",
                    path=f"bsiAuditReport.allgemeines.formaleGrundlagen.table.rows[{idx}].Version / Edition, Datum",
                    message=f"Fehlende Versionsangabe in Kapitel 1.8 für '{row.get('Bezeichnung', '?')}'.",
                ))


def _check_voraudit(
    voraudit: Dict[str, Any],
    known_ids: Set[str],
    referenced_ids: Set[str],
    issues: List[ValidationIssue],
) -> None:
    if voraudit:
        _check_question_block(
            voraudit,
            "bsiAuditReport.voraudit",
            known_ids,
            referenced_ids,
            issues,
            skip_after_first_false=True,
        )


def _check_chapter_3(
    doku: Dict[str, Any],
    known_ids: Set[str],
    referenced_ids: Set[str],
    issues: List[ValidationIssue],
) -> None:
    def walk(node: Dict[str, Any], path: str) -> None:
        sub = str(node.get("subchapterNumber") or "")
        skip_first = sub in ("3.3.2", "3.6.2", "3.8")
        opt = (2,) if sub == "3.4.6" else ((0,) if sub == "3.3.8" else ())
        completeness_guard = sub.startswith(("3.3", "3.4", "3.5"))
        if isinstance(node.get("content"), list):
            _check_question_block(
                node,
                path,
                known_ids,
                referenced_ids,
                issues,
                skip_after_first_false=skip_first,
                optional_question_indices=opt,
                check_completeness_wording=completeness_guard,
            )
        for key, child in node.items():
            if key in ("content", "table") or not isinstance(child, dict):
                continue
            walk(child, f"{path}.{key}")

    walk(doku, "bsiAuditReport.dokumentenpruefung")


def _check_chapter_4(ch4: Dict[str, Any], issues: List[ValidationIssue]) -> None:
    planung = ch4.get("auditplanung") or {}
    if "anzahlModellierteBausteine" in planung and planung.get("anzahlModellierteBausteine") in (None, "", 0):
        issues.append(ValidationIssue(
            code="MISSING_BAUSTEIN_COUNTS",
            severity="warning",
            subchapter="4.1",
            path="bsiAuditReport.erstellungEinesPruefplans.auditplanung.anzahlModellierteBausteine",
            message="Anzahl der im Informationsverbund modellierten Bausteine (Kapitel 4.1) ist nicht befüllt.",
        ))
    if "anzahlZuPruefendeBausteine" in planung and planung.get("anzahlZuPruefendeBausteine") in (None, "", 0):
        issues.append(ValidationIssue(
            code="MISSING_BAUSTEIN_COUNTS",
            severity="warning",
            subchapter="4.1",
            path="bsiAuditReport.erstellungEinesPruefplans.auditplanung.anzahlZuPruefendeBausteine",
            message="Anzahl der während der Zertifikatslaufzeit zu prüfenden Bausteine (Kapitel 4.1) ist nicht befüllt.",
        ))


def _check_chapter_5(
    voa: Dict[str, Any],
    known_ids: Set[str],
    referenced_ids: Set[str],
    id_category: Dict[str, str],
    issues: List[ValidationIssue],
) -> None:
    # 5.1 Wirksamkeit ISMS + Datum der letzten Managementbewertung
    s51 = voa.get("wirksamkeitSicherheitsmanagementsystem") or {}
    if s51:
        _check_question_block(
            s51,
            "bsiAuditReport.vorOrtAudit.wirksamkeitSicherheitsmanagementsystem",
            known_ids,
            referenced_ids,
            issues,
        )
        content51 = s51.get("content") or []
        questions51 = [i for i in content51 if isinstance(i, dict) and i.get("type") == "question"]
        mgmt_yes = len(questions51) >= 11 and questions51[10].get("answer") is True
        refs51, legacy51 = _section_finding_refs(
            content51,
            known_ids,
            referenced_ids,
            "5.1",
            "bsiAuditReport.vorOrtAudit.wirksamkeitSicherheitsmanagementsystem",
            [],
        )
        has_dev_51 = any(r.startswith(("AG-", "AS-")) for r in refs51) or any(c in ("AG", "AS") for c in legacy51)
        for idx, item in enumerate(content51):
            if isinstance(item, dict) and item.get("type") == "prose" and "managementbewertung" in str(item.get("label") or "").lower():
                raw_date = str(item.get("text") or "").strip()
                d_path = f"bsiAuditReport.vorOrtAudit.wirksamkeitSicherheitsmanagementsystem.content[{idx}].text"
                if raw_date and _parse_any_date(raw_date) is None:
                    issues.append(ValidationIssue(
                        code="INVALID_MANAGEMENT_REVIEW_DATE",
                        severity="blocker",
                        subchapter="5.1",
                        path=d_path,
                        message=(
                            f"'Datum der letzten Managementbewertung' enthält Freitext {raw_date!r} "
                            "statt eines Datums (DD.MM.YYYY oder YYYY-MM-DD)."
                        ),
                    ))
                elif mgmt_yes and not raw_date and not has_dev_51:
                    issues.append(ValidationIssue(
                        code="INVALID_MANAGEMENT_REVIEW_DATE",
                        severity="blocker",
                        subchapter="5.1",
                        path=d_path,
                        message="Managementbewertung mit 'Ja' bestätigt, aber 'Datum der letzten Managementbewertung' ist leer.",
                    ))

    # 5.2 Änderungen am Informationsverbund
    s52 = voa.get("aenderungenAmInformationsverbund") or {}
    if s52:
        _check_question_block(
            s52,
            "bsiAuditReport.vorOrtAudit.aenderungenAmInformationsverbund",
            known_ids,
            referenced_ids,
            issues,
            skip_after_first_false=True,
        )

    # 5.3 Behebung der Abweichungen und Empfehlungen
    s53 = voa.get("behebungAbweichungen") or {}
    if s53:
        _check_question_block(
            s53,
            "bsiAuditReport.vorOrtAudit.behebungAbweichungen",
            known_ids,
            referenced_ids,
            issues,
            skip_after_first_false=True,
        )

    # 5.4 Einhaltung der Auflagen
    s54 = voa.get("einhaltungAuflagen") or {}
    if s54:
        q54_content = s54.get("content") or []
        q0 = next((i for i in q54_content if isinstance(i, dict) and i.get("type") == "question"), None)
        if q0 is not None and q0.get("answer") is None:
            issues.append(ValidationIssue(
                code="UNANSWERED_QUESTION",
                severity="blocker",
                subchapter="5.4",
                path="bsiAuditReport.vorOrtAudit.einhaltungAuflagen.content[0].answer",
                message="Pflichtfrage unbeantwortet (null): 'Gab es im vorhergehenden Audit Auflagen?'.",
            ))
        elif q0 is not None and q0.get("answer") is True:
            sub54 = dict(s54.get("bearbeitungAuflagen") or {}, subchapterNumber="5.4")
            _check_question_block(
                sub54,
                "bsiAuditReport.vorOrtAudit.einhaltungAuflagen.bearbeitungAuflagen",
                known_ids,
                referenced_ids,
                issues,
            )

    # 5.5.1, 5.5.2, 5.5.3
    s55 = voa.get("verifikationDesITGrundschutzChecks") or {}
    bausteine = s55.get("einzelergebnisse", {}).get("bausteinPruefungen") or []
    s55_devs = [
        canonical_id(tok)
        for bp in bausteine if isinstance(bp, dict)
        for anf in (bp.get("anforderungen") or []) if isinstance(anf, dict)
        for tok in ID_RE.findall(str(anf.get("abweichungen") or ""))
        if canonical_id(tok) in known_ids and canonical_id(tok).startswith(("AG-", "AS-"))
    ]
    if isinstance(s55.get("zusammenfassung"), dict):
        _check_question_block(
            s55["zusammenfassung"],
            "bsiAuditReport.vorOrtAudit.verifikationDesITGrundschutzChecks.zusammenfassung",
            known_ids,
            referenced_ids,
            issues,
            extra_deviation_ids=s55_devs,
        )
    if isinstance(s55.get("ergebnis"), dict):
        _section_finding_refs(
            s55["ergebnis"].get("content") or [],
            known_ids,
            referenced_ids,
            "5.5.3",
            "bsiAuditReport.vorOrtAudit.verifikationDesITGrundschutzChecks.ergebnis",
            issues,
        )

    for b_idx, bp in enumerate(bausteine):
        if not isinstance(bp, dict):
            continue
        sub = str(bp.get("subchapterNumber") or f"5.5.2.{b_idx + 1}")
        b_path = f"bsiAuditReport.vorOrtAudit.verifikationDesITGrundschutzChecks.einzelergebnisse.bausteinPruefungen[{b_idx}]"
        if not str(bp.get("auditor") or "").strip():
            issues.append(ValidationIssue(
                code="MISSING_AUDITOR",
                severity="blocker",
                subchapter=sub,
                path=f"{b_path}.auditor",
                message=f"Feld 'Auditor(en)' fehlt bei Bausteinprüfung '{bp.get('baustein') or sub}'.",
            ))
        for a_idx, anf in enumerate(bp.get("anforderungen") or []):
            if not isinstance(anf, dict):
                continue
            a_path = f"{b_path}.anforderungen[{a_idx}]"
            _check_checklist_item(
                anf,
                label=str(anf.get("nummer") or f"#{a_idx + 1}"),
                subchapter=sub,
                path=a_path,
                known_ids=known_ids,
                referenced_ids=referenced_ids,
                id_category=id_category,
                is_risk_measure=False,
                issues=issues,
            )

    # 5.6.1, 5.6.2, 5.6.3
    s56 = voa.get("risikoanalyseA5") or {}
    massnahmen = s56.get("einzelergebnisseDerRisikoanalyse", {}).get("massnahmenPruefungen") or []
    s56_devs = [
        canonical_id(tok)
        for mp in massnahmen if isinstance(mp, dict)
        for tok in ID_RE.findall(str(mp.get("abweichungen") or ""))
        if canonical_id(tok) in known_ids and canonical_id(tok).startswith(("AG-", "AS-"))
    ]
    if isinstance(s56.get("zusammenfassungDerRisikoanalyse"), dict):
        _check_question_block(
            s56["zusammenfassungDerRisikoanalyse"],
            "bsiAuditReport.vorOrtAudit.risikoanalyseA5.zusammenfassungDerRisikoanalyse",
            known_ids,
            referenced_ids,
            issues,
            skip_after_first_false=True,
            extra_deviation_ids=s56_devs,
        )
    if isinstance(s56.get("ergebnisDerRisikoanalyse"), dict):
        _section_finding_refs(
            s56["ergebnisDerRisikoanalyse"].get("content") or [],
            known_ids,
            referenced_ids,
            "5.6.3",
            "bsiAuditReport.vorOrtAudit.risikoanalyseA5.ergebnisDerRisikoanalyse",
            issues,
        )

    for m_idx, mp in enumerate(massnahmen):
        if not isinstance(mp, dict):
            continue
        m_label = str(mp.get("massnahme") or "").strip()
        if not m_label:
            continue  # untouched empty template placeholder row
        m_path = f"bsiAuditReport.vorOrtAudit.risikoanalyseA5.einzelergebnisseDerRisikoanalyse.massnahmenPruefungen[{m_idx}]"
        bew = str(mp.get("bewertung") or "").strip()
        if bew and bew != "N/A" and not str(mp.get("auditor") or "").strip():
            issues.append(ValidationIssue(
                code="MISSING_AUDITOR",
                severity="blocker",
                subchapter="5.6.2",
                path=f"{m_path}.auditor",
                message=f"Feld 'Auditor(en)' fehlt bei Risikoanalyse-Maßnahme '{m_label}'.",
            ))
        _check_checklist_item(
            mp,
            label=m_label,
            subchapter="5.6.2",
            path=m_path,
            known_ids=known_ids,
            referenced_ids=referenced_ids,
            id_category=id_category,
            is_risk_measure=True,
            issues=issues,
        )


def _check_checklist_item(
    item: Dict[str, Any],
    *,
    label: str,
    subchapter: str,
    path: str,
    known_ids: Set[str],
    referenced_ids: Set[str],
    id_category: Dict[str, str],
    is_risk_measure: bool,
    issues: List[ValidationIssue],
) -> None:
    bewertung = str(item.get("bewertung") or "").strip()
    note = str(item.get("auditfeststellung") or "").strip()
    abw = str(item.get("abweichungen") or "").strip()

    item_ids = [canonical_id(tok) for tok in ID_RE.findall(abw)]
    for raw_tok in ID_RE.findall(abw):
        cid = canonical_id(raw_tok)
        referenced_ids.add(cid)
        if cid not in known_ids:
            issues.append(ValidationIssue(
                code="DANGLING_FINDING_REF",
                severity="blocker",
                subchapter=subchapter,
                path=f"{path}.abweichungen",
                message=f"Feststellungsreferenz {raw_tok} bei '{label}' existiert nicht in Kapitel 7.2.",
            ))

    has_dev = any(
        (id_category.get(cid) in ("AG", "AS") or cid.startswith(("AG-", "AS-")))
        for cid in item_ids
    ) or bool(re.match(r"^\s*\[?(?:AG|AS)\b", abw))
    only_rec = (bool(item_ids) and not has_dev) or bool(re.match(r"^\s*\[?E\b", abw))

    if has_dev and bewertung == "Umgesetzt":
        issues.append(ValidationIssue(
            code="BEWERTUNG_DEVIATION_CONFLICT",
            severity="blocker",
            subchapter=subchapter,
            path=f"{path}.bewertung",
            message=(
                f"Widerspruch bei '{label}': Bewertung steht auf 'Umgesetzt', obwohl Abweichung "
                f"({abw}) eingetragen ist."
            ),
        ))

    if bewertung and bewertung != "N/A":
        if not _has_checked_method(item.get("pruefmethode")):
            issues.append(ValidationIssue(
                code="MISSING_PRUEFMETHODE",
                severity="blocker",
                subchapter=subchapter,
                path=f"{path}.pruefmethode",
                message=f"Keine Prüfmethode (D/I/C/S/A/B) ausgewählt bei '{label}'.",
            ))
        if not note:
            issues.append(ValidationIssue(
                code="MISSING_AUDITFESTSTELLUNG",
                severity="blocker",
                subchapter=subchapter,
                path=f"{path}.auditfeststellung",
                message=f"Leeres Feld 'Auditfeststellung im Detail mit Nachweisen' bei '{label}'.",
            ))

    if is_risk_measure and note and _CROSS_REF_STUB_RE.search(note) and len(note) < 80:
        issues.append(ValidationIssue(
            code="UNRESOLVED_CROSS_REF",
            severity="blocker",
            subchapter=subchapter,
            path=f"{path}.auditfeststellung",
            message=(
                f"Unaufgelöster Querverweis in 5.6.2 bei '{label}' ({note!r}); "
                "konkreten Nachweistext aus 5.5.2 spiegeln."
            ),
        ))

    if is_risk_measure and bewertung == "Nicht umgesetzt":
        a4_status = _a4_status_from_doku(item.get("dokuAntragsteller"))
        if (a4_status == "Ja" or only_rec) and not has_dev:
            issues.append(ValidationIssue(
                code="RISK_MEASURE_DOWNGRADED_TO_E",
                severity="blocker",
                subchapter=subchapter,
                path=f"{path}.abweichungen",
                message=(
                    f"Risikoanalyse-Maßnahme '{label}' ist vor Ort 'Nicht umgesetzt'"
                    + (f" (laut A.4: {a4_status})" if a4_status else "")
                    + ", trägt aber keine Abweichung (AG/AS)."
                ),
            ))


def _check_chapter_6(
    gesamtvotum: Dict[str, Any],
    known_ids: Set[str],
    referenced_ids: Set[str],
    issues: List[ValidationIssue],
) -> None:
    text = str(gesamtvotum.get("gesamteinschaetzung") or "").strip()
    for raw_ref in extract_prose_reference_ids(text, known_ids):
        cid = canonical_id(raw_ref)
        referenced_ids.add(cid)
        if cid not in known_ids:
            issues.append(ValidationIssue(
                code="DANGLING_FINDING_REF",
                severity="blocker",
                subchapter="6",
                path="bsiAuditReport.gesamtvotum.gesamteinschaetzung",
                message=f"Referenz {raw_ref} in Kapitel 6 existiert nicht in Kapitel 7.2.",
            ))

    if len(text) < 30:
        issues.append(ValidationIssue(
            code="INCOMPLETE_GESAMTEINSCHAETZUNG",
            severity="blocker",
            subchapter="6",
            path="bsiAuditReport.gesamtvotum.gesamteinschaetzung",
            message="Gesamteinschätzung in Kapitel 6 fehlt oder ist zu kurz (< 30 Zeichen).",
        ))
    elif not _SENTENCE_END_RE.search(text):
        issues.append(ValidationIssue(
            code="INCOMPLETE_GESAMTEINSCHAETZUNG",
            severity="blocker",
            subchapter="6",
            path="bsiAuditReport.gesamtvotum.gesamteinschaetzung",
            message="Gesamteinschätzung in Kapitel 6 endet ohne Satzabschlusszeichen (abgebrochener Satz).",
        ))

    votum = gesamtvotum.get("votum") or {}
    if votum.get("entspricht") not in (True, False):
        issues.append(ValidationIssue(
            code="MISSING_VOTUM",
            severity="blocker",
            subchapter="6",
            path="bsiAuditReport.gesamtvotum.votum.entspricht",
            message="Gesamtvotum in Kapitel 6 ('erfüllt' / 'nicht erfüllt') ist nicht ausgewählt.",
        ))


def _check_orphan_findings(
    current_ids: Set[str],
    referenced_ids: Set[str],
    issues: List[ValidationIssue],
) -> None:
    orphans = sorted(
        current_ids - referenced_ids,
        key=lambda cid: (cid.split("-")[0], int(cid.split("-")[1])),
    )
    for cid in orphans:
        issues.append(ValidationIssue(
            code="ORPHAN_CURRENT_FINDING",
            severity="blocker",
            subchapter="7.2",
            path=f"finding-{cid}",
            message=f"Aktuelle Feststellung {cid} in Kapitel 7.2 wird nirgends im Hauptteil (Kapitel 1–6) referenziert.",
        ))


def _check_checker_warnings(
    entries: List[Dict[str, Any]],
    issues: List[ValidationIssue],
) -> None:
    """Surface Maker-Checker items marked `needs_human_review=True` so unverified outputs never pass silently."""
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("needs_human_review"):
            continue
        verdict = entry.get("verdict")
        task = str(entry.get("task") or entry.get("stage") or "unknown")
        probs = "; ".join(str(p) for p in (entry.get("probleme") or [])[:3])
        severity = "blocker" if verdict == "fail" else "warning"
        issues.append(ValidationIssue(
            code="CHECKER_HUMAN_REVIEW_REQUIRED",
            severity=severity,
            subchapter=str(entry.get("stage") or "QS"),
            path="bsiAuditReport.checkerWarnings",
            message=(
                f"Vier-Augen-Prüfung ({verdict or 'offen'}) erfordert manuelle Freigabe bei '{task}'"
                + (f": {probs}" if probs else ".")
            ),
        ))
