# src/audit/stages/stage_1_general.py
"""Chapter 1 ('Allgemeines') runner: scope description with previous-report anchor and <=800-char bound.

Data flow:
  - Reads optional `Scan-Report` output (previous Chapter 1.4 `kurzbezeichnung` / `kurzbeschreibung`)
    plus source documents from `Zertifizierungsantrag`, `Aenderungszusammenstellung`,
    `Informationsverbund`, and `Strukturanalyse`.
  - On `Re-Zertifizierung` and surveillance audits, supplies the previous report's scope text as an
    explicit baseline. When `kurzbeschreibung` exceeds `SCOPE_MAX_CHARS` (800), deterministic
    sentence-boundary truncation brings it within the BSI limit; if the new text diverges from the
    previous cycle's wording, a structured delta note (`aenderungenSynthese`) is emitted for
    Chapter 5.2 so reviewers see why the text changed (or stayed stable despite deeper findings).
"""
import logging
import re
from typing import Any, Dict, Optional

from google.cloud.exceptions import NotFound

from src.assets_loader import load_asset_json
from src.clients.ai_client import AiClient
from src.clients.gcs_client import GcsClient
from src.clients.rag_client import RagClient
from src.config import AppConfig
from src.constants import (
    AUDIT_TYPE_1_UEA,
    AUDIT_TYPE_2_UEA,
    AUDIT_TYPE_RE,
    BUILD_VERSION,
    PROMPT_CONFIG_PATH,
    SCOPE_MAX_CHARS,
    STAGE_RESULTS_PATH,
)

_FOLLOWUP_AUDIT_TYPES = frozenset({
    AUDIT_TYPE_RE,
    "Rezertifizierungsaudit",
    AUDIT_TYPE_1_UEA,
    AUDIT_TYPE_2_UEA,
})
_NO_CHANGE_RE = re.compile(
    r"\b(?:keine\s+(?:wesentlichen\s+|relevanten\s+)?änderungen|unverändert|keine\s+anpassung)\b",
    re.IGNORECASE,
)


def clamp_scope_description(text: str, limit: int = SCOPE_MAX_CHARS) -> str:
    """Clamp `kurzbeschreibung` to `<= limit` characters at a clean sentence boundary."""
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    window = cleaned[:limit]
    sentence_end = max(window.rfind(". "), window.rfind("! "), window.rfind("? "))
    if sentence_end >= limit // 2:
        return window[: sentence_end + 1].strip()
    if window.endswith("."):
        return window
    word_cut = window[: limit - 1].rfind(" ")
    base = window[:word_cut].rstrip(",;:- ") if word_cut >= limit // 2 else window[: limit - 1].rstrip()
    return f"{base}."


class Chapter1Runner:
    """Generates Chapter 1.4, 1.5, 1.10 metadata and optional Chapter 5.2 cycle-delta context."""
    STAGE_NAME = "Chapter-1"

    def __init__(
        self,
        config: AppConfig,
        ai_client: AiClient,
        rag_client: RagClient,
        gcs_client: Optional[GcsClient] = None,
    ):
        self.config = config
        self.ai_client = ai_client
        self.rag_client = rag_client
        self.gcs_client = gcs_client
        self.prompt_config = load_asset_json(PROMPT_CONFIG_PATH)
        logging.info(f"Initialized runner for stage: {self.STAGE_NAME}")

    def _load_previous_scan(self) -> Dict[str, Any]:
        if self.gcs_client is None:
            return {}
        try:
            data = self.gcs_client.read_json(STAGE_RESULTS_PATH.format(stage_name="Scan-Report"))
            return data if isinstance(data, dict) else {}
        except NotFound:
            return {}
        except Exception as e:
            logging.warning(f"Chapter-1: could not read Scan-Report baseline: {e}")
            return {}

    async def _process_informationsverbund(
        self, previous_iv: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Handles 1.4 Informationsverbund with previous-report anchor and <=800-char limit."""
        logging.info("Processing 1.4 Informationsverbund...")

        stage_config = self.prompt_config["stages"]["Chapter-1"]["informationsverbund"]
        prompt_template = stage_config["prompt"]
        schema = load_asset_json(stage_config["schema_path"])

        source_categories = [
            "Zertifizierungsantrag",
            "Aenderungszusammenstellung",
            "Informationsverbund",
            "Strukturanalyse",
        ]
        gcs_uris = self.rag_client.get_gcs_uris_for_categories(source_categories)
        change_uris = self.rag_client.get_gcs_uris_for_categories(["Aenderungszusammenstellung"])

        prev_name = str(previous_iv.get("kurzbezeichnung") or "").strip()
        prev_desc = str(previous_iv.get("kurzbeschreibung") or "").strip()

        if not gcs_uris:
            if prev_desc and self.config.audit_type in _FOLLOWUP_AUDIT_TYPES:
                return {
                    "kurzbezeichnung": prev_name or "Informationsverbund",
                    "kurzbeschreibung": clamp_scope_description(prev_desc),
                    "finding": {
                        "category": "OK",
                        "description": "Geltungsbereich unverändert aus dem Vorbericht übernommen.",
                    },
                }
            logging.warning(f"No documents found for categories {source_categories}. Generating deterministic response.")
            return {
                "kurzbezeichnung": "Nicht ermittelt",
                "kurzbeschreibung": (
                    "Der Geltungsbereich des Informationsverbunds konnte aus den bereitgestellten "
                    "Dokumenten nicht eindeutig ermittelt werden. Dies muss manuell geklärt und dokumentiert werden."
                ),
                "finding": {
                    "category": "AS",
                    "description": (
                        "Die Abgrenzung des Geltungsbereichs ist unklar, da keine Dokumente der Kategorien "
                        "'Informationsverbund' oder 'Strukturanalyse' gefunden wurden. Dies ist eine schwerwiegende Abweichung."
                    ),
                },
            }

        prompt = prompt_template
        if prev_desc and self.config.audit_type in _FOLLOWUP_AUDIT_TYPES:
            prompt = (
                f"{prompt_template}\n\n"
                f"**Vorbericht Kapitel 1.4 (Referenzanker bei {self.config.audit_type}):**\n"
                f"- Kurzbezeichnung: {prev_name}\n"
                f"- Kurzbeschreibung: {prev_desc}\n"
                "Überprüfe anhand einer ggf. beigefügten Änderungszusammenstellung bzw. A.1, ob sich der "
                "Geltungsbereich tatsächlich geändert hat. Falls keine inhaltlichen Änderungen vorliegen, "
                "behalte den etablierten Verbundtext bei (maximal Rechtsform-/Namensaktualisierung, <= 800 Zeichen)."
            )

        result = await self.ai_client.generate_checked_json_response(
            prompt=prompt,
            json_schema=schema,
            gcs_uris=gcs_uris,
            request_context_log="Chapter-1: informationsverbund",
        )

        finding_text = " ".join([
            str((result.get("finding") or {}).get("description") or ""),
            str((result.get("finding") or {}).get("assessment") or ""),
            str(result.get("section_summary") or ""),
        ])
        if (
            prev_desc
            and len(prev_desc) <= SCOPE_MAX_CHARS
            and self.config.audit_type in _FOLLOWUP_AUDIT_TYPES
            and change_uris
            and _NO_CHANGE_RE.search(finding_text)
        ):
            logging.info("Chapter-1: 'keine Änderungen' detected with Änderungszusammenstellung; keeping anchored 1.4 scope description.")
            result["kurzbezeichnung"] = result.get("kurzbezeichnung") or prev_name
            result["kurzbeschreibung"] = prev_desc

        raw_desc = str(result.get("kurzbeschreibung") or "")
        if len(raw_desc) > SCOPE_MAX_CHARS:
            logging.info(
                f"Chapter-1: clamping kurzbeschreibung from {len(raw_desc)} to <= {SCOPE_MAX_CHARS} characters."
            )
            result["kurzbeschreibung"] = clamp_scope_description(raw_desc)
        return result

    @staticmethod
    def _build_cycle_synthesis(
        audit_type: str,
        previous_iv: Dict[str, Any],
        current_iv: Dict[str, Any],
        has_change_doc: bool,
    ) -> Optional[Dict[str, Any]]:
        """Build baseline context for Chapter 5.2 on Re-Zertifizierung / Überwachungsaudit."""
        if audit_type not in _FOLLOWUP_AUDIT_TYPES:
            return None
        prev_desc = " ".join(str(previous_iv.get("kurzbeschreibung") or "").split())
        curr_desc = " ".join(str(current_iv.get("kurzbeschreibung") or "").split())
        if not prev_desc and not has_change_doc:
            return None

        unchanged = bool(prev_desc and prev_desc == curr_desc)
        parts = []
        if has_change_doc:
            parts.append("Die eingereichte Änderungszusammenstellung wurde im Rahmen des Audits gesichtet.")
        if prev_desc:
            if unchanged:
                parts.append(
                    "Die Kurzbeschreibung des Informationsverbunds (Kapitel 1.4) entspricht unverändert dem Vorbericht."
                )
            else:
                parts.append(
                    "Die Kurzbeschreibung des Informationsverbunds (Kapitel 1.4) wurde gegenüber dem Vorbericht präzisiert; "
                    "etwaige Abweichungen im aktuellen Audit resultieren aus der vollständigen Dokumenten- und Stichprobenprüfung "
                    "des laufenden Zertifizierungszyklus."
                )
        return {
            "scope_unchanged": unchanged,
            "hinweis": " ".join(parts),
        }

    async def run(self, force_overwrite: bool = False) -> dict:
        """Executes the generation logic for Chapter 1."""
        logging.info(f"Executing stage: {self.STAGE_NAME}")

        previous_scan = self._load_previous_scan()
        previous_iv = previous_scan.get("informationsverbund") or {}
        informationsverbund_result = await self._process_informationsverbund(previous_iv)
        has_change_doc = bool(self.rag_client.get_gcs_uris_for_categories(["Aenderungszusammenstellung"]))
        aenderungen_synthese = self._build_cycle_synthesis(
            self.config.audit_type,
            previous_iv,
            informationsverbund_result,
            has_change_doc,
        )

        final_result: Dict[str, Any] = {
            "informationsverbund": informationsverbund_result,
            "audittyp": {
                "content": self.config.audit_type,
            },
            "toolbasierteUnterstuetzung": {
                "tool": (
                    "Antragsteller: ISMS-/GRC-Tool lt. Referenzdokumenten; "
                    "Auditteam: NTT DATA Audit Automator (mit schriftlicher Kundenfreigabe)"
                ),
                "version": BUILD_VERSION,
                "kompendiumStand": "Edition 2023",
            },
        }
        if aenderungen_synthese:
            final_result["aenderungenSynthese"] = aenderungen_synthese

        logging.info(f"Successfully generated data for stage {self.STAGE_NAME}")
        return final_result