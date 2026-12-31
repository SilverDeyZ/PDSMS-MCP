"""Lossless NARC (Nitro Archive) parser and byte-preserving builder."""

from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError


@dataclass
class NarcArchive:
    """Lossless NARC container preserving BTNF names/structure and 4-byte GMIF alignment."""

    members: list[bytes]
    btnf_raw: bytes
    bom: int = 0xFFFE
    version: int = 0x0100
    original_raw: bytes | None = None
    dirty: bool = False

    @classmethod
    def from_bytes(cls, data: bytes) -> NarcArchive:
        if len(data) < 0x10 or data[0:4] != b"NARC":
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Invalid NARC magic: {data[:4]!r}",
            )
        bom, version, file_size, hdr_size, n_blocks = struct.unpack_from("<HHIHH", data, 4)
        if hdr_size != 16 or n_blocks != 3:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Unsupported NARC header: hdr_size={hdr_size}, blocks={n_blocks}",
            )
        btaf_off = hdr_size
        if data[btaf_off : btaf_off + 4] != b"BTAF":
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "Missing BTAF section in NARC")
        btaf_size, count = struct.unpack_from("<II", data, btaf_off + 4)
        if btaf_off + 12 + count * 8 > len(data):
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "Truncated BTAF table in NARC")
        entries = [
            struct.unpack_from("<2I", data, btaf_off + 12 + i * 8)
            for i in range(count)
        ]

        btnf_off = btaf_off + btaf_size
        if btnf_off + 8 > len(data) or data[btnf_off : btnf_off + 4] != b"BTNF":
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "Missing BTNF section in NARC")
        btnf_size = struct.unpack_from("<I", data, btnf_off + 4)[0]
        btnf_raw = data[btnf_off : btnf_off + btnf_size]

        gmif_off = btnf_off + btnf_size
        if gmif_off + 8 > len(data) or data[gmif_off : gmif_off + 4] != b"GMIF":
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "Missing GMIF section in NARC")
        gmif_size = struct.unpack_from("<I", data, gmif_off + 4)[0]
        gmif_data_off = gmif_off + 8
        if gmif_off + gmif_size > len(data):
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "Truncated GMIF section in NARC")

        members: list[bytes] = []
        for s, e in entries:
            if s > e or gmif_data_off + e > len(data):
                raise PdsmsError(
                    ErrorCode.PROFILE_UNSUPPORTED,
                    f"Corrupt NARC member span ({s}, {e})",
                )
            members.append(data[gmif_data_off + s : gmif_data_off + e])

        return cls(
            members=members,
            btnf_raw=btnf_raw,
            bom=bom,
            version=version,
            original_raw=data,
            dirty=False,
        )

    def member_sha256(self, index: int) -> str:
        return hashlib.sha256(self.members[index]).hexdigest()

    def set_member(self, index: int, payload: bytes) -> None:
        if index < 0 or index >= len(self.members):
            raise PdsmsError(
                ErrorCode.OUT_OF_BOUNDS,
                f"NARC member index {index} out of range (0..{len(self.members) - 1})",
            )
        if self.members[index] != payload:
            self.members[index] = payload
            self.dirty = True

    def to_bytes(self) -> bytes:
        """Serialize NARC. Returns byte-identical original on no-op."""
        if not self.dirty and self.original_raw is not None:
            return self.original_raw

        count = len(self.members)
        btaf_size = 12 + count * 8
        gmif_body = bytearray()
        btaf_entries = bytearray()

        for m in self.members:
            # 4-byte align member start in GMIF (standard NARC padding with 0xFF or 0x00)
            pad = (-len(gmif_body)) % 4
            if pad:
                gmif_body.extend(b"\xff" * pad)
            start = len(gmif_body)
            gmif_body.extend(m)
            end = len(gmif_body)
            btaf_entries.extend(struct.pack("<2I", start, end))

        pad_end = (-len(gmif_body)) % 4
        if pad_end:
            gmif_body.extend(b"\xff" * pad_end)

        btaf = b"BTAF" + struct.pack("<II", btaf_size, count) + bytes(btaf_entries)
        btnf = self.btnf_raw
        gmif_size = 8 + len(gmif_body)
        gmif = b"GMIF" + struct.pack("<I", gmif_size) + bytes(gmif_body)

        total_size = 16 + len(btaf) + len(btnf) + len(gmif)
        header = struct.pack("<4sHHIHH", b"NARC", self.bom, self.version, total_size, 16, 3)
        return header + btaf + btnf + gmif

    @classmethod
    def build_minimal(cls, members: list[bytes]) -> NarcArchive:
        """Create a minimal valid NARC from raw member byte blobs (for synthetic fixtures)."""
        # Minimal empty BTNF: magic(4) + size(4=16) + subtable(4=8) + first_id(2=0) + num_dirs(2=1)
        btnf = struct.pack("<4sIIHH", b"BTNF", 16, 8, 0, 1)
        return cls(members=list(members), btnf_raw=btnf, dirty=True)
