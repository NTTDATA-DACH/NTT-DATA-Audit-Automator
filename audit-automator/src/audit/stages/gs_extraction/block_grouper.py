# bsi-audit-automator/src/audit/stages/gs_extraction/block_grouper.py
import logging
import re
from typing import Dict, Any, List, Optional, Tuple
from collections import defaultdict

from src.clients.gcs_client import GcsClient
from src.constants import FINAL_MERGED_LAYOUT_PATH, GROUPED_BLOCKS_PATH

from .sheet_parser import split_kuerzel
from .zielobjekt_index import normalize_key


class BlockGrouper:
    """
    Groups Document AI layout blocks by Zielobjekt context using a marker-based algorithm.
    Finds Zielobjekt identifiers as section markers and groups content between them.
    """

    def __init__(self, gcs_client: GcsClient):
        self.gcs_client = gcs_client

    async def group_layout_blocks_by_zielobjekt(self, system_map: Dict[str, Any], force_overwrite: bool):
        """
        Group layout blocks by Zielobjekt using a robust marker-based algorithm.
        
        Args:
            system_map: Ground truth map containing zielobjekte list
            force_overwrite: If True, reprocess even if output exists
        """
        if not force_overwrite and self.gcs_client.blob_exists(GROUPED_BLOCKS_PATH):
            logging.info(f"Grouped layout blocks file already exists. Skipping grouping.")
            return

        logging.info("Grouping layout blocks by Zielobjekt context using marker-based algorithm...")
        
        # Load layout data
        layout_data = await self.gcs_client.read_json_async(FINAL_MERGED_LAYOUT_PATH)
        all_blocks = layout_data.get("documentLayout", {}).get("blocks", [])

        # Initialize grouping structures
        grouped_blocks = defaultdict(list)
        
        # Flatten all blocks for consistent processing
        all_flattened_blocks = self._flatten_all_blocks(all_blocks)
        block_id_to_block_map = {}
        for b in all_flattened_blocks:
            raw_id = b.get('blockId')
            try:
                block_id_to_block_map[int(raw_id)] = b
            except (TypeError, ValueError):
                logging.warning(f"Skipping block with non-numeric blockId: {raw_id!r}")

        # Find Zielobjekt markers in the document
        markers = self._find_zielobjekt_markers(all_flattened_blocks, system_map)
        
        if not markers:
            # No markers is a recoverable, empty-result condition. Keep all blocks
            # ungrouped and continue rather than killing the whole process (previously
            # this called sys.exit(), which aborted the pipeline with success code 0).
            logging.warning("No Zielobjekt markers found in document. All blocks will be marked as ungrouped.")
            for bid in sorted(block_id_to_block_map.keys()):
                grouped_blocks["_UNGROUPED_"].append(block_id_to_block_map[bid])
        else:
            # Group blocks based on marker positions
            self._group_blocks_by_markers(markers, block_id_to_block_map, grouped_blocks)

        # Save grouped blocks
        await self.gcs_client.write_json_async({"zielobjekt_grouped_blocks": dict(grouped_blocks)}, GROUPED_BLOCKS_PATH)
        logging.info(f"Saved grouped layout blocks to {GROUPED_BLOCKS_PATH}")

    def _flatten_all_blocks(self, blocks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Flatten all blocks into a single list with hierarchical structure removed."""
        flattened = []
        
        def flatten_recursive(block_list):
            for block in block_list:
                # Add current block to flattened list
                flattened.append(block)
                
                # Process nested textBlock.blocks
                if 'textBlock' in block and 'blocks' in block['textBlock']:
                    flatten_recursive(block['textBlock']['blocks'])
                
                # Process table blocks
                if 'tableBlock' in block:
                    for row_type in ['headerRows', 'bodyRows']:
                        for row in block['tableBlock'].get(row_type, []):
                            for cell in row.get('cells', []):
                                if 'blocks' in cell:
                                    flatten_recursive(cell['blocks'])
        
        flatten_recursive(blocks)
        return flattened

    def _find_zielobjekt_markers(self, all_flattened_blocks: List[Dict[str, Any]], system_map: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Find Zielobjekt markers in the flattened blocks.

        A section heading may carry either the Kürzel ('SVR-01') or the descriptive
        name ('Main Web Server'), so both are accepted as markers — but a marker is
        always labelled with the Kürzel, because every consumer (ai_refiner,
        data_processor, stage 3's coverage check, stage 5's checklist) joins on it.

        A Zielobjekt may head several sections (A.4 exports are usually sorted by
        Baustein), so every exact match becomes a marker; consecutive duplicates are
        collapsed since they would only produce empty ranges.
        """
        exact_lookup: Dict[str, str] = {}
        kuerzel_by_norm: Dict[str, str] = {}
        names_by_norm: Dict[str, List[str]] = defaultdict(list)
        raw_kuerzels: List[str] = []

        for item in system_map.get("zielobjekte", []):
            kuerzel = (item.get("kuerzel") or "").strip()
            name = (item.get("name") or "").strip()
            identifier = kuerzel or name
            if not identifier:
                continue
            # Kürzel wins on exact collision: it is the value the rest of the pipeline uses.
            if kuerzel:
                exact_lookup[kuerzel] = identifier
                k_norm = normalize_key(kuerzel)
                if k_norm:
                    kuerzel_by_norm.setdefault(k_norm, identifier)
                if kuerzel not in raw_kuerzels:
                    raw_kuerzels.append(kuerzel)
            if name:
                exact_lookup.setdefault(name, identifier)
                n_norm = normalize_key(name)
                if n_norm and identifier not in names_by_norm[n_norm]:
                    names_by_norm[n_norm].append(identifier)

        # The Verbund name is a marker of its own only when no Zielobjekt carries it. Where the
        # map lists the Verbund as a Zielobjekt with a Kürzel, the heading belongs to that
        # Kürzel; a second candidate would make the bare heading ambiguous and send every
        # process-layer block below it to _UNGROUPED_.
        verbund_name = (system_map.get("informationsverbund_name") or "").strip()
        v_norm = normalize_key(verbund_name) if verbund_name else ""
        if verbund_name and not names_by_norm.get(v_norm):
            exact_lookup.setdefault(verbund_name, verbund_name)
            if v_norm:
                names_by_norm[v_norm].append(verbund_name)

        markers = []
        found_identifiers = set()

        # Search for blocks whose whole text is a Zielobjekt Kürzel, name, or both combined
        for block in all_flattened_blocks:
            direct_text = ""
            if 'textBlock' in block and 'text' in block['textBlock']:
                direct_text = block['textBlock']['text'].strip()

            kuerzel = (
                self._resolve_marker_text(direct_text, exact_lookup, kuerzel_by_norm, names_by_norm, raw_kuerzels)
                if direct_text else None
            )
            if not kuerzel:
                continue
            if markers and markers[-1]['kuerzel'] == kuerzel:
                continue  # repeated heading with nothing in between
            markers.append({'kuerzel': kuerzel, 'block_id': int(block.get('blockId', 0))})
            if kuerzel != "_UNGROUPED_":
                found_identifiers.add(kuerzel)

        all_known = set(exact_lookup.values()) | {cid for ids in names_by_norm.values() for cid in ids}
        unfound = sorted(all_known - found_identifiers)
        logging.info(
            f"Found {len(markers)} Zielobjekt markers for {len(found_identifiers)} Zielobjekte. "
            f"Unfound ({len(unfound)}): {unfound}"
        )
        return markers

    @staticmethod
    def _split_heading_with_known_kuerzel(text: str, raw_kuerzels: List[str]) -> Tuple[str, str]:
        """Split combined headings, including digitless Kürzel known from the system map."""
        kuerzel_part, name_part = split_kuerzel(text)
        if kuerzel_part != name_part:
            return kuerzel_part, name_part
        for known in sorted(raw_kuerzels, key=len, reverse=True):
            escaped = re.escape(known)
            lead = re.match(rf"^(?P<k>{escaped})\s*[\-–:]?\s+(?P<name>.+)$", text, flags=re.IGNORECASE)
            if lead:
                return lead["k"], lead["name"].strip()
            tail = re.match(rf"^(?P<name>.+?)\s*[\(\[](?P<k>{escaped})[\)\]]$", text, flags=re.IGNORECASE)
            if tail:
                return tail["k"], tail["name"].strip()
        return text, text

    @classmethod
    def _resolve_marker_text(
        cls,
        text: str,
        exact_lookup: Dict[str, str],
        kuerzel_by_norm: Dict[str, str],
        names_by_norm: Dict[str, List[str]],
        raw_kuerzels: List[str],
    ) -> Optional[str]:
        """Identifier for a block whose whole text is a Zielobjekt heading, else None.

        Exact Kürzel or unambiguous name matches first. Otherwise a combined heading
        ('S001 Fileserver', 'Fileserver (S001)', 'AD Active Directory') is split: its name
        part must match a known Zielobjekt name (after normalising case/whitespace), and a
        known Kürzel disambiguates shared names ('S001 Fileserver' vs 'S002 Fileserver')
        while rejecting contradictions ('APP-02 Main Web Server') and prose.
        """
        if text in exact_lookup:
            norm = normalize_key(text)
            if norm in kuerzel_by_norm or len(names_by_norm.get(norm, ())) <= 1:
                return exact_lookup[text]
            # Bare name shared by several Zielobjekte: mark an ambiguous boundary so its blocks
            # are routed to _UNGROUPED_ instead of silently folding into one of the candidates.
            return "_UNGROUPED_"

        kuerzel_part, name_part = cls._split_heading_with_known_kuerzel(text, raw_kuerzels)
        if kuerzel_part == name_part:
            return None
        name_norm = " ".join(normalize_key(name_part).split())
        candidates = [
            cid
            for key_norm, cids in names_by_norm.items()
            if " ".join(key_norm.split()) == name_norm
            for cid in cids
        ]
        if not candidates:
            return None
        kuerzel_identifier = kuerzel_by_norm.get(normalize_key(kuerzel_part))
        if kuerzel_identifier:
            return kuerzel_identifier if kuerzel_identifier in candidates else None
        return candidates[0] if len(candidates) == 1 else None

    def _group_blocks_by_markers(self, markers: List[Dict[str, Any]], block_id_to_block_map: Dict[int, Dict[str, Any]], grouped_blocks: defaultdict):
        """Group blocks based on marker positions."""
        # Sort markers by block ID position
        markers.sort(key=lambda m: m['block_id'])
        logging.info(f"Sorted {len(markers)} Zielobjekt markers.")

        # Get all block IDs in order
        sorted_block_ids = sorted(block_id_to_block_map.keys())
        
        # Handle blocks before first marker (ungrouped)
        first_marker_id = markers[0]['block_id']
        ungrouped_ids = [bid for bid in sorted_block_ids if bid < first_marker_id]
        for bid in ungrouped_ids:
            grouped_blocks["_UNGROUPED_"].append(block_id_to_block_map[bid])
        
        # Group blocks between consecutive markers
        for i, marker in enumerate(markers):
            start_id = marker['block_id']
            end_id = markers[i+1]['block_id'] if i + 1 < len(markers) else max(sorted_block_ids) + 1
            
            kuerzel = marker['kuerzel']
            group_ids = [bid for bid in sorted_block_ids if start_id <= bid < end_id]
            
            for bid in group_ids:
                grouped_blocks[kuerzel].append(block_id_to_block_map[bid])
            
            logging.info(f"Assigned {len(group_ids)} blocks to '{kuerzel}' (IDs {start_id}-{end_id-1}).")