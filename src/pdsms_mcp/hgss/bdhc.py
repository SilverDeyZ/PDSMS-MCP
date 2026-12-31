"""Lossless HGSS BDHC (height collision) parser, serializer, and multi-surface evaluator."""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError, SurfaceCandidate

FX16_ONE = 65536.0
FX12_ONE = 4096.0


@dataclass
class BdhcData:
    """HGSS BDHC binary format (16-byte header, verified on all 676 HeartGold US chunks).

    Header:
      0x00: "BDHC" (4 bytes)
      0x04: u16 n_points, n_slopes, n_consts, n_plates, n_strips, n_indices
    Tables:
      points:  n_points * (s32 x_fx16, s32 z_fx16) in tile units relative to chunk center
      slopes:  n_slopes * (s32 nx_fx12, s32 ny_fx12, s32 nz_fx12) unit normals
      consts:  n_consts * (s32 d_fx16) plane constant d
      plates:  n_plates * (u16 pt_a, u16 pt_b, u16 slope_idx, u16 const_idx)
      strips:  n_strips * (s32 scanline_z_fx16, u16 count, u16 start_idx)
      indices: n_indices * u16 plate indices
    """

    points: list[tuple[int, int]]
    slopes: list[tuple[int, int, int]]
    consts: list[int]
    plates: list[tuple[int, int, int, int]]
    strips: list[tuple[int, int, int]]
    indices: list[int]
    original_raw: bytes | None = None
    dirty: bool = False

    @classmethod
    def from_bytes(cls, data: bytes) -> BdhcData:
        if len(data) < 16 or data[0:4] != b"BDHC":
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Invalid BDHC magic: {data[:4]!r}",
            )
        n_pts, n_slopes, n_consts, n_plates, n_strips, n_idxs = struct.unpack_from("<6H", data, 4)
        expected = 16 + n_pts * 8 + n_slopes * 12 + n_consts * 4 + n_plates * 8 + n_strips * 8 + n_idxs * 2
        if expected != len(data):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"BDHC length mismatch: expected {expected}, got {len(data)}",
            )
        off = 16
        points = [struct.unpack_from("<2i", data, off + i * 8) for i in range(n_pts)]
        off += n_pts * 8
        slopes = [struct.unpack_from("<3i", data, off + i * 12) for i in range(n_slopes)]
        off += n_slopes * 12
        consts = [struct.unpack_from("<i", data, off + i * 4)[0] for i in range(n_consts)]
        off += n_consts * 4
        plates = [struct.unpack_from("<4H", data, off + i * 8) for i in range(n_plates)]
        off += n_plates * 8
        strips = [struct.unpack_from("<iHH", data, off + i * 8) for i in range(n_strips)]
        off += n_strips * 8
        indices = list(struct.unpack_from(f"<{n_idxs}H", data, off))

        return cls(
            points=points,
            slopes=slopes,
            consts=consts,
            plates=plates,
            strips=strips,
            indices=indices,
            original_raw=data,
            dirty=False,
        )

    def validate_integrity(self) -> list[str]:
        issues: list[str] = []
        n_pts, n_sl, n_co, n_pl, n_idx = (
            len(self.points),
            len(self.slopes),
            len(self.consts),
            len(self.plates),
            len(self.indices),
        )
        for pid, (pa, pb, si, ci) in enumerate(self.plates):
            if pa >= n_pts or pb >= n_pts:
                issues.append(f"Plate {pid} point index out of range ({pa},{pb} >= {n_pts})")
            if si >= n_sl:
                issues.append(f"Plate {pid} slope index out of range ({si} >= {n_sl})")
            if ci >= n_co:
                issues.append(f"Plate {pid} const index out of range ({ci} >= {n_co})")
        for sid, (_, cnt, start) in enumerate(self.strips):
            if start + cnt > n_idx:
                issues.append(f"Strip {sid} index slice [{start}:{start+cnt}] exceeds {n_idx}")
            else:
                for idx_val in self.indices[start : start + cnt]:
                    if idx_val >= n_pl:
                        issues.append(f"Strip {sid} references invalid plate {idx_val} >= {n_pl}")
        return issues

    def query_candidates(
        self,
        lx: float,
        lz: float,
        *,
        matrix_altitude_tiles: int = 0,
    ) -> list[SurfaceCandidate]:
        """Return ALL BDHC surface height candidates at local tile (lx, lz).

        Does NOT collapse overlapping multi-surface plates (e.g. bridges over water).
        """
        tx = (lx + 0.5) - 16.0
        tz = (lz + 0.5) - 16.0

        # Resolve candidate plate IDs via strip lookup if strips exist, else scan all plates
        plate_ids: list[int] = []
        if self.strips:
            # Strips are sorted by scanline_z ascending; first strip with tz <= scanline_z owns tz
            matched_strip = None
            for scan_z_fx, cnt, start in self.strips:
                if tz <= scan_z_fx / FX16_ONE:
                    matched_strip = (cnt, start)
                    break
            if matched_strip is not None:
                cnt, start = matched_strip
                plate_ids = self.indices[start : start + cnt]
        if not plate_ids:
            plate_ids = list(range(len(self.plates)))

        candidates: list[SurfaceCandidate] = []
        seen: set[int] = set()
        for pid in plate_ids:
            if pid in seen or pid >= len(self.plates):
                continue
            seen.add(pid)
            pa, pb, si, ci = self.plates[pid]
            if pa >= len(self.points) or pb >= len(self.points):
                continue
            ax, az = self.points[pa][0] / FX16_ONE, self.points[pa][1] / FX16_ONE
            bx, bz = self.points[pb][0] / FX16_ONE, self.points[pb][1] / FX16_ONE
            x0, x1 = (ax, bx) if ax <= bx else (bx, ax)
            z0, z1 = (az, bz) if az <= bz else (bz, az)
            if not (x0 <= tx <= x1 and z0 <= tz <= z1):
                continue
            nx, ny, nz = (v / FX12_ONE for v in self.slopes[si])
            d = self.consts[ci] / FX16_ONE
            if abs(ny) < 1e-6:
                continue
            y_tiles = (-d - nx * tx - nz * tz) / ny + float(matrix_altitude_tiles)
            y_model = y_tiles * 16.0
            norm_len = math.sqrt(nx * nx + ny * ny + nz * nz) or 1.0
            cos_theta = max(-1.0, min(1.0, abs(ny) / norm_len))
            slope_deg = math.degrees(math.acos(cos_theta))
            candidates.append(
                SurfaceCandidate(
                    plate_id=pid,
                    height_tiles=round(y_tiles, 6),
                    height_model=round(y_model, 4),
                    normal=(round(nx, 6), round(ny, 6), round(nz, 6)),
                    constant_d=round(d, 6),
                    slope_deg=round(slope_deg, 3),
                    bounds_tiles=(x0, z0, x1, z1),
                )
            )
        candidates.sort(key=lambda c: (c.height_model, c.plate_id))
        return candidates

    def select_surface(
        self,
        candidates: list[SurfaceCandidate],
        *,
        approach_height_model: float | None = None,
        surface_id: int | None = None,
    ) -> tuple[SurfaceCandidate | None, str]:
        """Select a surface explicitly by surface_id, by closest approach height, or unambiguous single."""
        if not candidates:
            return None, "no_bdhc_plate"
        if surface_id is not None:
            for c in candidates:
                if c.plate_id == surface_id:
                    return c, "explicit_surface_id"
            return None, f"surface_id_{surface_id}_not_found"
        if len(candidates) == 1:
            return candidates[0], "unambiguous_single"
        if approach_height_model is not None:
            best = min(candidates, key=lambda c: abs(c.height_model - approach_height_model))
            return best, "closest_to_approach_height"
        # Ambiguous multi-surface (e.g. bridge over water) without approach height: return highest with warning
        return candidates[-1], "ambiguous_multi_surface_highest"

    def to_bytes(self) -> bytes:
        if not self.dirty and self.original_raw is not None:
            return self.original_raw
        parts = [
            b"BDHC",
            struct.pack(
                "<6H",
                len(self.points),
                len(self.slopes),
                len(self.consts),
                len(self.plates),
                len(self.strips),
                len(self.indices),
            ),
        ]
        for x, z in self.points:
            parts.append(struct.pack("<2i", x, z))
        for nx, ny, nz in self.slopes:
            parts.append(struct.pack("<3i", nx, ny, nz))
        for c in self.consts:
            parts.append(struct.pack("<i", c))
        for pa, pb, si, ci in self.plates:
            parts.append(struct.pack("<4H", pa, pb, si, ci))
        for sz, cnt, st in self.strips:
            parts.append(struct.pack("<iHH", sz, cnt, st))
        if self.indices:
            parts.append(struct.pack(f"<{len(self.indices)}H", *self.indices))
        return b"".join(parts)

    @classmethod
    def build_flat(cls, height_tiles: float = 1.0) -> BdhcData:
        """Build a clean flat single-plate BDHC covering the full 32x32 chunk (-16..+16)."""
        pts = [(-16 * 65536, -16 * 65536), (16 * 65536, 16 * 65536)]
        slopes = [(0, 4096, 0)]
        consts = [int(round(-height_tiles * 65536))]
        plates = [(0, 1, 0, 0)]
        strips = [(16 * 65536, 1, 0)]
        indices = [0]
        return cls(pts, slopes, consts, plates, strips, indices, dirty=True)
