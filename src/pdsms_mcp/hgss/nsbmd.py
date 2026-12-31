"""Pure-Python lossless Nitro 3D NSBMD (BMD0/MDL0) inspector, grass appender, and egrass injector.

Supports TWO lossless native edit paths:
1. `append_grass_quads_to_nsbmd`: chunk already has a native `egrass` shape -> appends GX quads
   directly to that shape's display list, preserving all other shapes/materials/nodes/SBC verbatim.
2. `inject_egrass_material_and_shape`: chunk has NO `egrass` material/shape yet (e.g. Cherrygrove
   City, New Bark Town, Route 46 Chunk 113), while its AreaData map tileset (`BTX0`) contains
   `egrass` + `egrass_pl` -> surgically injects a donor `egrass` ResMatData, rebuilds NNS Patricia
   ResDicts (`mat`, `tex_to_mat`, `pal_to_mat`, `shp`), inserts `MAT + SHP` into `SBC` before
   `SCALEUP`/`RET`, appends the new `egrass` shape GX display list, and preserves 100% of existing
   nodes, existing `ResMatData`, and existing shape display lists byte-for-byte.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.hgss.nsbtx import (
    NsbtxIndex,
    build_nns_dict,
    patricia_lookup_nns_dict,
    read_nns_dict,
)
from pdsms_mcp.models import ErrorCode, PdsmsError

# Verified canonical 44-byte HeartGold US `egrass` ResMatData (identical across
# Route 29 Chunk 1 Area 2, Route 30 Chunk 6 Area 2, and Route 46 Chunk 114 Area 9).
CANONICAL_HGSS_EGRASS_MAT_DATA = bytes.fromhex(
    "00002c0039e7ff7f0000000081801f00fff81f3f00000300ffffffff0000ce1f100010000010000000100000"
)

# Nitro 3D GX GPU command parameter word counts
GX_CMD_PARAMS: dict[int, int] = {
    0x00: 0,  # NOP
    0x10: 1,  # MTX_MODE
    0x11: 0,  # MTX_PUSH
    0x12: 1,  # MTX_POP
    0x13: 1,  # MTX_STORE
    0x14: 1,  # MTX_RESTORE
    0x15: 0,  # MTX_IDENTITY
    0x16: 16, # MTX_LOAD_4x4
    0x17: 12, # MTX_LOAD_4x3
    0x18: 16, # MTX_MULT_4x4
    0x19: 12, # MTX_MULT_4x3
    0x1A: 9,  # MTX_MULT_3x3
    0x1B: 3,  # MTX_SCALE
    0x1C: 3,  # MTX_TRANS
    0x20: 1,  # COLOR
    0x21: 1,  # NORMAL
    0x22: 1,  # TEXCOORD
    0x23: 2,  # VTX_16
    0x24: 1,  # VTX_10
    0x25: 1,  # VTX_XY
    0x26: 1,  # VTX_XZ
    0x27: 1,  # VTX_YZ
    0x28: 1,  # VTX_DIFF
    0x29: 1,  # POLYGON_ATTR
    0x2A: 1,  # TEXIMAGE_PARAM
    0x2B: 1,  # PLTT_BASE
    0x30: 1,  # DIF_AMB
    0x31: 1,  # SPE_EMI
    0x32: 1,  # LIGHT_VECTOR
    0x33: 1,  # LIGHT_COLOR
    0x34: 32, # SHININESS
    0x40: 1,  # BEGIN_VTXS
    0x41: 0,  # END_VTXS
    0x50: 1,  # SWAP_BUFFERS
    0x60: 1,  # VIEWPORT
    0x70: 3,  # BOX_TEST
    0x71: 2,  # POS_TEST
    0x72: 1,  # VEC_TEST
}


def pack_gx_commands(cmds: list[tuple[int, list[int]]]) -> bytes:
    """Pack a sequence of (opcode, [u32_param, ...]) into 4-byte-aligned Nitro 3D GX bytecode."""
    out = bytearray()
    i = 0
    while i < len(cmds):
        chunk = cmds[i : i + 4]
        i += 4
        opcodes = [c[0] for c in chunk] + [0] * (4 - len(chunk))
        out.extend(bytes(opcodes))
        for _, params in chunk:
            for p in params:
                out.extend(struct.pack("<I", p & 0xFFFFFFFF))
    return bytes(out)


def _fx16_from_model(val_model: float, pos_scale: float) -> int:
    v = int(round(val_model / pos_scale * 4096.0))
    if not (-32768 <= v <= 32767):
        raise PdsmsError(
            ErrorCode.OUT_OF_BOUNDS,
            f"Vertex coordinate {val_model} overflows s16 for pos_scale={pos_scale} (raw={v})",
        )
    return v & 0xFFFF


def _pack_vtx16(x: float, y: float, z: float, pos_scale: float) -> tuple[int, list[int]]:
    rx = _fx16_from_model(x, pos_scale)
    ry = _fx16_from_model(y, pos_scale)
    rz = _fx16_from_model(z, pos_scale)
    return (0x23, [rx | (ry << 16), rz])


def _pack_texcoord(s_texels: float, t_texels: float) -> tuple[int, list[int]]:
    rs = int(round(s_texels * 16.0)) & 0xFFFF
    rt = int(round(t_texels * 16.0)) & 0xFFFF
    return (0x22, [rs | (rt << 16)])


@dataclass(frozen=True)
class NsbmdMaterial:
    index: int
    name: str
    texture_name: str | None
    palette_name: str | None


@dataclass(frozen=True)
class NsbmdShape:
    index: int
    name: str
    header_offset: int
    dl_offset_abs: int
    dl_size: int
    material_index: int | None
    material_name: str | None


@dataclass(frozen=True)
class NsbmdDocument:
    """Parsed metadata and exact byte offsets of a BMD0/MDL0 primary model."""

    raw: bytes
    file_size: int
    n_blocks: int
    mdl0_offset: int
    mdl0_size: int
    model_name: str
    model_offset: int
    model_size: int
    ofs_sbc: int
    ofs_mat: int
    ofs_shp: int
    ofs_evp: int
    n_nodes: int
    n_materials: int
    n_shapes: int
    pos_scale: float
    num_vertices: int
    num_polygons: int
    num_triangles: int
    num_quads: int
    bbox_min: tuple[float, float, float]
    bbox_max: tuple[float, float, float]
    materials: list[NsbmdMaterial]
    shapes: list[NsbmdShape]
    embedded_textures: NsbtxIndex | None

    @property
    def texture_names(self) -> list[str]:
        return sorted({m.texture_name for m in self.materials if m.texture_name})

    @property
    def palette_names(self) -> list[str]:
        return sorted({m.palette_name for m in self.materials if m.palette_name})

    def find_grass_shape(self) -> NsbmdShape | None:
        """Locate the native encounter tall-grass shape (material 'egrass' or texture 'egrass')."""
        mat_by_idx = {m.index: m for m in self.materials}
        for s in self.shapes:
            if s.material_name == "egrass":
                return s
            if s.material_index is not None:
                mat = mat_by_idx.get(s.material_index)
                if mat and (mat.name == "egrass" or mat.texture_name == "egrass"):
                    return s
        return None

    def extract_material_raw_data(self, material_name: str) -> bytes | None:
        """Extract the verbatim ResMatData bytes for material_name from this BMD0."""
        mat_base = self.model_offset + self.ofs_mat
        mat_dict = read_nns_dict(self.raw, mat_base + 4)
        for name, raw_off in mat_dict:
            if name == material_name:
                rel = struct.unpack("<I", raw_off)[0]
                abs_off = mat_base + rel
                _tag, size_field = struct.unpack_from("<HH", self.raw, abs_off)
                if size_field < 44 or abs_off + size_field > self.model_offset + self.ofs_shp:
                    return None
                return self.raw[abs_off : abs_off + size_field]
        return None

    def decode_shape_quads(self, shape_index: int) -> list[list[tuple[float, float, float]]]:
        """Decode vertex primitives (quads/triangles) in model space from a Shape's GX display list."""
        shp = self.shapes[shape_index]
        dl = self.raw[shp.dl_offset_abs : shp.dl_offset_abs + shp.dl_size]
        pos = 0
        cur_x = cur_y = cur_z = 0.0
        scale = self.pos_scale / 4096.0
        prim_type: int | None = None
        cur_verts: list[tuple[float, float, float]] = []
        prims: list[list[tuple[float, float, float]]] = []

        def s16(v: int) -> int:
            return v - 65536 if v >= 32768 else v

        def s10(v: int) -> int:
            return v - 1024 if v >= 512 else v

        def flush_prim() -> None:
            nonlocal cur_verts
            if prim_type == 1:  # GL_QUADS
                for k in range(0, len(cur_verts) - 3, 4):
                    prims.append(cur_verts[k : k + 4])
            elif prim_type == 0:  # GL_TRIANGLES
                for k in range(0, len(cur_verts) - 2, 3):
                    prims.append(cur_verts[k : k + 3])
            elif prim_type == 3:  # GL_QUAD_STRIP
                for k in range(0, len(cur_verts) - 3, 2):
                    prims.append([cur_verts[k], cur_verts[k + 1], cur_verts[k + 3], cur_verts[k + 2]])
            elif prim_type == 2:  # GL_TRIANGLE_STRIP
                for k in range(len(cur_verts) - 2):
                    if k % 2 == 0:
                        prims.append([cur_verts[k], cur_verts[k + 1], cur_verts[k + 2]])
                    else:
                        prims.append([cur_verts[k + 1], cur_verts[k], cur_verts[k + 2]])
            cur_verts = []

        while pos + 4 <= len(dl):
            cbytes = dl[pos : pos + 4]
            pos += 4
            for c in cbytes:
                np = GX_CMD_PARAMS.get(c)
                if np is None or pos + np * 4 > len(dl):
                    pos = len(dl)
                    break
                params = [struct.unpack_from("<I", dl, pos + i * 4)[0] for i in range(np)]
                pos += np * 4
                if c == 0x40:  # BEGIN_VTXS
                    flush_prim()
                    prim_type = params[0] & 3
                elif c == 0x41:  # END_VTXS
                    flush_prim()
                    prim_type = None
                elif c == 0x23:  # VTX_16
                    cur_x = s16(params[0] & 0xFFFF) * scale
                    cur_y = s16((params[0] >> 16) & 0xFFFF) * scale
                    cur_z = s16(params[1] & 0xFFFF) * scale
                    cur_verts.append((cur_x, cur_y, cur_z))
                elif c == 0x24:  # VTX_10 (shifted left 6 bits to 16-bit)
                    p = params[0]
                    cur_x = (s10(p & 0x3FF) << 6) * scale
                    cur_y = (s10((p >> 10) & 0x3FF) << 6) * scale
                    cur_z = (s10((p >> 20) & 0x3FF) << 6) * scale
                    cur_verts.append((cur_x, cur_y, cur_z))
                elif c == 0x25:  # VTX_XY
                    cur_x = s16(params[0] & 0xFFFF) * scale
                    cur_y = s16((params[0] >> 16) & 0xFFFF) * scale
                    cur_verts.append((cur_x, cur_y, cur_z))
                elif c == 0x26:  # VTX_XZ
                    cur_x = s16(params[0] & 0xFFFF) * scale
                    cur_z = s16((params[0] >> 16) & 0xFFFF) * scale
                    cur_verts.append((cur_x, cur_y, cur_z))
                elif c == 0x27:  # VTX_YZ
                    cur_y = s16(params[0] & 0xFFFF) * scale
                    cur_z = s16((params[0] >> 16) & 0xFFFF) * scale
                    cur_verts.append((cur_x, cur_y, cur_z))
                elif c == 0x28:  # VTX_DIFF
                    p = params[0]
                    cur_x += s10(p & 0x3FF) * scale
                    cur_y += s10((p >> 10) & 0x3FF) * scale
                    cur_z += s10((p >> 20) & 0x3FF) * scale
                    cur_verts.append((cur_x, cur_y, cur_z))
        flush_prim()
        return prims

    @classmethod
    def from_bytes(cls, data: bytes) -> NsbmdDocument:
        if len(data) < 20 or data[:4] != b"BMD0":
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, f"Invalid BMD0 magic: {data[:4]!r}")
        _magic, _bom, _ver, fsize, _hsize, nblocks = struct.unpack_from("<4sHHIHH", data, 0)
        mdl_off: int | None = None
        for b in range(nblocks):
            bo = struct.unpack_from("<I", data, 16 + b * 4)[0]
            if bo + 8 <= len(data) and data[bo : bo + 4] == b"MDL0":
                mdl_off = bo
                break
        if mdl_off is None:
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "BMD0 contains no MDL0 block")
        mdl_size = struct.unpack_from("<I", data, mdl_off + 4)[0]

        models = read_nns_dict(data, mdl_off + 8)
        if not models:
            raise PdsmsError(ErrorCode.PROFILE_UNSUPPORTED, "MDL0 has 0 models")
        m_name, m_entry = models[0]
        m_rel = struct.unpack("<I", m_entry)[0]
        m_off = mdl_off + m_rel

        m_size, ofs_sbc, ofs_mat, ofs_shp, ofs_evp = struct.unpack_from("<5I", data, m_off)
        _sbc_type, _srule, _tmode, n_nodes, n_mats, n_shps, _unused = struct.unpack_from(
            "<7B", data, m_off + 20
        )
        pos_scale_fx = struct.unpack_from("<i", data, m_off + 28)[0]
        pos_scale = pos_scale_fx / 4096.0 if pos_scale_fx else 1.0
        n_vtx, n_poly, n_tri, n_quad = struct.unpack_from("<4H", data, m_off + 36)
        bx0, by0, bz0, bxw, byh, bzd = struct.unpack_from("<6h", data, m_off + 44)
        box_scale_fx = struct.unpack_from("<i", data, m_off + 56)[0]
        bscale = (box_scale_fx / 4096.0) / 4096.0 if box_scale_fx else pos_scale / 4096.0
        bbox_min = (bx0 * bscale, by0 * bscale, bz0 * bscale)
        bbox_max = ((bx0 + bxw) * bscale, (by0 + byh) * bscale, (bz0 + bzd) * bscale)

        mat_base = m_off + ofs_mat
        ofs_tex_dict, ofs_pal_dict = struct.unpack_from("<HH", data, mat_base)
        mat_dict = read_nns_dict(data, mat_base + 4)
        tex_to_mat = read_nns_dict(data, mat_base + ofs_tex_dict) if ofs_tex_dict else []
        pal_to_mat = read_nns_dict(data, mat_base + ofs_pal_dict) if ofs_pal_dict else []

        mat_tex: dict[int, str] = {}
        for tname, traw in tex_to_mat:
            ofs_list, num_m, _bound = struct.unpack("<HBB", traw)
            for mid in data[mat_base + ofs_list : mat_base + ofs_list + num_m]:
                mat_tex[mid] = tname

        mat_pal: dict[int, str] = {}
        for pname, praw in pal_to_mat:
            ofs_list, num_m, _bound = struct.unpack("<HBB", praw)
            for mid in data[mat_base + ofs_list : mat_base + ofs_list + num_m]:
                mat_pal[mid] = pname

        materials = [
            NsbmdMaterial(
                index=i,
                name=name,
                texture_name=mat_tex.get(i),
                palette_name=mat_pal.get(i),
            )
            for i, (name, _) in enumerate(mat_dict)
        ]

        shp_to_mat = _parse_sbc_shape_materials(data[m_off + ofs_sbc : m_off + ofs_mat])

        shp_base = m_off + ofs_shp
        shp_dict = read_nns_dict(data, shp_base)
        shapes: list[NsbmdShape] = []
        for i, (sname, sraw) in enumerate(shp_dict):
            srel = struct.unpack("<I", sraw)[0]
            soff = shp_base + srel
            _tag, _ssz, _flags, ofs_dl, size_dl = struct.unpack_from("<HHIII", data, soff)
            mid = shp_to_mat.get(i)
            mname = materials[mid].name if (mid is not None and mid < len(materials)) else None
            shapes.append(
                NsbmdShape(
                    index=i,
                    name=sname,
                    header_offset=soff,
                    dl_offset_abs=soff + ofs_dl,
                    dl_size=size_dl,
                    material_index=mid,
                    material_name=mname,
                )
            )

        emb_tex = NsbtxIndex.from_bytes(data) if nblocks > 1 else None
        return cls(
            raw=data,
            file_size=fsize,
            n_blocks=nblocks,
            mdl0_offset=mdl_off,
            mdl0_size=mdl_size,
            model_name=m_name,
            model_offset=m_off,
            model_size=m_size,
            ofs_sbc=ofs_sbc,
            ofs_mat=ofs_mat,
            ofs_shp=ofs_shp,
            ofs_evp=ofs_evp,
            n_nodes=n_nodes,
            n_materials=n_mats,
            n_shapes=n_shps,
            pos_scale=pos_scale,
            num_vertices=n_vtx,
            num_polygons=n_poly,
            num_triangles=n_tri,
            num_quads=n_quad,
            bbox_min=bbox_min,
            bbox_max=bbox_max,
            materials=materials,
            shapes=shapes,
            embedded_textures=emb_tex,
        )


def _walk_sbc_commands(sbc: bytes) -> list[tuple[int, int, int, bytes]]:
    """Parse SBC bytecode into [(offset, op, opt, raw_cmd_bytes), ...] stopping at RET (0x01)."""
    out: list[tuple[int, int, int, bytes]] = []
    pos = 0
    n = len(sbc)
    while pos < n:
        start = pos
        op_full = sbc[pos]
        op = op_full & 0x1F
        opt = (op_full >> 5) & 0x07
        pos += 1
        if op == 0x00:  # NOP
            pass
        elif op == 0x01:  # RET
            out.append((start, op, opt, sbc[start:pos]))
            break
        elif op == 0x02:  # NODE
            pos += 2
        elif op == 0x03:  # MTX
            pos += 1
        elif op == 0x04:  # MAT
            pos += 1
        elif op == 0x05:  # SHP
            pos += 1
        elif op == 0x06:  # NODEDESC
            pos += 3 + (1 if opt & 1 else 0) + (1 if opt & 2 else 0)
        elif op in (0x07, 0x08):  # BB / BBY
            pos += 1 + (1 if opt & 1 else 0) + (1 if opt & 2 else 0)
        elif op == 0x09:  # NODEMIX
            if pos + 2 <= n:
                cnt = sbc[pos + 1]
                pos += 2 + cnt * 3
            else:
                break
        elif op == 0x0A:  # CALLDL
            pos += 8
        elif op == 0x0B:  # POSSCALE (SCALEDOWN / SCALEUP)
            pass
        elif op in (0x0C, 0x0D):  # ENVMAP / PRJMAP
            pos += 2
        else:
            break
        if pos > n:
            break
        out.append((start, op, opt, sbc[start:pos]))
    return out


def _parse_sbc_shape_materials(sbc: bytes) -> dict[int, int]:
    """Walk Nitro G3D SBC bytecode and record active MAT id for each SHP draw command."""
    shp_to_mat: dict[int, int] = {}
    cur_mat: int | None = None
    for _off, op, _opt, raw in _walk_sbc_commands(sbc):
        if op == 0x04 and len(raw) >= 2:
            cur_mat = raw[1]
        elif op == 0x05 and len(raw) >= 2 and cur_mat is not None:
            shp_to_mat[raw[1]] = cur_mat
    return shp_to_mat


def _merge_cells_to_rectangles(cells: list[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    """Canonically merge a sorted set of local (lx, lz) cells into minimal axis-aligned rectangles."""
    remaining = set(cells)
    rects: list[tuple[int, int, int, int]] = []
    while remaining:
        lz0, lx0 = min((z, x) for x, z in remaining)
        lx1 = lx0
        while (lx1 + 1, lz0) in remaining:
            lx1 += 1
        lz1 = lz0
        while all((x, lz1 + 1) in remaining for x in range(lx0, lx1 + 1)):
            lz1 += 1
        for z in range(lz0, lz1 + 1):
            for x in range(lx0, lx1 + 1):
                remaining.remove((x, z))
        rects.append((lx0, lz0, lx1, lz1))
    return rects


def _build_egrass_gx_dl(
    rects: list[tuple[int, int, int, int]],
    *,
    ground_height_model: float,
    pos_scale: float,
    y_offset: float = 2.0,
    z_offset: float = 2.0,
    close_prior: bool = False,
) -> bytes:
    """Build Nitro 3D GX display list bytecode for native HeartGold `egrass` quads."""
    y = ground_height_model + y_offset
    gx_cmds: list[tuple[int, list[int]]] = []
    if close_prior:
        gx_cmds.append((0x41, []))  # END_VTXS
    gx_cmds.extend(
        [
            (0x40, [1]),           # BEGIN_VTXS(1 = GL_QUADS)
            (0x21, [0x0007FC00]),  # NORMAL(0, +511/512, 0)
        ]
    )
    for lx0, lz0, lx1, lz1 in rects:
        x0 = lx0 * 16.0 - 256.0
        x1 = (lx1 + 1) * 16.0 - 256.0
        z0 = lz0 * 16.0 - 256.0 + z_offset
        z1 = (lz1 + 1) * 16.0 - 256.0 + z_offset
        s1 = (lx1 - lx0 + 1) * 16.0
        t1 = (lz1 - lz0 + 1) * 16.0
        gx_cmds.extend(
            [
                _pack_texcoord(0.0, t1),
                _pack_vtx16(x0, y, z1, pos_scale),
                _pack_texcoord(s1, t1),
                _pack_vtx16(x1, y, z1, pos_scale),
                _pack_texcoord(s1, 0.0),
                _pack_vtx16(x1, y, z0, pos_scale),
                _pack_texcoord(0.0, 0.0),
                _pack_vtx16(x0, y, z0, pos_scale),
            ]
        )
    gx_cmds.append((0x41, []))  # END_VTXS
    return pack_gx_commands(gx_cmds)


def _pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data if rem == 0 else data + (b"\x00" * (4 - rem))


def inject_egrass_material_and_shape(
    bmd_bytes: bytes,
    *,
    local_cells: list[tuple[int, int]],
    ground_height_model: float,
    donor_mat_data: bytes = CANONICAL_HGSS_EGRASS_MAT_DATA,
    material_name: str = "egrass",
    texture_name: str = "egrass",
    palette_name: str = "egrass_pl",
    y_offset: float = 2.0,
    z_offset: float = 2.0,
    display_list: bytes | None = None,
    display_quad_count: int | None = None,
) -> tuple[bytes, dict[str, object]]:
    """Surgically inject a new `egrass` material, shape, Patricia ResDicts, and SBC draw pair.

    Used when a chunk's BMD0 has NO existing `egrass` shape (e.g. Cherrygrove City Chunk 5,
    New Bark Town Chunk 0, Route 46 Chunk 113) while its AreaData BTX0 provides `egrass` + `egrass_pl`.
    Preserves 100% of existing nodes, existing ResMatData blobs, and existing shape display lists.
    """
    if not local_cells and display_list is None:
        return bmd_bytes, {"injected": False, "added_quads": 0, "added_verts": 0, "delta_bytes": 0}
    if display_list is not None:
        if not display_quad_count or len(display_list) % 4:
            raise PdsmsError(ErrorCode.INVALID_OPERATION, "Invalid authored quad display list")

    doc = NsbmdDocument.from_bytes(bmd_bytes)
    if display_list is None and doc.find_grass_shape() is not None:
        return append_grass_quads_to_nsbmd(
            bmd_bytes,
            local_cells=local_cells,
            ground_height_model=ground_height_model,
            y_offset=y_offset,
            z_offset=z_offset,
        )

    if doc.n_nodes != 1:
        raise PdsmsError(
            ErrorCode.MODEL_BACKEND_UNVERIFIED,
            f"Multi-node chunk injection not verified (n_nodes={doc.n_nodes})",
        )
    if doc.n_materials >= 255 or doc.n_shapes >= 255:
        raise PdsmsError(
            ErrorCode.BUDGET_EXCEEDED,
            f"Material ({doc.n_materials}) or shape ({doc.n_shapes}) count at u8 limit (255)",
        )
    if len(donor_mat_data) < 44 or len(donor_mat_data) % 4 != 0:
        raise PdsmsError(
            ErrorCode.INVALID_OPERATION,
            f"Invalid donor ResMatData length: {len(donor_mat_data)}",
        )

    # Verify model is the sole model in MDL0 (true for all HGSS terrain chunks)
    mdl_models = read_nns_dict(bmd_bytes, doc.mdl0_offset + 8)
    if len(mdl_models) != 1:
        raise PdsmsError(
            ErrorCode.MODEL_BACKEND_UNVERIFIED,
            f"Expected 1 model in MDL0, found {len(mdl_models)}",
        )

    # 1. Build new SBC inserting MAT(new_mat_idx) + SHP(new_shp_idx) before SCALEUP (0x2B) or RET (0x01)
    old_sbc = bmd_bytes[doc.model_offset + doc.ofs_sbc : doc.model_offset + doc.ofs_mat]
    sbc_cmds = _walk_sbc_commands(old_sbc)
    if not sbc_cmds or sbc_cmds[-1][1] != 0x01:
        raise PdsmsError(
            ErrorCode.MODEL_BACKEND_UNVERIFIED,
            "Unrecognized SBC bytecode terminator (missing RET 0x01)",
        )

    existing_mat_names = {m.name for m in doc.materials}
    new_mat_name = material_name
    if new_mat_name in existing_mat_names:
        # Rare edge case: material name exists without shape -> reuse its index!
        reuse_mat_idx = next(m.index for m in doc.materials if m.name == new_mat_name)
        mat_added = False
        new_mat_idx = reuse_mat_idx
    else:
        mat_added = True
        new_mat_idx = doc.n_materials

    existing_shp_names = {s.name for s in doc.shapes}
    new_shp_idx = doc.n_shapes
    cand_shp_name = f"polygon{new_shp_idx}"
    if cand_shp_name in existing_shp_names:
        cand_shp_name = f"egrass_p{new_shp_idx}"
    new_shp_name = cand_shp_name[:16]

    # Insert right before trailing SCALEUP (op=0x0B, opt=1 -> byte 0x2B) if present, else before RET (0x01)
    insert_cmd_idx = len(sbc_cmds) - 1
    if insert_cmd_idx > 0 and sbc_cmds[insert_cmd_idx - 1][3] == b"\x2b":
        insert_cmd_idx -= 1

    sbc_parts = [c[3] for c in sbc_cmds[:insert_cmd_idx]]
    sbc_parts.append(bytes([0x04, new_mat_idx, 0x05, new_shp_idx]))
    sbc_parts.extend(c[3] for c in sbc_cmds[insert_cmd_idx:])
    new_sbc = _pad4(b"".join(sbc_parts))

    # 2. Rebuild MatSection preserving ALL existing ResMatData blobs verbatim!
    mat_base = doc.model_offset + doc.ofs_mat
    mat_sec_end = doc.model_offset + doc.ofs_shp
    old_ofs_tex, old_ofs_pal = struct.unpack_from("<HH", bmd_bytes, mat_base)
    old_mat_dict = read_nns_dict(bmd_bytes, mat_base + 4)
    old_tex_dict = read_nns_dict(bmd_bytes, mat_base + old_ofs_tex) if old_ofs_tex else []
    old_pal_dict = read_nns_dict(bmd_bytes, mat_base + old_ofs_pal) if old_ofs_pal else []

    # Extract every existing ResMatData verbatim using its own u16 size field (fallback to span)
    old_mat_rels = [struct.unpack("<I", raw_off)[0] for _, raw_off in old_mat_dict]
    sorted_rels = sorted(set(old_mat_rels))
    mat_data_blobs: list[bytes] = []
    for idx_m, rel in enumerate(old_mat_rels):
        abs_m = mat_base + rel
        nxt = next((o for o in sorted_rels if o > rel), mat_sec_end - mat_base)
        _tag, msz = struct.unpack_from("<HH", bmd_bytes, abs_m)
        # Preserve exact span up to next material (or size field if valid and <= span)
        span = nxt - rel
        blob_len = span if span >= 44 else msz
        mat_data_blobs.append(bmd_bytes[abs_m : abs_m + blob_len])

    mat_names_new = [n for n, _ in old_mat_dict]
    if mat_added:
        mat_names_new.append(new_mat_name)
        mat_data_blobs.append(donor_mat_data)

    # Rebuild tex_to_mat and pal_to_mat mapping lists
    tex_map: list[tuple[str, list[int], int]] = []
    for tname, traw in old_tex_dict:
        ofs_l, num_m, bound = struct.unpack("<HBB", traw)
        mids = list(bmd_bytes[mat_base + ofs_l : mat_base + ofs_l + num_m])
        tex_map.append((tname, mids, bound))
    if mat_added:
        hit_t = next((i for i, (tn, _, _) in enumerate(tex_map) if tn == texture_name), None)
        if hit_t is not None:
            tn, mids, bound = tex_map[hit_t]
            if new_mat_idx not in mids:
                mids = mids + [new_mat_idx]
            tex_map[hit_t] = (tn, mids, bound)
        else:
            tex_map.append((texture_name, [new_mat_idx], 0))

    pal_map: list[tuple[str, list[int], int]] = []
    for pname, praw in old_pal_dict:
        ofs_l, num_m, bound = struct.unpack("<HBB", praw)
        mids = list(bmd_bytes[mat_base + ofs_l : mat_base + ofs_l + num_m])
        pal_map.append((pname, mids, bound))
    if mat_added:
        hit_p = next((i for i, (pn, _, _) in enumerate(pal_map) if pn == palette_name), None)
        if hit_p is not None:
            pn, mids, bound = pal_map[hit_p]
            if new_mat_idx not in mids:
                mids = mids + [new_mat_idx]
            pal_map[hit_p] = (pn, mids, bound)
        else:
            pal_map.append((palette_name, [new_mat_idx], 0))

    # Measure sizes to compute exact offsets inside MatSection
    dummy_mat_dict = build_nns_dict([(n, b"\x00\x00\x00\x00") for n in mat_names_new])
    dummy_tex_dict = build_nns_dict([(tn, b"\x00\x00\x00\x00") for tn, _, _ in tex_map])
    dummy_pal_dict = build_nns_dict([(pn, b"\x00\x00\x00\x00") for pn, _, _ in pal_map])

    new_ofs_tex = 4 + len(dummy_mat_dict)
    new_ofs_pal = new_ofs_tex + len(dummy_tex_dict)
    id_lists_start = new_ofs_pal + len(dummy_pal_dict)

    id_lists_blob = bytearray()
    tex_dict_entries: list[tuple[str, bytes]] = []
    for tn, mids, bound in tex_map:
        ofs_l = id_lists_start + len(id_lists_blob)
        id_lists_blob.extend(bytes(mids))
        tex_dict_entries.append((tn, struct.pack("<HBB", ofs_l, len(mids), bound)))

    pal_dict_entries: list[tuple[str, bytes]] = []
    for pn, mids, bound in pal_map:
        ofs_l = id_lists_start + len(id_lists_blob)
        id_lists_blob.extend(bytes(mids))
        pal_dict_entries.append((pn, struct.pack("<HBB", ofs_l, len(mids), bound)))

    # Pad id_lists_blob to 4-byte boundary before ResMatData array
    id_lists_padded = _pad4(bytes(id_lists_blob))
    mat_data_start = id_lists_start + len(id_lists_padded)

    mat_dict_entries: list[tuple[str, bytes]] = []
    cur_m_off = mat_data_start
    for name, blob in zip(mat_names_new, mat_data_blobs):
        mat_dict_entries.append((name, struct.pack("<I", cur_m_off)))
        cur_m_off += len(blob)

    final_mat_dict = build_nns_dict(mat_dict_entries)
    final_tex_dict = build_nns_dict(tex_dict_entries)
    final_pal_dict = build_nns_dict(pal_dict_entries)
    assert len(final_mat_dict) == len(dummy_mat_dict)
    assert len(final_tex_dict) == len(dummy_tex_dict)
    assert len(final_pal_dict) == len(dummy_pal_dict)

    new_mat_section = _pad4(
        struct.pack("<HH", new_ofs_tex, new_ofs_pal)
        + final_mat_dict
        + final_tex_dict
        + final_pal_dict
        + id_lists_padded
        + b"".join(mat_data_blobs)
    )

    # 3. Rebuild ShpSection preserving ALL existing 16B shape headers (flags) & GX display lists verbatim!
    rects = _merge_cells_to_rectangles(local_cells)
    new_dl = _build_egrass_gx_dl(
        rects,
        ground_height_model=ground_height_model,
        pos_scale=doc.pos_scale,
        y_offset=y_offset,
        z_offset=z_offset,
        close_prior=False,
    )
    if display_list is not None:
        new_dl = display_list
    n_quads = display_quad_count if display_list is not None else len(rects)
    assert n_quads is not None
    n_verts = n_quads * 4

    old_shp_names = [s.name for s in doc.shapes]
    old_shp_meta: list[tuple[int, int, int, bytes]] = []
    for s in doc.shapes:
        tag, ssz, flags, _od, _sd = struct.unpack_from("<HHIII", bmd_bytes, s.header_offset)
        dl_raw = bmd_bytes[s.dl_offset_abs : s.dl_offset_abs + s.dl_size]
        old_shp_meta.append((tag, ssz, flags, dl_raw))

    all_shp_names = old_shp_names + [new_shp_name]
    all_shp_meta = old_shp_meta + [(0, 16, 0x5, new_dl)]

    dummy_shp_dict = build_nns_dict([(n, b"\x00\x00\x00\x00") for n in all_shp_names])
    shp_hdrs_start = len(dummy_shp_dict)
    shp_dict_entries = [
        (n, struct.pack("<I", shp_hdrs_start + i * 16)) for i, n in enumerate(all_shp_names)
    ]
    final_shp_dict = build_nns_dict(shp_dict_entries)
    assert len(final_shp_dict) == len(dummy_shp_dict)

    dl_cursor = shp_hdrs_start + len(all_shp_meta) * 16
    shp_hdrs = bytearray()
    dl_blobs = bytearray()
    for i, (tag, ssz, flags, dl_raw) in enumerate(all_shp_meta):
        soff = shp_hdrs_start + i * 16
        ofs_dl = dl_cursor - soff
        shp_hdrs.extend(struct.pack("<HHIII", tag, ssz, flags, ofs_dl, len(dl_raw)))
        dl_blobs.extend(dl_raw)
        dl_cursor += len(dl_raw)

    new_shp_section = _pad4(final_shp_dict + bytes(shp_hdrs) + bytes(dl_blobs))

    # 4. Reassemble Model0 preserving Nodes section (64..ofs_sbc) & any EVP tail (ofs_evp..model_size) verbatim!
    nodes_section = bmd_bytes[doc.model_offset + 64 : doc.model_offset + doc.ofs_sbc]
    evp_tail = bmd_bytes[doc.model_offset + doc.ofs_evp : doc.model_offset + doc.model_size]

    new_ofs_sbc = 64 + len(nodes_section)
    new_ofs_mat = new_ofs_sbc + len(new_sbc)
    new_ofs_shp = new_ofs_mat + len(new_mat_section)
    new_ofs_evp = new_ofs_shp + len(new_shp_section)
    new_model_size = new_ofs_evp + len(evp_tail)

    m_hdr = bytearray(bmd_bytes[doc.model_offset : doc.model_offset + 64])
    struct.pack_into("<5I", m_hdr, 0, new_model_size, new_ofs_sbc, new_ofs_mat, new_ofs_shp, new_ofs_evp)
    m_hdr[24] = len(mat_names_new)
    m_hdr[25] = len(all_shp_names)
    struct.pack_into(
        "<4H",
        m_hdr,
        36,
        doc.num_vertices + n_verts,
        doc.num_polygons + n_quads,
        doc.num_triangles,
        doc.num_quads + n_quads,
    )

    new_model_blob = bytes(m_hdr) + nodes_section + new_sbc + new_mat_section + new_shp_section + evp_tail
    delta = len(new_model_blob) - doc.model_size

    # 5. Reassemble BMD0 container cleanly (preserve everything before model_offset and after model_end!)
    model_end = doc.model_offset + doc.model_size
    prefix = bytearray(bmd_bytes[: doc.model_offset])
    suffix = bmd_bytes[model_end:]
    struct.pack_into("<I", prefix, doc.mdl0_offset + 4, doc.mdl0_size + delta)
    struct.pack_into("<I", prefix, 8, doc.file_size + delta)
    for b in range(doc.n_blocks):
        bo = struct.unpack_from("<I", prefix, 16 + b * 4)[0]
        if bo >= model_end:
            struct.pack_into("<I", prefix, 16 + b * 4, bo + delta)

    edited = bytes(prefix) + new_model_blob + suffix

    # 6. Strict post-write verification: re-parse + Patricia lookups + untouched original shape DLs!
    vdoc = NsbmdDocument.from_bytes(edited)
    if vdoc.num_vertices != doc.num_vertices + n_verts:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Post-injection vertex count mismatch")
    if vdoc.n_shapes != doc.n_shapes + 1:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Post-injection shape count mismatch")
    v_mat_base = vdoc.model_offset + vdoc.ofs_mat
    v_tex_off, v_pal_off = struct.unpack_from("<HH", edited, v_mat_base)
    if patricia_lookup_nns_dict(edited, v_mat_base + 4, new_mat_name) != new_mat_idx:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Patricia lookup failed for injected material")
    if patricia_lookup_nns_dict(edited, v_mat_base + v_tex_off, texture_name) < 0:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Patricia lookup failed for injected texture")
    if patricia_lookup_nns_dict(edited, v_mat_base + v_pal_off, palette_name) < 0:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Patricia lookup failed for injected palette")
    if patricia_lookup_nns_dict(edited, vdoc.model_offset + vdoc.ofs_shp, new_shp_name) != new_shp_idx:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Patricia lookup failed for injected shape")
    for orig_s, new_s in zip(doc.shapes, vdoc.shapes[: doc.n_shapes]):
        orig_dl = bmd_bytes[orig_s.dl_offset_abs : orig_s.dl_offset_abs + orig_s.dl_size]
        new_dl_v = edited[new_s.dl_offset_abs : new_s.dl_offset_abs + new_s.dl_size]
        if orig_dl != new_dl_v:
            raise PdsmsError(ErrorCode.INVALID_OPERATION, f"Original shape {orig_s.index} DL mutated during injection")

    return edited, {
        "mode": "inject_new_egrass_material_shape",
        "injected_material": mat_added,
        "material_index": new_mat_idx,
        "material_name": new_mat_name,
        "texture_name": texture_name,
        "palette_name": palette_name,
        "shape_index": new_shp_idx,
        "shape_name": new_shp_name,
        "rectangles": [list(r) for r in rects],
        "added_quads": n_quads,
        "added_verts": n_verts,
        "delta_bytes": delta,
        "new_total_verts": vdoc.num_vertices,
        "new_total_polys": vdoc.num_polygons,
        "new_material_count": vdoc.n_materials,
        "new_shape_count": vdoc.n_shapes,
    }


def append_grass_quads_to_nsbmd(
    bmd_bytes: bytes,
    *,
    local_cells: list[tuple[int, int]],
    ground_height_model: float,
    y_offset: float = 2.0,
    z_offset: float = 2.0,
    allow_material_injection: bool = False,
    donor_mat_data: bytes = CANONICAL_HGSS_EGRASS_MAT_DATA,
) -> tuple[bytes, dict[str, object]]:
    """Surgically append native HeartGold tall-grass quads into the chunk's `egrass` Shape.

    If the chunk has no `egrass` shape yet:
    - When `allow_material_injection=True`, delegates to `inject_egrass_material_and_shape`.
    - Otherwise raises `MODEL_BACKEND_UNVERIFIED` (strict safety default).
    """
    if not local_cells:
        return bmd_bytes, {"added_quads": 0, "added_verts": 0, "delta_bytes": 0}

    doc = NsbmdDocument.from_bytes(bmd_bytes)
    grass_shape = doc.find_grass_shape()
    if grass_shape is None:
        if allow_material_injection:
            return inject_egrass_material_and_shape(
                bmd_bytes,
                local_cells=local_cells,
                ground_height_model=ground_height_model,
                donor_mat_data=donor_mat_data,
                y_offset=y_offset,
                z_offset=z_offset,
            )
        raise PdsmsError(
            ErrorCode.MODEL_BACKEND_UNVERIFIED,
            "Chunk NSBMD does not contain a native 'egrass' material/shape and material injection was not authorized.",
            action="verify_area_btx0_contains_egrass_and_enable_injection",
        )

    rects = _merge_cells_to_rectangles(local_cells)
    append_bytes = _build_egrass_gx_dl(
        rects,
        ground_height_model=ground_height_model,
        pos_scale=doc.pos_scale,
        y_offset=y_offset,
        z_offset=z_offset,
        close_prior=True,
    )
    delta = len(append_bytes)
    n_quads = len(rects)
    n_verts = n_quads * 4

    buf = bytearray(bmd_bytes)
    insert_at = grass_shape.dl_offset_abs + grass_shape.dl_size

    for shp in doc.shapes:
        soff = shp.header_offset
        _, _, _, od, sd = struct.unpack_from("<HHIII", buf, soff)
        if shp.index == grass_shape.index:
            struct.pack_into("<I", buf, soff + 12, sd + delta)
        elif soff + od >= insert_at:
            struct.pack_into("<I", buf, soff + 8, od + delta)

    struct.pack_into("<I", buf, doc.model_offset + 0, doc.model_size + delta)
    if doc.model_offset + doc.ofs_evp >= insert_at:
        struct.pack_into("<I", buf, doc.model_offset + 16, doc.ofs_evp + delta)
    struct.pack_into(
        "<4H",
        buf,
        doc.model_offset + 36,
        doc.num_vertices + n_verts,
        doc.num_polygons + n_quads,
        doc.num_triangles,
        doc.num_quads + n_quads,
    )

    struct.pack_into("<I", buf, doc.mdl0_offset + 4, doc.mdl0_size + delta)
    struct.pack_into("<I", buf, 8, doc.file_size + delta)
    for b in range(doc.n_blocks):
        bo = struct.unpack_from("<I", buf, 16 + b * 4)[0]
        if bo >= insert_at:
            struct.pack_into("<I", buf, 16 + b * 4, bo + delta)

    edited = bytes(buf[:insert_at]) + append_bytes + bytes(buf[insert_at:])
    verify_doc = NsbmdDocument.from_bytes(edited)
    if verify_doc.num_vertices != doc.num_vertices + n_verts:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Post-write NSBMD vertex verification failed")

    return edited, {
        "mode": "append_existing_egrass",
        "shape_index": grass_shape.index,
        "shape_name": grass_shape.name,
        "material_name": grass_shape.material_name,
        "rectangles": [list(r) for r in rects],
        "added_quads": n_quads,
        "added_verts": n_verts,
        "delta_bytes": delta,
        "insert_offset": insert_at,
        "new_total_verts": verify_doc.num_vertices,
        "new_total_polys": verify_doc.num_polygons,
    }


def remove_grass_quads_from_nsbmd(
    bmd_bytes: bytes,
    *,
    local_cells: list[tuple[int, int]],
) -> tuple[bytes, dict[str, object]]:
    """Surgically remove native `egrass` quads whose footprint overlaps local_cells."""
    doc = NsbmdDocument.from_bytes(bmd_bytes)
    grass_shape = doc.find_grass_shape()
    if grass_shape is None:
        return bmd_bytes, {"removed_cells": 0, "delta_bytes": 0}

    remove_set = set(local_cells)
    existing_quads = doc.decode_shape_quads(grass_shape.index)
    surviving_quads: list[tuple[float, float, float, float, float]] = []
    removed_count = 0
    for quad in existing_quads:
        if len(quad) != 4:
            continue
        xs = [v[0] for v in quad]
        ys = [v[1] for v in quad]
        zs = [v[2] for v in quad]
        x0, x1 = min(xs), max(xs)
        z0, z1 = min(zs), max(zs)
        y_avg = sum(ys) / 4.0
        lx0 = max(0, int(round((x0 + 256.0) / 16.0)))
        lx1 = min(31, int(round((x1 + 256.0) / 16.0)) - 1)
        lz0 = max(0, int(round((z0 - 2.0 + 256.0) / 16.0)))
        lz1 = min(31, int(round((z1 - 2.0 + 256.0) / 16.0)) - 1)
        covered = [(x, z) for z in range(lz0, lz1 + 1) for x in range(lx0, lx1 + 1)]
        hit = [c for c in covered if c in remove_set]
        if not hit:
            surviving_quads.append((x0, x1, z0, z1, y_avg))
        else:
            removed_count += len(hit)
            kept = [c for c in covered if c not in remove_set]
            for rlx0, rlz0, rlx1, rlz1 in _merge_cells_to_rectangles(kept):
                surviving_quads.append(
                    (
                        rlx0 * 16.0 - 256.0,
                        (rlx1 + 1) * 16.0 - 256.0,
                        rlz0 * 16.0 - 256.0 + 2.0,
                        (rlz1 + 1) * 16.0 - 256.0 + 2.0,
                        y_avg,
                    )
                )

    if removed_count == 0:
        return bmd_bytes, {"removed_cells": 0, "delta_bytes": 0}

    gx_cmds: list[tuple[int, list[int]]] = [
        (0x40, [1]),
        (0x21, [0x0007FC00]),
    ]
    for x0, x1, z0, z1, y in surviving_quads:
        s1 = x1 - x0
        t1 = z1 - z0
        gx_cmds.extend(
            [
                _pack_texcoord(0.0, t1),
                _pack_vtx16(x0, y, z1, doc.pos_scale),
                _pack_texcoord(s1, t1),
                _pack_vtx16(x1, y, z1, doc.pos_scale),
                _pack_texcoord(s1, 0.0),
                _pack_vtx16(x1, y, z0, doc.pos_scale),
                _pack_texcoord(0.0, 0.0),
                _pack_vtx16(x0, y, z0, doc.pos_scale),
            ]
        )
    gx_cmds.append((0x41, []))
    new_dl = pack_gx_commands(gx_cmds)

    old_dl_start = grass_shape.dl_offset_abs
    old_dl_end = old_dl_start + grass_shape.dl_size
    delta = len(new_dl) - grass_shape.dl_size
    old_quad_cnt = len(existing_quads)
    new_quad_cnt = len(surviving_quads)
    dq = new_quad_cnt - old_quad_cnt

    buf = bytearray(bmd_bytes)
    for shp in doc.shapes:
        soff = shp.header_offset
        _, _, _, od, _sd = struct.unpack_from("<HHIII", buf, soff)
        if shp.index == grass_shape.index:
            struct.pack_into("<I", buf, soff + 12, len(new_dl))
        elif soff + od >= old_dl_end:
            struct.pack_into("<I", buf, soff + 8, od + delta)

    struct.pack_into("<I", buf, doc.model_offset + 0, doc.model_size + delta)
    if doc.model_offset + doc.ofs_evp >= old_dl_end:
        struct.pack_into("<I", buf, doc.model_offset + 16, doc.ofs_evp + delta)
    struct.pack_into(
        "<4H",
        buf,
        doc.model_offset + 36,
        max(0, doc.num_vertices + dq * 4),
        max(0, doc.num_polygons + dq),
        doc.num_triangles,
        max(0, doc.num_quads + dq),
    )
    struct.pack_into("<I", buf, doc.mdl0_offset + 4, doc.mdl0_size + delta)
    struct.pack_into("<I", buf, 8, doc.file_size + delta)
    for b in range(doc.n_blocks):
        bo = struct.unpack_from("<I", buf, 16 + b * 4)[0]
        if bo >= old_dl_end:
            struct.pack_into("<I", buf, 16 + b * 4, bo + delta)

    edited = bytes(buf[:old_dl_start]) + new_dl + bytes(buf[old_dl_end:])
    return edited, {
        "removed_cells": removed_count,
        "old_quads": old_quad_cnt,
        "new_quads": new_quad_cnt,
        "delta_bytes": delta,
    }
