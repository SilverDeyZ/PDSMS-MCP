"""Crash-resumable transactional staging engine with atomic revision snapshots & concurrency safety."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from pydantic import TypeAdapter

from pdsms_mcp.assets.catalog import AssetCatalog
from pdsms_mcp.edit.operations import (
    EditOperation,
    MovePropOp,
    NativeTerrainOp,
    PaintBehaviorOp,
    PlaceGrassOp,
    PlacePropOp,
    RemoveGrassOp,
    RemovePropOp,
    ReplacePropOp,
    expand_region_cells,
)
from pdsms_mcp.edit.native_terrain import stage_native_terrain
from pdsms_mcp.hgss.buildings import BuildingRecord
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.nsbmd import (
    NsbmdDocument,
    append_grass_quads_to_nsbmd,
    remove_grass_quads_from_nsbmd,
)
from pdsms_mcp.hgss.smart_grass import edit_smart_grass
from pdsms_mcp.hgss.permissions import decode_permission_word, semantic_to_permission_word
from pdsms_mcp.integrations.dspre_handoff import build_encounter_handoff
from pdsms_mcp.integrations.java_worker import Java3dWorker
from pdsms_mcp.io.workspace import TransactionWorkspace, atomic_write_bytes, atomic_write_json
from pdsms_mcp.models import ErrorCode, MapRef, PdsmsError, ValidationReport
from pdsms_mcp.render.renderer import MapRenderer
from pdsms_mcp.validate.validator import TransactionValidator
from pdsms_mcp.world.index import WorldIndex, world_to_local

_OP_LIST_ADAPTER = TypeAdapter(list[EditOperation])


def _canonical_hash(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


class EditEngine:
    """Persistent, crash-resumable transactional editor over a read-only WorldIndex.

    - Writes ONLY inside `<workspace_root>/transactions/<tx_id>/`.
    - Publishes staged chunks into immutable `revisions/r<rev>/` directories BEFORE atomically
      replacing `state.json` (containing both the active revision pointer AND `idempotency_log`),
      so readers/validators/exporters NEVER observe an intermediate or half-written revision.
    - Serializes cross-transaction write-set conflict checks under a crash-safe `workspace_commit`
      lock so simultaneous multi-worker edits on the same `land_id` deterministically conflict.
    """

    def __init__(
        self,
        world: WorldIndex,
        *,
        java_worker: Java3dWorker | None = None,
        crash_hook: Callable[[str], None] | None = None,
    ) -> None:
        self.world = world
        self.ws = TransactionWorkspace(Path(world.workspace_root))
        self.catalog = AssetCatalog(world)
        self.java_worker = java_worker or Java3dWorker()
        self.validator = TransactionValidator(world, java_worker=self.java_worker)
        self.renderer = MapRenderer(world, java_worker=self.java_worker)
        self._crash_hook = crash_hook

    def _trigger_crash_hook(self, point: str) -> None:
        if self._crash_hook is not None:
            self._crash_hook(point)

    def _state_path(self, tx_id: str) -> Path:
        return self.ws.tx_dir(tx_id) / "state.json"

    def _load_state(self, tx_id: str) -> dict[str, Any]:
        sp = self._state_path(tx_id)
        if not sp.is_file():
            raise PdsmsError(ErrorCode.NOT_FOUND, f"Transaction {tx_id!r} not found")
        state = json.loads(sp.read_text(encoding="utf-8"))
        if state.get("base_rom_sha256") != self.world.rom.sha256:
            raise PdsmsError(
                ErrorCode.BASE_MISMATCH,
                f"Transaction {tx_id} targets ROM {state.get('base_rom_sha256')}, "
                f"but active ROM is {self.world.rom.sha256}",
            )
        if state.get("status") == "aborted":
            raise PdsmsError(ErrorCode.INVALID_OPERATION, f"Transaction {tx_id} was aborted")
        return state

    def _save_state(self, tx_id: str, state: dict[str, Any]) -> None:
        atomic_write_json(self._state_path(tx_id), state)

    def _load_staged_chunks(self, tx_id: str, state: dict[str, Any]) -> dict[int, bytes]:
        tx_dir = self.ws.tx_dir(tx_id)
        rev_rel = state.get("active_revision_dir", "chunks")
        chunks_dir = tx_dir / rev_rel
        out: dict[int, bytes] = {}
        for lid_str, meta in state.get("staged_members", {}).items():
            lid = int(lid_str)
            p = chunks_dir / f"land_{lid}.bin"
            if not p.is_file():
                raise PdsmsError(ErrorCode.NOT_FOUND, f"Missing staged chunk file for land_id={lid}")
            raw = p.read_bytes()
            if hashlib.sha256(raw).hexdigest() != meta["after_sha256"]:
                raise PdsmsError(ErrorCode.BASE_MISMATCH, f"Staged chunk {lid} corrupted on disk")
            out[lid] = raw
        return out

    def _check_cross_tx_conflicts(self, tx_id: str, write_land_ids: set[int]) -> None:
        """Detect concurrent active transactions modifying the same LandData member."""
        for p in self.ws.tx_root.iterdir():
            if not p.is_dir() or p.name == tx_id:
                continue
            sp = p / "state.json"
            if not sp.is_file():
                continue
            try:
                other = json.loads(sp.read_text(encoding="utf-8"))
            except Exception:
                continue
            if other.get("status") != "open":
                continue
            if other.get("base_rom_sha256") != self.world.rom.sha256:
                continue
            other_lids = {int(k) for k in other.get("staged_members", {})}
            overlap = write_land_ids & other_lids
            if overlap:
                raise PdsmsError(
                    ErrorCode.TX_CONFLICT,
                    f"Active transaction {other['tx_id']!r} already modifies LandData member(s) {sorted(overlap)}",
                    details={"conflicting_tx_id": other["tx_id"], "land_ids": sorted(overlap)},
                )

    def begin_edit(
        self,
        *,
        base_revision: str,
        title: str,
        declared_scope: list[int] | None = None,
    ) -> dict[str, Any]:
        if base_revision != self.world.rom.sha256:
            raise PdsmsError(
                ErrorCode.BASE_MISMATCH,
                f"base_revision {base_revision!r} does not match open ROM sha256 {self.world.rom.sha256!r}",
            )
        tx_id = f"tx_{uuid.uuid4().hex[:12]}"
        tx_dir = self.ws.tx_dir(tx_id)
        (tx_dir / "revisions" / "r0").mkdir(parents=True, exist_ok=True)
        state: dict[str, Any] = {
            "tx_id": tx_id,
            "project_id": self.world.project_ref.project_id,
            "base_rom_sha256": self.world.rom.sha256,
            "profile": self.world.profile.profile_id,
            "title": title,
            "declared_scope": declared_scope or [],
            "status": "open",
            "revision": 0,
            "active_revision_dir": "revisions/r0",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "operations": [],
            "idempotency_log": {},
            "staged_members": {},
            "edited_grass_shapes": {},
            "affected_maps": [],
            "handoffs": [],
            "last_validation": None,
        }
        self._save_state(tx_id, state)
        return {
            "tx_id": tx_id,
            "revision": 0,
            "base_rom_sha256": self.world.rom.sha256,
            "status": "open",
            "title": title,
        }

    def _replay_operations(
        self,
        ops: list[EditOperation],
    ) -> tuple[dict[int, bytes], dict[int, int | list[int]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Deterministically execute all operations from clean base ROM (atomic: fails all on any error)."""
        staged_chunks: dict[int, bytes] = {}
        edited_grass_shapes: dict[int, int | list[int]] = {}
        diagnostics: list[dict[str, Any]] = []
        affected_maps: dict[tuple[int, int], MapRef] = {}
        handoffs: list[dict[str, Any]] = []
        grass_modes: dict[int,bool] = {}

        def track_grass_mode(lid: int, smart: bool) -> None:
            if lid in grass_modes and grass_modes[lid] != smart:
                raise PdsmsError(ErrorCode.INVALID_OPERATION,
                    "Cannot mix core-only and Smart Drawing edits on one chunk in the same transaction")
            grass_modes[lid] = smart

        def get_working_chunk(lid: int) -> LandChunk:
            if lid in staged_chunks:
                return LandChunk.from_bytes(lid, staged_chunks[lid])
            return self.world.get_chunk(lid).clone()

        def check_shared(lid: int, scope: str) -> None:
            refs = self.world.land_references.get(lid, [])
            if len(refs) > 1 and scope != "all_references":
                raise PdsmsError(
                    ErrorCode.SHARED_RESOURCE,
                    f"LandData chunk {lid} is shared by {len(refs)} matrix cells; "
                    "pass scope='all_references' explicitly to edit all references.",
                    details={"land_id": lid, "reference_count": len(refs)},
                )

        def record_shapes(lid: int, indices: list[int]) -> None:
            old = edited_grass_shapes.get(lid, [])
            merged = sorted(set(([old] if isinstance(old, int) else old) + indices))
            if merged:
                edited_grass_shapes[lid] = merged[0] if len(merged) == 1 else merged

        def check_smart_support(chunk, mat, ev, mx: int, mz: int, border_tiles, ground_y: float) -> None:
            if len(self.world.land_references.get(chunk.land_id, [])) > 1:
                raise PdsmsError(ErrorCode.SHARED_RESOURCE, "Smart Drawing requires an unshared chunk")
            grid = chunk.parse_permissions()
            bdhc = chunk.parse_bdhc()
            props = {b.local_tile_approx for b in chunk.parse_buildings()}
            reserved = {(w.x,w.z) for w in ev.warp_events}
            reserved |= {pt for obj in ev.object_events for pt in obj.movement_tiles()}
            reserved |= {(bg.x,bg.z) for bg in ev.bg_events}
            reserved |= {(ce.x+dx,ce.z+dz) for ce in ev.coord_events for dx in range(ce.w) for dz in range(ce.h)}
            for lx,lz in border_tiles:
                wx,wz = mx*32+lx,mz*32+lz
                if (wx,wz) in reserved or (lx,lz) in props or grid.get(lx,lz) not in (0x0400,0x0000,0x0002):
                    raise PdsmsError(ErrorCode.FOOTPRINT_OCCUPIED,
                        f"Smart Drawing border overlaps blocked/occupied tile ({wx},{wz})")
                cands = bdhc.query_candidates(lx,lz,matrix_altitude_tiles=mat.get_altitude(mx,mz))
                if len(cands)!=1 or cands[0].slope_deg>0.1 or abs(cands[0].height_model-ground_y)>0.01:
                    raise PdsmsError(ErrorCode.SURFACE_AMBIGUOUS,
                        f"Smart Drawing border crosses an ambiguous or non-flat surface ({wx},{wz})")

        for idx, op in enumerate(ops):
            mref = op.map_ref
            hdr = self.world.get_header(mref.header_id)
            mat = self.world.get_matrix(hdr.matrix_id)
            if getattr(op,"smart_drawing",False) and mref.matrix_id is not None and mref.matrix_id!=hdr.matrix_id:
                raise PdsmsError(ErrorCode.INVALID_OPERATION, "Smart Drawing map/matrix reference mismatch")
            affected_maps[(hdr.header_id, hdr.matrix_id)] = MapRef(
                header_id=hdr.header_id, matrix_id=hdr.matrix_id, name=hdr.name
            )
            ev = self.world.get_events(hdr.events_bank)

            if isinstance(op, NativeTerrainOp):
                lid,raw,shapes,report=stage_native_terrain(self.world,op,staged_chunks)
                staged_chunks[lid]=raw
                record_shapes(lid,shapes)
                diagnostics.append({"op_index":idx,"op":op.op,"status":"staged","land_id":lid,"mesh_edit":report})

            elif isinstance(op, PlaceGrassOp):
                cells = expand_region_cells(op.region)
                # Verify encounter bank BEFORE any write (§8.1)
                enc = self.world.get_encounter_bank(hdr.wild_encounter_bank)
                if enc is None or enc.walk_rate <= 0:
                    handoff = build_encounter_handoff(
                        header_id=hdr.header_id,
                        map_name=hdr.name,
                        current_bank=hdr.wild_encounter_bank,
                        reason="Map has no active walking/grass wild encounter bank (walk_rate == 0 or bank 0xFF)",
                    )
                    if op.encounter_policy == "preserve_existing_nonzero_bank":
                        raise PdsmsError(
                            ErrorCode.ENCOUNTER_BANK_INVALID,
                            f"Map {hdr.name} (header {hdr.header_id}) has no active walking encounter bank "
                            f"(bank={hdr.wild_encounter_bank}). Use encounter_policy='require_handoff' to stage "
                            "geometry with an explicit hg-engine/DSPRE encounter handoff.",
                            details={"handoff": handoff},
                        )
                    handoffs.append(handoff)

                # Group cells by chunk (supports automatic atomic split across chunk boundaries!)
                by_chunk: dict[int, list[tuple[int, int, int, int, int, int]]] = {}
                warp_set = {(w.x, w.z) for w in ev.warp_events}
                npc_tiles = {pt for o in ev.object_events for pt in o.movement_tiles()}
                if op.smart_drawing:
                    npc_tiles |= {(bg.x,bg.z) for bg in ev.bg_events}
                    npc_tiles |= {(ce.x+dx,ce.z+dz) for ce in ev.coord_events for dx in range(ce.w) for dz in range(ce.h)}
                for wx, wz in cells:
                    mx, mz, lx, lz = world_to_local(wx, wz)
                    lid = mat.get_land_id(mx, mz)
                    if op.smart_drawing and (mx,mz,lid) not in mat.cells_for_header(hdr.header_id):
                        raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, "Smart Drawing tile outside requested map header")
                    if lid == 0xFFFF:
                        raise PdsmsError(
                            ErrorCode.OUT_OF_BOUNDS,
                            f"Tile ({wx},{wz}) lies outside populated map chunks",
                        )
                    if op.constraints.keep_warps and (wx, wz) in warp_set:
                        raise PdsmsError(
                            ErrorCode.FOOTPRINT_OCCUPIED,
                            f"Tile ({wx},{wz}) is occupied by a WarpEvent",
                        )
                    if op.constraints.keep_npcs and (wx, wz) in npc_tiles:
                        raise PdsmsError(
                            ErrorCode.FOOTPRINT_OCCUPIED,
                            f"Tile ({wx},{wz}) overlaps an NPC position or movement range",
                        )
                    by_chunk.setdefault(lid, []).append((wx, wz, mx, mz, lx, lz))

                chunk_reports: list[dict[str, Any]] = []
                for lid, c_cells in sorted(by_chunk.items()):
                    track_grass_mode(lid,op.smart_drawing)
                    check_shared(lid, op.constraints.scope)
                    chunk = get_working_chunk(lid)
                    if chunk.read_only:
                        raise PdsmsError(
                            ErrorCode.READ_ONLY_CHUNK,
                            f"Chunk {lid} is read-only: {chunk.read_only_reason}",
                        )
                    bdhc = chunk.parse_bdhc()
                    grid = chunk.parse_permissions()
                    prop_tiles = {b.local_tile_approx for b in chunk.parse_buildings()}

                    heights: set[float] = set()
                    local_list: list[tuple[int, int]] = []
                    for wx, wz, mx, mz, lx, lz in c_cells:
                        if (lx, lz) in prop_tiles:
                            raise PdsmsError(
                                ErrorCode.FOOTPRINT_OCCUPIED,
                                f"Tile ({wx},{wz}) is occupied by an existing BLD prop",
                            )
                        cands = bdhc.query_candidates(lx, lz, matrix_altitude_tiles=mat.get_altitude(mx, mz))
                        if len(cands) != 1:
                            raise PdsmsError(
                                ErrorCode.SURFACE_AMBIGUOUS,
                                f"Tile ({wx},{wz}) has {len(cands)} BDHC surfaces (must be unambiguous flat surface)",
                            )
                        if cands[0].slope_deg > 0.1:
                            raise PdsmsError(
                                ErrorCode.SURFACE_AMBIGUOUS,
                                f"Tile ({wx},{wz}) is sloped ({cands[0].slope_deg:.2f} deg); MVP place_grass requires flat ground",
                            )
                        heights.add(round(cands[0].height_model, 2))
                        local_list.append((lx, lz))

                    if len(heights) != 1:
                        raise PdsmsError(
                            ErrorCode.SURFACE_AMBIGUOUS,
                            f"Grass region in chunk {lid} spans multiple elevations: {sorted(heights)}",
                        )
                    ground_y = next(iter(heights))

                    # 1. Surgical native NSBMD edit FIRST:
                    #    - If chunk already has an `egrass` shape -> append quads directly.
                    #    - Otherwise verify AreaData map_tileset BTX0 contains `egrass` + `egrass_pl`
                    #      and inject donor `egrass` material + shape + Patricia ResDicts + SBC!
                    doc_before = NsbmdDocument.from_bytes(chunk.nsbmd_raw)
                    donor_source = "existing_chunk_shape"
                    if op.smart_drawing:
                        if any(grid.get(lx,lz) not in (0x0400,0x0002) for lx,lz in local_list):
                            raise PdsmsError(ErrorCode.FOOTPRINT_OCCUPIED, "Smart Drawing paints only walkable lawn or existing grass")
                        existing={(lx,lz) for lx,lz in local_list if grid.get(lx,lz)==0x0002}
                        new_bmd, mesh_info = edit_smart_grass(chunk.nsbmd_raw, local_cells=local_list, ground_height_model=ground_y, existing_cells=existing)
                        _,_,mx,mz,_,_ = c_cells[0]
                        check_smart_support(chunk,mat,ev,mx,mz,mesh_info["contour_tiles"],ground_y)
                        area = self.world.areas.get(hdr.area_data_bank)
                        if area is None:
                            raise PdsmsError(ErrorCode.TEXTURE_MISSING, "Map has no AreaData")
                        tex = self.world.get_map_textures(area.map_tileset)
                        edited = NsbmdDocument.from_bytes(new_bmd)
                        for material in edited.materials:
                            if material.name.startswith("egrass") and (material.texture_name not in tex.texture_set or material.palette_name not in tex.palette_set):
                                raise PdsmsError(ErrorCode.TEXTURE_MISSING, f"Smart Drawing requires compatible native texture and palette for {material.name}")
                        donor_source = "verified_native_hgss_contour_atlases"
                    elif doc_before.find_grass_shape() is not None:
                        new_bmd, mesh_info = append_grass_quads_to_nsbmd(
                            chunk.nsbmd_raw,
                            local_cells=local_list,
                            ground_height_model=ground_y,
                        )
                    else:
                        donor_mat_data, donor_source = self.world.find_donor_egrass_mat_data(
                            hdr.area_data_bank
                        )
                        new_bmd, mesh_info = append_grass_quads_to_nsbmd(
                            chunk.nsbmd_raw,
                            local_cells=local_list,
                            ground_height_model=ground_y,
                            allow_material_injection=True,
                            donor_mat_data=donor_mat_data,
                        )
                    chunk.set_nsbmd(new_bmd)
                    record_shapes(lid, mesh_info.get("shape_indices", [int(mesh_info["shape_index"])]))

                    # 2. Couple permission write (verified native 0x0002 tall grass)
                    tile_changes = []
                    for wx, wz, _mx, _mz, lx, lz in c_cells:
                        old_w = grid.get(lx, lz)
                        grid.set(lx, lz, 0x0002)
                        tile_changes.append(
                            {
                                "world_x": wx,
                                "world_z": wz,
                                "before": f"0x{old_w:04X}",
                                "after": "0x0002",
                            }
                        )
                    chunk.set_permissions(grid)
                    # BDHC explicitly untouched!
                    staged_chunks[lid] = chunk.to_bytes()
                    chunk_reports.append(
                        {
                            "land_id": lid,
                            "ground_height_model": ground_y,
                            "donor_source": donor_source,
                            "mesh_edit": mesh_info,
                            "tiles_changed": len(tile_changes),
                        }
                    )

                diagnostics.append(
                    {
                        "op_index": idx,
                        "op": op.op,
                        "status": "staged",
                        "chunks": chunk_reports,
                        "encounter_bank": hdr.wild_encounter_bank,
                        "encounter_walk_rate": enc.walk_rate if enc else 0,
                        "playable_without_handoff": bool(enc and enc.walk_rate > 0),
                    }
                )

            elif isinstance(op, RemoveGrassOp):
                cells = expand_region_cells(op.region)
                by_chunk_rm: dict[int, list[tuple[int, int, int, int]]] = {}
                for wx, wz in cells:
                    mx, mz, lx, lz = world_to_local(wx, wz)
                    lid = mat.get_land_id(mx, mz)
                    if op.smart_drawing and (mx,mz,lid) not in mat.cells_for_header(hdr.header_id):
                        raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, "Smart Drawing tile outside requested map header")
                    if lid == 0xFFFF:
                        raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Tile ({wx},{wz}) out of bounds")
                    by_chunk_rm.setdefault(lid, []).append((wx, wz, lx, lz))

                rm_reports = []
                for lid, c_cells in sorted(by_chunk_rm.items()):
                    track_grass_mode(lid,op.smart_drawing)
                    check_shared(lid, op.scope)
                    chunk = get_working_chunk(lid)
                    local_list = [(lx, lz) for _, _, lx, lz in c_cells]
                    grid = chunk.parse_permissions()
                    if op.smart_drawing:
                        if any(grid.get(lx,lz) not in (0x0002,0x0400) for lx,lz in local_list) or op.restore_permission_word!=0x0400:
                            raise PdsmsError(ErrorCode.INVALID_OPERATION, "Smart Drawing removes grass or safely ignores lawn and restores walkable lawn (0x0400)")
                        mx,mz,_,_=world_to_local(c_cells[0][0],c_cells[0][1])
                        bdhc=chunk.parse_bdhc()
                        cands=[bdhc.query_candidates(lx,lz,matrix_altitude_tiles=mat.get_altitude(mx,mz)) for lx,lz in local_list]
                        if any(len(c)!=1 or c[0].slope_deg>0.1 for c in cands):
                            raise PdsmsError(ErrorCode.SURFACE_AMBIGUOUS,"Smart Drawing removal requires unambiguous flat surfaces")
                        heights={round(c[0].height_model,2) for c in cands}
                        if len(heights)!=1:
                            raise PdsmsError(ErrorCode.SURFACE_AMBIGUOUS,"Smart Drawing removal spans different elevations")
                        ground_y=next(iter(heights))
                        existing={(lx,lz) for lx,lz in local_list if grid.get(lx,lz)==0x0002}
                        new_bmd,rm_info=edit_smart_grass(chunk.nsbmd_raw,local_cells=local_list,ground_height_model=ground_y,remove=True,existing_cells=existing)
                        check_smart_support(chunk,mat,ev,mx,mz,rm_info["contour_tiles"],ground_y)
                        record_shapes(lid,rm_info["shape_indices"])
                    else:
                        new_bmd, rm_info = remove_grass_quads_from_nsbmd(
                            chunk.nsbmd_raw, local_cells=local_list
                        )
                        gshp = NsbmdDocument.from_bytes(new_bmd).find_grass_shape()
                        if gshp:
                            record_shapes(lid,[gshp.index])
                    chunk.set_nsbmd(new_bmd)
                    for _, _, lx, lz in c_cells:
                        grid.set(lx, lz, op.restore_permission_word)
                    chunk.set_permissions(grid)
                    staged_chunks[lid] = chunk.to_bytes()
                    rm_reports.append({"land_id": lid, **rm_info})
                diagnostics.append({"op_index": idx, "op": op.op, "status": "staged", "chunks": rm_reports})

            elif isinstance(op, PaintBehaviorOp):
                if op.semantic_behavior == "tall_grass" and not op.allow_visual_mismatch:
                    raise PdsmsError(
                        ErrorCode.GEOMETRY_PERM_MISMATCH,
                        "Refusing to paint tall_grass permission without 3D mesh geometry; "
                        "use place_grass instead (or set allow_visual_mismatch=true explicitly).",
                    )
                new_word = semantic_to_permission_word(op.semantic_behavior)
                cells = expand_region_cells(op.region)
                by_chunk_pb: dict[int, list[tuple[int, int, int, int]]] = {}
                for wx, wz in cells:
                    mx, mz, lx, lz = world_to_local(wx, wz)
                    lid = mat.get_land_id(mx, mz)
                    if lid == 0xFFFF:
                        raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Tile ({wx},{wz}) out of bounds")
                    by_chunk_pb.setdefault(lid, []).append((wx, wz, lx, lz))
                for lid, c_cells in sorted(by_chunk_pb.items()):
                    check_shared(lid, op.scope)
                    chunk = get_working_chunk(lid)
                    grid = chunk.parse_permissions()
                    for wx, wz, lx, lz in c_cells:
                        old_w = grid.get(lx, lz)
                        if op.expected_old_word is not None and old_w != op.expected_old_word:
                            raise PdsmsError(
                                ErrorCode.BASE_MISMATCH,
                                f"Tile ({wx},{wz}) expected 0x{op.expected_old_word:04X}, found 0x{old_w:04X}",
                            )
                        grid.set(lx, lz, new_word)
                    chunk.set_permissions(grid)
                    staged_chunks[lid] = chunk.to_bytes()
                diagnostics.append(
                    {"op_index": idx, "op": op.op, "status": "staged", "cells": len(cells), "word": f"0x{new_word:04X}"}
                )

            elif isinstance(op, PlacePropOp):
                aref = self.catalog.verify_building_compatibility(mref, op.model_id)
                if not aref.compatible:
                    code = (
                        ErrorCode.TEXTURE_MISSING
                        if any("TEXTURE_MISSING" in r or "PALETTE_MISSING" in r for r in aref.incompatibility_reasons)
                        else ErrorCode.ASSET_INCOMPATIBLE
                    )
                    raise PdsmsError(
                        code,
                        f"Building model {op.model_id} is incompatible with {hdr.name}: {aref.incompatibility_reasons}",
                        details={"asset": aref.model_dump()},
                    )
                mx, mz, lx, lz = world_to_local(op.world_x, op.world_z)
                lid = mat.get_land_id(mx, mz)
                if lid == 0xFFFF:
                    raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Tile ({op.world_x},{op.world_z}) out of bounds")
                check_shared(lid, op.scope)
                if any(w.x == op.world_x and w.z == op.world_z for w in ev.warp_events):
                    raise PdsmsError(
                        ErrorCode.FOOTPRINT_OCCUPIED,
                        f"Cannot place prop on WarpEvent tile ({op.world_x},{op.world_z})",
                    )
                chunk = get_working_chunk(lid)
                bdhc = chunk.parse_bdhc()
                cands = bdhc.query_candidates(lx, lz, matrix_altitude_tiles=mat.get_altitude(mx, mz))
                sel, sel_note = bdhc.select_surface(cands, surface_id=op.surface_id)
                if sel is None:
                    raise PdsmsError(
                        ErrorCode.SURFACE_AMBIGUOUS,
                        f"No valid BDHC surface at ({op.world_x},{op.world_z}): {sel_note}",
                    )
                if len(cands) > 1 and op.surface_id is None:
                    raise PdsmsError(
                        ErrorCode.SURFACE_AMBIGUOUS,
                        f"Ambiguous multi-surface tile ({op.world_x},{op.world_z}) with {len(cands)} surfaces; specify surface_id",
                    )

                rec, q_err = BuildingRecord.from_tile_anchor(
                    model_id=op.model_id,
                    lx=lx,
                    lz=lz,
                    height_model=sel.height_model,
                    rotate_deg=op.rotate_deg,
                    scale=op.scale,
                )
                blds = chunk.parse_buildings()
                blds.append(rec)
                chunk.set_buildings(blds)
                if op.footprint_policy == "solid_obstacle":
                    grid = chunk.parse_permissions()
                    grid.set(lx, lz, 0x8000)
                    chunk.set_permissions(grid)
                staged_chunks[lid] = chunk.to_bytes()
                new_stable_id = f"prop_{lid}_{len(blds)-1}_{rec.sha256()[:10]}"
                diagnostics.append(
                    {
                        "op_index": idx,
                        "op": op.op,
                        "status": "staged",
                        "land_id": lid,
                        "prop_stable_id": new_stable_id,
                        "model_id": op.model_id,
                        "position_model": list(rec.position_model),
                        "quantization_error_model": list(q_err),
                        "selected_surface_id": sel.plate_id,
                    }
                )

            elif isinstance(op, (MovePropOp, RemovePropOp, ReplacePropOp)):
                found: tuple[int, int, int, int, BuildingRecord] | None = None
                for mx, mz, lid in mat.cells_for_header(hdr.header_id):
                    chunk = get_working_chunk(lid)
                    for r_idx, bld in enumerate(chunk.parse_buildings()):
                        sid = f"prop_{lid}_{r_idx}_{bld.sha256()[:10]}"
                        if sid == op.prop_stable_id:
                            found = (mx, mz, lid, r_idx, bld)
                            break
                    if found:
                        break
                if found is None:
                    raise PdsmsError(
                        ErrorCode.NOT_FOUND,
                        f"Prop {op.prop_stable_id!r} not found in map {hdr.header_id}",
                    )
                mx, mz, lid, r_idx, old_rec = found
                check_shared(lid, op.scope)
                chunk = get_working_chunk(lid)
                blds = chunk.parse_buildings()
                old_lx, old_lz = old_rec.local_tile_approx

                if isinstance(op, RemovePropOp):
                    blds.pop(r_idx)
                    chunk.set_buildings(blds)
                    if op.restore_footprint_word is not None:
                        grid = chunk.parse_permissions()
                        grid.set(old_lx, old_lz, op.restore_footprint_word)
                        chunk.set_permissions(grid)
                    staged_chunks[lid] = chunk.to_bytes()
                    diagnostics.append({"op_index": idx, "op": op.op, "status": "staged", "removed_prop": op.prop_stable_id})

                elif isinstance(op, ReplacePropOp):
                    aref = self.catalog.verify_building_compatibility(mref, op.new_model_id)
                    if not aref.compatible:
                        code = (
                            ErrorCode.TEXTURE_MISSING
                            if any("TEXTURE_MISSING" in r or "PALETTE_MISSING" in r for r in aref.incompatibility_reasons)
                            else ErrorCode.ASSET_INCOMPATIBLE
                        )
                        raise PdsmsError(
                            code,
                            f"Replacement model {op.new_model_id} incompatible: {aref.incompatibility_reasons}",
                        )
                    old_rec.model_id = op.new_model_id
                    blds[r_idx] = old_rec
                    chunk.set_buildings(blds)
                    staged_chunks[lid] = chunk.to_bytes()
                    diagnostics.append({"op_index": idx, "op": op.op, "status": "staged", "new_model_id": op.new_model_id})

                elif isinstance(op, MovePropOp):
                    dmx, dmz, dlx, dlz = world_to_local(op.dest_world_x, op.dest_world_z)
                    dest_lid = mat.get_land_id(dmx, dmz)
                    if dest_lid == 0xFFFF:
                        raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, "Destination tile out of bounds")
                    check_shared(dest_lid, op.scope)
                    dest_chunk = chunk if dest_lid == lid else get_working_chunk(dest_lid)
                    bdhc = dest_chunk.parse_bdhc()
                    cands = bdhc.query_candidates(dlx, dlz, matrix_altitude_tiles=mat.get_altitude(dmx, dmz))
                    sel, _ = bdhc.select_surface(cands, surface_id=op.surface_id)
                    if sel is None:
                        raise PdsmsError(ErrorCode.SURFACE_AMBIGUOUS, "No BDHC surface at move destination")
                    moved_rec, q_err = BuildingRecord.from_tile_anchor(
                        model_id=old_rec.model_id,
                        lx=dlx,
                        lz=dlz,
                        height_model=sel.height_model,
                    )
                    moved_rec.rot_x_raw = old_rec.rot_x_raw
                    moved_rec.rot_y_raw = old_rec.rot_y_raw
                    moved_rec.rot_z_raw = old_rec.rot_z_raw
                    moved_rec.scale_x_fx12 = old_rec.scale_x_fx12
                    moved_rec.scale_y_fx12 = old_rec.scale_y_fx12
                    moved_rec.scale_z_fx12 = old_rec.scale_z_fx12
                    moved_rec.unknown_tail = old_rec.unknown_tail

                    if dest_lid == lid:
                        blds[r_idx] = moved_rec
                        chunk.set_buildings(blds)
                        grid = chunk.parse_permissions()
                        if op.restore_old_footprint_word is not None:
                            grid.set(old_lx, old_lz, op.restore_old_footprint_word)
                        if op.footprint_policy == "solid_obstacle":
                            grid.set(dlx, dlz, 0x8000)
                        chunk.set_permissions(grid)
                        staged_chunks[lid] = chunk.to_bytes()
                    else:
                        blds.pop(r_idx)
                        chunk.set_buildings(blds)
                        if op.restore_old_footprint_word is not None:
                            g_old = chunk.parse_permissions()
                            g_old.set(old_lx, old_lz, op.restore_old_footprint_word)
                            chunk.set_permissions(g_old)
                        staged_chunks[lid] = chunk.to_bytes()

                        d_blds = dest_chunk.parse_buildings()
                        d_blds.append(moved_rec)
                        dest_chunk.set_buildings(d_blds)
                        if op.footprint_policy == "solid_obstacle":
                            g_new = dest_chunk.parse_permissions()
                            g_new.set(dlx, dlz, 0x8000)
                            dest_chunk.set_permissions(g_new)
                        staged_chunks[dest_lid] = dest_chunk.to_bytes()
                    diagnostics.append(
                        {
                            "op_index": idx,
                            "op": op.op,
                            "status": "staged",
                            "from_land_id": lid,
                            "to_land_id": dest_lid,
                            "quantization_error_model": list(q_err),
                        }
                    )

        # Don't retain a stale encounter handoff after every newly drawn
        # tile has been erased, and deduplicate repeated brush strokes.
        active_handoffs=[]
        seen_encounter_headers=set()
        for h in handoffs:
            if h.get("handoff_type")!="encounter_table_update":
                active_handoffs.append(h)
                continue
            hid=h["target_header_id"]
            if hid in seen_encounter_headers:continue
            header=self.world.get_header(hid)
            matrix=self.world.get_matrix(header.matrix_id)
            has_new_grass=False
            for _,_,lid in matrix.cells_for_header(hid):
                if lid not in staged_chunks:continue
                old_grid=self.world.get_chunk(lid).parse_permissions()
                new_grid=LandChunk.from_bytes(lid,staged_chunks[lid]).parse_permissions()
                if any(new_grid.get(x,z)==0x0002 and old_grid.get(x,z)!=0x0002 for x in range(32) for z in range(32)):
                    has_new_grass=True
                    break
            if has_new_grass:
                active_handoffs.append(h)
                seen_encounter_headers.add(hid)

        return (
            staged_chunks,
            edited_grass_shapes,
            diagnostics,
            [m.model_dump() for m in affected_maps.values()],
            active_handoffs,
        )

    def _publish_revision_atomic(
        self,
        tx_id: str,
        state: dict[str, Any],
        new_revision: int,
        staged_chunks: dict[int, bytes],
        edited_grass_shapes: dict[int, int | list[int]],
        affected_maps: list[dict[str, Any]],
        handoffs: list[dict[str, Any]],
        *,
        idempotency_entry: tuple[str, str, dict[str, Any]] | None = None,
    ) -> None:
        """Write an immutable revision snapshot directory FIRST, then commit state.json atomically.

        Readers observing `state.json` ALWAYS see a complete, hash-consistent revision directory
        (never an intermediate or partially cleaned `chunks/` directory).
        """
        tx_dir = self.ws.tx_dir(tx_id)
        rev_rel = f"revisions/r{new_revision}_{uuid.uuid4().hex[:6]}"
        rev_dir = tx_dir / rev_rel
        rev_dir.mkdir(parents=True, exist_ok=True)

        staged_meta: dict[str, Any] = {}
        for lid, raw in sorted(staged_chunks.items()):
            before = self.world.get_chunk(lid)
            after = LandChunk.from_bytes(lid, raw)
            atomic_write_bytes(rev_dir / f"land_{lid}.bin", raw)
            staged_meta[str(lid)] = {
                "archive": self.world.profile.land_data_narc,
                "member_id": lid,
                "before_sha256": before.sha256(),
                "after_sha256": after.sha256(),
                "before_sections": before.section_hashes(),
                "after_sections": after.section_hashes(),
            }

        self._trigger_crash_hook("before_state_commit")

        prev_rev_rel = state.get("active_revision_dir")
        state["revision"] = new_revision
        state["active_revision_dir"] = rev_rel
        state["staged_members"] = staged_meta
        state["edited_grass_shapes"] = {str(k): v for k, v in edited_grass_shapes.items()}
        state["affected_maps"] = affected_maps
        state["handoffs"] = handoffs
        state["last_validation"] = None
        if idempotency_entry is not None:
            ikey, phash, result_obj = idempotency_entry
            state["idempotency_log"][ikey] = {
                "payload_hash": phash,
                "result": result_obj,
            }

        # Single atomic state.json commit publishes revision + chunks pointer + idempotency_log together!
        self._save_state(tx_id, state)

        self._trigger_crash_hook("after_state_commit")

        # Best-effort garbage collection of superseded revision snapshots AFTER commit
        if prev_rev_rel and prev_rev_rel != rev_rel and prev_rev_rel.startswith("revisions/"):
            old_dir = tx_dir / prev_rev_rel
            if old_dir.is_dir():
                shutil.rmtree(old_dir, ignore_errors=True)

    def stage_ops(
        self,
        *,
        tx_id: str,
        expected_tx_revision: int,
        idempotency_key: str,
        operations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        with self.ws.acquire_lock(f"tx_{tx_id}"):
            state = self._load_state(tx_id)
            payload_hash = _canonical_hash(operations)

            # Idempotency check BEFORE revision check so crash-retries return identical result
            idem_entry = state.get("idempotency_log", {}).get(idempotency_key)
            if idem_entry is not None:
                if idem_entry["payload_hash"] != payload_hash:
                    raise PdsmsError(
                        ErrorCode.IDEMPOTENCY_CONFLICT,
                        f"idempotency_key {idempotency_key!r} already used with a different payload",
                    )
                return idem_entry["result"]

            if state["revision"] != expected_tx_revision:
                raise PdsmsError(
                    ErrorCode.TX_CONFLICT,
                    f"Revision mismatch for {tx_id}: expected {expected_tx_revision}, current {state['revision']}",
                )

            parsed_new = _OP_LIST_ADAPTER.validate_python(operations)
            existing_ops = _OP_LIST_ADAPTER.validate_python([o["payload"] for o in state["operations"]])
            combined_ops = existing_ops + parsed_new

            staged_chunks, grass_shapes, diags, affected_maps, handoffs = self._replay_operations(
                combined_ops
            )

            # Serialize cross-transaction land_id conflict check + atomic commit under workspace_commit lock
            with self.ws.acquire_lock("workspace_commit", wait_timeout_sec=5.0):
                self._check_cross_tx_conflicts(tx_id, set(staged_chunks.keys()))

                new_rev = state["revision"] + 1
                new_op_entries = [
                    {
                        "operation_id": f"op_{uuid.uuid4().hex[:10]}",
                        "revision_added": new_rev,
                        "payload": op_obj.model_dump(),
                    }
                    for op_obj in parsed_new
                ]
                state["operations"].extend(new_op_entries)

                result = {
                    "tx_id": tx_id,
                    "revision": new_rev,
                    "staged_operation_count": len(parsed_new),
                    "total_operations": len(state["operations"]),
                    "operation_ids": [o["operation_id"] for o in new_op_entries],
                    "diagnostics": diags[-len(parsed_new) :],
                    "modified_chunks": sorted(staged_chunks.keys()),
                    "handoffs": handoffs,
                    "validation_required": True,
                }
                self._publish_revision_atomic(
                    tx_id,
                    state,
                    new_rev,
                    staged_chunks,
                    grass_shapes,
                    affected_maps,
                    handoffs,
                    idempotency_entry=(idempotency_key, payload_hash, result),
                )
                return result

    def undo(
        self,
        *,
        tx_id: str,
        expected_tx_revision: int,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        with self.ws.acquire_lock(f"tx_{tx_id}"):
            state = self._load_state(tx_id)
            if state["revision"] != expected_tx_revision:
                raise PdsmsError(
                    ErrorCode.TX_CONFLICT,
                    f"Revision mismatch for {tx_id}: expected {expected_tx_revision}, current {state['revision']}",
                )
            if not state["operations"]:
                raise PdsmsError(ErrorCode.INVALID_OPERATION, "No operations to undo")
            if operation_id is None:
                removed = state["operations"].pop()
            else:
                idx = next(
                    (i for i, o in enumerate(state["operations"]) if o["operation_id"] == operation_id),
                    None,
                )
                if idx is None:
                    raise PdsmsError(ErrorCode.NOT_FOUND, f"operation_id {operation_id!r} not found")
                removed = state["operations"].pop(idx)

            remaining = _OP_LIST_ADAPTER.validate_python([o["payload"] for o in state["operations"]])
            staged_chunks, grass_shapes, _diags, affected_maps, handoffs = self._replay_operations(
                remaining
            )
            new_rev = state["revision"] + 1
            with self.ws.acquire_lock("workspace_commit", wait_timeout_sec=5.0):
                self._publish_revision_atomic(
                    tx_id,
                    state,
                    new_rev,
                    staged_chunks,
                    grass_shapes,
                    affected_maps,
                    handoffs,
                )
            return {
                "tx_id": tx_id,
                "revision": new_rev,
                "undone_operation_id": removed["operation_id"],
                "remaining_operations": len(state["operations"]),
                "modified_chunks": sorted(staged_chunks.keys()),
                "validation_required": True,
            }

    def abort_edit(self, *, tx_id: str, expected_tx_revision: int) -> dict[str, Any]:
        with self.ws.acquire_lock(f"tx_{tx_id}"):
            with self.ws.acquire_lock("workspace_commit", wait_timeout_sec=5.0):
                state = self._load_state(tx_id)
                if state["revision"] != expected_tx_revision:
                    raise PdsmsError(
                        ErrorCode.TX_CONFLICT,
                        f"Revision mismatch for {tx_id}: expected {expected_tx_revision}, current {state['revision']}",
                    )
                state["status"] = "aborted"
                self._save_state(tx_id, state)
                for sub in ("chunks", "revisions"):
                    d = self.ws.tx_dir(tx_id) / sub
                    if d.exists():
                        shutil.rmtree(d, ignore_errors=True)
                return {"tx_id": tx_id, "status": "aborted", "original_rom_intact": True}

    def get_staged_overrides(self, tx_id: str) -> dict[int, bytes]:
        state = self._load_state(tx_id)
        return self._load_staged_chunks(tx_id, state)

    def preview_diff(
        self,
        *,
        tx_id: str,
        expected_tx_revision: int,
        layers: list[str] | None = None,
        include_3d: bool = True,
    ) -> dict[str, Any]:
        state = self._load_state(tx_id)
        if state["revision"] != expected_tx_revision:
            raise PdsmsError(
                ErrorCode.TX_CONFLICT,
                f"Revision mismatch: expected {expected_tx_revision}, current {state['revision']}",
            )
        staged = self._load_staged_chunks(tx_id, state)
        tx_dir = self.ws.tx_dir(tx_id)
        preview_dir = tx_dir / f"preview_r{state['revision']}"
        preview_dir.mkdir(parents=True, exist_ok=True)

        tile_diffs: list[dict[str, Any]] = []
        prop_diffs: list[dict[str, Any]] = []
        mesh_diffs: list[dict[str, Any]] = []
        diff_coords: set[tuple[int, int]] = set()
        maps = [MapRef(**m) for m in state.get("affected_maps", [])]

        for mref in maps:
            mat = self.world.get_matrix(mref.matrix_id)
            for mx, mz, lid in mat.cells_for_header(mref.header_id):
                if lid not in staged:
                    continue
                b_chunk = self.world.get_chunk(lid)
                a_chunk = LandChunk.from_bytes(lid, staged[lid])
                b_grid = b_chunk.parse_permissions()
                a_grid = a_chunk.parse_permissions()
                for lz in range(32):
                    for lx in range(32):
                        bw, aw = b_grid.get(lx, lz), a_grid.get(lx, lz)
                        if bw != aw:
                            wx, wz = mx * 32 + lx, mz * 32 + lz
                            diff_coords.add((wx, wz))
                            tile_diffs.append(
                                {
                                    "world_x": wx,
                                    "world_z": wz,
                                    "land_id": lid,
                                    "before_hex": f"0x{bw:04X}",
                                    "after_hex": f"0x{aw:04X}",
                                    "before_behavior": decode_permission_word(bw).behavior_name,
                                    "after_behavior": decode_permission_word(aw).behavior_name,
                                }
                            )
                if b_chunk.nsbmd_raw!=a_chunk.nsbmd_raw:
                    b_doc=NsbmdDocument.from_bytes(b_chunk.nsbmd_raw)
                    a_doc=NsbmdDocument.from_bytes(a_chunk.nsbmd_raw)
                    shape_changes=[]
                    for i in range(max(b_doc.n_shapes,a_doc.n_shapes)):
                        bs=b_doc.shapes[i] if i<b_doc.n_shapes else None
                        ass=a_doc.shapes[i] if i<a_doc.n_shapes else None
                        before=b_chunk.nsbmd_raw[bs.dl_offset_abs:bs.dl_offset_abs+bs.dl_size] if bs else None
                        after=a_chunk.nsbmd_raw[ass.dl_offset_abs:ass.dl_offset_abs+ass.dl_size] if ass else None
                        if before!=after:
                            shape_changes.append({"shape_index":i,"material":ass.material_name if ass else bs.material_name,
                                "before_sha256":hashlib.sha256(before).hexdigest() if before is not None else None,
                                "after_sha256":hashlib.sha256(after).hexdigest() if after is not None else None})
                    mesh_diffs.append({"land_id":lid,"before_vertices":b_doc.num_vertices,
                                      "after_vertices":a_doc.num_vertices,"changed_shapes":shape_changes})
                b_blds = b_chunk.parse_buildings()
                a_blds = a_chunk.parse_buildings()
                if [r.sha256() for r in b_blds] != [r.sha256() for r in a_blds]:
                    prop_diffs.append(
                        {
                            "land_id": lid,
                            "before_count": len(b_blds),
                            "after_count": len(a_blds),
                        }
                    )

        renders: dict[str, Any] = {}
        if maps:
            primary_map = maps[0]
            viewport = None
            if diff_coords:
                xs = [c[0] for c in diff_coords]
                zs = [c[1] for c in diff_coords]
                viewport = (max(0, min(xs) - 6), max(0, min(zs) - 6), max(xs) + 6, max(zs) + 6)
            renders["before_2d"] = self.renderer.render_2d_annotated(
                primary_map,
                preview_dir / "before_2d.png",
                viewport=viewport,
                layers=layers,
                diff_tiles=diff_coords,
                title_suffix="BEFORE",
            )
            renders["after_2d"] = self.renderer.render_2d_annotated(
                primary_map,
                preview_dir / "after_2d.png",
                viewport=viewport,
                layers=layers,
                overrides=staged,
                diff_tiles=diff_coords,
                title_suffix="AFTER",
            )
            if include_3d and staged and self.java_worker.available:
                first_lid = sorted(staged)[0]
                renders["before_3d"] = self.renderer.render_3d_chunk(
                    primary_map, first_lid, preview_dir / f"before_3d_chunk_{first_lid}.png"
                )
                renders["after_3d"] = self.renderer.render_3d_chunk(
                    primary_map,
                    first_lid,
                    preview_dir / f"after_3d_chunk_{first_lid}.png",
                    out_gltf=preview_dir / f"after_3d_chunk_{first_lid}.gltf",
                    overrides=staged,
                )

        return {
            "tx_id": tx_id,
            "revision": state["revision"],
            "tile_diff_count": len(tile_diffs),
            "tile_diffs": tile_diffs[:256],
            "prop_diffs": prop_diffs,
            "mesh_diffs": mesh_diffs,
            "modified_chunks": sorted(staged.keys()),
            "renders": renders,
        }

    def validate_tx(
        self,
        *,
        tx_id: str,
        expected_tx_revision: int,
        badge_profiles: list[list[str]] | None = None,
    ) -> ValidationReport:
        with self.ws.acquire_lock(f"tx_{tx_id}"):
            state = self._load_state(tx_id)
            if state["revision"] != expected_tx_revision:
                raise PdsmsError(
                    ErrorCode.TX_CONFLICT,
                    f"Revision mismatch: expected {expected_tx_revision}, current {state['revision']}",
                )
            staged = self._load_staged_chunks(tx_id, state)
            maps = [MapRef(**m) for m in state.get("affected_maps", [])]
            grass_shapes = {int(k): [int(i) for i in v] if isinstance(v,list) else int(v) for k, v in state.get("edited_grass_shapes", {}).items()}
            report = self.validator.validate(
                tx_id=tx_id,
                revision=state["revision"],
                staged_chunks=staged,
                affected_maps=maps,
                edited_grass_shapes=grass_shapes,
                handoffs=state.get("handoffs", []),
                badge_profiles=badge_profiles,
            )
            state["last_validation"] = report.model_dump()
            self._save_state(tx_id, state)
            return report

    def get_state_for_export(self, tx_id: str, validation_digest: str) -> tuple[dict[str, Any], dict[int, bytes]]:
        state = self._load_state(tx_id)
        lv = state.get("last_validation")
        if not lv or lv.get("status") != "valid" or lv.get("revision") != state["revision"]:
            raise PdsmsError(
                ErrorCode.VALIDATION_STALE,
                "Transaction has no fresh passing validation for its current revision; run pdsms_validate first.",
            )
        if lv.get("validation_digest") != validation_digest:
            raise PdsmsError(
                ErrorCode.VALIDATION_STALE,
                f"validation_digest mismatch: expected {lv.get('validation_digest')}, got {validation_digest}",
            )
        return state, self._load_staged_chunks(tx_id, state)
