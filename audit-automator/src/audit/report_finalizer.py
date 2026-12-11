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
    since the documents have been reviewed in full;
  * the same call breaks every AG of the current audit into its Teilbefunde (one per
    corrective action) and grades each on its own by Grundsatz 4b: an AG only where the
    Teilbefund is a deviation that matters, an E for a small, isolated gap. Many small
    things make a deviation, so a collective AG with more than seven Teilbefunde stays as
    it is. With two to seven, each small Teilbefund becomes a recommendation that can be
    tracked on its own, and the AG keeps only its major Teilbefunde (or is dissolved when it
    has none). Code checks that no piece of evidence of the AG is lost or invented, stores
    the AG's number with each new recommendation and moves every reference;
  * after a split the rows have changed, so the model groups them once more: the new
    recommendations may repeat existing ones or, with those, add up to more than seven
    pointing the same way, which is an AG again.
"""
import difflib
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from google.cloud.exceptions import NotFound

from src.assets_loader import load_asset_json
from src.audit.report_generator import ReportGenerator
from src.audit.report_references import (
    CHAPTER_7_EMBEDDED_REF_RE,
    ID_RE,
    PREVIOUS_SOURCE_PREFIX,
    canonical_id,
    centralize_findings,
    compliance_answer_passed,
    extract_prose_reference_ids,
    fallback_assessment,
    is_compliance_question,
    is_inverted_compliance_question,
    is_previous_row,
    is_reference_prose_item,
    iter_prose_references,
    reference_text,
    remap_prose_reference_ids,
    update_reference_text,
    validate_report_references,
)
from src.audit.report_validator import (
    enrich_on_site_consistency,
    proofread_onsite_notes,
    validate_bsi_report,
)
from src.clients.ai_client import AiClient, current_stage
from src.clients.gcs_client import GcsClient
from src.config import AppConfig
from src.constants import (
    CHECKER_LOG_PATH,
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
# Row field of a recommendation that came out of a split AG: the number that AG had. The
# number stays reserved, so it never names another finding.
SOURCE_FINDING_FIELD = "source_finding_id"
# A hand-edited copy of a finding text still counts as that finding from this similarity on.
_CHAPTER_MATCH_RATIO = 0.9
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
_EVIDENCE_TOKEN_RE = re.compile(r"[0-9A-Za-zÄÖÜäöüß][0-9A-Za-zÄÖÜäöüß._/\-]*")
# "drei Empfehlungen", "2 geringfügige Abweichungen": a count in a text is not rewritten when
# the findings behind it are merged or split, so such a text is reported for a look.
_FINDING_COUNT_RE = re.compile(
    r"\b(?:\d+|zwei|drei|vier|fünf|sechs|sieben|acht|neun|zehn|elf|zwölf|mehrere|einige)\s+"
    r"(?:(?:geringfügige[nr]?|schwerwiegende[nr]?|weitere[nr]?|neue[nr]?)\s+)?(?:Abweichungen|Empfehlungen|Feststellungen)\b",
    re.IGNORECASE,
)


def normalize_text(text: Any) -> str:
    """Comparison form of a finding text: case, punctuation, spacing and a leading ID ignored."""
    lowered = str(text or "").strip().lower()
    lowered = _LEADING_ID_RE.sub("", lowered)
    return " ".join(_NON_WORD_RE.sub(" ", lowered).split())


def evidence_tokens(text: Any) -> Set[str]:
    """The tokens of a finding text that name concrete evidence: everything carrying a digit
    (Zielobjekt-Kürzel 'SRV-01', requirement IDs 'SYS.1.1.A3', documents 'A.1', standards
    '200-2', chapters '8.1.4', dates, versions). Bare numbers below four digits are counts
    ('3 Zielobjekte'), which legitimately change when a finding is split, and are left out."""
    tokens: Set[str] = set()
    for raw in _EVIDENCE_TOKEN_RE.findall(str(text or "")):
        token = raw.strip("._/-").casefold()
        if not any(ch.isdigit() for ch in token):
            continue
        if token.isdigit() and len(token) < 4:
            continue
        tokens.add(token)
    return tokens


_NORM_TOKEN_RE = re.compile(r"200-\d|\d+(?:\.\d+)+")


def is_norm_token(token: str) -> bool:
    """True for a token that cites the rule, not the evidence: a BSI standard ('200-2') or a
    chapter number ('8.2.5'). The rule a collective finding cites once holds for each of its
    Teilbefunde, so one of them not repeating it has lost nothing."""
    return _NORM_TOKEN_RE.fullmatch(token) is not None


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
    split_into: List[str] = field(default_factory=list)   # keys of the recommendations split off a collective AG
    dissolved: bool = False             # a split AG without a major Teilbefund: only its recommendations remain
    split_from: Optional[str] = None    # key of the collective AG this recommendation came out of

    @property
    def dropped(self) -> bool:
        """No row in the final tables: folded into another finding, or split up completely."""
        return self.folded_into is not None or self.dissolved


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
    teilbefunde: List[Dict[str, str]] = field(default_factory=list)   # art == "ag_aufteilung"

    def as_dict(self) -> Dict[str, Any]:
        data = {
            "ids": self.ids, "behalten": self.behalten, "konfidenz": self.konfidenz,
            "begruendung": self.begruendung, "quelle": self.quelle, "art": self.art,
            "zusammenfassung": self.zusammenfassung, "status": self.status,
            "wirkung": self.wirkung,
        }
        if self.art == "ag_aufteilung":
            # Nothing is "kept" in a split: `ids` holds the AG and, once applied, its recommendations.
            data["behalten"] = ""
            data["teilbefunde"] = self.teilbefunde
        return data


def _validate_input_table_ids(report: Dict[str, Any]) -> List[str]:
    """Checks the Chapter 7.2 numbers the stage starts from; returns what it tolerates.

    Only one thing stops the stage: the same regular number twice within one audit, because
    the references to it cannot be told apart. Everything else is the stage's own job or not
    its business: a row of the current audit without a number, with an irregular one or with
    the prefix of another table gets its final number here (the table decides the category);
    a number of the previous audit is kept exactly as the scan read it. A previous 'E-01'
    next to an unfinalized 'E-1' is fine as well, `_assign_numbers` moves the new one.
    """
    tables = report["bsiAuditReport"]["anhang"]["abweichungenUndEmpfehlungen"]
    seen_by_origin: Set[Tuple[bool, str]] = set()
    errors: List[str] = []
    notes: List[str] = []
    for category, table_key in FINDINGS_TABLES.items():
        for row in tables.get(table_key, {}).get("table", {}).get("rows", []):
            nummer = row.get("Nummer")
            text = nummer.strip() if isinstance(nummer, str) else ""
            previous = is_previous_row(row)
            if not ID_RE.fullmatch(text) or not text.startswith(category + "-"):
                notes.append(
                    f"{table_key}: Nummer {nummer!r} "
                    + ("des vorherigen Audits bleibt wie geschrieben" if previous else "wird neu vergeben")
                )
                continue
            origin_key = (previous, canonical_id(text))
            if origin_key in seen_by_origin:
                errors.append(f"Duplicate Chapter 7 ID: {nummer}")
            seen_by_origin.add(origin_key)
    if errors:
        raise ValueError("Report reference validation failed: " + "; ".join(errors))
    for note in notes:
        logging.warning(f"Chapter 7.2 input: {note}.")
    return notes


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

    def __init__(self, config: AppConfig, gcs_client: GcsClient, ai_client: AiClient,
                 apply_ag_split: bool = True, proofread_notes: Optional[bool] = None):
        self.config = config
        self.gcs_client = gcs_client
        self.ai_client = ai_client
        # False (--propose-ag-split): a split of a collective AG is validated and written to the
        # log as a proposal only; the report keeps the AG.
        self.apply_ag_split = apply_ag_split
        # None: disabled; False: preview diffs in finalize log only; True: apply token-safe fixes.
        self.proofread_notes = proofread_notes
        stage_config = load_asset_json(PROMPT_CONFIG_PATH)["stages"][STAGE_NAME]["duplikate"]
        self.prompt_template: str = "\n\n".join(filter(None, (
            stage_config["prompt"], stage_config.get("ag_zusammenfassung", ""),
            stage_config.get("ag_aufteilung", ""),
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
        judge_model = getattr(self.ai_client, "judge_model", self.ai_client.model)
        key_material = json.dumps(
            {"prompt": prompt, "schema": self.schema, "model": judge_model,
             "thinking": self.ai_client._resolve_thinking_level(model=judge_model)},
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

        logging.info(f"Asking judge model '{judge_model}' for duplicate groups over {len(items)} findings...")
        response = await self.ai_client.generate_checked_json_response(
            prompt=prompt,
            json_schema=self.schema,
            request_context_log=f"{STAGE_NAME}: duplikate",
            role="judge",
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

    def _split_decisions(self, response: Dict[str, Any], findings_by_key: Dict[str, Finding]) -> List[Decision]:
        """The model's Teilbefunde per AG, checked by code before anything is split.

        Many small things make a deviation: more than FINALIZER_RECOMMENDATION_AG_THRESHOLD
        Teilbefunde stay one collective AG. So does an AG whose Teilbefunde are all major
        (Grundsatz 4b); splitting it would re-grade nothing. Otherwise the split must carry
        every piece of evidence of the AG (`evidence_tokens`) and none the AG does not have,
        and each Teilbefund needs its corrective action and its own grade.
        """
        decisions: List[Decision] = []
        seen: Set[str] = set()
        for entry in response.get("ag_aufteilungen") or []:
            raw_id = str(entry.get("id") or "").strip()
            key = self._resolve_key(findings_by_key, raw_id)
            try:
                confidence = float(entry.get("konfidenz"))
            except (TypeError, ValueError):
                confidence = 0.0
            parts: List[Dict[str, str]] = []
            for part in entry.get("teilbefunde") or []:
                if not isinstance(part, dict):
                    continue
                text = " ".join(str(part.get("beschreibung") or "").split())
                action = " ".join(str(part.get("korrektur") or "").split())
                if text or action:
                    parts.append({"beschreibung": text, "korrektur": action,
                                  "kategorie": str(part.get("kategorie") or "").strip().upper()})
            decision = Decision(
                ids=[key or raw_id], behalten=key or raw_id, konfidenz=confidence,
                begruendung=str(entry.get("begruendung") or ""), quelle="modell",
                art="ag_aufteilung", teilbefunde=parts,
            )
            decisions.append(decision)
            if key is None:
                decision.status = f"verworfen: unbekannte ID '{raw_id}'"
                continue
            if key in seen:
                decision.status = "verworfen: AG bereits in einer früheren Aufteilung genannt"
                continue
            seen.add(key)
            finding = findings_by_key[key]
            if finding.previous or finding.category != "AG":
                decision.status = "verworfen: nur geringfügige Abweichungen (AG) des aktuellen Audits werden aufgeteilt"
                continue
            texts = [normalize_text(f"{part['beschreibung']} {part['korrektur']}") for part in parts]
            if len(parts) < 2:
                decision.status = "verworfen: weniger als zwei Teilbefunde, keine Sammelabweichung"
            elif len(parts) > FINALIZER_RECOMMENDATION_AG_THRESHOLD:
                decision.status = (
                    f"unveraendert: {len(parts)} Teilbefunde, mehr als {FINALIZER_RECOMMENDATION_AG_THRESHOLD}; "
                    f"die Sammel-AG bleibt bestehen"
                )
            elif any(not part["beschreibung"] or not part["korrektur"] for part in parts):
                decision.status = "manuell pruefen: Teilbefund ohne Sachverhalt oder ohne Korrekturmaßnahme"
            elif any(part["kategorie"] not in ("AG", "E") for part in parts):
                decision.status = "manuell pruefen: Teilbefund ohne Einstufung (AG oder E)"
            elif all(part["kategorie"] == "AG" for part in parts):
                decision.status = (
                    f"unveraendert: alle {len(parts)} Teilbefunde sind für sich wesentlich (Grundsatz 4b); "
                    f"die AG bleibt bestehen"
                )
            elif len(set(texts)) < len(texts):
                decision.status = "manuell pruefen: Teilbefunde wiederholen sich"
            else:
                original = evidence_tokens(finding.description)
                carried = set().union(*(evidence_tokens(f"{part['beschreibung']} {part['korrektur']}") for part in parts))
                missing = original - carried
                lost, invented = sorted(t for t in missing if not is_norm_token(t)), sorted(carried - original)
                norm_only = sorted(t for t in missing if is_norm_token(t))
                if norm_only:
                    decision.wirkung.append(f"Normverweis der AG nicht in den Teilbefunden wiederholt: {', '.join(norm_only)}")
                if lost:
                    decision.status = f"manuell pruefen: Belege der AG fehlen in den Teilbefunden ({', '.join(lost)})"
                elif invented:
                    decision.status = f"manuell pruefen: Teilbefunde nennen Belege, die nicht in der AG stehen ({', '.join(invented)})"
        return decisions

    def _apply_splits(self, decisions: List[Decision], findings: List[Finding],
                      findings_by_key: Dict[str, Finding]) -> int:
        """Splits the collective AGs whose decision passed every check; returns how many.

        Each small Teilbefund ('E') becomes a recommendation of its own. The major ones ('AG')
        stay the deviation: the AG keeps its row and number and now describes only them. An
        AG without a major Teilbefund is dissolved. Runs after the duplicate groups: an AG a
        group has resolved into another finding is left alone. Findings that point to the AG
        follow it to its recommendations, except that a deviation of the previous audit keeps
        the AG it was closed by. The new recommendations join `findings` without a number;
        `_assign_numbers` gives them the next free ones.
        """
        applied = 0
        for decision in decisions:
            if decision.status != "offen":
                continue
            if decision.konfidenz < FINALIZER_CONFIDENCE_THRESHOLD:
                decision.status = f"manuell pruefen: Konfidenz {decision.konfidenz:.2f} unter {FINALIZER_CONFIDENCE_THRESHOLD}"
                continue
            finding = findings_by_key[decision.behalten]
            if finding.folded_into is not None or finding.closed_by is not None or finding.ag_summary:
                decision.status = "manuell pruefen: die AG ist in einer Dublettengruppe aufgegangen; Aufteilung nicht eindeutig"
                continue
            major = [part for part in decision.teilbefunde if part["kategorie"] == "AG"]
            minor = [part for part in decision.teilbefunde if part["kategorie"] == "E"]
            # Findings a duplicate group resolved into this AG follow it to the recommendations.
            # A deviation of the previous audit must not end up closed by recommendations alone.
            old_deviation = any(
                other.closed_by == finding.key and other.previous and other.category in ("AG", "AS")
                for other in findings
            )
            if old_deviation and not major:
                decision.status = (
                    "manuell pruefen: eine Abweichung des vorherigen Audits verweist auf diese AG; "
                    "ohne wesentlichen Teilbefund bliebe von ihr nur eine Empfehlung"
                )
                continue
            outcome = (
                f"{len(minor)} Empfehlung(en) abgespalten, die AG bleibt mit {len(major)} wesentlichen Teilbefund(en)"
                if major else f"AG in {len(minor)} Empfehlungen aufgeteilt"
            )
            if not self.apply_ag_split:
                decision.status = f"manuell pruefen: Aufteilung nur vorgeschlagen (--propose-ag-split): {outcome}"
                continue

            def text_of(part: Dict[str, str]) -> str:
                return f"{part['beschreibung']} Korrektur: {part['korrektur']}"

            for index, part in enumerate(minor, start=1):
                new = Finding(
                    key=f"{finding.key}/T{index}", category="E", number=None, description=text_of(part),
                    source=finding.source, previous=False, open=True, order=len(findings),
                    row={
                        "Nummer": "",
                        "Beschreibung der Empfehlung": text_of(part),
                        "Quelle (Kapitel)": finding.source,
                        "Behebungsfrist": "N/A",
                        "Status": "Zur Umsetzung empfohlen",
                    },
                    split_from=finding.key,
                )
                findings.append(new)
                findings_by_key[new.key] = new
                finding.split_into.append(new.key)
            if major:
                # The old text still identifies the finding for a legacy '[AG] text' item.
                finding.aliases.append(finding.description)
                finding.description = " ".join(text_of(part) for part in major)
                finding.row["Beschreibung der Abweichung"] = finding.description
                decision.status = f"angewendet (AG bleibt; {len(minor)} E abgespalten)"
            else:
                finding.dissolved = True
                decision.status = f"angewendet (AG -> {len(minor)} E; Aufteilung)"
            decision.ids = [finding.key, *finding.split_into]
            decision.wirkung.append(f"{finding.key}: {outcome}")
            applied += 1
        return applied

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
        """Previous findings keep their number as written; new ones continue per category.

        A dissolved AG still takes its number, although it has no row any more, and the number
        of an AG dissolved in an earlier run (recorded with its recommendations, held by no
        row) is skipped: a number that once named a finding never names another one.
        """
        held = {(f.category, f.number) for f in findings if f.number is not None}
        reserved: Dict[str, Set[int]] = {}
        for f in findings:
            category, number = parse_finding_id(f.row.get(SOURCE_FINDING_FIELD))
            if category and (category, number) not in held:
                reserved.setdefault(category, set()).add(number)
        renumbered: Dict[str, str] = {}
        for category in FINDINGS_TABLES:
            in_category = [f for f in findings if f.category == category]
            highest = max((f.number for f in in_category if f.previous and f.number is not None), default=0)
            for f in in_category:
                if f.previous:
                    f.final_id = f.key.split("#")[0]
            new_ones = [f for f in in_category if not f.previous and f.folded_into is None]
            new_ones.sort(key=lambda f: (f.number if f.number is not None else 10**9, f.order))
            for f in new_ones:
                highest += 1
                while highest in reserved.get(category, ()):
                    highest += 1
                f.final_id = f"{category}-{highest:02d}"
                if f.key.split("#")[0] != f.final_id:
                    renumbered[f.key] = f.final_id
        by_key = {f.key: f for f in findings}
        for f in findings:
            if f.split_from and f.category == "E" and not f.dropped:
                f.row[SOURCE_FINDING_FIELD] = by_key[f.split_from].final_id
        return renumbered

    @staticmethod
    def _final_ids_of(findings_by_key: Dict[str, Finding], key: str) -> List[str]:
        """The final number(s) a finding is known by: its own, the survivor's when it was
        folded or closed, and those of the recommendations split off it (alone, when the AG
        was dissolved)."""
        ids: List[str] = []
        seen: Set[str] = set()

        def collect(current: str) -> None:
            while current not in seen:
                seen.add(current)
                f = findings_by_key[current]
                nxt = f.folded_into or f.closed_by
                if nxt is None:
                    if not f.dissolved:
                        ids.append(f.final_id or f.key)
                    for part in f.split_into:
                        collect(part)
                    return
                current = nxt

        collect(key)
        return list(dict.fromkeys(ids)) or [findings_by_key[key].final_id or key]

    @classmethod
    def _final_id_of(cls, findings_by_key: Dict[str, Finding], key: str) -> str:
        """`_final_ids_of` as it stands in a text: several numbers separated by ', '."""
        return ", ".join(cls._final_ids_of(findings_by_key, key))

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
                recorded = f.row.get(SOURCE_FINDING_FIELD)
                if not f.split_from and isinstance(recorded, str) and ID_RE.fullmatch(recorded.strip()):
                    # Recorded in an earlier run: follow the AG if this run renumbered it.
                    f.row[SOURCE_FINDING_FIELD] = remap_id_token(recorded.strip())
                if f.closed_by:
                    f.row["Status"] = f"Geschlossen, siehe {self._final_id_of(findings_by_key, f.closed_by)}"
                elif isinstance(f.row.get("Status"), str):
                    f.row["Status"] = ID_RE.sub(lambda m: remap_id_token(m.group()), f.row["Status"])
            kept.sort(key=lambda f: (parse_finding_id(f.final_id)[1] or 10**9, f.order))
            tables[table_key].setdefault("table", {})["rows"] = [f.row for f in kept]

    # ------------------------------------------------------------------ chapter texts
    def _reference_chapters(self, report: Dict[str, Any], findings: List[Finding],
                            findings_by_key: Dict[str, Finding]) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
        """Writes the final numbers into the reference-bearing fields of the chapters.

        Returns the references written, the paths of legacy Feststellungen ('[AG] text') no
        Chapter 7.2 row could be matched to (those keep their text for the auditor), and
        notes on texts that state a count of findings although the findings behind them were
        merged or split: the numbers in the references are right, the count word may not be.
        """
        by_text: Dict[str, List[Finding]] = {}
        for f in findings:
            for desc in (f.description, *f.aliases):
                if desc:
                    by_text.setdefault(normalize_text(desc), []).append(f)
        references: List[Dict[str, Any]] = []
        unmatched: List[str] = []
        count_notes: List[str] = []

        def note_counts(text: str, path: str, survivors: List[Finding]) -> None:
            if any(s.ag_summary or s.split_into for s in survivors):
                for phrase in dict.fromkeys(match.group(0) for match in _FINDING_COUNT_RE.finditer(text)):
                    count_notes.append(
                        f"'{phrase}' at {path}: Feststellungen dieses Textes wurden zusammengefasst oder aufgeteilt, Anzahl prüfen"
                    )

        def match_legacy(category: str, text: str) -> Tuple[Optional[Finding], str]:
            """The row a '[AG] text' item belongs to. The auditor edits these reports by hand,
            so after the exact text a remark appended to one copy and a lightly reworded copy
            still find their row; two candidates are no match."""
            norm = normalize_text(text)
            exact = by_text.get(norm, [])
            same_category = [f for f in exact if f.category == category or (category == "E" and f.ag_summary)]
            if same_category:
                return same_category[0], "exakt"
            if exact:
                return exact[0], "exakt (andere Kategorie)"
            # Rows a duplicate group has merged are one candidate: they end at the same row.
            if len(norm) >= 40:
                contained = {
                    survivor_of(f).key: f for row_norm, members in by_text.items() for f in members
                    if len(row_norm) >= 40 and (norm.startswith(row_norm) or row_norm.startswith(norm))
                }
                if len(contained) == 1:
                    return next(iter(contained.values())), "enthalten"
            scored = sorted(
                ((difflib.SequenceMatcher(None, norm, row_norm).ratio(), members[0]) for row_norm, members in by_text.items()),
                key=lambda pair: pair[0], reverse=True,
            )
            if scored and scored[0][0] >= _CHAPTER_MATCH_RATIO:
                best = survivor_of(scored[0][1]).key
                runner_up = next((ratio for ratio, f in scored[1:] if survivor_of(f).key != best), 0.0)
                if runner_up < _CHAPTER_MATCH_RATIO:
                    return scored[0][1], f"aehnlich {scored[0][0]:.2f}"
            return None, ""

        exact_old: Dict[str, Finding] = {}
        canonical_old: Dict[str, Optional[Finding]] = {}
        for f in findings:
            raw = f.key.split("#")[0]
            if ID_RE.fullmatch(raw):
                exact_old[raw] = f
                canon = canonical_id(raw)
                canonical_old[canon] = None if canon in canonical_old else f
        known_old = set(canonical_old)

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

            def replace_one(value: str, explicit: bool) -> str:
                finding = lookup_old(value)
                if finding is None:
                    if explicit:
                        raise ValueError(f"Report reference validation failed: missing ID {value}")
                    return value  # 'siehe E-02 im Gebäudeplan': customer text, not a finding
                touched.append(survivor_of(finding))
                return self._final_id_of(findings_by_key, finding.key)

            return remap_prose_reference_ids(text, replace_one), touched

        def remap_references(refs: List[str], path: str) -> List[str]:
            final: List[str] = []
            for ref in refs:
                finding = lookup_old(ref)
                if finding is None:
                    raise ValueError(f"Report reference validation failed: missing ID {ref} at {path}")
                final.extend(self._final_ids_of(findings_by_key, finding.key))
            return list(dict.fromkeys(final))

        def remap_bare_ids(text: str) -> str:
            def replace_id(m):
                finding = lookup_old(m.group())
                return m.group() if finding is None else self._final_id_of(findings_by_key, finding.key)
            return ID_RE.sub(replace_id, text)

        def structured_references(node: Dict[str, Any], text: str, path: str) -> List[str]:
            """The node's `findingReferences`, checked against the IDs its text shows."""
            refs = node["findingReferences"]
            if not isinstance(refs, list) or any(not isinstance(ref, str) or not ID_RE.fullmatch(ref) for ref in refs):
                raise ValueError(f"Report reference validation failed: inconsistent targets at {path}")
            # An editor that lists every ID-shaped token may have picked up customer text
            # ('siehe AS-400'); such a token is no reference and leaves the list.
            loose_unknown = {
                canonical_id(token) for token, explicit in iter_prose_references(text)
                if not explicit and canonical_id(token) not in known_old
            }
            refs = [ref for ref in refs if canonical_id(ref) not in loose_unknown]
            visible = extract_prose_reference_ids(text, known_old)
            if len(refs) != len(set(refs)) or {canonical_id(r) for r in refs} != {canonical_id(v) for v in visible}:
                raise ValueError(f"Report reference validation failed: inconsistent targets at {path}")
            return refs

        # Sections whose only compliance question may have to follow a re-grading of their finding.
        regraded_sections: List[Tuple[Dict[str, Any], list, str, Dict[str, Any], bool, bool]] = []
        known_final = {canonical_id(f.final_id) for f in findings if f.final_id and ID_RE.fullmatch(f.final_id)}

        def note_regrading(node: Dict[str, Any], content: Optional[list], survivors: List[Finding],
                           entry: Dict[str, Any]) -> None:
            promoted = any(s.ag_summary for s in survivors)
            demoted = any(s.split_into for s in survivors)
            if content and (promoted or demoted):
                regraded_sections.append((node, content, fallback_assessment(content), entry, promoted, demoted))

        def walk(node: Any, path: str, chapter: str, content: Optional[list] = None) -> None:
            if isinstance(node, dict):
                local_content = node.get("content") if isinstance(node.get("content"), list) else content
                if node.get("type") == "finding" and isinstance(node.get("findingText"), str):
                    if "findingReferences" in node:
                        refs = structured_references(node, node["findingText"], path)
                        remapped_text, survivors = remap_prose(node["findingText"])
                        remapped_refs = remap_references(refs, path)
                        node["findingReferences"] = remapped_refs
                        node["findingText"] = update_reference_text(remapped_text, remapped_refs)
                        note_counts(node["findingText"], f"{path}.findingText", survivors)
                        entry = {"path": path, "final_ids": remapped_refs, "match": "id"}
                        references.append(entry)
                        note_regrading(node, local_content, survivors, entry)
                        return
                    m = _FINDING_TEXT_RE.match(node["findingText"])
                    if m and m.group(1) != "OK" and m.group(2).strip():
                        category, text = m.group(1), m.group(2).strip()
                        explicit = ID_RE.findall(node["findingText"].split("]", 1)[0])
                        by_id = lookup_old(explicit[0]) if explicit else None
                        by_id_text_fits = by_id is not None and normalize_text(text) in {
                            normalize_text(d) for d in (by_id.description, *by_id.aliases) if d
                        }
                        if by_id_text_fits:
                            finding, how = by_id, "id"
                        else:
                            # The number does not fit the text (or there is none): the text decides,
                            # and only if it finds no row the number is taken at its word.
                            finding, how = match_legacy(category, text)
                            if finding is None and by_id is not None:
                                finding, how = by_id, "id (Text weicht ab)"
                        if finding is None:
                            unmatched.append(path)
                            logging.warning(f"No unambiguous chapter 7.2 row matches the Feststellung at {path}; its number stays open.")
                        else:
                            final_ids = self._final_ids_of(findings_by_key, finding.key)
                            assessment = str(node.pop("assessment", "") or "").strip() or fallback_assessment(local_content or [])
                            node["findingReferences"] = final_ids
                            node["findingText"] = " ".join(filter(None, (assessment, reference_text(final_ids))))
                            entry = {"path": path, "finding": finding.key, "final_id": final_ids[0],
                                     "final_ids": final_ids, "match": how}
                            references.append(entry)
                            note_regrading(node, local_content, [survivor_of(finding)], entry)
                    elif not m or m.group(1) == "OK":
                        node["findingText"], _ = remap_prose(node["findingText"])
                    return

                if node.get("type") == "prose" and isinstance(node.get("text"), str):
                    if is_reference_prose_item(chapter, node):
                        if "findingReferences" in node:
                            refs = structured_references(node, node["text"], path)
                            remapped_text, touched = remap_prose(node["text"])
                            remapped_refs = remap_references(refs, path)
                            node["findingReferences"] = remapped_refs
                            node["text"] = update_reference_text(remapped_text, remapped_refs, summary=True)
                        else:
                            remapped_text, touched = remap_prose(node["text"])
                            if touched:
                                found_refs = extract_prose_reference_ids(remapped_text, known_final)
                                node["findingReferences"] = found_refs
                                remapped_text = update_reference_text(remapped_text, found_refs, summary=True)
                            node["text"] = remapped_text
                        note_counts(node["text"], f"{path}.text", touched)
                    return

                for k, v in list(node.items()):
                    if k == "table":
                        continue
                    field_path = f"{path}.{k}"
                    if k == "gesamteinschaetzung" and isinstance(v, str):
                        node[k], touched = remap_prose(v)
                        note_counts(node[k], field_path, touched)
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
            if chapter not in ("titlePage", "allgemeines", "erstellungEinesPruefplans", "anhang", "checkerWarnings"):
                walk(content, f"bsiAuditReport.{chapter}", chapter)
        iv_sec = root.get("allgemeines", {}).get("informationsverbund")
        if isinstance(iv_sec, dict):
            walk(iv_sec, "bsiAuditReport.allgemeines.informationsverbund", "allgemeines")

        # Grundsatz 5: a section's Ja/Nein follows the category of its findings. Once every
        # reference carries its final number:
        #   - When an AG is dissolved into recommendations and NO deviation remains in the
        #     section, EVERY failed compliance question in that section becomes compliant (even
        #     when the section has > 1 compliance questions: zero deviations means zero failed
        #     compliance criteria).
        #   - When recommendations promote to an AG, a single compliance question turns to its
        #     failed state; with several questions it is ambiguous which one failed, so those
        #     stay with the auditor (and `report_validator` flags the mismatch if untouched).
        for node, content, old_fallback, entry, promoted, demoted in regraded_sections:
            compliance = [item for item in content if is_compliance_question(item)]
            if not compliance:
                continue
            section_refs = [
                ref for item in content if isinstance(item, dict) and item.get("type") == "finding"
                for ref in item.get("findingReferences") or []
            ]
            has_deviation = any(not ref.startswith("E-") for ref in section_refs)
            changed_answers = False
            if promoted and has_deviation and len(compliance) == 1:
                question = compliance[0]
                if compliance_answer_passed(question) is True:
                    question["answer"] = True if is_inverted_compliance_question(question) else False
                    entry["answer"] = "Ja -> Nein"
                    changed_answers = True
            elif demoted and not has_deviation and section_refs:
                flipped = 0
                for question in compliance:
                    if compliance_answer_passed(question) is False:
                        question["answer"] = False if is_inverted_compliance_question(question) else True
                        flipped += 1
                if flipped:
                    entry["answer"] = "Nein -> Ja" if flipped == 1 else f"{flipped}x Nein -> Ja"
                    changed_answers = True
            if changed_answers and old_fallback and old_fallback in node["findingText"]:
                node["findingText"] = node["findingText"].replace(old_fallback, fallback_assessment(content), 1)
        return references, unmatched, count_notes

    @staticmethod
    def _all_finding_references(report: Dict[str, Any]) -> List[str]:
        """Every ID in a `findingReferences` list of the report."""
        found: List[str] = []

        def walk(node: Any) -> None:
            if isinstance(node, dict):
                refs = node.get("findingReferences")
                if isinstance(refs, list):
                    found.extend(ref for ref in refs if isinstance(ref, str))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(report.get("bsiAuditReport", {}))
        return found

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
                    dev_ids = [self._final_id_of(findings_by_key, f.key) for f in open_dev]
                    parts.append(
                        f"Noch offene Abweichungen des vorherigen Audits: {listed(open_dev)}. "
                        f"Abweichungen: siehe Kapitel 7.2 ({', '.join(dev_ids)})."
                    )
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
        input_notes = _validate_input_table_ids(report)
        findings = collect_findings(report)
        findings_by_key = {f.key: f for f in findings}
        total = len(findings)
        previous = sum(1 for f in findings if f.previous)
        logging.info(f"Chapter 7.2 holds {total} findings: {previous} from the previous audit, {total - previous} new.")

        decisions = deterministic_groups(findings)
        logging.info(f"{len(decisions)} group(s) resolved deterministically (identical text).")
        groups_source = "keine (keine Feststellungen)"
        response: Dict[str, Any] = {}
        split_decisions: List[Decision] = []
        # One finding has no duplicate, but a single AG of the current audit can still be a
        # collective one, so the call is made for it as well.
        if len(findings) >= 2 or any(not f.previous and f.category == "AG" for f in findings):
            response, groups_source = await self._model_groups(findings)
            model_decisions = self._model_decisions(response, findings_by_key)
            split_decisions = self._split_decisions(response, findings_by_key)
            logging.info(
                f"Model returned {len(model_decisions)} group(s) and {len(split_decisions)} AG breakdown(s) ({groups_source})."
            )
            decisions.extend(model_decisions)

        self._apply(decisions, findings_by_key)
        closed_not_refound, ignored_ids = self._close_not_refound(response, findings_by_key)
        splits_applied = self._apply_splits(split_decisions, findings, findings_by_key)
        decisions.extend(split_decisions)

        # A split changes the rows the groups were formed over: a new recommendation may repeat
        # an existing finding. So the rows as they stand now are grouped once more. This pass
        # only looks for duplicates of the new recommendations. It does not sum them up to an AG
        # again (that would undo the split and bury the single recommendations in one long
        # text; the count was already judged per AG: more than seven Teilbefunde stay an AG),
        # and it does not reopen what the first pass decided about the other findings.
        second_pass_source = None
        if splits_applied:
            active = [f for f in findings if not f.dropped]
            second, second_pass_source = await self._model_groups(active)
            second_decisions = self._model_decisions(second, findings_by_key)
            for decision in second_decisions:
                decision.quelle = "modell (2. Durchgang nach Aufteilung)"
                if decision.status != "offen":
                    continue
                if decision.art != "duplikat":
                    decision.status = "verworfen: der 2. Durchgang fasst abgespaltene Empfehlungen nicht wieder zu einer AG zusammen"
                elif not any(findings_by_key[key].split_from for key in decision.ids):
                    decision.status = "verworfen: der 2. Durchgang prüft nur Dubletten der abgespaltenen Empfehlungen"
            logging.info(f"Second pass after {splits_applied} split(s): {len(second_decisions)} group(s) ({second_pass_source}).")
            self._apply(second_decisions, findings_by_key)
            decisions.extend(second_decisions)
        previous_open = sum(1 for f in findings if f.previous and f.open)
        logging.info(
            f"{previous_open} previous finding(s) were open; {len(closed_not_refound)} document-review finding(s) "
            f"not met again are closed, {len(ignored_ids)} ID(s) named by the model were not open previous findings."
        )
        renumbered = self._assign_numbers(findings)
        self._rebuild_tables(report, findings, findings_by_key)
        references, unmatched, count_notes = self._reference_chapters(report, findings, findings_by_key)
        behebung_counts = self._fill_behebung_und_auflagen(report, findings, findings_by_key)
        on_site_enrichment = enrich_on_site_consistency(report)
        proofread_summary: Optional[Dict[str, Any]] = None
        if self.proofread_notes is not None:
            proofread_summary = await proofread_onsite_notes(
                report,
                self.ai_client,
                apply=bool(self.proofread_notes),
                gcs_client=self.gcs_client,
            )
        # A legacy Feststellung without a row keeps its text and is listed in the log; the
        # auditor resolves it in the editor. Everything else has to be consistent.
        centralize_findings(report, strict=False)
        reference_warnings = validate_report_references(report, allow_unresolved=True) + count_notes
        stage_checker_entries = [e for e in self.ai_client.checker_log if e.get("stage") == STAGE_NAME]
        flagged_checker = [e for e in stage_checker_entries if e.get("needs_human_review")]
        if flagged_checker:
            existing_cw = list(report["bsiAuditReport"].get("checkerWarnings") or [])
            report["bsiAuditReport"]["checkerWarnings"] = [
                *(w for w in existing_cw if isinstance(w, dict) and w.get("stage") != STAGE_NAME),
                *flagged_checker,
            ]
        validation = validate_bsi_report(report, strict=False)
        if validation.blockers:
            logging.warning(
                f"Pre-submission validation found {len(validation.blockers)} blocker(s) and "
                f"{len(validation.warnings)} warning(s) remaining for on-site completion."
            )
        else:
            logging.info(f"Pre-submission validation passed with 0 blockers ({len(validation.warnings)} warning(s)).")
        splits = [
            {
                "quelle": f.final_id,
                "ag_bleibt": not f.dissolved,
                # A recommendation the second pass merged shows the number it went into.
                "empfehlungen": list(dict.fromkeys(
                    final_id for k in f.split_into for final_id in self._final_ids_of(findings_by_key, k)
                )),
            }
            for f in findings if f.split_into
        ]
        referenced = {
            ref for entry in references for ref in entry.get("final_ids") or []
        } | set(self._all_finding_references(report))
        for split in splits:
            missing = [e for e in split["empfehlungen"] if e not in referenced]
            if missing and len(missing) < len(split["empfehlungen"]):  # an AG no chapter names has no reference to move
                reference_warnings.append(
                    f"Aufteilung {split['quelle']}: {', '.join(missing)} wird in keinem Fachkapitel referenziert"
                )
        logging.info(
            f"5.3/5.4: {behebung_counts['behebung_questions']} question(s) answered, "
            f"{behebung_counts['previous_open_deviations']} previous deviation(s) and "
            f"{behebung_counts['previous_open_recommendations']} recommendation(s) still open, "
            f"{behebung_counts['auflagen_rows']} Auflage(n) in 5.4."
        )

        split_all = [d for d in decisions if d.art == "ag_aufteilung"]
        groups = [d for d in decisions if d.art != "ag_aufteilung"]
        applied = [d for d in groups if d.status.startswith("angewendet")]
        manual = [d for d in groups if d.status.startswith("manuell")]
        counts = {
            "findings": total,
            "previous": previous,
            "new": total - previous,
            "groups_deterministic": sum(1 for d in groups if d.quelle == "deterministisch"),
            "groups_model": sum(1 for d in groups if d.quelle.startswith("modell")),
            "groups_applied": len(applied),
            "regraded": sum(1 for d in applied if d.status.startswith("angewendet (Neubewertung")),
            "groups_below_threshold": sum(1 for d in manual if d.status.startswith("manuell pruefen: Konfidenz")),
            "groups_guarded": sum(1 for d in manual if not d.status.startswith("manuell pruefen: Konfidenz")),
            "groups_rejected": sum(1 for d in groups if d.status.startswith(("verworfen", "uebersprungen"))),
            "new_dropped": sum(1 for f in findings if f.folded_into is not None),
            "ag_splits_applied": len(splits),
            "ag_splits_dissolved": sum(1 for f in findings if f.dissolved),
            "ag_splits_proposed": sum(1 for d in split_all if "nur vorgeschlagen" in d.status),
            "ag_splits_manual": sum(
                1 for d in split_all if d.status.startswith("manuell") and "nur vorgeschlagen" not in d.status
            ),
            "ag_kept_collective": sum(1 for d in split_all if d.status.startswith("unveraendert")),
            "recommendations_from_splits": sum(len(f.split_into) for f in findings),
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
        logging.info(
            f"Collective AGs: {counts['ag_splits_applied']} split ({counts['ag_splits_dissolved']} dissolved, the rest "
            f"keep their major Teilbefunde) into {counts['recommendations_from_splits']} recommendation(s), "
            f"{counts['ag_splits_proposed']} split(s) only proposed, {counts['ag_splits_manual']} left for manual "
            f"review, {counts['ag_kept_collective']} unchanged (more than {FINALIZER_RECOMMENDATION_AG_THRESHOLD} "
            f"Teilbefunde, or all of them major)."
        )
        log = {
            "stage": STAGE_NAME,
            "groups_source": groups_source,
            "second_pass_source": second_pass_source,
            "confidence_threshold": FINALIZER_CONFIDENCE_THRESHOLD,
            "max_new_per_group": FINALIZER_MAX_NEW_PER_GROUP,
            "ag_split_threshold": FINALIZER_RECOMMENDATION_AG_THRESHOLD,
            "ag_split_applied": self.apply_ag_split,
            "counts": counts,
            "decisions": [d.as_dict() for d in decisions],
            "renumbering": renumbered,
            "ag_aufteilungen": splits,
            "input_warnings": input_notes,
            "reference_warnings": reference_warnings,
            "closed_not_refound": closed_not_refound,
            "document_review_ids_ignored": ignored_ids,
            "chapter_references": references,
            "chapter_unmatched": unmatched,
            "on_site_enrichment": on_site_enrichment,
            "proofread": proofread_summary,
            "validation": validation.as_dict(),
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
        validate_report_references(report, allow_unresolved=True)
        await self.gcs_client.write_json_async(report, output_path)
        logging.info(f"Final report saved to {output_path}")

        # Persist Finalize-Report checker verdicts to CHECKER_LOG_PATH and log token/cache summary.
        stage_verdicts = [e for e in self.ai_client.checker_log if e.get("stage") == STAGE_NAME]
        if stage_verdicts:
            try:
                existing_log = await self.gcs_client.read_json_async(CHECKER_LOG_PATH)
            except Exception:
                existing_log = []
            merged_log = [e for e in (existing_log or []) if isinstance(e, dict) and e.get("stage") != STAGE_NAME] + stage_verdicts
            await self.gcs_client.write_json_async(merged_log, CHECKER_LOG_PATH)
            self.ai_client.checker_log[:] = [e for e in self.ai_client.checker_log if e.get("stage") != STAGE_NAME]
        if hasattr(self.ai_client, "usage_summary"):
            logging.info(self.ai_client.usage_summary())
        return output_path
