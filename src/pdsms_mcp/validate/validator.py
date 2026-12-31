"""Deterministic transaction validator computing reproducible validation_digest."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from pdsms_mcp.assets.catalog import AssetCatalog
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.nsbmd import NsbmdDocument
from pdsms_mcp.integrations.java_worker import Java3dWorker
from pdsms_mcp.models import (
    ErrorCode,
    MapRef,
    MemberDiff,
    ValidationIssue,
    ValidationReport,
)
from pdsms_mcp.world.index import WorldIndex
from pdsms_mcp.world.reachability import analyze_map_reachability


class TransactionValidator:
    """Validates a staged transaction across binary, geometry, resource, BDHC, budget, and topology checks."""

    def __init__(
        self,
        world: WorldIndex,
        *,
        java_worker: Java3dWorker | None = None,
    ) -> None:
        self.world = world
        self.catalog = AssetCatalog(world)
        self.java_worker = java_worker or Java3dWorker()

    def validate(
        self,
        *,
        tx_id: str,
        revision: int,
        staged_chunks: dict[int, bytes],
        affected_maps: list[MapRef],
        edited_grass_shapes: dict[int, int] | None = None,
        badge_profiles: list[list[str]] | None = None,
        extra_blockers: list[ValidationIssue] | None = None,
        extra_warnings: list[ValidationIssue] | None = None,
    ) -> ValidationReport:
        blockers: list[ValidationIssue] = list(extra_blockers or [])
        warnings: list[ValidationIssue] = list(extra_warnings or [])
        member_diffs: list[MemberDiff] = []
        checks: dict[str, Any] = {
            "binary_parse_after_write": True,
            "bdhc_integrity": True,
            "ds_budget": {},
            "java_nds4j_oracle": {},
            "reachability": {},
        }

        # 1. Per-chunk binary, geometry, BDHC, DS budget, and independent Java Nds4j oracle verification
        for lid in sorted(staged_chunks):
            after_raw = staged_chunks[lid]
            before_chunk = self.world.get_chunk(lid)
            before_raw = before_chunk.to_bytes()
            after_chunk = LandChunk.from_bytes(lid, after_raw)

            if after_chunk.read_only:
                checks["binary_parse_after_write"] = False
                blockers.append(
                    ValidationIssue(
                        code=ErrorCode.READ_ONLY_CHUNK.value,
                        severity="blocker",
                        message=f"Edited chunk {lid} failed lossless re-parse: {after_chunk.read_only_reason}",
                    )
                )
                continue

            # Re-serialize check
            if after_chunk.to_bytes() != after_raw:
                checks["binary_parse_after_write"] = False
                blockers.append(
                    ValidationIssue(
                        code=ErrorCode.INVALID_OPERATION.value,
                        severity="blocker",
                        message=f"Edited chunk {lid} failed deterministic round-trip serialization",
                    )
                )

            b_sec = before_chunk.section_hashes()
            a_sec = after_chunk.section_hashes()
            preserved = [k for k in b_sec if b_sec[k] == a_sec[k]]
            member_diffs.append(
                MemberDiff(
                    archive=self.world.profile.land_data_narc,
                    member_id=lid,
                    before_sha256=before_chunk.sha256(),
                    after_sha256=after_chunk.sha256(),
                    before_size=len(before_raw),
                    after_size=len(after_raw),
                    before_sections=b_sec,
                    after_sections=a_sec,
                    preserved_sections=preserved,
                )
            )

            # BDHC integrity check
            bdhc = after_chunk.parse_bdhc()
            bdhc_issues = bdhc.validate_integrity()
            if bdhc_issues:
                checks["bdhc_integrity"] = False
                for msg in bdhc_issues:
                    blockers.append(
                        ValidationIssue(
                            code=ErrorCode.SURFACE_AMBIGUOUS.value,
                            severity="blocker",
                            message=f"Chunk {lid} BDHC integrity error: {msg}",
                        )
                    )

            # NSBMD parse + DS geometry budget check
            b_doc = NsbmdDocument.from_bytes(before_chunk.nsbmd_raw)
            a_doc = NsbmdDocument.from_bytes(after_chunk.nsbmd_raw)
            prof = self.world.profile
            checks["ds_budget"][str(lid)] = {
                "before_verts": b_doc.num_vertices,
                "after_verts": a_doc.num_vertices,
                "before_polys": b_doc.num_polygons,
                "after_polys": a_doc.num_polygons,
                "before_bytes": len(before_raw),
                "after_bytes": len(after_raw),
                "max_verts": prof.ds_budget_max_verts,
                "max_polys": prof.ds_budget_max_polys,
                "max_bytes": prof.ds_budget_max_chunk_bytes,
            }
            if (
                a_doc.num_vertices > prof.ds_budget_max_verts
                or a_doc.num_polygons > prof.ds_budget_max_polys
                or len(after_raw) > prof.ds_budget_max_chunk_bytes
            ):
                blockers.append(
                    ValidationIssue(
                        code=ErrorCode.BUDGET_EXCEEDED.value,
                        severity="blocker",
                        message=(
                            f"Chunk {lid} exceeds DS geometry/size budget: "
                            f"verts={a_doc.num_vertices}/{prof.ds_budget_max_verts}, "
                            f"polys={a_doc.num_polygons}/{prof.ds_budget_max_polys}, "
                            f"bytes={len(after_raw)}/{prof.ds_budget_max_chunk_bytes}"
                        ),
                    )
                )
            elif (
                a_doc.num_vertices > prof.ds_budget_warn_verts
                or a_doc.num_polygons > prof.ds_budget_warn_polys
            ):
                warnings.append(
                    ValidationIssue(
                        code=ErrorCode.BUDGET_EXCEEDED.value,
                        severity="warning",
                        message=f"Chunk {lid} approaching DS geometry warning threshold",
                    )
                )

            # Optional independent Java Nds4j verification when NSBMD changed
            if b_sec["nsbmd"] != a_sec["nsbmd"] and self.java_worker.available:
                allowed_shp = (edited_grass_shapes or {}).get(lid, -1)
                jres = self.java_worker.verify_nsbmd_edit(
                    before_chunk.nsbmd_raw, after_chunk.nsbmd_raw, allowed_shp
                )
                checks["java_nds4j_oracle"][str(lid)] = jres
                if not jres.get("ok"):
                    blockers.append(
                        ValidationIssue(
                            code=ErrorCode.MODEL_BACKEND_UNVERIFIED.value,
                            severity="blocker",
                            message=f"Independent Nds4j 3D oracle rejected chunk {lid}: {jres}",
                        )
                    )

        # 2. Directional reachability & warp/NPC connectivity regression checks
        profiles_to_check = badge_profiles if badge_profiles is not None else [[], ["zephyr", "hive", "plain", "fog"]]
        seen_maps: set[tuple[int, int]] = set()
        for mref in affected_maps:
            key = (mref.header_id, mref.matrix_id)
            if key in seen_maps:
                continue
            seen_maps.add(key)

            # Verify every building prop on map is area/texture compatible
            hdr = self.world.get_header(mref.header_id)
            mat = self.world.get_matrix(hdr.matrix_id)
            for _mx, _mz, lid in mat.cells_for_header(hdr.header_id):
                if lid not in staged_chunks:
                    continue
                chunk = LandChunk.from_bytes(lid, staged_chunks[lid])
                for bld in chunk.parse_buildings():
                    aref = self.catalog.verify_building_compatibility(mref, bld.model_id)
                    if not aref.compatible:
                        code = (
                            ErrorCode.TEXTURE_MISSING.value
                            if any("TEXTURE_MISSING" in r or "PALETTE_MISSING" in r for r in aref.incompatibility_reasons)
                            else ErrorCode.ASSET_INCOMPATIBLE.value
                        )
                        blockers.append(
                            ValidationIssue(
                                code=code,
                                severity="blocker",
                                message=f"Prop model {bld.model_id} in chunk {lid} incompatible: {aref.incompatibility_reasons}",
                            )
                        )

            map_reach_report: list[dict[str, Any]] = []
            for badges in profiles_to_check:
                before_r = analyze_map_reachability(self.world, mref, badges=badges)
                after_r = analyze_map_reachability(
                    self.world, mref, badges=badges, overrides=staged_chunks
                )
                lost_warps = [
                    wk for wk, ok in before_r.warp_reachability.items() if ok and not after_r.warp_reachability.get(wk, False)
                ]
                lost_npcs = [
                    nk for nk, ok in before_r.npc_reachability.items() if ok and not after_r.npc_reachability.get(nk, False)
                ]
                lost_exits = [
                    side
                    for side, cnt in before_r.exit_edges_connected.items()
                    if cnt > 0 and after_r.exit_edges_connected.get(side, 0) == 0
                ]
                if lost_warps:
                    blockers.append(
                        ValidationIssue(
                            code=ErrorCode.REGION_DISCONNECTED.value,
                            severity="blocker",
                            message=f"Map {mref.header_id} lost warp connectivity under badges={badges}: {lost_warps}",
                            details={"lost_warps": lost_warps, "badges": badges},
                        )
                    )
                if lost_exits:
                    blockers.append(
                        ValidationIssue(
                            code=ErrorCode.REGION_DISCONNECTED.value,
                            severity="blocker",
                            message=f"Map {mref.header_id} severed perimeter exit(s) under badges={badges}: {lost_exits}",
                            details={"lost_exits": lost_exits, "badges": badges},
                        )
                    )
                if lost_npcs:
                    warnings.append(
                        ValidationIssue(
                            code=ErrorCode.REGION_DISCONNECTED.value,
                            severity="warning",
                            message=f"Map {mref.header_id} lost direct adjacency to NPC(s) under badges={badges}: {lost_npcs}",
                        )
                    )
                if after_r.component_count > before_r.component_count:
                    blockers.append(
                        ValidationIssue(
                            code=ErrorCode.REGION_DISCONNECTED.value,
                            severity="blocker",
                            message=(
                                f"Map {mref.header_id} disconnected walkable region "
                                f"(components {before_r.component_count} -> {after_r.component_count}, badges={badges})"
                            ),
                        )
                    )
                map_reach_report.append(
                    {
                        "badges": badges,
                        "before_walkable": before_r.walkable_tile_count,
                        "after_walkable": after_r.walkable_tile_count,
                        "before_components": before_r.component_count,
                        "after_components": after_r.component_count,
                        "before_exits": before_r.exit_edges_connected,
                        "after_exits": after_r.exit_edges_connected,
                        "lost_warps": lost_warps,
                        "lost_exits": lost_exits,
                    }
                )
            checks["reachability"][str(mref.header_id)] = map_reach_report

        status = "valid" if not blockers else "blocked"
        digest: str | None = None
        if status == "valid":
            digest_payload = {
                "tx_id": tx_id,
                "revision": revision,
                "rom_sha256": self.world.rom.sha256,
                "diffs": [
                    (d.archive, d.member_id, d.before_sha256, d.after_sha256)
                    for d in member_diffs
                ],
            }
            digest = hashlib.sha256(
                json.dumps(digest_payload, sort_keys=True).encode("utf-8")
            ).hexdigest()

        return ValidationReport(
            tx_id=tx_id,
            revision=revision,
            status=status,
            blockers=blockers,
            warnings=warnings,
            checks=checks,
            member_diffs=member_diffs,
            validation_digest=digest,
            build_performed=False,
        )
