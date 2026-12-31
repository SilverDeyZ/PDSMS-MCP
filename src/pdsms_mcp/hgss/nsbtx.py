"""Pure-Python Nitro 3D NSBTX (BTX0/TEX0) texture & palette directory reader."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError


def read_nns_dict(buf: bytes, off: int) -> list[tuple[str, bytes]]:
    """Read a standard NNS G3D ResDict returning [(name, entry_bytes), ...]."""
    if off + 8 > len(buf):
        raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, f"NNS dict header out of bounds at 0x{off:x}")
    _rev, count, _size_dict, _unk, ofs_data = struct.unpack_from("<BBHHH", buf, off)
    data_start = off + ofs_data
    if data_start + 4 > len(buf):
        raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, f"NNS dict data out of bounds at 0x{data_start:x}")
    unit_size, ofs_names = struct.unpack_from("<HH", buf, data_start)
    entries: list[tuple[str, bytes]] = []
    for i in range(count):
        e_start = data_start + 4 + i * unit_size
        n_start = data_start + ofs_names + i * 16
        if e_start + unit_size > len(buf) or n_start + 16 > len(buf):
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, f"NNS dict entry {i} out of bounds")
        raw_entry = buf[e_start : e_start + unit_size]
        name = buf[n_start : n_start + 16].split(b"\x00", 1)[0].decode("ascii", errors="replace")
        entries.append((name, raw_entry))
    return entries


@dataclass(frozen=True)
class NsbtxIndex:
    texture_names: list[str]
    palette_names: list[str]

    @property
    def texture_set(self) -> set[str]:
        return set(self.texture_names)

    @property
    def palette_set(self) -> set[str]:
        return set(self.palette_names)

    @classmethod
    def from_bytes(cls, data: bytes) -> NsbtxIndex:
        if len(data) < 20 or data[:4] not in (b"BTX0", b"BMD0"):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Invalid NSBTX/BMD0 magic: {data[:4]!r}",
            )
        n_blocks = struct.unpack_from("<H", data, 14)[0]
        tex_off: int | None = None
        for b in range(n_blocks):
            bo = struct.unpack_from("<I", data, 16 + b * 4)[0]
            if bo + 8 <= len(data) and data[bo : bo + 4] == b"TEX0":
                tex_off = bo
                break
        if tex_off is None:
            return cls(texture_names=[], palette_names=[])
        tex_dict_rel = struct.unpack_from("<H", data, tex_off + 14)[0]
        pal_dict_rel = struct.unpack_from("<H", data, tex_off + 52)[0]
        tex_entries = read_nns_dict(data, tex_off + tex_dict_rel)
        pal_entries = read_nns_dict(data, tex_off + pal_dict_rel)
        return cls(
            texture_names=[n for n, _ in tex_entries],
            palette_names=[n for n, _ in pal_entries],
        )
