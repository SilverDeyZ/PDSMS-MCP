"""Lossless HGSS MapMatrix (a/0/4/1) codec."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError


@dataclass
class MapMatrix:
    matrix_id: int
    width: int
    height: int
    has_headers: bool
    has_altitudes: bool
    name: str
    headers_grid: list[int] | None  # length width * height (u16)
    altitudes_grid: list[int] | None  # length width * height (u8)
    maps_grid: list[int]  # length width * height (u16 LandData IDs; 0xFFFF = empty)
    original_raw: bytes | None = None
    dirty: bool = False

    @classmethod
    def from_bytes(cls, matrix_id: int, data: bytes) -> MapMatrix:
        if len(data) < 5:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"MapMatrix {matrix_id} truncated ({len(data)} bytes)",
            )
        w, h, has_hdr, has_alt, name_len = struct.unpack_from("<5B", data, 0)
        pos = 5
        if pos + name_len > len(data):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"MapMatrix {matrix_id} truncated name",
            )
        name = data[pos : pos + name_len].decode("ascii", errors="replace")
        pos += name_len
        n_cells = w * h

        headers_grid: list[int] | None = None
        if has_hdr:
            if pos + 2 * n_cells > len(data):
                raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, f"MapMatrix {matrix_id} truncated headers")
            headers_grid = list(struct.unpack_from(f"<{n_cells}H", data, pos))
            pos += 2 * n_cells

        altitudes_grid: list[int] | None = None
        if has_alt:
            if pos + n_cells > len(data):
                raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, f"MapMatrix {matrix_id} truncated altitudes")
            altitudes_grid = list(struct.unpack_from(f"<{n_cells}B", data, pos))
            pos += n_cells

        if pos + 2 * n_cells != len(data):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"MapMatrix {matrix_id} size mismatch: expected {pos + 2 * n_cells}, got {len(data)}",
            )
        maps_grid = list(struct.unpack_from(f"<{n_cells}H", data, pos))

        return cls(
            matrix_id=matrix_id,
            width=w,
            height=h,
            has_headers=bool(has_hdr),
            has_altitudes=bool(has_alt),
            name=name,
            headers_grid=headers_grid,
            altitudes_grid=altitudes_grid,
            maps_grid=maps_grid,
            original_raw=data,
            dirty=False,
        )

    def cell_index(self, mx: int, mz: int) -> int:
        if not (0 <= mx < self.width and 0 <= mz < self.height):
            raise PdsmsError(
                ErrorCode.OUT_OF_BOUNDS,
                f"Matrix {self.matrix_id} cell ({mx},{mz}) out of bounds ({self.width}x{self.height})",
            )
        return mz * self.width + mx

    def get_land_id(self, mx: int, mz: int) -> int:
        return self.maps_grid[self.cell_index(mx, mz)]

    def get_header_id(self, mx: int, mz: int) -> int | None:
        if self.headers_grid is None:
            return None
        return self.headers_grid[self.cell_index(mx, mz)]

    def get_altitude(self, mx: int, mz: int) -> int:
        if self.altitudes_grid is None:
            return 0
        return self.altitudes_grid[self.cell_index(mx, mz)]

    def cells_for_header(self, header_id: int) -> list[tuple[int, int, int]]:
        """Return list of (mx, mz, land_id) cells belonging to header_id."""
        out: list[tuple[int, int, int]] = []
        for mz in range(self.height):
            for mx in range(self.width):
                idx = mz * self.width + mx
                lid = self.maps_grid[idx]
                if lid == 0xFFFF:
                    continue
                if self.headers_grid is not None:
                    if self.headers_grid[idx] == header_id:
                        out.append((mx, mz, lid))
                else:
                    out.append((mx, mz, lid))
        return out

    def cells_for_land_id(self, land_id: int) -> list[tuple[int, int]]:
        """Return all (mx, mz) cells referencing land_id (for shared-chunk detection)."""
        out: list[tuple[int, int]] = []
        for mz in range(self.height):
            for mx in range(self.width):
                if self.maps_grid[mz * self.width + mx] == land_id:
                    out.append((mx, mz))
        return out

    def to_bytes(self) -> bytes:
        if not self.dirty and self.original_raw is not None:
            return self.original_raw
        name_bytes = self.name.encode("ascii")
        parts = [
            struct.pack(
                "<5B",
                self.width,
                self.height,
                1 if self.has_headers else 0,
                1 if self.has_altitudes else 0,
                len(name_bytes),
            ),
            name_bytes,
        ]
        if self.has_headers and self.headers_grid is not None:
            parts.append(struct.pack(f"<{len(self.headers_grid)}H", *self.headers_grid))
        if self.has_altitudes and self.altitudes_grid is not None:
            parts.append(struct.pack(f"<{len(self.altitudes_grid)}B", *self.altitudes_grid))
        parts.append(struct.pack(f"<{len(self.maps_grid)}H", *self.maps_grid))
        return b"".join(parts)
