"""Lossless HGSS 48-byte BLD (building / static prop) record codec."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError

BLD_RECORD_SIZE = 48
FX16_ONE = 65536.0
FX12_ONE = 4096


@dataclass
class BuildingRecord:
    """Verified 48-byte HGSS LandData BLD record.

    Layout (little-endian, verified across all 676 HeartGold US chunks):
      0x00: u32 model_id
      0x04: s32 x_fx16_16  (tiles relative to chunk center; 1.0 tile = 16.0 model units)
      0x08: s32 y_fx16_16  (height in tile units; 1.0 = 16.0 model units)
      0x0C: s32 z_fx16_16  (tiles relative to chunk center)
      0x10: u32 rot_x_raw  (low u16 = angle in 65536/360 units; high u16 preserved)
      0x14: u32 rot_y_raw
      0x18: u32 rot_z_raw
      0x1C: s32 scale_x_fx12 (0x1000 = 1.0)
      0x20: s32 scale_y_fx12 (0x1000 = 1.0)
      0x24: s32 scale_z_fx12 (0x1000 = 1.0)
      0x28: bytes[8] unknown_tail (preserved byte-for-byte; all 0x00 in vanilla HG US)
    """

    model_id: int
    x_fx16: int
    y_fx16: int
    z_fx16: int
    rot_x_raw: int = 0
    rot_y_raw: int = 0
    rot_z_raw: int = 0
    scale_x_fx12: int = FX12_ONE
    scale_y_fx12: int = FX12_ONE
    scale_z_fx12: int = FX12_ONE
    unknown_tail: bytes = b"\x00" * 8

    @classmethod
    def from_bytes(cls, data: bytes) -> BuildingRecord:
        if len(data) != BLD_RECORD_SIZE:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"BLD record must be 48 bytes, got {len(data)}",
            )
        (
            model_id,
            x_fx,
            y_fx,
            z_fx,
            rx,
            ry,
            rz,
            sx,
            sy,
            sz,
        ) = struct.unpack_from("<I3i3I3i", data, 0)
        return cls(
            model_id=model_id,
            x_fx16=x_fx,
            y_fx16=y_fx,
            z_fx16=z_fx,
            rot_x_raw=rx,
            rot_y_raw=ry,
            rot_z_raw=rz,
            scale_x_fx12=sx,
            scale_y_fx12=sy,
            scale_z_fx12=sz,
            unknown_tail=data[40:48],
        )

    @classmethod
    def from_tile_anchor(
        cls,
        *,
        model_id: int,
        lx: float,
        lz: float,
        height_model: float,
        rotate_deg: tuple[float, float, float] = (0.0, 0.0, 0.0),
        scale: tuple[float, float, float] = (1.0, 1.0, 1.0),
    ) -> tuple[BuildingRecord, tuple[float, float, float]]:
        """Create a BuildingRecord from local tile anchor (lx, lz) + BDHC model height.

        Tile center (lx, lz) maps to tile_rel = (lx + 0.5) - 16.0.
        Returns (record, quantization_error_model_xyz).
        """
        tx_target = (lx + 0.5) - 16.0
        ty_target = height_model / 16.0
        tz_target = (lz + 0.5) - 16.0

        x_fx = int(round(tx_target * FX16_ONE))
        y_fx = int(round(ty_target * FX16_ONE))
        z_fx = int(round(tz_target * FX16_ONE))

        q_err = (
            (x_fx / FX16_ONE - tx_target) * 16.0,
            (y_fx / FX16_ONE - ty_target) * 16.0,
            (z_fx / FX16_ONE - tz_target) * 16.0,
        )

        def deg_to_u16(d: float) -> int:
            return int(round((d % 360.0) * 65536.0 / 360.0)) & 0xFFFF

        rec = cls(
            model_id=model_id,
            x_fx16=x_fx,
            y_fx16=y_fx,
            z_fx16=z_fx,
            rot_x_raw=deg_to_u16(rotate_deg[0]),
            rot_y_raw=deg_to_u16(rotate_deg[1]),
            rot_z_raw=deg_to_u16(rotate_deg[2]),
            scale_x_fx12=int(round(scale[0] * FX12_ONE)),
            scale_y_fx12=int(round(scale[1] * FX12_ONE)),
            scale_z_fx12=int(round(scale[2] * FX12_ONE)),
        )
        return rec, q_err

    @property
    def position_tiles(self) -> tuple[float, float, float]:
        return (self.x_fx16 / FX16_ONE, self.y_fx16 / FX16_ONE, self.z_fx16 / FX16_ONE)

    @property
    def position_model(self) -> tuple[float, float, float]:
        tx, ty, tz = self.position_tiles
        return (tx * 16.0, ty * 16.0, tz * 16.0)

    @property
    def local_tile_approx(self) -> tuple[int, int]:
        tx, _, tz = self.position_tiles
        lx = max(0, min(31, int(round(tx + 16.0 - 0.5))))
        lz = max(0, min(31, int(round(tz + 16.0 - 0.5))))
        return (lx, lz)

    @property
    def rotation_u16(self) -> tuple[int, int, int]:
        return (self.rot_x_raw & 0xFFFF, self.rot_y_raw & 0xFFFF, self.rot_z_raw & 0xFFFF)

    @property
    def scale_fx12(self) -> tuple[int, int, int]:
        return (self.scale_x_fx12, self.scale_y_fx12, self.scale_z_fx12)

    def to_bytes(self) -> bytes:
        if len(self.unknown_tail) != 8:
            raise ValueError("unknown_tail must be 8 bytes")
        return (
            struct.pack(
                "<I3i3I3i",
                self.model_id,
                self.x_fx16,
                self.y_fx16,
                self.z_fx16,
                self.rot_x_raw,
                self.rot_y_raw,
                self.rot_z_raw,
                self.scale_x_fx12,
                self.scale_y_fx12,
                self.scale_z_fx12,
            )
            + self.unknown_tail
        )

    def sha256(self) -> str:
        return hashlib.sha256(self.to_bytes()).hexdigest()


def parse_buildings(data: bytes) -> list[BuildingRecord]:
    if len(data) % BLD_RECORD_SIZE != 0:
        raise PdsmsError(
            ErrorCode.PROFILE_UNSUPPORTED,
            f"BLD section length {len(data)} is not a multiple of 48",
        )
    return [
        BuildingRecord.from_bytes(data[i : i + BLD_RECORD_SIZE])
        for i in range(0, len(data), BLD_RECORD_SIZE)
    ]


def serialize_buildings(records: list[BuildingRecord]) -> bytes:
    return b"".join(r.to_bytes() for r in records)
