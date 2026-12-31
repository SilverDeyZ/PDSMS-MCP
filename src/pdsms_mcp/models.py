"""Strict Pydantic domain models, error codes, and canonical references for PDSMS-MCP."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class StrictModel(BaseModel):
    """Base model with strict schema enforcement (additionalProperties: false)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ErrorCode(str, Enum):
    PROFILE_UNSUPPORTED = "PROFILE_UNSUPPORTED"
    BASE_MISMATCH = "BASE_MISMATCH"
    SHARED_RESOURCE = "SHARED_RESOURCE"
    OUT_OF_BOUNDS = "OUT_OF_BOUNDS"
    FOOTPRINT_OCCUPIED = "FOOTPRINT_OCCUPIED"
    SURFACE_AMBIGUOUS = "SURFACE_AMBIGUOUS"
    ENCOUNTER_BANK_INVALID = "ENCOUNTER_BANK_INVALID"
    ENCOUNTER_HANDOFF_REQUIRED = "ENCOUNTER_HANDOFF_REQUIRED"
    GEOMETRY_PERM_MISMATCH = "GEOMETRY_PERM_MISMATCH"
    TEXTURE_MISSING = "TEXTURE_MISSING"
    ASSET_INCOMPATIBLE = "ASSET_INCOMPATIBLE"
    REGION_DISCONNECTED = "REGION_DISCONNECTED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    MODEL_BACKEND_UNVERIFIED = "MODEL_BACKEND_UNVERIFIED"
    VALIDATION_STALE = "VALIDATION_STALE"
    TX_CONFLICT = "TX_CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    READ_ONLY_CHUNK = "READ_ONLY_CHUNK"
    PATH_DENIED = "PATH_DENIED"
    NOT_FOUND = "NOT_FOUND"
    INVALID_OPERATION = "INVALID_OPERATION"


class PdsmsError(Exception):
    """Structured domain error with stable ErrorCode and actionable details."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: dict[str, Any] | None = None,
        action: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.action = action

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code.value,
            "message": self.message,
        }
        if self.details:
            out["details"] = self.details
        if self.action:
            out["action"] = self.action
        return out


class ProjectRef(StrictModel):
    project_id: str
    project_alias: str
    game: str
    profile: str
    rom_sha256: str
    rom_crc32: str
    source_commit: str | None = None
    workspace_root: str
    format_version: str = "1.0"
    capability_flags: dict[str, bool] = Field(default_factory=dict)


class MapRef(StrictModel):
    header_id: int = Field(ge=0)
    matrix_id: int = Field(ge=0)
    name: str | None = None


class ChunkRef(StrictModel):
    matrix_id: int = Field(ge=0)
    mx: int = Field(ge=0)
    mz: int = Field(ge=0)
    land_id: int = Field(ge=0)
    member_sha256: str


class SurfaceCandidate(StrictModel):
    plate_id: int
    height_tiles: float
    height_model: float
    normal: tuple[float, float, float]
    constant_d: float
    slope_deg: float
    bounds_tiles: tuple[float, float, float, float]


class TileRef(StrictModel):
    matrix_id: int = Field(ge=0)
    world_x: int = Field(ge=0)
    world_z: int = Field(ge=0)
    surface_id: int | None = None


class TileInfo(StrictModel):
    matrix_id: int
    world_x: int
    world_z: int
    mx: int
    mz: int
    lx: int
    lz: int
    land_id: int
    chunk_model_x: float
    chunk_model_z: float
    permission_raw: int
    permission_hex: str
    behavior_byte: int
    behavior_name: str
    collision_byte: int
    solid: bool
    surfable: bool
    encounter_capable: bool
    matrix_altitude: int
    surface_candidates: list[SurfaceCandidate] = Field(default_factory=list)
    selected_surface_id: int | None = None
    selected_height_model: float | None = None
    provenance: str = "rom_base"
    occupancy: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class AssetRef(StrictModel):
    kind: Literal["exterior_building", "interior_building", "grass_motif"]
    id: int | str
    archive: str
    member_sha256: str
    namespace: str
    model_name: str
    texture_names: list[str] = Field(default_factory=list)
    palette_names: list[str] = Field(default_factory=list)
    compatible: bool = True
    incompatibility_reasons: list[str] = Field(default_factory=list)
    estimated_footprint_tiles: tuple[int, int] = (1, 1)


class PropRef(StrictModel):
    chunk: ChunkRef
    stable_id: str
    record_index: int
    record_sha256: str
    model_id: int
    position_tiles: tuple[float, float, float]
    position_model: tuple[float, float, float]
    quantization_error_model: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rotation_u16: tuple[int, int, int]
    scale_fx12: tuple[int, int, int]
    footprint_tiles: list[tuple[int, int]] = Field(default_factory=list)


class ValidationIssue(StrictModel):
    code: str
    severity: Literal["blocker", "warning", "info"]
    message: str
    op_index: int | None = None
    action: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class MemberDiff(StrictModel):
    archive: str
    member_id: int
    before_sha256: str
    after_sha256: str
    before_size: int
    after_size: int
    before_sections: dict[str, str] = Field(default_factory=dict)
    after_sections: dict[str, str] = Field(default_factory=dict)
    preserved_sections: list[str] = Field(default_factory=list)


class ValidationReport(StrictModel):
    tx_id: str
    revision: int
    status: Literal["valid", "blocked"]
    geometry_valid: bool = True
    playable_ready: bool = True
    blockers: list[ValidationIssue] = Field(default_factory=list)
    playability_blockers: list[ValidationIssue] = Field(default_factory=list)
    unresolved_handoffs: list[dict[str, Any]] = Field(default_factory=list)
    warnings: list[ValidationIssue] = Field(default_factory=list)
    checks: dict[str, Any] = Field(default_factory=dict)
    member_diffs: list[MemberDiff] = Field(default_factory=list)
    validation_digest: str | None = None
    build_performed: bool = False
