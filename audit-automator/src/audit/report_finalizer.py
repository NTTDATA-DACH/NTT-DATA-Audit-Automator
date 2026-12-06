# src/audit/report_finalizer.py
"""Final stage over the assembled (and hand-edited) report: one finding per Sachverhalt,
final numbers, and those numbers in the chapter texts.

Runs after `--generate-report` and after the auditor has edited the report, so it works on
the report JSON itself, never on the stage results: the hand edits are the single source of
truth by then. Everything outside the findings is copied through untouched, which includes
the audit plan in chapter 4 the audit has already been scheduled by.

Deterministic first, the model on the residual:
  * rows with identical text (after normalising) are duplicates by code;
  * the model groups semantic duplicates and qualifying recommendation summaries (> 7 similar
    current recommendations showing a structural problem) in ONE call over all rows of
    chapter 7.2; the checker re-judges the groups;
  * code applies a group only at or above FINALIZER_CONFIDENCE_THRESHOLD and only with IDs
    it sent, closes a superseded finding of the previous audit with a reference to the
    newer one, drops a new finding contained in an existing one, renumbers the remaining
    new findings per category after the previous audit's numbers, and updates references
    across the chapters without duplicating Chapter 7 descriptions;
  * the same model call names the open findings of the previous audit that concern the
    document review (A.0 to A.6); those the current audit did not find again are closed,
    since the documents have been reviewed in full.
"""
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from google.cloud.exceptions import NotFound

from src.assets_loader import load_asset_json
from src.audit.report_generator import ReportGenerator
from src.audit.report_references import (
    CHAPTER_7_EMBEDDED_REF_RE,
    ID_RE,
    canonical_id,
    centralize_findings,
    extract_prose_reference_ids,
    fallback_assessment,
    is_compliance_question,
    is_reference_prose_item,
    reference_text,
    remap_prose_reference_ids,
    update_reference_text,
    validate_report_references,
)
from src.clients.ai_client import AiClient, current_stage
from src.clients.gcs_client import GcsClient
from src.config import AppConfig
from src.constants import (
    FINAL_REPORT_SUFFIX,
    FINALIZER_BASE,
    FINALIZER_CONFIDENCE_THRESHOLD,
    FINALIZER_MAX_NEW_PER_GROUP,
    FINALIZER_RECOMMENDATION_AG_THRESHOLD,
    PROMPT_CONFIG_PATH,
    REPORT_FILE_PREFIX,
    RESULTS_BASE,
)

STAGE_NAME = "Finalize-Report"

# Chapter 7.2: one table per category. The table a row sits in decides its category.
FINDINGS_TABLES = {
    "AS": "schwerwiegendeAbweichungen",
    "AG": "geringfuegigeAbweichungen",
    "E": "empfehlungen",
}
DESCRIPTION_COLUMNS = ("Beschreibung der Abweichung", "Beschreibung der Empfehlung")
PREVIOUS_SOURCE_PREFIX = "Previous Audit"
# A previous-audit finding whose status starts with one of these is already closed; every
# other status ("Offen", "Teilweise", "Zur Umsetzung empfohlen", ...) counts as open.
CLOSED_STATUS_PREFIXES = ("korrekt", "geschlossen", "behoben", "erledigt", "umgesetzt")
NOT_REFOUND_STATUS = "Geschlossen (Dokumentenprüfung: nicht erneut festgestellt)"

_ID_RE = re.compile(r"^\s*(AG|AS|E)-0*(\d+)\s*$")
# "[AG] text", "[AG-12] text" and the untouched "[OK] text" of a Feststellung item.
_FINDING_TEXT_RE = re.compile(r"^\[(AG|AS|E|OK)(?:-\d+)?\]\s*(.*)$", re.DOTALL)
# Old reports repeat the number inside the text ("AG-8.: ..."); it is no part of the content.
_LEADING_ID_RE = re.compile(r"^(ag|as|e)-\d+\s*\.?\s*:?\s*")
_NON_WORD_RE = re.compile(r"[^0-9a-zäöüß]+")


def normalize_text(text: Any) -> str:
    """Comparison form of a finding text: case, punctuation, spacing and a leading ID ignored."""
    lowered = str(text or "").strip().lower()
    lowered = _LEADING_ID_RE.sub("", lowered)
    return " ".join(_NON_WORD_RE.sub(" ", lowered).split())


def is_open_status(status: Any) -> bool:
    """True unless the status says the finding is done."""
    return not str(status or "").strip().lower().startswith(CLOSED_STATUS_PREFIXES)


def parse_finding_id(value: Any) -> Tuple[Optional[str], Optional[int]]:
    """'AG-08' -> ('AG', 8); anything else -> (None, None)."""
    match = _ID_RE.match(str(value or ""))
    if not match:
        return None, None
    return match.group(1), int(match.group(2))


@dataclass
class Finding:
    """One row of chapter 7.2 while the stage works on it."""
    key: str                      # the model's handle: the row's Nummer, made unique
    category: str                 # from the table the row sits in
    number: Optional[int]
    description: str
    source: str
    previous: bool
    open: bool                    # status does not say the finding is done
    row: Dict[str, Any]
    order: int                    # position over all tables, for stable sorting
    aliases: List[str] = field(default_factory=list)
    ag_summary: bool = False
    final_id: Optional[str] = None
    folded_into: Optional[str] = None   # key of the finding this one is dropped in favour of
    closed_by: Optional[str] = None     # key of the newer finding this previous one yields to
    refound: bool = False               # a finding of the current audit was folded into this one
    closed_not_refound: bool = False    # document-review finding the current audit did not meet again

    @property
    def dropped(self) -> bool:
        return self.folded_into is not None


@dataclass
class Decision:
    """One duplicate or recommendation-summary group and what became of it."""
    ids: List[str]
    behalten: str
    konfidenz: float
    begruendung: str
    quelle: str                   # "deterministisch" | "modell"
    art: str = "duplikat"
    zusammenfassung: str = ""
    status: str = "offen"
    wirkung: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ids": self.ids, "behalten": self.behalten, "konfidenz": self.konfidenz,
            "begruendung": self.begruendung, "quelle": self.quelle, "art": self.art,
            "zusammenfassung": self.zusammenfassung, "status": self.status,
            "wirkung": self.wirkung,
        }


def _validate_input_table_ids(report: Dict[str, Any]) -> None:
    """Reject malformed, wrong-table or same-origin duplicate Chapter 7.2 IDs before grouping.

    A cross-origin collision (previous 'E-01' vs unfinalized new 'E-1') is allowed on input
    because `_assign_numbers` renumbers new findings after previous ones; `validate_report_references`
    still enforces strict global uniqueness on the finalized output.
    """
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    seen_by_origin: Dict[Tuple[bool, str], str] = {}
    errors: List[str] = []
    for category, table_key in FINDINGS_TABLES.items():
        for row in tables.get(table_key, {}).get("table", {}).get("rows", []):
            nummer = row.get("Nummer")
            if not isinstance(nummer, str) or not ID_RE.fullmatch(nummer.strip()) or not nummer.strip().startswith(category + "-"):
                errors.append(f"Invalid Chapter 7 ID {nummer!r} in {table_key}")
                continue
            previous = str(row.get("Quelle (Kapitel)") or "").startswith(PREVIOUS_SOURCE_PREFIX)
            canon = canonical_id(nummer.strip())
            origin_key = (previous, canon)
            if origin_key in seen_by_origin:
                errors.append(f"Duplicate Chapter 7 ID: {nummer}")
            seen_by_origin[origin_key] = nummer
    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))


def collect_findings(report: Dict[str, Any]) -> List[Finding]:
    """Reads the three tables of chapter 7.2 into Finding objects (rows are shared, not copied)."""
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    findings: List[Finding] = []
    seen_keys: Dict[str, int] = {}
    for category, table_key in FINDINGS_TABLES.items():
        rows = tables.get(table_key, {}).get("table", {}).get("rows", [])
        for row in rows:
            nummer = str(row.get("Nummer") or "").strip()
            id_category, number = parse_finding_id(nummer)
            if id_category and id_category != category:
                logging.warning(
                    f"Row '{nummer}' sits in the {category} table but carries a {id_category} number; "
                    f"the table decides, the row is treated as {category}."
                )
            key = nummer or f"{category}-?"
            seen_keys[key] = seen_keys.get(key, 0) + 1
            if seen_keys[key] > 1:
                key = f"{key}#{seen_keys[key]}"
            description = next((str(row[c]) for c in DESCRIPTION_COLUMNS if row.get(c)), "")
            source = str(row.get("Quelle (Kapitel)") or "")
            findings.append(Finding(
                key=key, category=category, number=number, description=description, source=source,
                previous=source.startswith(PREVIOUS_SOURCE_PREFIX), open=is_open_status(row.get("Status")),
                row=row, order=len(findings),
            ))
    return findings


def deterministic_groups(findings: List[Finding]) -> List[Decision]:
    """Rows with the same normalised text are one finding; the oldest one is kept."""
    by_text: Dict[str, List[Finding]] = {}
    for finding in findings:
        text = normalize_text(finding.description)
        if text:
            by_text.setdefault(text, []).append(finding)
    decisions = []
    for members in by_text.values():
        if len(members) < 2:
            continue
        if (len(members) > FINALIZER_RECOMMENDATION_AG_THRESHOLD
                and all(not member.previous and member.category == "E" for member in members)):
            # More than 7 repeated current recommendations may indicate a structural AG;
            # let the model evaluate them instead of collapsing them into one E.
            continue
        keep = _oldest(members)
        current = [m for m in members if not m.previous]
        if current and len(current) < len(members) and len({m.category for m in members}) > 1:
            keep = _oldest(current)  # the same text, re-graded: the current grading applies
        decision = Decision(
            ids=[m.key for m in members], behalten=keep.key, konfidenz=1.0,
            begruendung="Identischer Text.", quelle="deterministisch",
        )
        guard = group_guard(members, keep)
        if guard:
            decision.status = guard
        decisions.append(decision)
    return decisions


def _oldest(members: List[Finding]) -> Finding:
    """Previous-audit findings before new ones, then the lower number, then table order."""
    return min(members, key=lambda f: (not f.previous, f.number if f.number is not None else 10**9, f.order))


def group_guard(members: List[Finding], keep: Finding) -> Optional[str]:
    """Structural reasons not to apply a duplicate group, however sure the model (or the text match) is.

    An Abweichung and an Empfehlung of the same audit are different things by the
    Auditierungsschema, so a group mixing them within one audit is a topic cluster, not a
    duplicate. Across audits a changed category is a re-grading (yesterday's AG is only an E
    today, or the other way round); that is allowed, but the current finding must be the one
    kept, since the current grading applies and the previous one is closed with a reference to
    it. Groups with many current findings are clusters as well. Each case is logged as
    'manuell pruefen' and leaves the report untouched.
    """
    for previous, origin in ((True, "des vorherigen Audits"), (False, "des aktuellen Audits")):
        categories = sorted({m.category for m in members if m.previous == previous})
        if len(categories) > 1:
            return f"manuell pruefen: Kategorien gemischt ({', '.join(categories)}) innerhalb {origin}"
    new_members = [m for m in members if not m.previous]
    if len(new_members) > FINALIZER_MAX_NEW_PER_GROUP:
        return (f"manuell pruefen: Gruppe zu gross ({len(new_members)} Feststellungen des aktuellen Audits, "
                f"hoechstens {FINALIZER_MAX_NEW_PER_GROUP})")
    if keep.previous and any(m.category != keep.category for m in new_members):
        new_category = next(m.category for m in new_members)
        return (f"manuell pruefen: Neubewertung ({keep.category} -> {new_category}), aber die alte "
                f"Feststellung soll behalten werden")
    return None


class ReportFinalizer:
    """Deduplicates, numbers and cross-references the findings of an assembled report."""

    def __init__(self, config: AppConfig, gcs_client: GcsClient, ai_client: AiClient):
        self.config = config
        self.gcs_client = gcs_client
        self.ai_client = ai_client
        stage_config = load_asset_json(PROMPT_CONFIG_PATH)["stages"][STAGE_NAME]["duplikate"]
        self.prompt_template: str = "\n\n".join(filter(None, (
            stage_config["prompt"], stage_config.get("ag_zusammenfassung", "")
        )))
        self.schema = load_asset_json(stage_config["schema_path"])
        logging.info(f"Report Finalizer initialized (confidence threshold {FINALIZER_CONFIDENCE_THRESHOLD}).")

    # ------------------------------------------------------------------ files
    async def latest_report_path(self) -> str:
        """The newest assembled report under results/, by its date stamp; finals excluded."""
        names = await self.gcs_client.list_blob_names_async(f"{RESULTS_BASE}/{REPORT_FILE_PREFIX}")
        candidates = sorted(
            n for n in names
            if n.endswith(".json") and not n.endswith(f"{FINAL_REPORT_SUFFIX}.json")
        )
        if not candidates:
            raise FileNotFoundError(
                f"No report found under gs://{self.config.bucket_name}/{RESULTS_BASE}/{REPORT_FILE_PREFIX}*.json. "
                "Run --generate-report first or pass the report path to --finalize-report."
            )
        return candidates[-1]

    @staticmethod
    def output_path_for(report_path: str) -> str:
        """results/report_261019.json -> results/report_261019_final.json (idempotent on a final)."""
        stem = report_path[:-5] if report_path.endswith(".json") else report_path
        if stem.endswith(FINAL_REPORT_SUFFIX):
            stem = stem[: -len(FINAL_REPORT_SUFFIX)]
        return f"{stem}{FINAL_REPORT_SUFFIX}.json"

    @staticmethod
    def log_path_for(report_path: str) -> str:
        name = report_path.rsplit("/", 1)[-1]
        stem = name[:-5] if name.endswith(".json") else name
        if stem.endswith(FINAL_REPORT_SUFFIX):
            stem = stem[: -len(FINAL_REPORT_SUFFIX)]
        return f"{FINALIZER_BASE}/{stem}_finalize_log.json"

    # ------------------------------------------------------------------ model
    def _model_items(self, findings: List[Finding]) -> List[Dict[str, Any]]:
        return [
            {
                "id": f.key,
                "kategorie": f.category,
                "herkunft": "vorheriges Audit" if f.previous else "aktuelles Audit",
                "quelle": f.source,
                "status": f.row.get("Status"),
                "offen": f.open,
                "beschreibung": f.description,
            }
            for f in findings
        ]

    async def _model_groups(self, findings: List[Finding]) -> Tuple[Dict[str, Any], str]:
        """The model's duplicate groups, from the run directory when the input is unchanged."""
        items = self._model_items(findings)
        prompt = self.prompt_template.replace(
            "{findings_json}", json.dumps(items, ensure_ascii=False, indent=1)
        )
        key_material = json.dumps(
            {"prompt": prompt, "schema": self.schema, "model": self.ai_client.model,
             "thinking": self.ai_client._resolve_thinking_level()},
            sort_keys=True, ensure_ascii=False,
        )
        key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:16]
        cache_path = f"{FINALIZER_BASE}/{key}/duplicate_groups.json"
        try:
            cached = await self.gcs_client.read_json_async(cache_path)
            logging.info(f"Duplicate groups for this report already exist at {cache_path}; no model call.")
            return cached, "cache"
        except NotFound:
            pass

        logging.info(f"Asking the model for duplicate groups over {len(items)} findings...")
        response = await self.ai_client.generate_checked_json_response(
            prompt=prompt,
            json_schema=self.schema,
            request_context_log=f"{STAGE_NAME}: duplikate",
        )
        # Raw answer first, so a bug in the code below costs a re-parse and not a second call.
        await self.gcs_client.write_json_async(response, cache_path)
        return response, "modell"

    # ------------------------------------------------------------------ decisions
    @staticmethod
    def _resolve_key(findings_by_key: Dict[str, Finding], raw_id: Any) -> Optional[str]:
        """Maps an ID the model returned onto a sent key: exact first, by number if unambiguous."""
        raw = str(raw_id or "").strip()
        if raw in findings_by_key:
            return raw
        category, number = parse_finding_id(raw)
        if category is None:
            return None
        matches = [k for k, f in findings_by_key.items() if (f.category, f.number) == (category, number)]
        return matches[0] if len(matches) == 1 else None

    def _model_decisions(self, response: Dict[str, Any], findings_by_key: Dict[str, Finding]) -> List[Decision]:
        decisions = []
        for group in response.get("gruppen") or []:
            ids, unknown = [], []
            for raw in group.get("ids") or []:
                key = self._resolve_key(findings_by_key, raw)
                if key is None:
                    unknown.append(str(raw))
                elif key not in ids:
                    ids.append(key)
            keep = self._resolve_key(findings_by_key, group.get("behalten"))
            try:
                confidence = float(group.get("konfidenz"))
            except (TypeError, ValueError):
                confidence = 0.0
            art = str(group.get("art") or "duplikat")
            decision = Decision(
                ids=ids + unknown, behalten=str(group.get("behalten") or ""), konfidenz=confidence,
                begruendung=str(group.get("begruendung") or ""), quelle="modell",
                art=art, zusammenfassung=str(group.get("zusammenfassung") or "").strip(),
            )
            if unknown:
                decision.status = f"verworfen: unbekannte IDs {unknown}"
            elif len(ids) < 2:
                decision.status = "verworfen: weniger als zwei Feststellungen"
            elif keep is None or keep not in ids:
                decision.status = "verworfen: 'behalten' ist keine ID der Gruppe"
            elif art == "ag_zusammenfassung":
                members = [findings_by_key[key] for key in ids]
                if len(ids) <= FINALIZER_RECOMMENDATION_AG_THRESHOLD:
                    decision.status = (
                        f"manuell pruefen: AG-Zusammenfassung erfordert mehr als "
                        f"{FINALIZER_RECOMMENDATION_AG_THRESHOLD} Empfehlungen"
                    )
                elif any(member.previous or member.category != "E" for member in members):
                    decision.status = "manuell pruefen: AG-Zusammenfassung nur aus aktuellen Empfehlungen zulässig"
                elif not decision.zusammenfassung:
                    decision.status = "manuell pruefen: AG-Zusammenfassung ohne Zusammenfassungstext"
                else:
                    decision.behalten = keep
            elif art != "duplikat":
                decision.status = f"verworfen: unbekannte Gruppenart '{art}'"
            else:
                decision.behalten = keep
                guard = self._group_guard(ids, keep, findings_by_key)
                if guard:
                    decision.status = guard
            decisions.append(decision)
        return decisions

    @staticmethod
    def _group_guard(ids: List[str], keep: str, findings_by_key: Dict[str, Finding]) -> Optional[str]:
        return group_guard([findings_by_key[k] for k in ids], findings_by_key[keep])

    @staticmethod
    def _apply(decisions: List[Decision], findings_by_key: Dict[str, Finding]) -> None:
        """Marks dropped and closed findings. Groups are applied in order; a member another
        group already resolved is skipped, and a kept finding that was itself folded away
        is followed to its survivor, so no row is resolved twice."""
        def survivor(key: str) -> str:
            seen = set()
            while key not in seen:
                seen.add(key)
                f = findings_by_key[key]
                nxt = f.folded_into or f.closed_by
                if nxt is None:
                    return key
                key = nxt
            return key

        for decision in decisions:
            if decision.status != "offen":
                continue
            if decision.konfidenz < FINALIZER_CONFIDENCE_THRESHOLD:
                decision.status = f"manuell pruefen: Konfidenz {decision.konfidenz:.2f} unter {FINALIZER_CONFIDENCE_THRESHOLD}"
                continue
            keep_key = survivor(decision.behalten)
            keep = findings_by_key[keep_key]
            members = [
                findings_by_key[k] for k in decision.ids
                if k != keep_key and findings_by_key[k].folded_into is None and findings_by_key[k].closed_by is None
            ]
            if not members:
                decision.status = "uebersprungen: alle Mitglieder bereits durch eine fruehere Gruppe aufgeloest"
                continue
            if decision.art == "ag_zusammenfassung":
                summary_members = [keep, *members]
                if len(summary_members) <= FINALIZER_RECOMMENDATION_AG_THRESHOLD:
                    decision.status = (
                        f"manuell pruefen: AG-Zusammenfassung erfordert mehr als "
                        f"{FINALIZER_RECOMMENDATION_AG_THRESHOLD} aktive Empfehlungen"
                    )
                    continue
                if any(member.previous or member.category != "E" for member in summary_members):
                    decision.status = "manuell pruefen: AG-Zusammenfassung nur aus aktuellen Empfehlungen zulässig"
                    continue
                if not decision.zusammenfassung:
                    decision.status = "manuell pruefen: AG-Zusammenfassung ohne Zusammenfassungstext"
                    continue
                keep.aliases.append(keep.description)
                sources = list(dict.fromkeys(
                    part.strip()
                    for member in summary_members
                    for part in str(member.source or "").split(",")
                    if part.strip()
                ))
                constituent_details = list(dict.fromkeys(
                    f"[{member.source or '?'}] {member.description.strip()}"
                    for member in summary_members
                    if member.description and member.description.strip()
                ))
                full_description = decision.zusammenfassung
                if constituent_details and normalize_text(decision.zusammenfassung) not in {
                    normalize_text(d) for d in constituent_details
                }:
                    full_description = (
                        f"{decision.zusammenfassung} "
                        f"(Zusammengefasste Einzelempfehlungen: {'; '.join(constituent_details)})"
                    )
                keep.category = "AG"
                keep.description = full_description
                keep.source = ", ".join(sources) or keep.source
                keep.row.pop("Beschreibung der Empfehlung", None)
                keep.row["Beschreibung der Abweichung"] = full_description
                keep.row["Quelle (Kapitel)"] = keep.source
                keep.row["Status"] = "Offen"
                keep.row["Behebungsfrist"] = "30 Tage nach Audit"
                keep.ag_summary = True
                decision.wirkung.append(
                    f"{len(summary_members)} Empfehlungen zu einer strukturellen AG zusammengefasst"
                )
            if keep_key != decision.behalten:
                decision.wirkung.append(f"'{decision.behalten}' ist bereits in '{keep_key}' aufgegangen; diese wird behalten")
            for member in members:
                if member.previous:
                    member.closed_by = keep_key
                    decision.wirkung.append(f"{member.key} (vorheriges Audit) geschlossen mit Verweis auf {keep_key}")
                else:
                    member.folded_into = keep_key
                    decision.wirkung.append(f"{member.key} (aktuelles Audit) entfaellt, Fundstelle verweist auf {keep_key}")
                    if keep.previous:
                        keep.refound = True
                        chapter = member.source or "?"
                        keep.row["Status"] = f"Offen (erneut festgestellt, Kapitel {chapter})"
                        decision.wirkung.append(f"{keep_key}: Status auf 'Offen (erneut festgestellt, Kapitel {chapter})' gesetzt")
            regraded = sorted({m.category for m in members if m.previous and m.category != keep.category})
            if decision.art == "ag_zusammenfassung":
                decision.status = "angewendet (E -> AG; Zusammenfassung)"
            else:
                decision.status = f"angewendet (Neubewertung {regraded[0]} -> {keep.category})" if regraded else "angewendet"

    @staticmethod
    def _close_not_refound(response: Dict[str, Any], findings_by_key: Dict[str, Finding]) -> Tuple[List[str], List[str]]:
        """Closes the open document-review findings of the previous audit that no finding of
        the current audit matched. The documents were reviewed in full, so a deviation that
        was not found again is gone; on-site findings are not touched, they are judged later.
        Returns (closed keys, IDs the model named that were not open previous findings)."""
        closed, ignored = [], []
        for raw in response.get("dokumentenpruefung_ids") or []:
            key = ReportFinalizer._resolve_key(findings_by_key, raw)
            f = findings_by_key.get(key) if key else None
            if f is None or not f.previous or not f.open:
                ignored.append(str(raw))
                continue
            if f.refound or f.closed_by or f.closed_not_refound:
                continue
            f.closed_not_refound = True
            f.row["Status"] = NOT_REFOUND_STATUS
            closed.append(f.key)
        return closed, ignored

    # ------------------------------------------------------------------ numbering and tables
    @staticmethod
    def _assign_numbers(findings: List[Finding]) -> Dict[str, str]:
        """Previous findings keep their number as written; new ones continue per category."""
        renumbered: Dict[str, str] = {}
        for category in FINDINGS_TABLES:
            in_category = [f for f in findings if f.category == category]
            highest = max((f.number for f in in_category if f.previous and f.number is not None), default=0)
            for f in in_category:
                if f.previous:
                    f.final_id = f.key.split("#")[0]
            new_ones = [f for f in in_category if not f.previous and not f.dropped]
            new_ones.sort(key=lambda f: (f.number if f.number is not None else 10**9, f.order))
            for f in new_ones:
                highest += 1
                f.final_id = f"{category}-{highest:02d}"
                if f.key.split("#")[0] != f.final_id:
                    renumbered[f.key] = f.final_id
        return renumbered

    @staticmethod
    def _final_id_of(findings_by_key: Dict[str, Finding], key: str) -> str:
        seen = set()
        while key not in seen:
            seen.add(key)
            f = findings_by_key[key]
            nxt = f.folded_into or f.closed_by
            if nxt is None:
                return f.final_id or f.key
            key = nxt
        return findings_by_key[key].final_id or key

    def _rebuild_tables(self, report: Dict[str, Any], findings: List[Finding], findings_by_key: Dict[str, Finding]) -> None:
        tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
        # Map canonical ID -> final ID where unambiguous; cross-origin collisions ('E-01' previous
        # vs 'E-1' current) keep exact string lookup first so neither shadows the other.
        exact_map = {f.key.split("#")[0]: self._final_id_of(findings_by_key, f.key) for f in findings if ID_RE.fullmatch(f.key.split("#")[0])}
        canonical_counts: Dict[str, int] = {}
        for f in findings:
            raw = f.key.split("#")[0]
            if ID_RE.fullmatch(raw):
                canon = canonical_id(raw)
                canonical_counts[canon] = canonical_counts.get(canon, 0) + 1
        canonical_map = {
            canonical_id(f.key.split("#")[0]): self._final_id_of(findings_by_key, f.key)
            for f in findings
            if ID_RE.fullmatch(f.key.split("#")[0]) and canonical_counts.get(canonical_id(f.key.split("#")[0])) == 1
        }

        def remap_id_token(token: str) -> str:
            if token in exact_map:
                return exact_map[token]
            return canonical_map.get(canonical_id(token), token)

        for category, table_key in FINDINGS_TABLES.items():
            if table_key not in tables:
                continue
            kept = [f for f in findings if f.category == category and not f.dropped]
            for f in kept:
                for column in DESCRIPTION_COLUMNS:
                    if isinstance(f.row.get(column), str):
                        # Strip only an explicit self-ID prefix with '.' or ':' ('AG-8.: ...'), never 'AS-400 ...'.
                        text = re.sub(r"^\s*(?:AG|AS|E)-\d+\s*(?:\.\s*:?|:)\s*", "", f.row[column])
                        f.row[column] = CHAPTER_7_EMBEDDED_REF_RE.sub(
                            lambda m: remap_id_token(m.group("id")), text
                        )
                f.row["Nummer"] = f.final_id
                if f.closed_by:
                    f.row["Status"] = f"Geschlossen, siehe {self._final_id_of(findings_by_key, f.closed_by)}"
                elif isinstance(f.row.get("Status"), str):
                    f.row["Status"] = ID_RE.sub(lambda m: remap_id_token(m.group()), f.row["Status"])
            kept.sort(key=lambda f: (parse_finding_id(f.final_id)[1] or 10**9, f.order))
            tables[table_key].setdefault("table", {})["rows"] = [f.row for f in kept]

    # ------------------------------------------------------------------ chapter texts
    def _reference_chapters(self, report: Dict[str, Any], findings: List[Finding],
                            findings_by_key: Dict[str, Finding]) -> Tuple[List[Dict[str, Any]], List[str]]:
        """Resolve legacy findings and remap explicit references in designated reference fields only."""
        by_text: Dict[str, List[Finding]] = {}
        for f in findings:
            for desc in (f.description, *f.aliases):
                if desc:
                    by_text.setdefault(normalize_text(desc), []).append(f)
        references, unmatched = [], []

        def match_legacy(category: str, text: str) -> Tuple[Optional[Finding], str]:
            norm = normalize_text(text)
            exact = by_text.get(norm, [])
            same_category = [f for f in exact if f.category == category or (category == "E" and f.ag_summary)]
            if same_category:
                return same_category[0], "exakt"
            return None, ""

        exact_old: Dict[str, Finding] = {}
        canonical_old: Dict[str, Optional[Finding]] = {}
        for f in findings:
            raw = f.key.split("#")[0]
            if ID_RE.fullmatch(raw):
                exact_old[raw] = f
                canon = canonical_id(raw)
                canonical_old[canon] = None if canon in canonical_old else f

        def lookup_old(token: str) -> Optional[Finding]:
            if token in exact_old:
                return exact_old[token]
            return canonical_old.get(canonical_id(token))

        def survivor_of(finding: Finding) -> Finding:
            cur = finding
            seen = set()
            while cur.key not in seen and (cur.folded_into or cur.closed_by):
                seen.add(cur.key)
                cur = findings_by_key[cur.folded_into or cur.closed_by]
            return cur

        def remap_prose(text: str) -> Tuple[str, List[Finding]]:
            touched: List[Finding] = []

            def replace_one(value: str) -> str:
                finding = lookup_old(value)
                if finding is None:
                    raise ValueError(f"Report reference validation failed: missing ID {value}")
                touched.append(survivor_of(finding))
                return self._final_id_of(findings_by_key, finding.key)

            return remap_prose_reference_ids(text, replace_one), touched

        def remap_bare_ids(text: str) -> str:
            def replace_id(m):
                value = m.group()
                finding = lookup_old(value)
                if finding is None:
                    raise ValueError(f"Report reference validation failed: missing ID {value}")
                return self._final_id_of(findings_by_key, finding.key)
            return ID_RE.sub(replace_id, text)

        def sync_promoted_ag_answers(content: Optional[list], survivors: List[Finding]) -> bool:
            if not content or not any(s.ag_summary for s in survivors):
                return False
            compliance = [item for item in content if is_compliance_question(item)]
            if len(compliance) == 1 and compliance[0].get("answer") is True:
                compliance[0]["answer"] = False
                return True
            return False

        def walk(node: Any, path: str, chapter: str, content: Optional[list] = None) -> None:
            if isinstance(node, dict):
                local_content = node.get("content") if isinstance(node.get("content"), list) else content
                if node.get("type") == "finding" and isinstance(node.get("findingText"), str):
                    if "findingReferences" in node:
                        refs = node["findingReferences"]
                        visible = extract_prose_reference_ids(node["findingText"])
                        if (not isinstance(refs, list)
                                or any(not isinstance(ref, str) or not ID_RE.fullmatch(ref) for ref in refs)
                                or len(refs) != len(set(refs))
                                or {canonical_id(r) for r in refs} != {canonical_id(v) for v in visible}):
                            raise ValueError(f"Report reference validation failed: inconsistent targets at {path}")
                        old_fallback = fallback_assessment(local_content or [])
                        remapped_text, survivors = remap_prose(node["findingText"])
                        remapped_refs = list(dict.fromkeys(remap_bare_ids(ref) for ref in refs))
                        flipped = sync_promoted_ag_answers(local_content, survivors)
                        if flipped and old_fallback and old_fallback in remapped_text:
                            remapped_text = remapped_text.replace(old_fallback, fallback_assessment(local_content or ""), 1)
                        node["findingReferences"] = remapped_refs
                        node["findingText"] = update_reference_text(remapped_text, remapped_refs)
                        references.append({"path": path, "final_ids": remapped_refs, "match": "id"})
                        return
                    m = _FINDING_TEXT_RE.match(node["findingText"])
                    if m and m.group(1) != "OK" and m.group(2).strip():
                        category, text = m.group(1), m.group(2).strip()
                        explicit = ID_RE.findall(node["findingText"].split("]", 1)[0])
                        if explicit:
                            target = lookup_old(explicit[0])
                            valid_cat = target is not None and (
                                target.category == category or (category == "E" and target.ag_summary)
                            )
                            valid_desc = target is not None and normalize_text(text) in {
                                normalize_text(d) for d in (target.description, *target.aliases) if d
                            }
                            if not valid_cat or not valid_desc:
                                raise ValueError(f"Report reference validation failed: incorrect target at {path}")
                            finding, how = target, "id"
                        else:
                            finding, how = match_legacy(category, text)
                        if finding is None:
                            unmatched.append(path)
                            logging.error(f"No unambiguous chapter 7.2 row matches the Feststellung at {path}.")
                        else:
                            surv = survivor_of(finding)
                            final_id = self._final_id_of(findings_by_key, finding.key)
                            sync_promoted_ag_answers(local_content, [surv])
                            assessment = node.pop("assessment", "") or fallback_assessment(local_content or [])
                            node["findingReferences"] = [final_id]
                            node["findingText"] = " ".join(filter(None, (assessment, reference_text([final_id]))))
                            references.append({"path": path, "finding": finding.key, "final_id": final_id, "match": how})
                    elif not m or m.group(1) == "OK":
                        node["findingText"], _ = remap_prose(node["findingText"])
                    return

                if node.get("type") == "prose" and isinstance(node.get("text"), str):
                    if is_reference_prose_item(chapter, node):
                        if "findingReferences" in node:
                            refs = node["findingReferences"]
                            visible = extract_prose_reference_ids(node["text"])
                            if (not isinstance(refs, list)
                                    or any(not isinstance(ref, str) or not ID_RE.fullmatch(ref) for ref in refs)
                                    or len(refs) != len(set(refs))
                                    or {canonical_id(r) for r in refs} != {canonical_id(v) for v in visible}):
                                raise ValueError(f"Report reference validation failed: inconsistent targets at {path}")
                            remapped_text, _ = remap_prose(node["text"])
                            remapped_refs = list(dict.fromkeys(remap_bare_ids(ref) for ref in refs))
                            node["findingReferences"] = remapped_refs
                            node["text"] = update_reference_text(remapped_text, remapped_refs, summary=True)
                        else:
                            remapped_text, _ = remap_prose(node["text"])
                            found_refs = extract_prose_reference_ids(remapped_text)
                            if found_refs:
                                node["findingReferences"] = found_refs
                                remapped_text = update_reference_text(remapped_text, found_refs, summary=True)
                            node["text"] = remapped_text
                    return

                for k, v in list(node.items()):
                    if k == "table":
                        continue
                    field_path = f"{path}.{k}"
                    if k == "gesamteinschaetzung" and isinstance(v, str):
                        node[k], _ = remap_prose(v)
                    elif k == "abweichungen" and isinstance(v, str):
                        node[k] = remap_bare_ids(v)
                    elif isinstance(v, (dict, list)):
                        walk(v, field_path, chapter, local_content)
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    if isinstance(v, (dict, list)):
                        walk(v, f"{path}[{i}]", chapter, content)

        root = report["bsiAuditReport"]
        for chapter, content in root.items():
            if chapter not in ("titlePage", "allgemeines", "erstellungEinesPruefplans", "anhang"):
                walk(content, f"bsiAuditReport.{chapter}", chapter)
        return references, unmatched

    # ------------------------------------------------------------------ chapters 5.3 / 5.4
    MAX_LISTED_OPEN = 15

    def _fill_behebung_und_auflagen(self, report: Dict[str, Any], findings: List[Finding],
                                    findings_by_key: Dict[str, Finding]) -> Dict[str, int]:
        """Answers 5.3 from the closure analysis and 5.4's first question from its table.

        5.3: Q1 is whether the previous report carried findings at all, Q2 whether every
        previous deviation (AG/AS) is closed by now, Q3 the same for recommendations (E).
        Closure cannot attest the Frist was met, only that nothing stayed open; what is
        still open is named in the Feststellung with its final number and status. The text
        carries no [Kategorie] prefix, so _reference_chapters never takes it for a finding.
        5.4's Bearbeitung questions need the on-site judgment and stay with the auditor.
        """
        voa = report.get("bsiAuditReport", {}).get("vorOrtAudit", {})

        def open_at_end(f: Finding) -> bool:
            return f.previous and f.open and not f.closed_by and not f.closed_not_refound and not f.dropped

        previous = [f for f in findings if f.previous]
        open_dev = [f for f in previous if open_at_end(f) and f.category in ("AG", "AS")]
        open_rec = [f for f in previous if open_at_end(f) and f.category == "E"]

        def listed(items: List[Finding]) -> str:
            ids = [f"{self._final_id_of(findings_by_key, f.key)} ({f.row.get('Status') or 'offen'})" for f in items]
            if len(ids) > self.MAX_LISTED_OPEN:
                ids = ids[:self.MAX_LISTED_OPEN] + [f"... (insgesamt {len(items)})"]
            return ", ".join(ids)

        filled = 0
        for item in voa.get("behebungAbweichungen", {}).get("content", []):
            if item.get("type") == "question":
                question = str(item.get("questionText") or "")
                if "vorhergehenden Auditbericht" in question:
                    item["answer"] = bool(previous)
                    filled += 1
                elif previous and "behoben" in question:
                    item["answer"] = not open_dev
                    filled += 1
                elif previous and "Empfehlungen" in question and "berücksichtigt" in question:
                    item["answer"] = not open_rec
                    filled += 1
            elif item.get("type") == "finding" and not str(item.get("findingText") or "").strip():
                parts = []
                if open_dev:
                    parts.append(f"Noch offene Abweichungen des vorherigen Audits: {listed(open_dev)}.")
                if open_rec:
                    parts.append(f"Noch nicht abschließend berücksichtigte Empfehlungen des vorherigen Audits: {listed(open_rec)}.")
                if not parts and previous:
                    parts.append("Alle Abweichungen und Empfehlungen des vorherigen Audits sind behoben bzw. berücksichtigt (siehe Kapitel 7.2).")
                if parts:
                    item["findingText"] = " ".join(parts)

        auflagen = voa.get("einhaltungAuflagen", {})
        auflagen_rows = auflagen.get("table", {}).get("rows", []) or []
        if auflagen_rows:
            for item in auflagen.get("content", []):
                if item.get("type") == "question" and item.get("answer") is None:
                    item["answer"] = True

        return {
            "behebung_questions": filled,
            "previous_open_deviations": len(open_dev),
            "previous_open_recommendations": len(open_rec),
            "auflagen_rows": len(auflagen_rows),
        }

    # ------------------------------------------------------------------ orchestration
    async def finalize(self, report: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Returns the finalized report (the input dict, modified) and the decision log."""
        _validate_input_table_ids(report)
        findings = collect_findings(report)
        findings_by_key = {f.key: f for f in findings}
        previous = sum(1 for f in findings if f.previous)
        logging.info(f"Chapter 7.2 holds {len(findings)} findings: {previous} from the previous audit, {len(findings) - previous} new.")

        decisions = deterministic_groups(findings)
        logging.info(f"{len(decisions)} group(s) resolved deterministically (identical text).")
        groups_source = "keine (keine Feststellungen)"
        response: Dict[str, Any] = {}
        if len(findings) >= 2:
            response, groups_source = await self._model_groups(findings)
            model_decisions = self._model_decisions(response, findings_by_key)
            logging.info(f"Model returned {len(model_decisions)} group(s) ({groups_source}).")
            decisions.extend(model_decisions)

        self._apply(decisions, findings_by_key)
        closed_not_refound, ignored_ids = self._close_not_refound(response, findings_by_key)
        previous_open = sum(1 for f in findings if f.previous and f.open)
        logging.info(
            f"{previous_open} previous finding(s) were open; {len(closed_not_refound)} document-review finding(s) "
            f"not met again are closed, {len(ignored_ids)} ID(s) named by the model were not open previous findings."
        )
        renumbered = self._assign_numbers(findings)
        self._rebuild_tables(report, findings, findings_by_key)
        references, unmatched = self._reference_chapters(report, findings, findings_by_key)
        behebung_counts = self._fill_behebung_und_auflagen(report, findings, findings_by_key)
        if unmatched:
            raise ValueError("Report reference validation failed: unresolved findings at " + ", ".join(unmatched))
        centralize_findings(report)
        validate_report_references(report)
        logging.info(
            f"5.3/5.4: {behebung_counts['behebung_questions']} question(s) answered, "
            f"{behebung_counts['previous_open_deviations']} previous deviation(s) and "
            f"{behebung_counts['previous_open_recommendations']} recommendation(s) still open, "
            f"{behebung_counts['auflagen_rows']} Auflage(n) in 5.4."
        )

        applied = [d for d in decisions if d.status.startswith("angewendet")]
        manual = [d for d in decisions if d.status.startswith("manuell")]
        counts = {
            "findings": len(findings),
            "previous": previous,
            "new": len(findings) - previous,
            "groups_deterministic": sum(1 for d in decisions if d.quelle == "deterministisch"),
            "groups_model": sum(1 for d in decisions if d.quelle == "modell"),
            "groups_applied": len(applied),
            "regraded": sum(1 for d in applied if d.status.startswith("angewendet (Neubewertung")),
            "groups_below_threshold": sum(1 for d in manual if d.status.startswith("manuell pruefen: Konfidenz")),
            "groups_guarded": sum(1 for d in manual if not d.status.startswith("manuell pruefen: Konfidenz")),
            "groups_rejected": sum(1 for d in decisions if d.status.startswith(("verworfen", "uebersprungen"))),
            "new_dropped": sum(1 for f in findings if f.dropped),
            "previous_closed": sum(1 for f in findings if f.closed_by),
            "previous_open": previous_open,
            "previous_closed_not_refound": len(closed_not_refound),
            "renumbered": len(renumbered),
            "chapter_references": len(references),
            "chapter_unmatched": len(unmatched),
            **behebung_counts,
        }
        logging.info(
            f"Finalize: {counts['groups_applied']} group(s) applied ({counts['regraded']} re-graded), "
            f"{counts['groups_below_threshold']} below the confidence threshold, {counts['groups_guarded']} left for "
            f"manual review (mixed categories, too large or a re-grading keeping the old finding), "
            f"{counts['groups_rejected']} rejected; {counts['new_dropped']} new finding(s) folded, "
            f"{counts['previous_closed']} previous finding(s) closed, {counts['renumbered']} renumbered, "
            f"{counts['chapter_references']} chapter reference(s) written, {counts['chapter_unmatched']} unmatched."
        )
        log = {
            "stage": STAGE_NAME,
            "groups_source": groups_source,
            "confidence_threshold": FINALIZER_CONFIDENCE_THRESHOLD,
            "max_new_per_group": FINALIZER_MAX_NEW_PER_GROUP,
            "counts": counts,
            "decisions": [d.as_dict() for d in decisions],
            "renumbering": renumbered,
            "closed_not_refound": closed_not_refound,
            "document_review_ids_ignored": ignored_ids,
            "chapter_references": references,
            "chapter_unmatched": unmatched,
            "checker": [e for e in self.ai_client.checker_log if e.get("stage") == STAGE_NAME],
        }
        return report, log

    async def run(self, report_path: Optional[str] = None) -> str:
        """Reads the report, finalizes it and writes report_<...>_final.json plus the log.
        Returns the output path."""
        current_stage.set(STAGE_NAME)
        input_path = report_path or await self.latest_report_path()
        output_path = self.output_path_for(input_path)
        logging.info(f"Finalizing report gs://{self.config.bucket_name}/{input_path} -> {output_path}")
        report = await self.gcs_client.read_json_async(input_path)
        if not ReportGenerator._is_report_structurally_valid(report):
            raise ValueError(f"{input_path} is not an assembled report (no 'bsiAuditReport' root).")

        report, log = await self.finalize(report)
        log.update({"input": input_path, "output": output_path})
        log_path = self.log_path_for(input_path)
        await self.gcs_client.write_json_async(log, log_path)
        logging.info(f"Finalize log written to {log_path}")

        if not ReportGenerator._validate_report_against_schema(report):
            raise ValueError("The finalized report failed schema validation; nothing was written (see the log above).")
        validate_report_references(report)
        await self.gcs_client.write_json_async(report, output_path)
        logging.info(f"Final report saved to {output_path}")
        return output_path
