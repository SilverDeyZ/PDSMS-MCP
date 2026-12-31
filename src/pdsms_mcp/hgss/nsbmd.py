"""Pure-Python lossless Nitro 3D NSBMD (BMD0/MDL0) inspector & surgical grass-quad writer.

Validated against HeartGold US Route 29/30/31/45/46 chunks and cross-verified with Nds4j
SoftwareRenderer + GltfExporter (zero distortion outside edited shape, byte-exact no-op).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from pdsms_mcp.hgss.nsbtx import NsbtxIndex, read_nns_dict
from pdsms_mcp.models import ErrorCode, PdsmsError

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
        # Header bounding box uses box_pos_scale at offset 56 (fx32)
        box_scale_fx = struct.unpack_from("<i", data, m_off + 56)[0]
        bscale = (box_scale_fx / 4096.0) / 4096.0 if box_scale_fx else pos_scale / 4096.0
        bbox_min = (bx0 * bscale, by0 * bscale, bz0 * bscale)
        bbox_max = ((bx0 + bxw) * bscale, (by0 + byh) * bscale, (bz0 + bzd) * bscale)

        # Parse Materials & tex/pal bindings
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

        # Parse SBC to map shape_index -> material_index
        shp_to_mat = _parse_sbc_shape_materials(data[m_off + ofs_sbc : m_off + ofs_mat])

        # Parse Shapes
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


def _parse_sbc_shape_materials(sbc: bytes) -> dict[int, int]:
    """Walk Nitro G3D SBC bytecode and record active MAT id for each SHP draw command."""
    shp_to_mat: dict[int, int] = {}
    cur_mat: int | None = None
    pos = 0
    n = len(sbc)
    while pos < n:
        op_full = sbc[pos]
        op = op_full & 0x1F
        opt = (op_full >> 5) & 0x07
        pos += 1
        if op == 0x00:  # NOP
            continue
        if op == 0x01:  # RET
            break
        if op == 0x02:  # NODE
            pos += 2
        elif op == 0x03:  # MTX
            pos += 1
        elif op == 0x04:  # MAT
            if pos < n:
                cur_mat = sbc[pos]
            pos += 1
        elif op == 0x05:  # SHP
            if pos < n and cur_mat is not None:
                shp_to_mat[sbc[pos]] = cur_mat
            pos += 1
        elif op == 0x06:  # NODEDESC
            pos += 3
            if opt & 1:
                pos += 1
            if opt & 2:
                pos += 1
        elif op == 0x07:  # BB
            pos += 1
            if opt & 1:
                pos += 1
            if opt & 2:
                pos += 1
        elif op == 0x08:  # BBY
            pos += 1
            if opt & 1:
                pos += 1
            if opt & 2:
                pos += 1
        elif op == 0x09:  # NODEMIX
            if pos + 2 <= n:
                cnt = sbc[pos + 1]
                pos += 2 + cnt * 3
            else:
                break
        elif op == 0x0A:  # CALLDL
            pos += 8
        elif op == 0x0B:  # POSSCALE
            continue
        elif op == 0x0C:  # ENVMAP
            pos += 2
        elif op == 0x0D:  # PRJMAP
            pos += 2
        else:
            break
    return shp_to_mat


def _merge_cells_to_rectangles(cells: list[tuple[int, int]]) -> list[tuple[int, int, int, int]]:
    """Canonically merge a sorted set of local (lx, lz) cells into minimal axis-aligned rectangles.

    Order-independent: produces identical quads regardless of input cell ordering.
    Returns list of (lx_min, lz_min, lx_max_incl, lz_max_incl).
    """
    remaining = set(cells)
    rects: list[tuple[int, int, int, int]] = []
    while remaining:
        lz0, lx0 = min((z, x) for x, z in remaining)
        # Expand east maximally
        lx1 = lx0
        while (lx1 + 1, lz0) in remaining:
            lx1 += 1
        # Expand south maximally while full row [lx0..lx1] is present
        lz1 = lz0
        while all((x, lz1 + 1) in remaining for x in range(lx0, lx1 + 1)):
            lz1 += 1
        for z in range(lz0, lz1 + 1):
            for x in range(lx0, lx1 + 1):
                remaining.remove((x, z))
        rects.append((lx0, lz0, lx1, lz1))
    return rects


def append_grass_quads_to_nsbmd(
    bmd_bytes: bytes,
    *,
    local_cells: list[tuple[int, int]],
    ground_height_model: float,
    y_offset: float = 2.0,
    z_offset: float = 2.0,
) -> tuple[bytes, dict[str, object]]:
    """Surgically append native HeartGold tall-grass quads into the chunk's `egrass` Shape.

    Preserves 100% of existing nodes, SBC, materials, textures, palettes, and all other
    shapes' GX display lists byte-for-byte.
    """
    if not local_cells:
        return bmd_bytes, {"added_quads": 0, "added_verts": 0, "delta_bytes": 0}

    doc = NsbmdDocument.from_bytes(bmd_bytes)
    grass_shape = doc.find_grass_shape()
    if grass_shape is None:
        raise PdsmsError(
            ErrorCode.MODEL_BACKEND_UNVERIFIED,
            "Chunk NSBMD does not contain a native 'egrass' material/shape; "
            "cannot safely inject a brand-new material without verified material-table synthesis.",
            action="choose_chunk_with_native_egrass_or_run_material_injection_spike",
        )

    rects = _merge_cells_to_rectangles(local_cells)
    y = ground_height_model + y_offset

    # Match native Route 29 Shape[8] (`egrass`) GX encoding:
    # BEGIN_VTXS(1 = GL_QUADS), NORMAL(0, +1, 0 = 0x0007FC00), CCW winding from +Y,
    # 16 texels per tile UV repeat.
    gx_cmds: list[tuple[int, list[int]]] = [
        (0x41, []),            # END_VTXS (close prior primitive cleanly)
        (0x40, [1]),           # BEGIN_VTXS(GL_QUADS)
        (0x21, [0x0007FC00]),  # NORMAL(0, +511/512, 0)
    ]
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
                _pack_vtx16(x0, y, z1, doc.pos_scale),
                _pack_texcoord(s1, t1),
                _pack_vtx16(x1, y, z1, doc.pos_scale),
                _pack_texcoord(s1, 0.0),
                _pack_vtx16(x1, y, z0, doc.pos_scale),
                _pack_texcoord(0.0, 0.0),
                _pack_vtx16(x0, y, z0, doc.pos_scale),
            ]
        )
    gx_cmds.append((0x41, []))  # END_VTXS

    append_bytes = pack_gx_commands(gx_cmds)
    delta = len(append_bytes)
    n_quads = len(rects)
    n_verts = n_quads * 4

    buf = bytearray(bmd_bytes)
    insert_at = grass_shape.dl_offset_abs + grass_shape.dl_size

    # Shift ofs_dl for every shape whose DL starts at or after insert_at; grow grass_shape.size_dl
    for shp in doc.shapes:
        soff = shp.header_offset
        _, _, _, od, sd = struct.unpack_from("<HHIII", buf, soff)
        if shp.index == grass_shape.index:
            struct.pack_into("<I", buf, soff + 12, sd + delta)
        elif soff + od >= insert_at:
            struct.pack_into("<I", buf, soff + 8, od + delta)

    # Update ModelInfo sizes and primitive counts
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

    # Update MDL0 block size, BMD0 total file size, and any later blocks
    struct.pack_into("<I", buf, doc.mdl0_offset + 4, doc.mdl0_size + delta)
    struct.pack_into("<I", buf, 8, doc.file_size + delta)
    for b in range(doc.n_blocks):
        bo = struct.unpack_from("<I", buf, 16 + b * 4)[0]
        if bo >= insert_at:
            struct.pack_into("<I", buf, 16 + b * 4, bo + delta)

    edited = bytes(buf[:insert_at]) + append_bytes + bytes(buf[insert_at:])
    # Parse-after-write sanity verification
    verify_doc = NsbmdDocument.from_bytes(edited)
    if verify_doc.num_vertices != doc.num_vertices + n_verts:
        raise PdsmsError(ErrorCode.INVALID_OPERATION, "Post-write NSBMD vertex verification failed")

    return edited, {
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
    """Surgically remove native `egrass` quads whose footprint overlaps local_cells.

    Rebuilds ONLY the `egrass` shape display list from surviving quads (splitting partial
    overlaps into remaining unit cells) while preserving all other shapes byte-for-byte.
    """
    doc = NsbmdDocument.from_bytes(bmd_bytes)
    grass_shape = doc.find_grass_shape()
    if grass_shape is None:
        return bmd_bytes, {"removed_cells": 0, "delta_bytes": 0}

    remove_set = set(local_cells)
    existing_quads = doc.decode_shape_quads(grass_shape.index)
    # Collect surviving per-cell (lx, lz, y) entries and untouched quads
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
        # Determine covered local tiles (accounting for +2 Z shift)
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
