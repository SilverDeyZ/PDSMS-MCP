"""Lossless HGSS LandData (a/0/6/5) chunk container codec."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass

from pdsms_mcp.hgss.bdhc import BdhcData
from pdsms_mcp.hgss.buildings import BuildingRecord, parse_buildings, serialize_buildings
from pdsms_mcp.hgss.permissions import PermissionsGrid
from pdsms_mcp.models import ErrorCode, PdsmsError

LAND_MARKER = 0x1234


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


@dataclass
class LandChunk:
    """Lossless HGSS LandData chunk preserving opaque extra section, PER, BLD, BMD0, BDHC.

    No-op serialization returns the exact original bytes byte-for-byte.
    Unknown variants are explicitly marked read_only rather than corrupted on write.
    """

    land_id: int
    marker: int
    extra_raw: bytes
    permissions_raw: bytes
    buildings_raw: bytes
    nsbmd_raw: bytes
    bdhc_raw: bytes
    original_raw: bytes | None = None
    read_only: bool = False
    read_only_reason: str | None = None
    dirty: bool = False

    @classmethod
    def from_bytes(cls, land_id: int, data: bytes) -> LandChunk:
        if len(data) < 0x14:
            return cls(
                land_id=land_id,
                marker=0,
                extra_raw=b"",
                permissions_raw=b"",
                buildings_raw=b"",
                nsbmd_raw=b"",
                bdhc_raw=b"",
                original_raw=data,
                read_only=True,
                read_only_reason=f"Chunk too short ({len(data)} bytes < 20)",
            )

        l_per, l_bld, l_bmd, l_bdhc, marker, l_ext = struct.unpack_from("<4I2H", data, 0)
        off_ext = 0x14
        off_per = off_ext + l_ext
        off_bld = off_per + l_per
        off_bmd = off_bld + l_bld
        off_bdhc = off_bmd + l_bmd
        end = off_bdhc + l_bdhc

        if end != len(data) or marker != LAND_MARKER or l_per != 0x800:
            return cls(
                land_id=land_id,
                marker=marker,
                extra_raw=b"",
                permissions_raw=b"",
                buildings_raw=b"",
                nsbmd_raw=b"",
                bdhc_raw=b"",
                original_raw=data,
                read_only=True,
                read_only_reason=(
                    f"Unsupported LandData variant: marker=0x{marker:04X}, "
                    f"l_per={l_per}, end={end}, total={len(data)}"
                ),
            )

        extra_raw = data[off_ext:off_per]
        per_raw = data[off_per:off_bld]
        bld_raw = data[off_bld:off_bmd]
        bmd_raw = data[off_bmd:off_bdhc]
        bdhc_raw = data[off_bdhc:end]

        ro = False
        ro_reason: str | None = None
        if l_bmd < 4 or bmd_raw[:4] != b"BMD0":
            ro = True
            ro_reason = f"Unexpected NSBMD magic: {bmd_raw[:4]!r}"
        elif l_bdhc < 4 or bdhc_raw[:4] != b"BDHC":
            ro = True
            ro_reason = f"Unexpected BDHC magic: {bdhc_raw[:4]!r}"
        elif l_bld % 48 != 0:
            ro = True
            ro_reason = f"BLD length {l_bld} not divisible by 48"

        return cls(
            land_id=land_id,
            marker=marker,
            extra_raw=extra_raw,
            permissions_raw=per_raw,
            buildings_raw=bld_raw,
            nsbmd_raw=bmd_raw,
            bdhc_raw=bdhc_raw,
            original_raw=data,
            read_only=ro,
            read_only_reason=ro_reason,
            dirty=False,
        )

    def section_hashes(self) -> dict[str, str]:
        return {
            "extra": _sha(self.extra_raw),
            "permissions": _sha(self.permissions_raw),
            "buildings": _sha(self.buildings_raw),
            "nsbmd": _sha(self.nsbmd_raw),
            "bdhc": _sha(self.bdhc_raw),
        }

    def section_sizes(self) -> dict[str, int]:
        return {
            "extra": len(self.extra_raw),
            "permissions": len(self.permissions_raw),
            "buildings": len(self.buildings_raw),
            "nsbmd": len(self.nsbmd_raw),
            "bdhc": len(self.bdhc_raw),
        }

    def parse_permissions(self) -> PermissionsGrid:
        return PermissionsGrid.from_bytes(self.permissions_raw)

    def parse_buildings(self) -> list[BuildingRecord]:
        return parse_buildings(self.buildings_raw)

    def parse_bdhc(self) -> BdhcData:
        return BdhcData.from_bytes(self.bdhc_raw)

    def _require_writable(self) -> None:
        if self.read_only:
            raise PdsmsError(
                ErrorCode.READ_ONLY_CHUNK,
                f"LandChunk {self.land_id} is read-only: {self.read_only_reason}",
            )

    def set_permissions(self, grid: PermissionsGrid) -> None:
        self._require_writable()
        raw = grid.to_bytes()
        if raw != self.permissions_raw:
            self.permissions_raw = raw
            self.dirty = True

    def set_buildings(self, records: list[BuildingRecord]) -> None:
        self._require_writable()
        raw = serialize_buildings(records)
        if raw != self.buildings_raw:
            self.buildings_raw = raw
            self.dirty = True

    def set_nsbmd(self, bmd_bytes: bytes) -> None:
        self._require_writable()
        if len(bmd_bytes) < 16 or bmd_bytes[:4] != b"BMD0":
            raise PdsmsError(ErrorCode.INVALID_OPERATION, "Invalid BMD0 payload")
        if bmd_bytes != self.nsbmd_raw:
            self.nsbmd_raw = bmd_bytes
            self.dirty = True

    def set_bdhc(self, bdhc: BdhcData) -> None:
        self._require_writable()
        raw = bdhc.to_bytes()
        if raw != self.bdhc_raw:
            self.bdhc_raw = raw
            self.dirty = True

    def to_bytes(self) -> bytes:
        """Serialize chunk. Returns byte-exact original on no-op."""
        if not self.dirty and self.original_raw is not None:
            return self.original_raw
        self._require_writable()
        hdr = struct.pack(
            "<4I2H",
            len(self.permissions_raw),
            len(self.buildings_raw),
            len(self.nsbmd_raw),
            len(self.bdhc_raw),
            self.marker,
            len(self.extra_raw),
        )
        return hdr + self.extra_raw + self.permissions_raw + self.buildings_raw + self.nsbmd_raw + self.bdhc_raw

    def sha256(self) -> str:
        return _sha(self.to_bytes())

    def clone(self) -> LandChunk:
        return LandChunk.from_bytes(self.land_id, self.to_bytes())
