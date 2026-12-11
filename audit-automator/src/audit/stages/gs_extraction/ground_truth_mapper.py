# bsi-audit-automator/src/audit/stages/gs_extraction/ground_truth_mapper.py
import logging
import json
from typing import Dict, Any, List

from src.assets_loader import load_asset_json
from src.audit.stages.gs_extraction.anforderung_fields import normalize_baustein_id
from src.clients.ai_client import AiClient
from src.clients.rag_client import RagClient
from src.clients.gcs_client import GcsClient
from src.constants import EXTRACTION_THINKING_LEVEL, GROUND_TRUTH_MAP_PATH, PROMPT_CONFIG_PATH


class GroundTruthMapper:
    """
    Responsible for creating the authoritative system structure map by extracting
    Zielobjekte and Baustein-to-Zielobjekt mappings from customer documents.
    """

    def __init__(self, ai_client: AiClient, rag_client: RagClient, gcs_client: GcsClient):
        self.ai_client = ai_client
        self.rag_client = rag_client
        self.gcs_client = gcs_client
        self.prompt_config = load_asset_json(PROMPT_CONFIG_PATH)


    def _structure_mappings(self, flat_mappings: List[Dict[str, str]]) -> Dict[str, List[str]]:
        """Convert flat mapping list from AI into structured dict of Baustein ID to Zielobjekt Kürzel list."""
        structured = {}
        for mapping in flat_mappings:
            raw_id = mapping.get("baustein_id")
            baustein_id = normalize_baustein_id(raw_id) if raw_id else ""
            kuerzel = mapping.get("zielobjekt_kuerzel")
            if baustein_id and kuerzel:
                if baustein_id not in structured:
                    structured[baustein_id] = []
                if kuerzel not in structured[baustein_id]:
                    structured[baustein_id].append(kuerzel)
        return structured

    async def create_system_structure_map(self, force_overwrite: bool) -> Dict[str, Any]:
        """
        Create the authoritative system structure map by extracting Zielobjekte (from A.1)
        and Baustein-to-Zielobjekt mappings (from A.3).
        This map serves as "Ground Truth".
        
        Args:
            force_overwrite: If True, regenerate even if map already exists
            
        Returns:
            Dict containing zielobjekte list and baustein_to_zielobjekt_mapping
        """
        if not force_overwrite and self.gcs_client.blob_exists(GROUND_TRUTH_MAP_PATH):
            logging.info(f"System structure map already exists. Loading from '{GROUND_TRUTH_MAP_PATH}'.")
            try:
                system_map = await self.gcs_client.read_json_async(GROUND_TRUTH_MAP_PATH)
                if not system_map.get("zielobjekte"):
                    logging.error("Loaded system structure map has empty 'zielobjekte'. Exiting.")
                    raise ValueError("No Zielobjekte found in loaded map. Cannot proceed.")
                return system_map
            except json.JSONDecodeError as e:
                logging.error(f"Invalid JSON in system structure map: {e}")
                raise
        
        logging.info("Generating new system structure map...")
        gt_config = self.prompt_config["stages"]["Chapter-3-Ground-Truth"]
        
        try:
            # Extract Zielobjekte from Strukturanalyse (A.1)
            z_task_config = gt_config["extract_zielobjekte"]
            z_uris = self.rag_client.get_gcs_uris_for_categories(["Strukturanalyse"])
            if not z_uris:
                raise FileNotFoundError(
                    "No document classified as 'Strukturanalyse' (A.1). The ground truth map "
                    "cannot be derived without it; extracting Zielobjekte from unrelated "
                    "documents would invent the system structure."
                )
            zielobjekte_result = await self.ai_client.generate_checked_json_response(
                prompt=z_task_config["prompt"], 
                json_schema=load_asset_json(z_task_config["schema_path"]), 
                gcs_uris=z_uris, 
                request_context_log="GT: extract_zielobjekte",
                thinking_level=EXTRACTION_THINKING_LEVEL,
            )

            # Extract Mappings from Modellierung (A.3)
            m_task_config = gt_config["extract_baustein_mappings"]
            m_uris = self.rag_client.get_gcs_uris_for_categories(["Modellierung"])
            if not m_uris:
                raise FileNotFoundError(
                    "No document classified as 'Modellierung' (A.3). The Baustein-to-Zielobjekt "
                    "mapping cannot be derived without it."
                )
            mappings_result = await self.ai_client.generate_checked_json_response(
                prompt=m_task_config["prompt"], 
                json_schema=load_asset_json(m_task_config["schema_path"]), 
                gcs_uris=m_uris, 
                request_context_log="GT: extract_baustein_mappings",
                thinking_level=EXTRACTION_THINKING_LEVEL,
            )

            # Construct the system map
            system_map = {
                "zielobjekte": zielobjekte_result.get("zielobjekte", []),
                "baustein_to_zielobjekt_mapping": self._structure_mappings(mappings_result.get("mappings", [])),
                "informationsverbund_name": zielobjekte_result.get("informationsverbund_name", "Gesamter Informationsverbund")
            }

            # Same guard the load path applies: an empty map lets 3.6.1 pass vacuously and
            # makes the next resumed run fail on the file this method wrote.
            if not system_map["zielobjekte"]:
                raise ValueError(
                    "No Zielobjekte could be extracted from the Strukturanalyse. "
                    "Cannot proceed with an empty system structure map."
                )

            # Save to GCS
            await self.gcs_client.write_json_async(system_map, GROUND_TRUTH_MAP_PATH)
            logging.info(f"Successfully created and saved system structure map to {GROUND_TRUTH_MAP_PATH}.")
            
            return system_map
            
        except Exception as e:
            logging.error(f"Failed to create system structure map: {e}", exc_info=True)
            raise