"""AssetCatalog: verifies building models & native grass motifs against AreaData & NSBTX packs."""

from __future__ import annotations

import hashlib
import math
from typing import Any

from pdsms_mcp.hgss.nsbmd import NsbmdDocument
from pdsms_mcp.models import AssetRef, ErrorCode, MapRef, PdsmsError
from pdsms_mcp.world.index import WorldIndex


class AssetCatalog:
    """Queries reusable native assets and enforces strict AreaData + NSBTX compatibility."""

    def __init__(self, world: WorldIndex) -> None:
        self.world = world

    def verify_building_compatibility(
        self,
        map_ref: MapRef,
        model_id: int,
    ) -> AssetRef:
        """Verify whether exterior/interior building model_id is compatible with map_ref's AreaData."""
        hdr = self.world.get_header(map_ref.header_id)
        area = self.world.areas.get(hdr.area_data_bank)
        if area is None:
            raise PdsmsError(
                ErrorCode.ASSET_INCOMPATIBLE,
                f"Map header {hdr.header_id} references missing AreaData {hdr.area_data_bank}",
            )
        archive_path = (
            self.world.profile.exterior_models_narc
            if area.is_outdoor
            else self.world.profile.interior_models_narc
        )
        narc = self.world.ext_models_narc if area.is_outdoor else self.world.int_models_narc
        kind = "exterior_building" if area.is_outdoor else "interior_building"

        if model_id < 0 or model_id >= len(narc.members):
            raise PdsmsError(
                ErrorCode.NOT_FOUND,
                f"Building model_id {model_id} out of range for {archive_path} (0..{len(narc.members)-1})",
            )

        raw = narc.members[model_id]
        doc = NsbmdDocument.from_bytes(raw)
        reasons: list[str] = []

        # 1. Check AreaBuildingList membership (a/0/4/3)
        allowed_ids = self.world.area_building_lists.get(area.buildings_tileset, [])
        if model_id not in allowed_ids:
            reasons.append(
                f"model_id {model_id} not in AreaBuildingList[{area.buildings_tileset}] "
                f"(area_data_bank={area.area_id})"
            )

        # 2. Check every referenced texture & palette exists in building NSBTX (a/0/7/0) or embedded TEX0
        bld_tex = self.world.get_building_textures(area.buildings_tileset)
        avail_tex = set(bld_tex.texture_set)
        avail_pal = set(bld_tex.palette_set)
        if doc.embedded_textures:
            avail_tex |= doc.embedded_textures.texture_set
            avail_pal |= doc.embedded_textures.palette_set

        missing_tex = [t for t in doc.texture_names if t not in avail_tex]
        missing_pal = [p for p in doc.palette_names if p not in avail_pal]
        if missing_tex:
            reasons.append(f"TEXTURE_MISSING: {missing_tex}")
        if missing_pal:
            reasons.append(f"PALETTE_MISSING: {missing_pal}")

        # Estimate footprint in tiles from header bounding box
        span_x = max(1, int(math.ceil((doc.bbox_max[0] - doc.bbox_min[0]) / 16.0)))
        span_z = max(1, int(math.ceil((doc.bbox_max[2] - doc.bbox_min[2]) / 16.0)))

        return AssetRef(
            kind=kind,
            id=model_id,
            archive=archive_path,
            member_sha256=hashlib.sha256(raw).hexdigest(),
            namespace=f"area_{area.area_id}_bldts_{area.buildings_tileset}",
            model_name=doc.model_name,
            texture_names=doc.texture_names,
            palette_names=doc.palette_names,
            compatible=len(reasons) == 0,
            incompatibility_reasons=reasons,
            estimated_footprint_tiles=(min(span_x, 16), min(span_z, 16)),
        )

    def find_assets(
        self,
        map_ref: MapRef,
        *,
        kind: str = "all",
        query: str = "",
        only_compatible: bool = True,
        limit: int = 25,
        offset: int = 0,
    ) -> dict[str, Any]:
        hdr = self.world.get_header(map_ref.header_id)
        area = self.world.areas.get(hdr.area_data_bank)
        if area is None:
            raise PdsmsError(ErrorCode.NOT_FOUND, f"AreaData {hdr.area_data_bank} not found")

        results: list[dict[str, Any]] = []
        q = query.strip().lower()

        # Native grass motif discovery on map's chunks (existing shape OR injectable via AreaData BTX0)
        if kind in ("all", "grass_motif"):
            mat = self.world.get_matrix(hdr.matrix_id)
            map_tex = self.world.get_map_textures(area.map_tileset)
            found_native_grass = False
            for _mx, _mz, lid in mat.cells_for_header(hdr.header_id):
                chunk = self.world.get_chunk(lid)
                if chunk.read_only:
                    continue
                doc = NsbmdDocument.from_bytes(chunk.nsbmd_raw)
                gshp = doc.find_grass_shape()
                if gshp is not None:
                    found_native_grass = True
                    gmat = doc.materials[gshp.material_index] if gshp.material_index is not None else None
                    tname = gmat.texture_name if gmat else "egrass"
                    pname = gmat.palette_name if gmat else "egrass_pl"
                    reasons: list[str] = []
                    if tname and tname not in map_tex.texture_set:
                        reasons.append(f"TEXTURE_MISSING: {tname}")
                    if pname and pname not in map_tex.palette_set:
                        reasons.append(f"PALETTE_MISSING: {pname}")
                    aref = AssetRef(
                        kind="grass_motif",
                        id=f"egrass_chunk_{lid}",
                        archive=self.world.profile.land_data_narc,
                        member_sha256=chunk.sha256(),
                        namespace=f"area_{area.area_id}_mapts_{area.map_tileset}",
                        model_name=f"{doc.model_name}:{gshp.name}",
                        texture_names=[tname] if tname else [],
                        palette_names=[pname] if pname else [],
                        compatible=len(reasons) == 0,
                        incompatibility_reasons=reasons,
                        estimated_footprint_tiles=(1, 1),
                    )
                    if not q or q in aref.model_name.lower() or q in "grass egrass":
                        if not only_compatible or aref.compatible:
                            results.append(aref.model_dump())
            if not found_native_grass:
                inj_reasons: list[str] = []
                if "egrass" not in map_tex.texture_set:
                    inj_reasons.append("TEXTURE_MISSING: egrass")
                if "egrass_pl" not in map_tex.palette_set:
                    inj_reasons.append("PALETTE_MISSING: egrass_pl")
                inj_ref = AssetRef(
                    kind="grass_motif",
                    id=f"egrass_inject_area_{area.area_id}",
                    archive=self.world.profile.map_textures_narc,
                    member_sha256=self.world.map_tex_narc.member_sha256(area.map_tileset),
                    namespace=f"area_{area.area_id}_mapts_{area.map_tileset}",
                    model_name="egrass:inject_donor_material_shape",
                    texture_names=["egrass"],
                    palette_names=["egrass_pl"],
                    compatible=len(inj_reasons) == 0,
                    incompatibility_reasons=inj_reasons,
                    estimated_footprint_tiles=(1, 1),
                )
                if not q or q in inj_ref.model_name.lower() or q in "grass egrass":
                    if not only_compatible or inj_ref.compatible:
                        results.append(inj_ref.model_dump())

        # Area building models
        if kind in ("all", "exterior_building", "interior_building"):
            narc = self.world.ext_models_narc if area.is_outdoor else self.world.int_models_narc
            candidate_ids = (
                self.world.area_building_lists.get(area.buildings_tileset, [])
                if only_compatible
                else list(range(len(narc.members)))
            )
            for mid in candidate_ids:
                if mid >= len(narc.members):
                    continue
                try:
                    aref = self.verify_building_compatibility(map_ref, mid)
                except PdsmsError:
                    continue
                if q and q not in aref.model_name.lower() and q != str(mid):
                    continue
                if only_compatible and not aref.compatible:
                    continue
                results.append(aref.model_dump())

        page = results[offset : offset + limit]
        return {
            "total": len(results),
            "items": page,
            "next_cursor": str(offset + limit) if offset + limit < len(results) else None,
        }
