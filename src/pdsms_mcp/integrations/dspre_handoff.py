"""Structured handoff requests for DSPRE-MCP / hg-engine gameplay data owners.

PDSMS-MCP edits geometry/terrain/props only; warps, events, trainers, scripts, and
encounter tables remain owned by hg-engine / DSPRE-MCP (§2 & §9).
"""

from __future__ import annotations

from typing import Any


def build_encounter_handoff(
    *,
    header_id: int,
    map_name: str,
    current_bank: int,
    reason: str,
) -> dict[str, Any]:
    return {
        "handoff_type": "encounter_table_update",
        "owner": "hg-engine / DSPRE-MCP",
        "target_header_id": header_id,
        "target_map_name": map_name,
        "current_encounter_bank": current_bank,
        "reason": reason,
        "action_required": (
            "Assign a valid non-zero walking/grass encounter bank in hg-engine encounter sources "
            "or DSPRE-MCP before enabling wild encounters on this map."
        ),
        "auto_applied": False,
    }


def build_warp_handoff(
    *,
    header_id: int,
    map_name: str,
    world_x: int,
    world_z: int,
    building_model_id: int,
) -> dict[str, Any]:
    return {
        "handoff_type": "door_warp_registration",
        "owner": "hg-engine / DSPRE-MCP",
        "target_header_id": header_id,
        "target_map_name": map_name,
        "door_world_tile": [world_x, world_z],
        "building_model_id": building_model_id,
        "action_required": (
            "Add matching WarpEvent entry in data/eventdata/zone_event and verify return warp anchor."
        ),
        "auto_applied": False,
    }
