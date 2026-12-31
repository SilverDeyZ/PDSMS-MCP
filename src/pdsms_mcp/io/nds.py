"""Read-only Nintendo DS ROM reader with ARM9 BLZ decompression."""

from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path

from pdsms_mcp.models import ErrorCode, PdsmsError


def blz_decompress(buf: bytes, arm9_ram_base: int = 0x02000000) -> bytes:
    """Decompress a Nintendo DS BLZ-compressed ARM9 binary cleanly in memory."""
    sig = b"\x21\x06\xc0\xde\xde\xc0\x06\x21"
    idx = buf.find(sig)
    if idx < 8:
        return buf
    comp_end = struct.unpack_from("<I", buf, idx - 0x08)[0]
    if comp_end == 0 or comp_end <= arm9_ram_base:
        return buf
    comp_len = comp_end - arm9_ram_base
    if comp_len > len(buf) or comp_len < 8:
        return buf
    extra_size = struct.unpack_from("<I", buf, comp_len - 4)[0]
    header_size = buf[comp_len - 5]
    top_size = struct.unpack_from("<I", buf, comp_len - 8)[0] & 0x00FFFFFF
    if header_size < 8 or top_size > comp_len:
        return buf
    out_len = comp_len + extra_size
    out = bytearray(out_len)
    start_src = comp_len - top_size
    out[:start_src] = buf[:start_src]
    src = comp_len - header_size
    dst = out_len
    while src > start_src:
        src -= 1
        flags = buf[src]
        for bit in range(8):
            if src <= start_src:
                break
            if (flags & (0x80 >> bit)) == 0:
                src -= 1
                dst -= 1
                out[dst] = buf[src]
            else:
                src -= 2
                v = struct.unpack_from("<H", buf, src)[0]
                length = ((v >> 12) & 0xF) + 3
                disp = (v & 0xFFF) + 3
                for _ in range(length):
                    dst -= 1
                    out[dst] = out[dst + disp]
    return bytes(out) + buf[comp_len:]


class NdsRom:
    """Strictly read-only NDS ROM container reader (never mutates the source ROM)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).resolve()
        if not self.path.is_file():
            raise PdsmsError(
                ErrorCode.NOT_FOUND,
                f"ROM file not found: {self.path}",
            )
        self._data = self.path.read_bytes()
        if len(self._data) < 0x200:
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"File too small to be an NDS ROM ({len(self._data)} bytes)",
            )
        self.sha256 = hashlib.sha256(self._data).hexdigest()
        self.crc32 = f"{zlib.crc32(self._data) & 0xFFFFFFFF:08X}"

        self.title = self._data[0:12].decode("ascii", errors="replace").rstrip("\x00")
        self.game_code = self._data[12:16].decode("ascii", errors="replace")
        self.maker_code = self._data[16:18].decode("ascii", errors="replace")
        self.rom_version = self._data[0x1E]

        self.arm9_off, self.arm9_entry, self.arm9_load, self.arm9_size = (
            struct.unpack_from("<4I", self._data, 0x20)
        )
        self.fnt_off, self.fnt_size, self.fat_off, self.fat_size = (
            struct.unpack_from("<4I", self._data, 0x40)
        )
        if self.fat_off + self.fat_size > len(self._data) or self.fnt_off + self.fnt_size > len(self._data):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                "Invalid NDS FNT/FAT header bounds",
            )
        fat_count = self.fat_size // 8
        self._fat: list[tuple[int, int]] = [
            struct.unpack_from("<2I", self._data, self.fat_off + i * 8)
            for i in range(fat_count)
        ]
        self._files: dict[str, int] = self._parse_fnt(
            self._data[self.fnt_off : self.fnt_off + self.fnt_size]
        )
        self._arm9_decompressed: bytes | None = None

    @staticmethod
    def _parse_fnt(fnt: bytes) -> dict[str, int]:
        files: dict[str, int] = {}

        def walk_dir(dir_id: int, prefix: str) -> None:
            idx = dir_id & 0xFFF
            if idx * 8 + 8 > len(fnt):
                return
            sub_off, first_fid, _ = struct.unpack_from("<IHH", fnt, idx * 8)
            pos = sub_off
            fid = first_fid
            while pos < len(fnt):
                ctrl = fnt[pos]
                pos += 1
                if ctrl == 0:
                    break
                length = ctrl & 0x7F
                name = fnt[pos : pos + length].decode("ascii", errors="replace")
                pos += length
                if ctrl & 0x80:
                    sub_dir_id = struct.unpack_from("<H", fnt, pos)[0]
                    pos += 2
                    walk_dir(sub_dir_id, f"{prefix}{name}/")
                else:
                    files[f"{prefix}{name}"] = fid
                    fid += 1

        walk_dir(0xF000, "")
        return files

    @property
    def file_paths(self) -> set[str]:
        return set(self._files.keys())

    def has_file(self, archive_path: str) -> bool:
        return archive_path in self._files

    def read_file(self, archive_path: str) -> bytes:
        fid = self._files.get(archive_path)
        if fid is None or fid >= len(self._fat):
            raise PdsmsError(
                ErrorCode.NOT_FOUND,
                f"Archive {archive_path!r} not found in ROM",
            )
        start, end = self._fat[fid]
        if start > end or end > len(self._data):
            raise PdsmsError(
                ErrorCode.PROFILE_UNSUPPORTED,
                f"Corrupt FAT bounds for {archive_path!r}: ({start}, {end})",
            )
        return self._data[start:end]

    def read_arm9(self, *, decompress: bool = True) -> bytes:
        raw = self._data[self.arm9_off : self.arm9_off + self.arm9_size]
        if not decompress:
            return raw
        if self._arm9_decompressed is None:
            self._arm9_decompressed = blz_decompress(raw, arm9_ram_base=self.arm9_load)
        return self._arm9_decompressed

    def is_hg_engine_rom(self) -> bool:
        """Heuristic check for hg-engine built ROMs (extra overlays or custom files)."""
        # Vanilla HG US has 129 overlays (FAT count 513). hg-engine adds overlays/entries.
        return len(self._fat) > 513 or self.has_file("a/0/0/0") and self.crc32 != "C180A0E9"
