"""Synthetic HGSS-layout NDS ROM builder for CI tests (ZERO Nintendo assets)."""

from __future__ import annotations

import struct
from pathlib import Path

from pdsms_mcp.hgss.bdhc import BdhcData
from pdsms_mcp.hgss.land import LAND_MARKER
from pdsms_mcp.hgss.nsbmd import pack_gx_commands
from pdsms_mcp.io.narc import NarcArchive


def _build_nns_dict(entries: list[tuple[str, bytes]]) -> bytes:
    """Build a minimal valid NNS G3D ResDict matching read_nns_dict."""
    count = len(entries)
    unit_size = len(entries[0][1]) if entries else 4
    # Header(8) + patricia placeholder(4 * (count + 1)) -> ofs_data
    ofs_data = 8 + 4 * (count + 1)
    ofs_names = 4 + count * unit_size
    names_blob = b"".join(name.encode("ascii")[:16].ljust(16, b"\x00") for name, _ in entries)
    entries_blob = b"".join(val for _, val in entries)
    total_size = ofs_data + ofs_names + len(names_blob)
    hdr = struct.pack("<BBHHH", 0, count, total_size, 8, ofs_data)
    patricia = b"\x00" * (4 * (count + 1))
    data_hdr = struct.pack("<HH", unit_size, ofs_names)
    return hdr + patricia + data_hdr + entries_blob + names_blob


def build_synthetic_nsbtx(textures: list[str], palettes: list[str]) -> bytes:
    tex_dict = _build_nns_dict([(t, struct.pack("<II", 0, 0)) for t in textures])
    pal_dict = _build_nns_dict([(p, struct.pack("<I", 0)) for p in palettes])
    tex_dict_rel = 0x3C
    pal_dict_rel = tex_dict_rel + len(tex_dict)
    tex0_hdr = bytearray(0x3C)
    tex0_hdr[0:4] = b"TEX0"
    struct.pack_into("<H", tex0_hdr, 14, tex_dict_rel)
    struct.pack_into("<H", tex0_hdr, 52, pal_dict_rel)
    tex0_body = bytes(tex0_hdr) + tex_dict + pal_dict
    struct.pack_into("<I", tex0_body_ba := bytearray(tex0_body), 4, len(tex0_body))
    btx_size = 20 + len(tex0_body_ba)
    btx_hdr = struct.pack("<4sHHIHHI", b"BTX0", 0xFEFF, 1, btx_size, 16, 1, 20)
    return btx_hdr + bytes(tex0_body_ba)


def build_synthetic_nsbmd(
    model_name: str = "syn_chunk",
    *,
    include_egrass: bool = True,
    texture_name: str = "egrass",
    palette_name: str = "egrass_pl",
    terrain_shapes=None,
) -> bytes:
    """Build a minimal valid BMD0/MDL0 binary with 2 shapes (ground + optional egrass)."""
    mat_names = [name for name,_ in terrain_shapes] if terrain_shapes else (["ground", "egrass"] if include_egrass else ["ground"])
    mat_dict = _build_nns_dict([(n, struct.pack("<I", 0)) for n in mat_names])

    # tex_to_mat & pal_to_mat
    tex_list_off = 4 + len(mat_dict)
    if terrain_shapes:
        texture_names={"tree01":"tree01gs","tree01_re":"tree01_re","tree01_un":"tree01_un","grass01":"grass01gs","ground":"ground_tx"}
        palette_names={"tree01":"tree01","tree01_re":"tree01_re","tree01_un":"tree01_un","grass01":"grass01","ground":"ground_pl"}
        tex_entries=[(texture_names[name],struct.pack("<HBB",i,1,0)) for i,name in enumerate(mat_names)]
        pal_entries=[(palette_names[name],struct.pack("<HBB",i,1,0)) for i,name in enumerate(mat_names)]
        id_bytes=bytes(range(len(mat_names)))
    elif include_egrass:
        tex_entries = [("ground_tx", struct.pack("<HBB", 0, 1, 0)), (texture_name, struct.pack("<HBB", 1, 1, 0))]
        pal_entries = [("ground_pl", struct.pack("<HBB", 0, 1, 0)), (palette_name, struct.pack("<HBB", 1, 1, 0))]
        id_bytes = bytes([0, 1])
    else:
        tex_entries = [(texture_name, struct.pack("<HBB", 0, 1, 0))]
        pal_entries = [(palette_name, struct.pack("<HBB", 0, 1, 0))]
        id_bytes = bytes([0])

    # Build mat section: u16 ofsTexDict, u16 ofsPalDict, mat_dict, tex_dict, pal_dict, id_bytes
    # Compute exact offsets cleanly
    tmp_tex = _build_nns_dict(tex_entries)
    tmp_pal = _build_nns_dict(pal_entries)
    ofs_tex = 4 + len(mat_dict)
    ofs_pal = ofs_tex + len(tmp_tex)
    ids_off = ofs_pal + len(tmp_pal)

    if terrain_shapes:
        tex_dict=_build_nns_dict([(texture_names[name],struct.pack("<HBB",ids_off+i,1,0)) for i,name in enumerate(mat_names)])
        pal_dict=_build_nns_dict([(palette_names[name],struct.pack("<HBB",ids_off+i,1,0)) for i,name in enumerate(mat_names)])
    elif include_egrass:
        tex_dict = _build_nns_dict([
            ("ground_tx", struct.pack("<HBB", ids_off, 1, 0)),
            (texture_name, struct.pack("<HBB", ids_off + 1, 1, 0)),
        ])
        pal_dict = _build_nns_dict([
            ("ground_pl", struct.pack("<HBB", ids_off, 1, 0)),
            (palette_name, struct.pack("<HBB", ids_off + 1, 1, 0)),
        ])
    else:
        tex_dict = _build_nns_dict([(texture_name, struct.pack("<HBB", ids_off, 1, 0))])
        pal_dict = _build_nns_dict([(palette_name, struct.pack("<HBB", ids_off, 1, 0))])
    mat_section = struct.pack("<HH", ofs_tex, ofs_pal) + mat_dict + tex_dict + pal_dict + id_bytes
    while len(mat_section) % 4 != 0:
        mat_section += b"\x00"

    # SBC: MAT(0) SHP(0) [MAT(1) SHP(1)] RET
    sbc = bytes([0x04, 0x00, 0x05, 0x00] + ([0x04, 0x01, 0x05, 0x01] if include_egrass else []) + [0x01])
    if terrain_shapes:
        sbc=bytes(sum(([0x04,i,0x05,i] for i in range(len(mat_names))),[])+[0x01])
    while len(sbc) % 4 != 0:
        sbc += b"\x00"

    # Two minimal GX display lists (1 quad each)
    dl0 = pack_gx_commands([(0x40, [1]), (0x21, [0x0007FC00]), (0x41, [])])
    dl1 = pack_gx_commands([(0x40, [1]), (0x21, [0x0007FC00]), (0x41, [])])
    shp_names = ["polygon0", "polygon1"] if include_egrass else ["polygon0"]
    dls = [dl0, dl1] if include_egrass else [dl0]
    if terrain_shapes:
        from pdsms_mcp.hgss.smart_grass import _display
        shp_names=[f"polygon{i}" for i in range(len(terrain_shapes))]
        dls=[_display(qs,64.0) for _,qs in terrain_shapes]

    # Build Shape dict + 16B shape headers + DLs
    dummy_shp_dict = _build_nns_dict([(n, struct.pack("<I", 0)) for n in shp_names])
    shp_hdrs_rel = len(dummy_shp_dict)
    shp_dict = _build_nns_dict([
        (n, struct.pack("<I", shp_hdrs_rel + i * 16)) for i, n in enumerate(shp_names)
    ])
    dl_cursor = shp_hdrs_rel + len(shp_names) * 16
    shp_hdrs = bytearray()
    for i, dl in enumerate(dls):
        soff = shp_hdrs_rel + i * 16
        ofs_dl = dl_cursor - soff
        shp_hdrs.extend(struct.pack("<HHIII", 0, 16, 0x5, ofs_dl, len(dl)))
        dl_cursor += len(dl)
    shp_section = shp_dict + bytes(shp_hdrs) + b"".join(dls)

    # Model header (64 bytes)
    nodes=b""
    if terrain_shapes:
        stub=_build_nns_dict([("identity",struct.pack("<I",0))])
        nodes=_build_nns_dict([("identity",struct.pack("<I",len(stub)))])+struct.pack("<HH",7,0x1000)
    ofs_sbc = 64+len(nodes)
    ofs_mat = ofs_sbc + len(sbc)
    ofs_shp = ofs_mat + len(mat_section)
    m_size = ofs_shp + len(shp_section)
    ofs_evp = m_size
    pos_scale_fx = 64 * 4096
    inv_scale_fx = 4096 // 64
    m_hdr = bytearray(64)
    struct.pack_into("<5I", m_hdr, 0, m_size, ofs_sbc, ofs_mat, ofs_shp, ofs_evp)
    struct.pack_into("<7B", m_hdr, 20, 0, 0, 0, 1, len(mat_names), len(shp_names), 0)
    struct.pack_into("<2i", m_hdr, 28, pos_scale_fx, inv_scale_fx)
    nq=sum(len(qs) for _,qs in terrain_shapes) if terrain_shapes else 0
    struct.pack_into("<4H", m_hdr, 36, 4*nq, nq, 0, nq)
    struct.pack_into("<6h", m_hdr, 44, -8192, 0, -8192, 16384, 1024, 16384)
    struct.pack_into("<i", m_hdr, 56, pos_scale_fx)

    model_blob = bytes(m_hdr) + nodes + sbc + mat_section + shp_section
    tmp_mdict = _build_nns_dict([(model_name, struct.pack("<I", 0))])
    mdl_dict = _build_nns_dict([(model_name, struct.pack("<I", 8 + len(tmp_mdict)))])
    mdl_size = 8 + len(mdl_dict) + len(model_blob)
    mdl_block = b"MDL0" + struct.pack("<I", mdl_size) + mdl_dict + model_blob
    bmd_size = 20 + len(mdl_block)
    bmd_hdr = struct.pack("<4sHHIHHI", b"BMD0", 0xFEFF, 2, bmd_size, 16, 1, 20)
    return bmd_hdr + mdl_block


def build_synthetic_land_chunk(
    *,
    per_words: list[int] | None = None,
    bld_raw: bytes = b"",
    extra_raw: bytes = b"",
    include_egrass: bool = True,
    bdhc: BdhcData | None = None,
) -> bytes:
    words = per_words if per_words is not None else [0x0400] * 1024
    per_raw = struct.pack("<1024H", *words)
    bmd_raw = build_synthetic_nsbmd(include_egrass=include_egrass)
    bdhc_raw = (bdhc or BdhcData.build_flat(1.0)).to_bytes()
    hdr = struct.pack(
        "<4I2H",
        len(per_raw),
        len(bld_raw),
        len(bmd_raw),
        len(bdhc_raw),
        LAND_MARKER,
        len(extra_raw),
    )
    return hdr + extra_raw + per_raw + bld_raw + bmd_raw + bdhc_raw


def build_synthetic_hgss_rom(out_path: Path, *, native_terrain=False) -> Path:
    """Create a self-contained synthetic HGSS-compatible NDS ROM for offline CI tests.

    Layout:
      - Header 33 (Route 29): matrix 0, area 2, enc 1 (walk=25), events 0, chunks (0,0)->0 and (1,0)->1
      - Chunk 0: flat walkable ground + corridor + native egrass shape + 96B extra
      - Chunk 1: flat walkable ground + native egrass shape (for cross-chunk split tests!)
      - Chunk 2: shared across (0,1) and (1,1) (for SHARED_RESOURCE tests!)
      - Chunk 3: sloped surface + NO egrass shape (for SURFACE_AMBIGUOUS / MODEL_BACKEND_UNVERIFIED tests!)
      - Exterior model 0 (compatible with Area 2), model 1 (incompatible / missing texture!)
    """
    # Permissions for Chunk 0: walkable 0x0400 everywhere, border wall 0x8000 except east exit to Chunk 1
    per0 = [0x0400] * 1024
    for x in range(32):
        per0[0 * 32 + x] = 0x8000
        per0[31 * 32 + x] = 0x8000
    for z in range(32):
        per0[z * 32 + 0] = 0x8000
    # Narrow 1-tile bridge corridor at x=10, z=10..15 surrounded by walls so T09 can sever it!
    for z in range(1, 31):
        if z != 15:
            per0[z * 32 + 10] = 0x8000

    per1 = [0x0400] * 1024

    # Sloped BDHC for Chunk 3
    sloped_bdhc = BdhcData(
        points=[(-16 * 65536, -16 * 65536), (16 * 65536, 16 * 65536)],
        slopes=[(-2896, 2896, 0)],  # 45-degree slope
        consts=[0],
        plates=[(0, 1, 0, 0)],
        strips=[(16 * 65536, 1, 0)],
        indices=[0],
        dirty=True,
    )

    chunk0 = build_synthetic_land_chunk(per_words=per0, extra_raw=b"\xAB" * 96, include_egrass=True)
    chunk1 = build_synthetic_land_chunk(per_words=per1, include_egrass=True)
    chunk2 = build_synthetic_land_chunk(per_words=[0x0400] * 1024, include_egrass=True)
    chunk3 = build_synthetic_land_chunk(per_words=[0x0400] * 1024, include_egrass=False, bdhc=sloped_bdhc)

    if native_terrain:
        from pdsms_mcp.hgss.land import LandChunk
        from pdsms_mcp.hgss.smart_grass import Quad,make_quad
        fronts=[];backs=[];forest=[];lawn=[]
        def face(x,z,width,u0,u1,rear=False):
            x0=x*16-256;zb=(z+2)*16-256-(7 if rear else 6)
            return Quad(((x0,16,zb,u0,64),(x0+width,16,zb,u1,64),
                         (x0+width,65.34375,zb-40.765625,u1,0),(x0,65.34375,zb-40.765625,u0,0)),0x18b51800)
        def base(x,z,width,qs,word):
            qs.append(make_quad(x*2,z*2,(x+width)*2-1,(z+2)*2-1,16,0,0,0))
            for j in range(z,z+2):
                for i in range(x,x+width):per1[j*32+i]=word
        for x,z in ((5,20),(20,7)):
            base(x,z,2,forest,0x8006);fronts.append(face(x-1,z,64,0,64))
        # Complete pair: left cap, right cap and native rear filler (same z base).
        x,z=18,20;base(x,z,4,forest,0x8006)
        fronts.append(face(x-1,z,40,0,40))
        def translated_face(q,delta):
            return Quad(tuple((a+delta,b,c,u,v) for a,b,c,u,v in q.vertices),q.normal)
        fronts.append(translated_face(face(x,z,40,24,64),40))
        backs.append(translated_face(face(x,z,16,24,40),24))
        for x,z,width in ((5,7,2),(26,7,2),(22,14,4)):
            base(x,z,width,lawn,0x0400)
        # Extra unrelated shape to verify byte preservation.
        dec=[make_quad(2,2,3,3,16,0,0,0)]
        terrain_shapes=[("tree01",fronts),("tree01_re",backs),("tree01_un",forest),("grass01",lawn),("ground",dec)]
        chunk1=LandChunk.from_bytes(1,build_synthetic_land_chunk(per_words=per1))
        chunk1.set_nsbmd(build_synthetic_nsbmd(terrain_shapes=terrain_shapes))
        chunk1=chunk1.to_bytes()
    land_narc = NarcArchive.build_minimal([chunk0, chunk1, chunk2, chunk3]).to_bytes()

    # Matrix 0: 3x2 grid
    # (0,0)->land 0 (hdr 33), (1,0)->land 1 (hdr 33), (2,0)->land 3 (hdr 34)
    # (0,1)->land 2 (hdr 35), (1,1)->land 2 (hdr 35, SHARED!), (2,1)->0xFFFF
    w, h = 3, 2
    hdrs = [33, 33, 34, 35, 35, 0]
    alts = [0, 0, 0, 0, 0, 0]
    maps = [0, 1, 3, 2, 2, 0xFFFF]
    mat0 = (
        struct.pack("<5B", w, h, 1, 1, 3)
        + b"map"
        + struct.pack("<6H", *hdrs)
        + struct.pack("<6B", *alts)
        + struct.pack("<6H", *maps)
    )
    matrix_narc = NarcArchive.build_minimal([mat0]).to_bytes()

    # AreaData: area 0, 1, 2 (area 2 -> bld_ts=0, map_ts=0, outdoor=1)
    area_bytes = [struct.pack("<HHHBB", 0, 0, 0, 1, 1) for _ in range(3)]
    area_narc = NarcArchive.build_minimal(area_bytes).to_bytes()

    # AreaBuildingList: tileset 0 allows only model_id 0 (NOT model_id 1!)
    abld_narc = NarcArchive.build_minimal([struct.pack("<HH", 1, 0)]).to_bytes()

    map_tex_narc = NarcArchive.build_minimal(
        [build_synthetic_nsbtx(
            ["ground_tx", "egrass"]+(["tree01gs","tree01_re","tree01_un","grass01gs"] if native_terrain else []),
            ["ground_pl", "egrass_pl"]+(["tree01","tree01_re","tree01_un","grass01"] if native_terrain else []))]
    ).to_bytes()
    bld_tex_narc = NarcArchive.build_minimal(
        [build_synthetic_nsbtx(["prop_ok_tx"], ["prop_ok_pl"])]
    ).to_bytes()

    ext_m0 = build_synthetic_nsbmd("prop_ok", include_egrass=False, texture_name="prop_ok_tx", palette_name="prop_ok_pl")
    ext_m1 = build_synthetic_nsbmd("prop_bad", include_egrass=False, texture_name="missing_tx", palette_name="missing_pl")
    ext_narc = NarcArchive.build_minimal([ext_m0, ext_m1]).to_bytes()
    int_narc = NarcArchive.build_minimal([ext_m0]).to_bytes()

    # ZoneEvents 0 (for Route 29): 1 warp at (4, 4) -> hdr 60, 1 NPC at (6, 6) with range (0,0)
    ev0 = (
        struct.pack("<I", 0)  # 0 bg
        + struct.pack("<I", 1)  # 1 obj
        + struct.pack("<HHHHHHhHHHhhHHi", 0, 10, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 6, 6, 0)
        + struct.pack("<I", 1)  # 1 warp
        + struct.pack("<HHHHI", 4, 4, 60, 0, 0)
        + struct.pack("<I", 0)  # 0 coord
    )
    events_narc = NarcArchive.build_minimal([ev0]).to_bytes()

    # Encounters: bank 0 (walk=0), bank 1 (walk=25)
    enc0 = bytes([0, 15, 0, 0, 0, 0]) + b"\x00" * 190
    enc1 = bytes([25, 0, 0, 0, 0, 0]) + b"\x00" * 190
    enc_narc = NarcArchive.build_minimal([enc0, enc1]).to_bytes()

    # Build ARM9 buffer (uncompressed) with MapHeaders at 0xF6BE0
    arm9 = bytearray(0xF6BE0 + 40 * 24)
    def write_hdr(hid: int, enc: int, area: int, mat: int, evt: int) -> None:
        raw = struct.pack("<BBHHHHHHHHHI", enc, area, 0, mat, 0, 0, 0, 0, 0, evt, 0, (2 << 8))
        arm9[0xF6BE0 + hid * 24 : 0xF6BE0 + (hid + 1) * 24] = raw

    write_hdr(33, enc=1, area=2, mat=0, evt=0)  # Route 29 (valid walk enc)
    write_hdr(34, enc=0, area=2, mat=0, evt=0)  # Route 30 (walk=0 + sloped chunk 3)
    write_hdr(35, enc=1, area=2, mat=0, evt=0)  # Route 31 (shared chunk 2)

    # Assemble minimal NDS ROM with FNT + FAT
    rom_files: list[tuple[str, bytes]] = sorted(
        [
            ("a/0/6/5", land_narc),
            ("a/0/4/1", matrix_narc),
            ("a/0/4/2", area_narc),
            ("a/0/4/3", abld_narc),
            ("a/0/4/4", map_tex_narc),
            ("a/0/7/0", bld_tex_narc),
            ("a/0/4/0", ext_narc),
            ("a/1/4/8", int_narc),
            ("a/0/3/2", events_narc),
            ("a/0/3/7", enc_narc),
        ],
        key=lambda item: (item[0].rsplit("/", 1)[0], item[0]),
    )

    # Build flat-tree FNT supporting nested paths a/0/6/5 etc.
    dirs: dict[str, int] = {"": 0xF000}
    dir_children: dict[int, list[tuple[str, bool, int]]] = {0xF000: []}
    file_blobs: list[bytes] = []

    def ensure_dir(parts: list[str]) -> int:
        cur = ""
        parent_id = 0xF000
        for p in parts:
            nxt = f"{cur}/{p}" if cur else p
            if nxt not in dirs:
                new_id = 0xF000 + len(dirs)
                dirs[nxt] = new_id
                dir_children[new_id] = []
                dir_children[parent_id].append((p, True, new_id))
            parent_id = dirs[nxt]
            cur = nxt
        return parent_id

    for path_str, blob in rom_files:
        parts = path_str.split("/")
        did = ensure_dir(parts[:-1])
        fid = len(file_blobs)
        file_blobs.append(blob)
        dir_children[did].append((parts[-1], False, fid))

    num_dirs = len(dirs)
    subtables = bytearray()
    main_table = bytearray(num_dirs * 8)
    for idx in range(num_dirs):
        did = 0xF000 + idx
        sub_off = num_dirs * 8 + len(subtables)
        children = dir_children[did]
        file_ids = [val for _, is_d, val in children if not is_d]
        first_fid = min(file_ids) if file_ids else 0
        # Sort files by fid so sequential increment matches!
        files_sorted = sorted([(n, val) for n, is_d, val in children if not is_d], key=lambda x: x[1])
        subdirs_sorted = [(n, val) for n, is_d, val in children if is_d]
        struct.pack_into("<IHH", main_table, idx * 8, sub_off, first_fid, num_dirs if idx == 0 else 0xF000)
        for name, _fid in files_sorted:
            nb = name.encode("ascii")
            subtables.append(len(nb))
            subtables.extend(nb)
        for name, sdid in subdirs_sorted:
            nb = name.encode("ascii")
            subtables.append(0x80 | len(nb))
            subtables.extend(nb)
            subtables.extend(struct.pack("<H", sdid))
        subtables.append(0)
    fnt = bytes(main_table) + bytes(subtables)

    # Assemble binary image
    rom = bytearray(0x4000)
    rom[0:12] = b"POKEMON HG\x00\x00"
    rom[12:16] = b"IPKE"
    rom[16:18] = b"01"
    rom[0x1E] = 0

    arm9_off = len(rom)
    rom.extend(arm9)
    while len(rom) % 0x200 != 0:
        rom.append(0)
    fnt_off = len(rom)
    rom.extend(fnt)
    while len(rom) % 0x200 != 0:
        rom.append(0)
    fat_off = len(rom)
    fat_size = len(file_blobs) * 8
    rom.extend(b"\x00" * fat_size)
    while len(rom) % 0x200 != 0:
        rom.append(0)

    fat_entries: list[tuple[int, int]] = []
    for blob in file_blobs:
        s = len(rom)
        rom.extend(blob)
        e = len(rom)
        fat_entries.append((s, e))
        while len(rom) % 4 != 0:
            rom.append(0)

    for i, (s, e) in enumerate(fat_entries):
        struct.pack_into("<2I", rom, fat_off + i * 8, s, e)

    struct.pack_into("<4I", rom, 0x20, arm9_off, 0x02000800, 0x02000000, len(arm9))
    struct.pack_into("<4I", rom, 0x40, fnt_off, len(fnt), fat_off, fat_size)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(bytes(rom))
    return out_path
