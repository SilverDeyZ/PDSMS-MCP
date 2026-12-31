"""Pure-Python Nitro 3D NSBTX (BTX0/TEX0) reader & NNS G3D Patricia ResDict codec."""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.models import ErrorCode, PdsmsError


def _get_name_bit(name_bytes: bytes, ref_bit: int) -> int:
    byte_idx = ref_bit >> 3
    if byte_idx >= len(name_bytes):
        return 0
    return (name_bytes[byte_idx] >> (ref_bit & 7)) & 1


def _highest_differing_bit(a: bytes, b: bytes) -> int:
    max_len = max(len(a), len(b))
    for i in range(max_len - 1, -1, -1):
        av = a[i] if i < len(a) else 0
        bv = b[i] if i < len(b) else 0
        if av != bv:
            diff = av ^ bv
            return i * 8 + (diff.bit_length() - 1)
    return 0


def build_nns_dict(entries: list[tuple[str, bytes]]) -> bytes:
    """Build a valid NNS G3D ResDict with a genuine pre-order Patricia trie.

    The generated Patricia tree is functionally identical to NITRO SDK g3dcvtr /
    Nintendo DS runtime `NNS_G3dGetResDataByName` and is self-verified via
    `patricia_lookup_nns_dict` for every entry.
    """
    count = len(entries)
    if count == 0:
        # Empty dictionary: rev=0, count=0, sizeDict=16, unk=8, ofsData=12, root node(4B), unit=4, ofsNames=4
        return struct.pack("<BBHHHBBBBHH", 0, 0, 16, 8, 12, 0x7F, 0, 0, 0, 4, 4)

    unit_size = len(entries[0][1])
    for name, raw in entries:
        if len(raw) != unit_size:
            raise ValueError(f"Inconsistent ResDict entry size for {name!r}: {len(raw)} != {unit_size}")
    names = [n for n, _ in entries]
    if len(set(names)) != len(names):
        raise ValueError(f"Duplicate keys in NNS ResDict: {names}")
    name_bytes = [n.encode("ascii")[:16] for n in names]

    # Build Patricia tree: node = [ref_bit, left, right, idx_entry]
    nodes: list[list[int]] = [[0x7F, 0, 0, 0]]
    for e_idx, nb in enumerate(name_bytes):
        # 1. Search to leaf (back-edge where ref_bit stops decreasing)
        cur = 0
        nxt = nodes[0][1]
        while nodes[cur][0] > nodes[nxt][0]:
            cur = nxt
            nxt = nodes[nxt][2] if _get_name_bit(nb, nodes[nxt][0]) else nodes[nxt][1]
        leaf_bytes = b"" if nxt == 0 else name_bytes[nodes[nxt][3]]
        r = _highest_differing_bit(nb, leaf_bytes)

        # 2. Descend to splice point
        cur = 0
        nxt = nodes[0][1]
        while nodes[cur][0] > nodes[nxt][0] and nodes[nxt][0] > r:
            cur = nxt
            nxt = nodes[nxt][2] if _get_name_bit(nb, nodes[nxt][0]) else nodes[nxt][1]

        # 3. Insert new node
        new_idx = len(nodes)
        if _get_name_bit(nb, r):
            nn = [r, nxt, new_idx, e_idx]
        else:
            nn = [r, new_idx, nxt, e_idx]
        if nodes[cur][1] == nxt:
            nodes[cur][1] = new_idx
        else:
            nodes[cur][2] = new_idx
        nodes.append(nn)

    # 4. Pre-order DFS node renumbering (matching NITRO g3dcvtr layout)
    n_nodes = len(nodes)
    new_index = [-1] * n_nodes
    new_index[0] = 0
    counter = [1]

    def dfs(u: int) -> None:
        lc, rc = nodes[u][1], nodes[u][2]
        if nodes[lc][0] < nodes[u][0] and new_index[lc] < 0:
            new_index[lc] = counter[0]
            counter[0] += 1
            dfs(lc)
        if nodes[rc][0] < nodes[u][0] and new_index[rc] < 0:
            new_index[rc] = counter[0]
            counter[0] += 1
            dfs(rc)

    dfs(0)
    reordered: list[list[int]] = [[0, 0, 0, 0] for _ in range(n_nodes)]
    for old_i, src in enumerate(nodes):
        ni = new_index[old_i] if new_index[old_i] >= 0 else old_i
        nl = new_index[src[1]] if new_index[src[1]] >= 0 else src[1]
        nr = new_index[src[2]] if new_index[src[2]] >= 0 else src[2]
        reordered[ni] = [src[0], nl, nr, src[3]]

    ofs_data = 12 + 4 * count
    ofs_names = 4 + count * unit_size
    size_dict = ofs_data + ofs_names + 16 * count

    out = bytearray()
    out.extend(struct.pack("<BBHHH", 0, count, size_dict, 8, ofs_data))
    for ref_bit, left, right, idx_entry in reordered:
        out.extend(struct.pack("<BBBB", ref_bit, left, right, idx_entry))
    out.extend(struct.pack("<HH", unit_size, ofs_names))
    for _, raw in entries:
        out.extend(raw)
    for nb in name_bytes:
        out.extend(nb.ljust(16, b"\x00"))

    built = bytes(out)
    # Self-verify every entry via authentic DS Patricia traversal
    for idx, name in enumerate(names):
        if patricia_lookup_nns_dict(built, 0, name) != idx:
            raise PdsmsError(
                ErrorCode.INVALID_OPERATION,
                f"NNS Patricia ResDict self-verification failed for key {name!r}",
            )
    return built


def patricia_lookup_nns_dict(buf: bytes, off: int, name: str) -> int:
    """Perform an exact Nintendo DS runtime Patricia trie lookup on an NNS ResDict.

    Returns entry index (0..count-1) on match, or -1 if not found.
    """
    _rev, count, _size_dict, _unk, ofs_data = struct.unpack_from("<BBHHH", buf, off)
    if count == 0:
        return -1
    nodes = [struct.unpack_from("<BBBB", buf, off + 8 + i * 4) for i in range(count + 1)]
    key = name.encode("ascii")[:16]
    cur = 0
    nxt = nodes[0][1]
    steps = 0
    while nodes[cur][0] > nodes[nxt][0]:
        cur = nxt
        nxt = nodes[nxt][2] if _get_name_bit(key, nodes[nxt][0]) else nodes[nxt][1]
        steps += 1
        if steps > count + 2:
            return -1
    e_idx = nodes[nxt][3]
    if e_idx >= count:
        return -1
    data_start = off + ofs_data
    _unit_size, ofs_names = struct.unpack_from("<HH", buf, data_start)
    n_start = data_start + ofs_names + e_idx * 16
    stored = buf[n_start : n_start + 16].split(b"\x00", 1)[0].decode("ascii", errors="replace")
    return e_idx if stored == name else -1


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
