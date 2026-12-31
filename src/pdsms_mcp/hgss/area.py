"""HGSS AreaData, AreaBuildingList, EncounterBank, and ZoneEvents codecs."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError


@dataclass(frozen=True)
class AreaData:
    area_id: int
    buildings_tileset: int
    map_tileset: int
    dynamic_texture_type: int
    area_type: int  # 0 = indoor, 1 = outdoor
    light_type: int

    @property
    def is_outdoor(self) -> bool:
        return self.area_type == 1

    @classmethod
    def from_bytes(cls, area_id: int, data: bytes) -> AreaData:
        if len(data) != 8:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"AreaData {area_id} must be 8 bytes, got {len(data)}",
            )
        bld_ts, map_ts, dyn_tex, area_type, light_type = struct.unpack("<HHHBB", data)
        return cls(
            area_id=area_id,
            buildings_tileset=bld_ts,
            map_tileset=map_ts,
            dynamic_texture_type=dyn_tex,
            area_type=area_type,
            light_type=light_type,
        )


def parse_area_building_list(data: bytes) -> list[int]:
    """Parse a/0/4/3 member: count (u16) followed by count model IDs (u16)."""
    if len(data) < 2:
        return []
    count = struct.unpack_from("<H", data, 0)[0]
    max_items = (len(data) - 2) // 2
    n = min(count, max_items)
    return list(struct.unpack_from(f"<{n}H", data, 2))


@dataclass(frozen=True)
class EncounterBank:
    bank_id: int
    walk_rate: int
    surf_rate: int
    rock_smash_rate: int
    old_rod_rate: int
    good_rod_rate: int
    super_rod_rate: int
    raw_size: int

    @classmethod
    def from_bytes(cls, bank_id: int, data: bytes) -> EncounterBank:
        if len(data) < 6:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"EncounterBank {bank_id} too short ({len(data)} bytes)",
            )
        walk, surf, rock, old, good, sup = struct.unpack_from("<6B", data, 0)
        return cls(
            bank_id=bank_id,
            walk_rate=walk,
            surf_rate=surf,
            rock_smash_rate=rock,
            old_rod_rate=old,
            good_rod_rate=good,
            super_rod_rate=sup,
            raw_size=len(data),
        )


@dataclass(frozen=True)
class BgEvent:
    script_id: int
    event_type: int
    x: int
    z: int
    y: int
    direction: int


@dataclass(frozen=True)
class ObjectEvent:
    event_id: int
    sprite_id: int
    movement: int
    event_type: int
    event_flag: int
    script_id: int
    facing_direction: int
    params: tuple[int, int, int]
    x_range: int
    z_range: int
    x: int
    z: int
    y: int

    def movement_tiles(self) -> list[tuple[int, int]]:
        """Conservative bounding rectangle of tiles an NPC can occupy given (x_range, z_range)."""
        xr = max(0, self.x_range)
        zr = max(0, self.z_range)
        out: list[tuple[int, int]] = []
        for dz in range(-zr, zr + 1):
            for dx in range(-xr, xr + 1):
                out.append((self.x + dx, self.z + dz))
        return out


@dataclass(frozen=True)
class WarpEvent:
    x: int
    z: int
    dest_header: int
    dest_anchor: int
    y: int


@dataclass(frozen=True)
class CoordEvent:
    script_id: int
    x: int
    z: int
    w: int
    h: int
    y: int
    val: int
    var: int


@dataclass(frozen=True)
class ZoneEvents:
    events_bank: int
    bg_events: list[BgEvent]
    object_events: list[ObjectEvent]
    warp_events: list[WarpEvent]
    coord_events: list[CoordEvent]

    @classmethod
    def from_bytes(cls, events_bank: int, data: bytes) -> ZoneEvents:
        pos = 0
        if len(data) < 16:
            return cls(events_bank, [], [], [], [])
        n_bg = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        bgs: list[BgEvent] = []
        for i in range(n_bg):
            sid, etype, x, z, y, d = struct.unpack_from("<HHiiiH", data, pos + i * 20)
            bgs.append(BgEvent(sid, etype, x, z, y, d))
        pos += n_bg * 20

        n_obj = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        objs: list[ObjectEvent] = []
        for i in range(n_obj):
            (
                eid, spr, mov, etype, eflag, sid, fdir, p0, p1, p2, xr, zr, x, z, y
            ) = struct.unpack_from("<HHHHHHhHHHhhHHi", data, pos + i * 32)
            objs.append(
                ObjectEvent(eid, spr, mov, etype, eflag, sid, fdir, (p0, p1, p2), xr, zr, x, z, y)
            )
        pos += n_obj * 32

        n_warp = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        warps: list[WarpEvent] = []
        for i in range(n_warp):
            x, z, hdr, anc, y = struct.unpack_from("<HHHHI", data, pos + i * 12)
            warps.append(WarpEvent(x, z, hdr, anc, y))
        pos += n_warp * 12

        n_coord = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        coords: list[CoordEvent] = []
        for i in range(n_coord):
            sid, x, z, w, h, y, val, var = struct.unpack_from("<HhhHHHHH", data, pos + i * 16)
            coords.append(CoordEvent(sid, x, z, w, h, y, val, var))
        pos += n_coord * 16

        if pos != len(data):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"ZoneEvents {events_bank} trailing bytes: parsed {pos}, total {len(data)}",
            )
        return cls(events_bank, bgs, objs, warps, coords)
