"""Discriminated union of business-level terrain & prop operations (strict schemas)."""

from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import Field

from pdsms_mcp.models import ErrorCode, MapRef, PdsmsError, StrictModel


class RectRegion(StrictModel):
    kind: Literal["rect"] = "rect"
    x_min: int = Field(ge=0)
    z_min: int = Field(ge=0)
    x_max: int = Field(ge=0)
    z_max: int = Field(ge=0)


class CellsRegion(StrictModel):
    kind: Literal["cells"] = "cells"
    cells: list[tuple[int, int]] = Field(min_length=1)


RegionSpec = Annotated[Union[RectRegion, CellsRegion], Field(discriminator="kind")]


def expand_region_cells(region: RegionSpec) -> list[tuple[int, int]]:
    """Canonically expand a rect (inclusive bounds) or cell list into sorted unique (world_x, world_z)."""
    if isinstance(region, RectRegion):
        if region.x_max < region.x_min or region.z_max < region.z_min:
            raise PdsmsError(
                ErrorCode.INVALID_OPERATION,
                f"Invalid rect bounds: ({region.x_min},{region.z_min})..({region.x_max},{region.z_max})",
            )
        area = (region.x_max - region.x_min + 1) * (region.z_max - region.z_min + 1)
        if area > 1024:
            raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Region too large ({area} cells > 1024)")
        return sorted(
            (x, z)
            for z in range(region.z_min, region.z_max + 1)
            for x in range(region.x_min, region.x_max + 1)
        )
    if len(region.cells) > 1024:
        raise PdsmsError(ErrorCode.OUT_OF_BOUNDS, f"Too many cells ({len(region.cells)} > 1024)")
    return sorted({(x, z) for x, z in region.cells})


class GrassConstraints(StrictModel):
    keep_warps: bool = True
    keep_npcs: bool = True
    keep_path_connections: bool = True
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class PlaceGrassOp(StrictModel):
    op: Literal["place_grass"] = "place_grass"
    map_ref: MapRef
    region: RegionSpec
    donor_asset: str | None = None
    elevation_policy: Literal["preserve_existing_flat_surface"] = "preserve_existing_flat_surface"
    encounter_policy: Literal["preserve_existing_nonzero_bank", "require_handoff"] = (
        "preserve_existing_nonzero_bank"
    )
    smart_drawing: bool = False  # explicit opt-in preserves P0/P0.1 clients
    constraints: GrassConstraints = Field(default_factory=GrassConstraints)


class RemoveGrassOp(StrictModel):
    op: Literal["remove_grass"] = "remove_grass"
    map_ref: MapRef
    region: RegionSpec
    restore_permission_word: int = Field(default=0x0400, ge=0, le=0xFFFF)
    smart_drawing: bool = False
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class PaintBehaviorOp(StrictModel):
    op: Literal["paint_behavior"] = "paint_behavior"
    map_ref: MapRef
    region: RegionSpec
    semantic_behavior: str
    expected_old_word: int | None = Field(default=None, ge=0, le=0xFFFF)
    allow_visual_mismatch: bool = False
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class PlacePropOp(StrictModel):
    op: Literal["place_prop"] = "place_prop"
    map_ref: MapRef
    model_id: int = Field(ge=0)
    world_x: int = Field(ge=0)
    world_z: int = Field(ge=0)
    surface_id: int | None = None
    rotate_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)
    scale: tuple[float, float, float] = (1.0, 1.0, 1.0)
    footprint_policy: Literal["solid_obstacle", "decorative_keep_perm"] = "solid_obstacle"
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class MovePropOp(StrictModel):
    op: Literal["move_prop"] = "move_prop"
    map_ref: MapRef
    prop_stable_id: str
    dest_world_x: int = Field(ge=0)
    dest_world_z: int = Field(ge=0)
    surface_id: int | None = None
    restore_old_footprint_word: int | None = Field(default=None, ge=0, le=0xFFFF)
    footprint_policy: Literal["solid_obstacle", "decorative_keep_perm"] = "solid_obstacle"
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class RemovePropOp(StrictModel):
    op: Literal["remove_prop"] = "remove_prop"
    map_ref: MapRef
    prop_stable_id: str
    restore_footprint_word: int | None = Field(default=None, ge=0, le=0xFFFF)
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class ReplacePropOp(StrictModel):
    op: Literal["replace_prop"] = "replace_prop"
    map_ref: MapRef
    prop_stable_id: str
    new_model_id: int = Field(ge=0)
    scope: Literal["unshared_chunk_only", "all_references"] = "unshared_chunk_only"


class TerrainPermissionChange(StrictModel):
    world_x: int = Field(ge=0)
    world_z: int = Field(ge=0)
    expected_old_word: int = Field(ge=0, le=0xFFFF)
    new_word: int = Field(ge=0, le=0xFFFF)


class TerrainSelectionRef(StrictModel):
    region: RectRegion
    selection_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class NativeTerrainOp(StrictModel):
    op: Literal["remove_terrain_motif", "move_terrain_motif", "replace_terrain_motif"]
    map_ref: MapRef
    family: Literal["tree01"] = "tree01"
    target: TerrainSelectionRef
    donor: TerrainSelectionRef
    lawn_donor: TerrainSelectionRef | None = None
    retained_side: Literal["left", "right"] | None = None
    permissions: list[TerrainPermissionChange] = Field(min_length=4, max_length=16)


EditOperation = Annotated[
    Union[
        NativeTerrainOp,
        PlaceGrassOp,
        RemoveGrassOp,
        PaintBehaviorOp,
        PlacePropOp,
        MovePropOp,
        RemovePropOp,
        ReplacePropOp,
    ],
    Field(discriminator="op"),
]
