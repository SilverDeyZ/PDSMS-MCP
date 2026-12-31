"""Lossless HGSS binary format codecs (zero MCP dependencies)."""

from pdsms_mcp.hgss.area import (
    AreaData,
    BgEvent,
    CoordEvent,
    EncounterBank,
    ObjectEvent,
    WarpEvent,
    ZoneEvents,
    parse_area_building_list,
)
from pdsms_mcp.hgss.bdhc import BdhcData
from pdsms_mcp.hgss.buildings import BuildingRecord, parse_buildings, serialize_buildings
from pdsms_mcp.hgss.header import MapHeader, parse_map_headers
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.matrix import MapMatrix
from pdsms_mcp.hgss.nsbmd import (
    NsbmdDocument,
    NsbmdMaterial,
    NsbmdShape,
    append_grass_quads_to_nsbmd,
    remove_grass_quads_from_nsbmd,
)
from pdsms_mcp.hgss.nsbtx import NsbtxIndex
from pdsms_mcp.hgss.permissions import (
    METATILE_BEHAVIOR_NAMES,
    PermissionsGrid,
    decode_permission_word,
    semantic_to_permission_word,
)

__all__ = [
    "AreaData",
    "BgEvent",
    "CoordEvent",
    "EncounterBank",
    "ObjectEvent",
    "WarpEvent",
    "ZoneEvents",
    "parse_area_building_list",
    "BdhcData",
    "BuildingRecord",
    "parse_buildings",
    "serialize_buildings",
    "MapHeader",
    "parse_map_headers",
    "LandChunk",
    "MapMatrix",
    "NsbmdDocument",
    "NsbmdMaterial",
    "NsbmdShape",
    "append_grass_quads_to_nsbmd",
    "remove_grass_quads_from_nsbmd",
    "NsbtxIndex",
    "METATILE_BEHAVIOR_NAMES",
    "PermissionsGrid",
    "decode_permission_word",
    "semantic_to_permission_word",
]
