"""HGSS 16-bit permission / metatile behavior codec (pokeheartgold verified)."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError

# Verified against pret/pokeheartgold include/constants/metatile_behavior.h & R7 fixtures
METATILE_BEHAVIOR_NAMES: dict[int, str] = {
    0x00: "normal",
    0x02: "tall_grass",
    0x03: "very_tall_grass",
    0x06: "headbutt_tree",
    0x08: "cave_floor",
    0x10: "water_river",
    0x11: "whirlpool",
    0x13: "waterfall",
    0x15: "water_sea",
    0x16: "puddle",
    0x17: "shallow_water",
    0x1D: "puddle_no_splash",
    0x20: "ice",
    0x21: "sand",
    0x38: "ledge_east",
    0x39: "ledge_west",
    0x3A: "ledge_north",
    0x3B: "ledge_south",
    0x3C: "ladder_north",
    0x3D: "ladder_south",
    0x3E: "ladder_down",
    0x40: "slide_east",
    0x41: "slide_west",
    0x42: "slide_north",
    0x43: "slide_south",
    0x4B: "rock_climb_ns",
    0x4C: "rock_climb_ew",
    0x5E: "warp_stair_east",
    0x5F: "warp_stair_west",
    0x62: "warp_mat_south",
    0x63: "warp_mat_north",
    0x69: "door_warp",
    0x6E: "warp_cave_exit",
    0x70: "bridge",
    0x71: "bridge_over_water",
    0x72: "bridge_over_sand",
    0x73: "bridge_over_snow",
}

# Verified native permission words from HeartGold US / pkHG-Re R7 fixtures (§3.4)
# NEVER compute tall_grass via naive `old | 0x02` — upper byte attributes can disable encounters!
SEMANTIC_PERMISSION_WORDS: dict[str, int] = {
    "tall_grass": 0x0002,
    "walkable_ground": 0x0400,
    "walkable_plain": 0x0000,
    "solid_obstacle": 0x8000,
    "headbutt_tree": 0x8006,
    "water_river": 0x0010,
    "water_sea": 0x0015,
    "ledge_east": 0x8038,
    "ledge_west": 0x8039,
    "ledge_north": 0x803A,
    "ledge_south": 0x803B,
    "rock_climb_ns": 0x804B,
    "rock_climb_ew": 0x804C,
}

SURFABLE_BEHAVIORS = {0x10, 0x11, 0x13, 0x15}
ENCOUNTER_BEHAVIORS = {0x02, 0x03, 0x08, 0x10, 0x15}
LEDGE_DIRECTIONS: dict[int, tuple[int, int]] = {
    0x38: (1, 0),   # east
    0x39: (-1, 0),  # west
    0x3A: (0, -1),  # north
    0x3B: (0, 1),   # south
}


@dataclass(frozen=True)
class DecodedPermission:
    raw: int
    hex_str: str
    behavior_byte: int
    behavior_name: str
    collision_byte: int
    solid: bool
    surfable: bool
    encounter_capable: bool


def decode_permission_word(word: int) -> DecodedPermission:
    behavior = word & 0x00FF
    collision = (word >> 8) & 0x00FF
    # High bit 0x8000 marks standard impassable collision in HGSS (except directional overrides like ledges/Rock Climb)
    solid = bool(word & 0x8000)
    surfable = behavior in SURFABLE_BEHAVIORS
    # Tall grass encounters require non-solid collision byte (e.g. 0x0002), NOT 0x8002!
    encounter = (behavior in ENCOUNTER_BEHAVIORS) and not solid
    return DecodedPermission(
        raw=word,
        hex_str=f"0x{word:04X}",
        behavior_byte=behavior,
        behavior_name=METATILE_BEHAVIOR_NAMES.get(behavior, f"behavior_0x{behavior:02X}"),
        collision_byte=collision,
        solid=solid,
        surfable=surfable,
        encounter_capable=encounter,
    )


def semantic_to_permission_word(semantic: str) -> int:
    if semantic not in SEMANTIC_PERMISSION_WORDS:
        raise PdsmsError(
            ErrorCode.INVALID_OPERATION,
            f"Unknown semantic behavior {semantic!r}. Allowed: {sorted(SEMANTIC_PERMISSION_WORDS)}",
        )
    return SEMANTIC_PERMISSION_WORDS[semantic]


class PermissionsGrid:
    """32x32 grid of 16-bit little-endian permission words (2048 bytes)."""

    SIZE_BYTES = 2048

    def __init__(self, words: list[int], original_raw: bytes | None = None) -> None:
        if len(words) != 1024:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Permissions grid must have 1024 words, got {len(words)}",
            )
        self.words = list(words)
        self._original_raw = original_raw
        self.dirty = original_raw is None

    @classmethod
    def from_bytes(cls, data: bytes) -> PermissionsGrid:
        if len(data) != cls.SIZE_BYTES:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Permissions section must be 2048 bytes, got {len(data)}",
            )
        return cls(list(struct.unpack("<1024H", data)), original_raw=data)

    def get(self, lx: int, lz: int) -> int:
        if not (0 <= lx < 32 and 0 <= lz < 32):
            raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Local tile ({lx},{lz}) out of 0..31")
        return self.words[lz * 32 + lx]

    def set(self, lx: int, lz: int, word: int) -> None:
        if not (0 <= lx < 32 and 0 <= lz < 32):
            raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Local tile ({lx},{lz}) out of 0..31")
        if not (0 <= word <= 0xFFFF):
            raise PdsmsError(ErrorCode.INVALID_OPERATION, f"Permission word out of u16 range: {word}")
        idx = lz * 32 + lx
        if self.words[idx] != word:
            self.words[idx] = word
            self.dirty = True

    def to_bytes(self) -> bytes:
        if not self.dirty and self._original_raw is not None:
            return self._original_raw
        return struct.pack("<1024H", *self.words)
