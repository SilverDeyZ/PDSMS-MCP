"""WorldIndex: read-only HGSS world indexer, coordinate resolver, and placement recommender."""

from __future__ import annotations

import hashlib
from typing import Any

from pdsms_mcp.hgss.area import (
    AreaData,
    EncounterBank,
    ZoneEvents,
    parse_area_building_list,
)
from pdsms_mcp.hgss.bdhc import BdhcData
from pdsms_mcp.hgss.buildings import BuildingRecord
from pdsms_mcp.hgss.header import MapHeader, parse_map_headers
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.matrix import MapMatrix
from pdsms_mcp.hgss.nsbmd import NsbmdDocument
from pdsms_mcp.hgss.nsbtx import NsbtxIndex
from pdsms_mcp.hgss.permissions import decode_permission_word
from pdsms_mcp.io.narc import NarcArchive
from pdsms_mcp.io.nds import NdsRom
from pdsms_mcp.models import (
    ChunkRef,
    ErrorCode,
    MapRef,
    PdsmsError,
    PropRef,
    ProjectRef,
    TileInfo,
)
from pdsms_mcp.profiles.hgss import RomProfile, detect_profile


def world_to_local(world_x: int, world_z: int) -> tuple[int, int, int, int]:
    """Convert global matrix tile coordinates (world_x, world_z) -> (mx, mz, lx, lz)."""
    mx = world_x // 32
    mz = world_z // 32
    lx = world_x % 32
    lz = world_z % 32
    return mx, mz, lx, lz


def local_to_chunk_model_center(lx: int, lz: int) -> tuple[float, float]:
    """Canonical chunk-local model coordinates of tile center (§3.1)."""
    return ((lx + 0.5) * 16.0 - 256.0, (lz + 0.5) * 16.0 - 256.0)


class WorldIndex:
    """In-memory indexed read-only view of an HGSS ROM (supports staged chunk overrides)."""

    def __init__(
        self,
        rom: NdsRom,
        profile: RomProfile,
        *,
        project_alias: str,
        workspace_root: str,
        ruleset: str = "pkhg_re_r7_r8",
    ) -> None:
        self.rom = rom
        self.profile = profile
        self.project_alias = project_alias
        self.workspace_root = workspace_root
        self.ruleset = ruleset

        self.land_narc = NarcArchive.from_bytes(rom.read_file(profile.land_data_narc))
        self.matrix_narc = NarcArchive.from_bytes(rom.read_file(profile.map_matrix_narc))
        self.area_narc = NarcArchive.from_bytes(rom.read_file(profile.area_data_narc))
        self.area_bld_narc = NarcArchive.from_bytes(rom.read_file(profile.area_building_list_narc))
        self.map_tex_narc = NarcArchive.from_bytes(rom.read_file(profile.map_textures_narc))
        self.bld_tex_narc = NarcArchive.from_bytes(rom.read_file(profile.building_textures_narc))
        self.ext_models_narc = NarcArchive.from_bytes(rom.read_file(profile.exterior_models_narc))
        self.int_models_narc = NarcArchive.from_bytes(rom.read_file(profile.interior_models_narc))
        self.events_narc = NarcArchive.from_bytes(rom.read_file(profile.zone_events_narc))
        self.encounters_narc = NarcArchive.from_bytes(rom.read_file(profile.encounters_narc))

        self.matrices: dict[int, MapMatrix] = {
            i: MapMatrix.from_bytes(i, raw) for i, raw in enumerate(self.matrix_narc.members)
        }
        self.areas: dict[int, AreaData] = {
            i: AreaData.from_bytes(i, raw) for i, raw in enumerate(self.area_narc.members)
        }
        self.area_building_lists: dict[int, list[int]] = {
            i: parse_area_building_list(raw) for i, raw in enumerate(self.area_bld_narc.members)
        }

        arm9 = rom.read_arm9(decompress=True)
        parsed_headers = parse_map_headers(
            arm9,
            profile.arm9_header_table_offset,
            profile.header_count_hint,
            max_matrix_id=len(self.matrices) - 1,
            max_area_id=len(self.areas) - 1,
        )
        self.headers: dict[int, MapHeader] = {h.header_id: h for h in parsed_headers}

        # Precompute shared-chunk reverse map: land_id -> [(matrix_id, mx, mz, header_id)]
        self.land_references: dict[int, list[tuple[int, int, int, int | None]]] = {}
        for mid, mat in self.matrices.items():
            for mz in range(mat.height):
                for mx in range(mat.width):
                    lid = mat.get_land_id(mx, mz)
                    if lid == 0xFFFF:
                        continue
                    hid = mat.get_header_id(mx, mz)
                    self.land_references.setdefault(lid, []).append((mid, mx, mz, hid))

        # Caches (immutable per ROM)
        self._chunk_cache: dict[int, LandChunk] = {}
        self._bdhc_cache: dict[int, BdhcData] = {}
        self._map_tex_cache: dict[int, NsbtxIndex] = {}
        self._bld_tex_cache: dict[int, NsbtxIndex] = {}
        self._events_cache: dict[int, ZoneEvents] = {}
        self._encounters_cache: dict[int, EncounterBank] = {}

        pid_hash = hashlib.sha256(f"{project_alias}:{rom.sha256}".encode("utf-8")).hexdigest()[:16]
        self.project_ref = ProjectRef(
            project_id=f"proj_{pid_hash}",
            project_alias=project_alias,
            game=profile.game_name,
            profile=profile.profile_id,
            rom_sha256=rom.sha256,
            rom_crc32=rom.crc32,
            workspace_root=workspace_root,
            capability_flags={
                "native_read": True,
                "native_prop_edit": True,
                "native_grass_edit": True,
                "native_terrain_edit": True,
                "pdsms_authoring": False,
                "auto_build": False,
            },
        )

    @classmethod
    def open_rom(
        cls,
        rom_path: str,
        *,
        project_alias: str,
        workspace_root: str,
        expected_rom_sha256: str | None = None,
        ruleset: str = "pkhg_re_r7_r8",
    ) -> WorldIndex:
        rom = NdsRom(rom_path)
        if expected_rom_sha256 and rom.sha256.lower() != expected_rom_sha256.lower():
            raise PdsmsError(
                ErrorCode.BASE_MISMATCH,
                f"ROM SHA-256 mismatch: expected {expected_rom_sha256}, got {rom.sha256}",
                details={"expected": expected_rom_sha256, "actual": rom.sha256},
            )
        profile = detect_profile(
            rom.game_code,
            rom.title,
            rom.rom_version,
            rom.file_paths,
            is_hg_engine_hint=rom.is_hg_engine_rom(),
        )
        return cls(
            rom,
            profile,
            project_alias=project_alias,
            workspace_root=workspace_root,
            ruleset=ruleset,
        )

    def get_chunk(
        self,
        land_id: int,
        *,
        overrides: dict[int, bytes] | None = None,
    ) -> LandChunk:
        if overrides and land_id in overrides:
            return LandChunk.from_bytes(land_id, overrides[land_id])
        if land_id not in self._chunk_cache:
            if land_id < 0 or land_id >= len(self.land_narc.members):
                raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"land_id {land_id} out of range")
            self._chunk_cache[land_id] = LandChunk.from_bytes(land_id, self.land_narc.members[land_id])
        return self._chunk_cache[land_id]

    def get_bdhc(
        self,
        land_id: int,
        *,
        overrides: dict[int, bytes] | None = None,
    ) -> BdhcData:
        if overrides and land_id in overrides:
            return self.get_chunk(land_id, overrides=overrides).parse_bdhc()
        if land_id not in self._bdhc_cache:
            self._bdhc_cache[land_id] = self.get_chunk(land_id).parse_bdhc()
        return self._bdhc_cache[land_id]

    def get_map_textures(self, tileset_id: int) -> NsbtxIndex:
        if tileset_id not in self._map_tex_cache:
            if tileset_id < 0 or tileset_id >= len(self.map_tex_narc.members):
                raise PdsmsError(ErrorCode.TEXTURE_MISSING, f"Map tileset {tileset_id} not found")
            self._map_tex_cache[tileset_id] = NsbtxIndex.from_bytes(self.map_tex_narc.members[tileset_id])
        return self._map_tex_cache[tileset_id]

    def get_building_textures(self, tileset_id: int) -> NsbtxIndex:
        if tileset_id not in self._bld_tex_cache:
            if tileset_id < 0 or tileset_id >= len(self.bld_tex_narc.members):
                raise PdsmsError(ErrorCode.TEXTURE_MISSING, f"Building tileset {tileset_id} not found")
            self._bld_tex_cache[tileset_id] = NsbtxIndex.from_bytes(self.bld_tex_narc.members[tileset_id])
        return self._bld_tex_cache[tileset_id]

    def get_events(self, events_bank: int) -> ZoneEvents:
        if events_bank not in self._events_cache:
            if 0 <= events_bank < len(self.events_narc.members):
                self._events_cache[events_bank] = ZoneEvents.from_bytes(
                    events_bank, self.events_narc.members[events_bank]
                )
            else:
                self._events_cache[events_bank] = ZoneEvents(events_bank, [], [], [], [])
        return self._events_cache[events_bank]

    def get_encounter_bank(self, bank_id: int) -> EncounterBank | None:
        if bank_id == 0xFF or bank_id < 0 or bank_id >= len(self.encounters_narc.members):
            return None
        if bank_id not in self._encounters_cache:
            self._encounters_cache[bank_id] = EncounterBank.from_bytes(
                bank_id, self.encounters_narc.members[bank_id]
            )
        return self._encounters_cache[bank_id]

    def get_header(self, header_id: int) -> MapHeader:
        if header_id not in self.headers:
            raise PdsmsError(ErrorCode.NOT_FOUND, f"Map header {header_id} not found")
        return self.headers[header_id]

    def get_matrix(self, matrix_id: int) -> MapMatrix:
        if matrix_id not in self.matrices:
            raise PdsmsError(ErrorCode.NOT_FOUND, f"Map matrix {matrix_id} not found")
        return self.matrices[matrix_id]

    def find_maps(self, query: str = "", *, limit: int = 20, offset: int = 0) -> dict[str, Any]:
        q = query.strip().lower()
        matches: list[dict[str, Any]] = []
        for hid in sorted(self.headers):
            hdr = self.headers[hid]
            if q and q not in hdr.name.lower() and q != str(hid):
                continue
            mat = self.matrices.get(hdr.matrix_id)
            cells = mat.cells_for_header(hid) if mat else []
            if cells:
                min_mx = min(c[0] for c in cells)
                max_mx = max(c[0] for c in cells)
                min_mz = min(c[1] for c in cells)
                max_mz = max(c[1] for c in cells)
                bounds = {
                    "x_min": min_mx * 32,
                    "z_min": min_mz * 32,
                    "x_max": (max_mx + 1) * 32 - 1,
                    "z_max": (max_mz + 1) * 32 - 1,
                }
            else:
                bounds = None
            matches.append(
                {
                    "map_ref": MapRef(header_id=hid, matrix_id=hdr.matrix_id, name=hdr.name).model_dump(),
                    "map_type": hdr.map_type_name,
                    "area_data_bank": hdr.area_data_bank,
                    "encounter_bank": hdr.wild_encounter_bank,
                    "chunk_cells": [{"mx": mx, "mz": mz, "land_id": lid} for mx, mz, lid in cells],
                    "world_bounds": bounds,
                }
            )
        page = matches[offset : offset + limit]
        next_cursor = str(offset + limit) if offset + limit < len(matches) else None
        return {
            "total": len(matches),
            "items": page,
            "next_cursor": next_cursor,
        }

    def inspect_map(
        self,
        map_ref: MapRef,
        *,
        include_neighbors: bool = False,
        overrides: dict[int, bytes] | None = None,
    ) -> dict[str, Any]:
        hdr = self.get_header(map_ref.header_id)
        if hdr.matrix_id != map_ref.matrix_id:
            raise PdsmsError(
                ErrorCode.INVALID_OPERATION,
                f"Header {hdr.header_id} belongs to matrix {hdr.matrix_id}, not {map_ref.matrix_id}",
            )
        mat = self.get_matrix(hdr.matrix_id)
        area = self.areas.get(hdr.area_data_bank)
        enc = self.get_encounter_bank(hdr.wild_encounter_bank)
        events = self.get_events(hdr.events_bank)
        cells = mat.cells_for_header(hdr.header_id)

        chunks_out: list[dict[str, Any]] = []
        for mx, mz, lid in cells:
            chunk = self.get_chunk(lid, overrides=overrides)
            refs = self.land_references.get(lid, [])
            bmd_doc = NsbmdDocument.from_bytes(chunk.nsbmd_raw) if not chunk.read_only else None
            blds = chunk.parse_buildings() if not chunk.read_only else []
            chunks_out.append(
                {
                    "chunk_ref": ChunkRef(
                        matrix_id=mat.matrix_id,
                        mx=mx,
                        mz=mz,
                        land_id=lid,
                        member_sha256=chunk.sha256(),
                    ).model_dump(),
                    "world_bounds": {
                        "x_min": mx * 32,
                        "z_min": mz * 32,
                        "x_max": mx * 32 + 31,
                        "z_max": mz * 32 + 31,
                    },
                    "matrix_altitude": mat.get_altitude(mx, mz),
                    "read_only": chunk.read_only,
                    "read_only_reason": chunk.read_only_reason,
                    "shared_reference_count": len(refs),
                    "is_shared": len(refs) > 1,
                    "section_sizes": chunk.section_sizes(),
                    "section_hashes": chunk.section_hashes(),
                    "prop_count": len(blds),
                    "nsbmd_summary": {
                        "model_name": bmd_doc.model_name,
                        "vertices": bmd_doc.num_vertices,
                        "polygons": bmd_doc.num_polygons,
                        "materials": len(bmd_doc.materials),
                        "shapes": len(bmd_doc.shapes),
                        "has_native_egrass": bmd_doc.find_grass_shape() is not None,
                    }
                    if bmd_doc
                    else None,
                }
            )

        neighbors: list[dict[str, Any]] = []
        if include_neighbors and cells:
            own_set = {(mx, mz) for mx, mz, _ in cells}
            seen_nb: set[tuple[int, int]] = set()
            for mx, mz, _ in cells:
                for dx, dz in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    nx, nz = mx + dx, mz + dz
                    if (nx, nz) in own_set or (nx, nz) in seen_nb:
                        continue
                    if 0 <= nx < mat.width and 0 <= nz < mat.height:
                        nlid = mat.get_land_id(nx, nz)
                        if nlid != 0xFFFF:
                            seen_nb.add((nx, nz))
                            nhid = mat.get_header_id(nx, nz)
                            nhdr = self.headers.get(nhid) if nhid is not None else None
                            neighbors.append(
                                {
                                    "mx": nx,
                                    "mz": nz,
                                    "land_id": nlid,
                                    "header_id": nhid,
                                    "header_name": nhdr.name if nhdr else None,
                                }
                            )

        return {
            "map_ref": MapRef(header_id=hdr.header_id, matrix_id=hdr.matrix_id, name=hdr.name).model_dump(),
            "header": {
                "map_type": hdr.map_type_name,
                "area_data_bank": hdr.area_data_bank,
                "wild_encounter_bank": hdr.wild_encounter_bank,
                "events_bank": hdr.events_bank,
                "scripts_bank": hdr.scripts_bank,
                "follow_mode": hdr.follow_mode,
                "bike_allowed": hdr.bike_allowed,
                "fly_allowed": hdr.fly_allowed,
            },
            "area_data": {
                "area_id": area.area_id,
                "buildings_tileset": area.buildings_tileset,
                "map_tileset": area.map_tileset,
                "is_outdoor": area.is_outdoor,
                "allowed_building_models_count": len(self.area_building_lists.get(area.buildings_tileset, [])),
            }
            if area
            else None,
            "encounters": {
                "bank_id": enc.bank_id,
                "walk_rate": enc.walk_rate,
                "surf_rate": enc.surf_rate,
                "rock_smash_rate": enc.rock_smash_rate,
                "old_rod_rate": enc.old_rod_rate,
                "good_rod_rate": enc.good_rod_rate,
                "super_rod_rate": enc.super_rod_rate,
            }
            if enc
            else None,
            "events_summary": {
                "bg_events": len(events.bg_events),
                "object_events": len(events.object_events),
                "warp_events": len(events.warp_events),
                "coord_events": len(events.coord_events),
                "warps": [
                    {"x": w.x, "z": w.z, "dest_header": w.dest_header, "dest_anchor": w.dest_anchor}
                    for w in events.warp_events
                ],
                "objects": [
                    {
                        "id": o.event_id,
                        "x": o.x,
                        "z": o.z,
                        "x_range": o.x_range,
                        "z_range": o.z_range,
                        "sprite_id": o.sprite_id,
                    }
                    for o in events.object_events
                ],
            },
            "chunks": chunks_out,
            "neighbors": neighbors,
            "coordinate_convention": {
                "chunk_size_tiles": 32,
                "tile_size_model_units": 16.0,
                "chunk_model_center_formula": "X=(lx+0.5)*16-256, Z=(lz+0.5)*16-256",
                "height_axis": "Y_model = Y_tiles * 16.0 (from BDHC planes + matrix_altitude)",
            },
        }

    def list_chunk_props(
        self,
        matrix_id: int,
        mx: int,
        mz: int,
        *,
        overrides: dict[int, bytes] | None = None,
    ) -> list[PropRef]:
        mat = self.get_matrix(matrix_id)
        lid = mat.get_land_id(mx, mz)
        if lid == 0xFFFF:
            return []
        chunk = self.get_chunk(lid, overrides=overrides)
        cref = ChunkRef(
            matrix_id=matrix_id, mx=mx, mz=mz, land_id=lid, member_sha256=chunk.sha256()
        )
        out: list[PropRef] = []
        for idx, rec in enumerate(chunk.parse_buildings()):
            lx, lz = rec.local_tile_approx
            rsha = rec.sha256()
            out.append(
                PropRef(
                    chunk=cref,
                    stable_id=f"prop_{lid}_{idx}_{rsha[:10]}",
                    record_index=idx,
                    record_sha256=rsha,
                    model_id=rec.model_id,
                    position_tiles=rec.position_tiles,
                    position_model=rec.position_model,
                    rotation_u16=rec.rotation_u16,
                    scale_fx12=rec.scale_fx12,
                    footprint_tiles=[(mx * 32 + lx, mz * 32 + lz)],
                )
            )
        return out

    def query_tile(
        self,
        matrix_id: int,
        world_x: int,
        world_z: int,
        *,
        surface_id: int | None = None,
        approach_height_model: float | None = None,
        overrides: dict[int, bytes] | None = None,
    ) -> TileInfo:
        mat = self.get_matrix(matrix_id)
        mx, mz, lx, lz = world_to_local(world_x, world_z)
        lid = mat.get_land_id(mx, mz)
        if lid == 0xFFFF:
            raise PdsmsError(
                ErrorCode.OUT_OF_BOUNDS,
                f"No chunk at matrix {matrix_id} cell ({mx},{mz}) for tile ({world_x},{world_z})",
            )
        chunk = self.get_chunk(lid, overrides=overrides)
        grid = chunk.parse_permissions()
        word = grid.get(lx, lz)
        dec = decode_permission_word(word)
        alt = mat.get_altitude(mx, mz)
        bdhc = self.get_bdhc(lid, overrides=overrides)
        cands = bdhc.query_candidates(lx, lz, matrix_altitude_tiles=alt)
        sel, sel_note = bdhc.select_surface(
            cands, approach_height_model=approach_height_model, surface_id=surface_id
        )
        cx, cz = local_to_chunk_model_center(lx, lz)

        occupancy: list[str] = []
        # Check props in chunk
        for idx, bld in enumerate(chunk.parse_buildings()):
            blx, blz = bld.local_tile_approx
            if blx == lx and blz == lz:
                occupancy.append(f"prop:{idx}:model_{bld.model_id}")

        # Check events for owning header
        hid = mat.get_header_id(mx, mz)
        if hid is not None and hid in self.headers:
            ev = self.get_events(self.headers[hid].events_bank)
            for w in ev.warp_events:
                if w.x == world_x and w.z == world_z:
                    occupancy.append(f"warp->header_{w.dest_header}")
            for o in ev.object_events:
                if o.x == world_x and o.z == world_z:
                    occupancy.append(f"npc:{o.event_id}")
                elif (world_x, world_z) in o.movement_tiles():
                    occupancy.append(f"npc_range:{o.event_id}")
            for bg in ev.bg_events:
                if bg.x == world_x and bg.z == world_z:
                    occupancy.append(f"bg_event:{bg.script_id}")
            for ce in ev.coord_events:
                if ce.x <= world_x < ce.x + ce.w and ce.z <= world_z < ce.z + ce.h:
                    occupancy.append(f"coord_trigger:{ce.script_id}")

        warnings: list[str] = []
        if len(cands) > 1 and surface_id is None and approach_height_model is None:
            warnings.append(f"Multiple overlapping BDHC surfaces ({len(cands)}): {sel_note}")
        if not cands:
            warnings.append("No BDHC plate covers this tile")

        prov = "staged_tx" if (overrides and lid in overrides) else "rom_base"
        return TileInfo(
            matrix_id=matrix_id,
            world_x=world_x,
            world_z=world_z,
            mx=mx,
            mz=mz,
            lx=lx,
            lz=lz,
            land_id=lid,
            chunk_model_x=cx,
            chunk_model_z=cz,
            permission_raw=dec.raw,
            permission_hex=dec.hex_str,
            behavior_byte=dec.behavior_byte,
            behavior_name=dec.behavior_name,
            collision_byte=dec.collision_byte,
            solid=dec.solid,
            surfable=dec.surfable,
            encounter_capable=dec.encounter_capable,
            matrix_altitude=alt,
            surface_candidates=cands,
            selected_surface_id=sel.plate_id if sel else None,
            selected_height_model=sel.height_model if sel else None,
            provenance=prov,
            occupancy=occupancy,
            warnings=warnings,
        )

    def find_donor_egrass_mat_data(self, area_id: int) -> tuple[bytes, str]:
        """Locate a verified donor `egrass` ResMatData from a chunk in area_id, or canonical fallback.

        Always verifies that the area's map_tileset BTX0 contains both `egrass` texture and `egrass_pl` palette.
        """
        from pdsms_mcp.hgss.nsbmd import CANONICAL_HGSS_EGRASS_MAT_DATA

        area = self.areas.get(area_id)
        if area is None:
            raise PdsmsError(ErrorCode.ASSET_INCOMPATIBLE, f"AreaData {area_id} not found")
        mtex = self.get_map_textures(area.map_tileset)
        missing = []
        if "egrass" not in mtex.texture_set:
            missing.append("texture:egrass")
        if "egrass_pl" not in mtex.palette_set:
            missing.append("palette:egrass_pl")
        if missing:
            raise PdsmsError(
                ErrorCode.TEXTURE_MISSING,
                f"Area {area_id} map_tileset {area.map_tileset} lacks required egrass resources: {missing}",
                details={"area_id": area_id, "map_tileset": area.map_tileset, "missing": missing},
            )

        # Prefer extracting verbatim ResMatData from another chunk sharing this exact AreaData
        for hid, hdr in self.headers.items():
            if hdr.area_data_bank != area_id:
                continue
            mat = self.matrices.get(hdr.matrix_id)
            if mat is None:
                continue
            for _mx, _mz, lid in mat.cells_for_header(hid):
                chunk = self.get_chunk(lid)
                if chunk.read_only:
                    continue
                doc = NsbmdDocument.from_bytes(chunk.nsbmd_raw)
                raw_mat = doc.extract_material_raw_data("egrass")
                if raw_mat is not None:
                    return raw_mat, f"donor_chunk_{lid}_area_{area_id}"
        return CANONICAL_HGSS_EGRASS_MAT_DATA, f"canonical_hgss_egrass_verified_area_{area_id}"

    def find_placements(
        self,
        map_ref: MapRef,
        *,
        intent: str,
        footprint: tuple[int, int] = (3, 2),
        rect: tuple[int, int, int, int] | None = None,
        max_candidates: int = 5,
        overrides: dict[int, bytes] | None = None,
        smart_drawing: bool = False,
    ) -> dict[str, Any]:
        """Rank valid flat, unoccupied, reachable, non-blocking placements for grass or prop intents."""
        from collections import deque

        hdr = self.get_header(map_ref.header_id)
        mat = self.get_matrix(hdr.matrix_id)
        cells = mat.cells_for_header(hdr.header_id)
        area = self.areas.get(hdr.area_data_bank)
        fw, fh = footprint
        if fw < 1 or fh < 1:
            raise PdsmsError(ErrorCode.INVALID_OPERATION, "Footprint width/height must be >= 1")

        # Check whether area map_tileset supports egrass injection
        area_has_egrass_tex = False
        area_has_contours = False
        if area is not None:
            try:
                mtex = self.get_map_textures(area.map_tileset)
                area_has_egrass_tex = ("egrass" in mtex.texture_set) and ("egrass_pl" in mtex.palette_set)
                from pdsms_mcp.hgss.smart_grass import FAMILY
                area_has_contours = all(n in mtex.texture_set and n+"_pl" in mtex.palette_set for n in FAMILY)
            except PdsmsError:
                area_has_egrass_tex = False

        # Compute legitimately accessible walkable components (largest component + any component with
        # a warp, NPC, or perimeter exit — excludes decorative fenced-off pockets like Cherrygrove NE yard!)
        ev = self.get_events(hdr.events_bank)
        anchor_tiles: set[tuple[int, int]] = set()
        for w in ev.warp_events:
            anchor_tiles.add((w.x, w.z))
        for o in ev.object_events:
            anchor_tiles.add((o.x, o.z))

        min_wx = min(mx for mx, _, _ in cells) * 32 if cells else 0
        max_wx = (max(mx for mx, _, _ in cells) + 1) * 32 - 1 if cells else -1
        min_wz = min(mz for _, mz, _ in cells) * 32 if cells else 0
        max_wz = (max(mz for _, mz, _ in cells) + 1) * 32 - 1 if cells else -1

        walkable_map: set[tuple[int, int]] = set()
        for mx, mz, lid in cells:
            chunk = self.get_chunk(lid, overrides=overrides)
            if chunk.read_only:
                continue
            grid = chunk.parse_permissions()
            for lz in range(32):
                for lx in range(32):
                    dec = decode_permission_word(grid.get(lx, lz))
                    if not dec.solid and not dec.surfable:
                        walkable_map.add((mx * 32 + lx, mz * 32 + lz))

        all_components: list[set[tuple[int, int]]] = []
        visited_all: set[tuple[int, int]] = set()
        for pt in walkable_map:
            if pt in visited_all:
                continue
            comp: set[tuple[int, int]] = set()
            q = deque([pt])
            visited_all.add(pt)
            while q:
                cx, cz = q.popleft()
                comp.add((cx, cz))
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nb = (cx + dx, cz + dz)
                    if nb in walkable_map and nb not in visited_all:
                        visited_all.add(nb)
                        q.append(nb)
            all_components.append(comp)

        all_components.sort(key=len, reverse=True)
        main_component: set[tuple[int, int]] = set()
        for idx_c, comp in enumerate(all_components):
            touches_exit = any(
                x in (min_wx, max_wx) or z in (min_wz, max_wz) for x, z in comp
            )
            has_anchor = any(
                (ax + dx, az + dz) in comp
                for ax, az in anchor_tiles
                for dx, dz in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1))
            )
            if idx_c == 0 or touches_exit or has_anchor:
                main_component |= comp

        # Collect occupied tiles from events
        blocked_event_tiles: set[tuple[int, int]] = set()
        for w in ev.warp_events:
            blocked_event_tiles.add((w.x, w.z))
        for o in ev.object_events:
            blocked_event_tiles.update(o.movement_tiles())
        for bg in ev.bg_events:
            blocked_event_tiles.add((bg.x, bg.z))
        for ce in ev.coord_events:
            for dz in range(ce.h):
                for dx in range(ce.w):
                    blocked_event_tiles.add((ce.x + dx, ce.z + dz))

        candidates: list[dict[str, Any]] = []
        rejection_counts: dict[str, int] = {}

        def reject(reason: str) -> None:
            rejection_counts[reason] = rejection_counts.get(reason, 0) + 1

        for mx, mz, lid in cells:
            chunk = self.get_chunk(lid, overrides=overrides)
            if chunk.read_only:
                reject("read_only_chunk")
                continue
            if len(self.land_references.get(lid, [])) > 1:
                reject("shared_chunk")
                continue
            grass_mode = "n/a"
            if intent == "place_grass":
                if smart_drawing and not area_has_contours:
                    reject("missing_smart_grass_texture_palette")
                    continue
                bmd_doc = NsbmdDocument.from_bytes(chunk.nsbmd_raw)
                if bmd_doc.find_grass_shape() is not None:
                    grass_mode = "append_existing_egrass"
                elif area_has_egrass_tex and bmd_doc.n_nodes == 1:
                    grass_mode = "inject_new_egrass_material_shape"
                else:
                    reject("no_native_egrass_shape_or_texture")
                    continue
            grid = chunk.parse_permissions()
            bdhc = self.get_bdhc(lid, overrides=overrides)
            alt = mat.get_altitude(mx, mz)
            prop_tiles = {bld.local_tile_approx for bld in chunk.parse_buildings()}

            for lz0 in range(1, 32 - fh):
                for lx0 in range(1, 32 - fw):
                    wx0, wz0 = mx * 32 + lx0, mz * 32 + lz0
                    wx1, wz1 = wx0 + fw - 1, wz0 + fh - 1
                    if rect is not None:
                        rx0, rz0, rx1, rz1 = rect
                        if wx0 < rx0 or wz0 < rz0 or wx1 > rx1 or wz1 > rz1:
                            continue

                    ok = True
                    heights: set[float] = set()
                    reason: str | None = None
                    meadow_bonus = 0
                    for dz in range(fh):
                        for dx in range(fw):
                            lx, lz = lx0 + dx, lz0 + dz
                            wx, wz = wx0 + dx, wz0 + dz
                            if main_component and (wx, wz) not in main_component:
                                ok, reason = False, "unreachable_isolated_area"
                                break
                            if (wx, wz) in blocked_event_tiles:
                                ok, reason = False, "event_or_npc_range"
                                break
                            if (lx, lz) in prop_tiles:
                                ok, reason = False, "prop_occupied"
                                break
                            word = grid.get(lx, lz)
                            dec = decode_permission_word(word)
                            if dec.solid or dec.surfable or dec.behavior_byte not in (0x00,):
                                ok, reason = False, f"non_walkable_ground:{dec.behavior_name}"
                                break
                            if smart_drawing and intent == "place_grass" and word != 0x0400:
                                ok, reason = False, "smart_core_requires_lawn"
                                break
                            if word == 0x0400:
                                meadow_bonus += 2
                            sc = bdhc.query_candidates(lx, lz, matrix_altitude_tiles=alt)
                            if len(sc) != 1:
                                ok, reason = False, "ambiguous_or_missing_bdhc"
                                break
                            if sc[0].slope_deg > 0.1:
                                ok, reason = False, "sloped_surface"
                                break
                            heights.add(round(sc[0].height_model, 2))
                        if not ok:
                            break
                    if not ok:
                        reject(reason or "invalid")
                        continue
                    if len(heights) != 1:
                        reject("uneven_elevation")
                        continue

                    border_walkable = 0
                    border_meadow = 0
                    safe_halo = True
                    for dz in range(-1, fh + 1):
                        for dx in range(-1, fw + 1):
                            if 0 <= dx < fw and 0 <= dz < fh:
                                continue
                            bx, bz = lx0 + dx, lz0 + dz
                            if 0 <= bx < 32 and 0 <= bz < 32:
                                bdec = decode_permission_word(grid.get(bx, bz))
                                if not bdec.solid and not bdec.surfable:
                                    border_walkable += 1
                                border_meadow += int(grid.get(bx,bz)==0x0400)
                                if smart_drawing and intent=="place_grass":
                                    sc=bdhc.query_candidates(bx,bz,matrix_altitude_tiles=alt)
                                    if (grid.get(bx,bz) not in (0x0400,0x0000,0x0002)
                                        or (mx*32+bx,mz*32+bz) in blocked_event_tiles
                                        or (bx,bz) in prop_tiles
                                        or len(sc)!=1 or sc[0].slope_deg>0.1
                                        or abs(sc[0].height_model-next(iter(heights)))>0.01):
                                        safe_halo=False
                            elif smart_drawing and intent=="place_grass":
                                safe_halo=False
                    if not safe_halo:
                        reject("smart_contour_halo_blocked")
                        continue

                    score = border_walkable + meadow_bonus + (2*border_meadow if smart_drawing else 0)
                    candidates.append(
                        {
                            "score": score,
                            "region": {
                                "kind": "rect",
                                "x_min": wx0,
                                "z_min": wz0,
                                "x_max": wx1,
                                "z_max": wz1,
                            },
                            "local_bounds": {
                                "lx_min": lx0,
                                "lz_min": lz0,
                                "lx_max": lx0 + fw - 1,
                                "lz_max": lz0 + fh - 1,
                            },
                            "chunk": {"mx": mx, "mz": mz, "land_id": lid},
                            "height_model": next(iter(heights)),
                            "walkable_border_tiles": border_walkable,
                            "grass_backend_mode": grass_mode,
                            **({"smart_drawing": True, "lawn_border_tiles": border_meadow} if smart_drawing and intent=="place_grass" else {}),
                        }
                    )

        candidates.sort(key=lambda c: (-c["score"], c["region"]["z_min"], c["region"]["x_min"]))
        return {
            "map_ref": map_ref.model_dump(),
            "intent": intent,
            "footprint": [fw, fh],
            "candidates": candidates[:max_candidates],
            "total_valid_candidates": len(candidates),
            "rejection_summary": rejection_counts,
        }
