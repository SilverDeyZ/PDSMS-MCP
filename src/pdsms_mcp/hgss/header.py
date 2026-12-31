"""HGSS 24-byte MapHeader codec and canonical HeartGold map name registry."""

from __future__ import annotations

import struct
from dataclasses import dataclass

# Canonical HeartGold US map names (from pret/pokeheartgold include/constants/maps.h)
KNOWN_MAP_NAMES: dict[int, str] = {
    0: "Everywhere",
    1: "Nothing",
    2: "Union Room",
    3: "Underground",
    6: "Bellchime Trail",
    7: "Burned Tower 1F",
    9: "Route 1",
    10: "Route 2",
    11: "Route 3",
    12: "Route 4",
    13: "Route 5",
    14: "Route 6",
    15: "Route 7",
    16: "Route 8",
    17: "Route 9",
    18: "Route 10",
    19: "Route 11",
    20: "Route 12",
    21: "Route 13",
    22: "Route 14",
    23: "Route 15",
    24: "Route 16",
    25: "Route 17",
    26: "Route 18",
    27: "Route 22",
    28: "Route 24",
    29: "Route 25",
    30: "Route 26",
    31: "Route 27",
    32: "Route 28",
    33: "Route 29",
    34: "Route 30",
    35: "Route 31",
    36: "Route 32",
    37: "Route 33",
    38: "Route 34",
    39: "Route 35",
    40: "Route 36",
    41: "Route 37",
    42: "Route 38",
    43: "Route 39",
    44: "Route 42",
    45: "Route 43",
    46: "Route 44",
    47: "Route 45",
    48: "Route 46",
    49: "Pallet Town",
    50: "Viridian City",
    51: "Pewter City",
    52: "Cerulean City",
    53: "Lavender Town",
    54: "Vermilion City",
    55: "Celadon City",
    56: "Fuchsia City",
    57: "Cinnabar Island",
    58: "Indigo Plateau",
    59: "Saffron City",
    60: "New Bark Town",
    61: "New Bark Elm's Lab 1F",
    63: "New Bark Player House 1F",
    67: "Cherrygrove City",
    73: "Violet City",
    74: "Azalea Town",
    75: "Cianwood City",
    76: "Goldenrod City",
    77: "Olivine City",
    78: "Ecruteak City",
    87: "Mahogany Town",
    88: "Blackthorn City",
    89: "Lake of Rage",
    90: "Route 40",
    91: "Route 41",
    92: "Route 47",
    93: "Route 48",
    134: "Route 29 / Route 46 Gate",
    176: "Dark Cave South",
}

MAP_TYPE_NAMES: dict[int, str] = {
    0: "invalid",
    1: "city_town",
    2: "route",
    3: "cave",
    4: "interior",
    5: "pokemon_center",
    6: "underground",
}


@dataclass(frozen=True)
class MapHeader:
    header_id: int
    name: str
    wild_encounter_bank: int
    area_data_bank: int
    move_model_bank: int
    world_map_x: int
    world_map_y: int
    matrix_id: int
    scripts_bank: int
    script_header_bank: int
    msg_bank: int
    day_music_id: int
    night_music_id: int
    events_bank: int
    mapsec: int
    area_icon: int
    region_no: int
    weather: int
    map_type: int
    camera_type: int
    follow_mode: int
    battle_bg: int
    bike_allowed: bool
    escape_rope_allowed: bool
    fly_allowed: bool
    raw: bytes

    @property
    def map_type_name(self) -> str:
        return MAP_TYPE_NAMES.get(self.map_type, f"unknown_{self.map_type}")

    @property
    def has_wild_encounters(self) -> bool:
        return self.wild_encounter_bank != 0xFF

    @classmethod
    def from_bytes(cls, header_id: int, raw: bytes) -> MapHeader:
        if len(raw) != 24:
            raise ValueError(f"MapHeader must be 24 bytes, got {len(raw)}")
        enc, area, u1, mat, scr, scrh, msg, dmus, nmus, evt, u2, flags = struct.unpack(
            "<BBHHHHHHHHHI", raw
        )
        return cls(
            header_id=header_id,
            name=KNOWN_MAP_NAMES.get(header_id, f"Map_{header_id:03d}"),
            wild_encounter_bank=enc,
            area_data_bank=area,
            move_model_bank=u1 & 0xF,
            world_map_x=(u1 >> 4) & 0x3F,
            world_map_y=(u1 >> 10) & 0x3F,
            matrix_id=mat,
            scripts_bank=scr,
            script_header_bank=scrh,
            msg_bank=msg,
            day_music_id=dmus,
            night_music_id=nmus,
            events_bank=evt,
            mapsec=u2 & 0xFF,
            area_icon=(u2 >> 8) & 0xF,
            region_no=flags & 0x1,
            weather=(flags >> 1) & 0x7F,
            map_type=(flags >> 8) & 0xF,
            camera_type=(flags >> 12) & 0x3F,
            follow_mode=(flags >> 18) & 0x3,
            battle_bg=(flags >> 20) & 0x1F,
            bike_allowed=bool((flags >> 25) & 1),
            escape_rope_allowed=bool((flags >> 27) & 1),
            fly_allowed=bool((flags >> 28) & 1),
            raw=raw,
        )


def parse_map_headers(
    arm9_decompressed: bytes,
    table_offset: int,
    count: int,
    *,
    max_matrix_id: int | None = None,
    max_area_id: int | None = None,
) -> list[MapHeader]:
    """Read sequential 24-byte MapHeader records from decompressed ARM9."""
    headers: list[MapHeader] = []
    for hid in range(count):
        off = table_offset + hid * 24
        if off + 24 > len(arm9_decompressed):
            break
        hdr = MapHeader.from_bytes(hid, arm9_decompressed[off : off + 24])
        if max_matrix_id is not None and hdr.matrix_id > max_matrix_id and hid > 10:
            break
        if max_area_id is not None and hdr.area_data_bank > max_area_id and hid > 10:
            break
        headers.append(hdr)
    return headers
