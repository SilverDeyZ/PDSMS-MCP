"""Unit & round-trip tests on synthetic HGSS fixtures (runs cleanly in CI with zero ROM)."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdsms_mcp.hgss.bdhc import BdhcData
from pdsms_mcp.hgss.buildings import BuildingRecord, parse_buildings, serialize_buildings
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.hgss.nsbmd import (
    NsbmdDocument,
    append_grass_quads_to_nsbmd,
    remove_grass_quads_from_nsbmd,
)
from pdsms_mcp.hgss.permissions import PermissionsGrid, decode_permission_word
from pdsms_mcp.io.narc import NarcArchive
from pdsms_mcp.models import ErrorCode, PdsmsError
from pdsms_mcp.profiles.hgss import detect_profile
from tests.synthetic_rom import build_synthetic_land_chunk, build_synthetic_nsbmd


def test_profile_refuses_unknown_game_code() -> None:
    with pytest.raises(PdsmsError) as ei:
        detect_profile("XXXX", "UNKNOWN", 0, set())
    assert ei.value.code == ErrorCode.PROFILE_UNSUPPORTED


def test_narc_lossless_noop_and_targeted_edit() -> None:
    m0, m1, m2 = b"AAAA", b"BBBBBB", b"CCCCCCCC"
    raw = NarcArchive.build_minimal([m0, m1, m2]).to_bytes()
    narc = NarcArchive.from_bytes(raw)
    assert narc.to_bytes() == raw  # byte-exact no-op

    narc.set_member(1, b"DDDDDDDDDD")
    rebuilt = NarcArchive.from_bytes(narc.to_bytes())
    assert rebuilt.members[0] == m0
    assert rebuilt.members[1] == b"DDDDDDDDDD"
    assert rebuilt.members[2] == m2


def test_land_chunk_lossless_extra_and_readonly_variant() -> None:
    raw = build_synthetic_land_chunk(extra_raw=b"\xDE\xAD\xBE\xEF" * 24)
    chunk = LandChunk.from_bytes(112, raw)
    assert not chunk.read_only
    assert len(chunk.extra_raw) == 96
    assert chunk.to_bytes() == raw

    # Corrupt marker -> declared read-only, never silently rewritten
    bad = bytearray(raw)
    bad[0x10] = 0xFF
    ro_chunk = LandChunk.from_bytes(999, bytes(bad))
    assert ro_chunk.read_only
    assert ro_chunk.to_bytes() == bytes(bad)
    with pytest.raises(PdsmsError) as ei:
        ro_chunk.set_permissions(PermissionsGrid([0] * 1024))
    assert ei.value.code == ErrorCode.READ_ONLY_CHUNK


def test_building_record_48_byte_roundtrip_and_quantization() -> None:
    rec, q_err = BuildingRecord.from_tile_anchor(
        model_id=32, lx=15, lz=16, height_model=32.0, rotate_deg=(0.0, 90.0, 0.0)
    )
    raw = serialize_buildings([rec])
    assert len(raw) == 48
    parsed = parse_buildings(raw)[0]
    assert parsed.to_bytes() == raw
    assert parsed.model_id == 32
    assert parsed.local_tile_approx == (15, 16)
    assert abs(parsed.position_model[1] - 32.0) < 1e-3
    assert all(abs(e) < 1e-3 for e in q_err)


def test_bdhc_multi_surface_overlap_and_roundtrip() -> None:
    # Two overlapping plates: water at +24 (1.5 tiles) and bridge deck at +48 (3.0 tiles)
    bdhc = BdhcData(
        points=[(-16 * 65536, -16 * 65536), (16 * 65536, 16 * 65536)],
        slopes=[(0, 4096, 0)],
        consts=[int(-1.5 * 65536), int(-3.0 * 65536)],
        plates=[(0, 1, 0, 0), (0, 1, 0, 1)],
        strips=[(16 * 65536, 2, 0)],
        indices=[0, 1],
        dirty=True,
    )
    raw = bdhc.to_bytes()
    reparsed = BdhcData.from_bytes(raw)
    assert reparsed.to_bytes() == raw
    assert reparsed.validate_integrity() == []

    cands = reparsed.query_candidates(10, 10)
    assert len(cands) == 2
    assert [c.height_model for c in cands] == [24.0, 48.0]
    sel_low, _ = reparsed.select_surface(cands, approach_height_model=20.0)
    sel_high, _ = reparsed.select_surface(cands, approach_height_model=46.0)
    assert sel_low is not None and sel_low.height_model == 24.0
    assert sel_high is not None and sel_high.height_model == 48.0


def test_nsbmd_grass_append_order_independent_and_remove() -> None:
    bmd = build_synthetic_nsbmd(include_egrass=True)
    cells_a = [(5, 5), (6, 5), (7, 5), (5, 6), (6, 6), (7, 6)]
    cells_b = list(reversed(cells_a))
    edited_a, info_a = append_grass_quads_to_nsbmd(bmd, local_cells=cells_a, ground_height_model=16.0)
    edited_b, _ = append_grass_quads_to_nsbmd(bmd, local_cells=cells_b, ground_height_model=16.0)
    assert edited_a == edited_b  # canonical order-independent!
    assert info_a["added_quads"] == 1
    assert info_a["added_verts"] == 4

    doc = NsbmdDocument.from_bytes(edited_a)
    assert doc.num_vertices == 4
    assert doc.num_quads == 1
    # Shape 0 (ground) display list strictly unchanged!
    orig_doc = NsbmdDocument.from_bytes(bmd)
    s0_orig = bmd[orig_doc.shapes[0].dl_offset_abs : orig_doc.shapes[0].dl_offset_abs + orig_doc.shapes[0].dl_size]
    s0_edit = edited_a[doc.shapes[0].dl_offset_abs : doc.shapes[0].dl_offset_abs + doc.shapes[0].dl_size]
    assert s0_orig == s0_edit

    # Remove 2 cells -> splits remaining 4 cells cleanly
    after_rm, rm_info = remove_grass_quads_from_nsbmd(edited_a, local_cells=[(5, 5), (5, 6)])
    assert rm_info["removed_cells"] == 2
    assert NsbmdDocument.from_bytes(after_rm).num_quads == 1


def test_permissions_semantic_decoding() -> None:
    g = decode_permission_word(0x0002)
    assert g.behavior_name == "tall_grass"
    assert not g.solid and g.encounter_capable
    blocked_g = decode_permission_word(0x8002)
    assert blocked_g.solid and not blocked_g.encounter_capable


def test_nns_patricia_resdict_build_and_ds_lookup() -> None:
    import struct
    from pdsms_mcp.hgss.nsbtx import build_nns_dict, patricia_lookup_nns_dict, read_nns_dict

    names = [
        "pond_on", "tree01", "tree01_un", "road01", "road01_r",
        "grass01", "grass02", "allpeak", "egrass", "egrass_pl",
        "flower03", "cliff01", "bridge_a", "fence_w",
    ]
    entries = [(n, struct.pack("<I", i * 16)) for i, n in enumerate(names)]
    raw = build_nns_dict(entries)
    read_back = read_nns_dict(raw, 0)
    assert [n for n, _ in read_back] == names
    for i, n in enumerate(names):
        assert patricia_lookup_nns_dict(raw, 0, n) == i
    assert patricia_lookup_nns_dict(raw, 0, "does_not_exist") == -1


def test_nsbmd_egrass_material_and_shape_injection_synthetic() -> None:
    from pdsms_mcp.hgss.nsbmd import inject_egrass_material_and_shape

    bmd_no_grass = build_synthetic_nsbmd(include_egrass=False, texture_name="ground_tx", palette_name="ground_pl")
    orig_doc = NsbmdDocument.from_bytes(bmd_no_grass)
    assert orig_doc.find_grass_shape() is None
    assert orig_doc.n_materials == 1 and orig_doc.n_shapes == 1

    cells = [(3, 20), (4, 20), (5, 20), (3, 21), (4, 21), (5, 21)]
    edited, info = inject_egrass_material_and_shape(bmd_no_grass, local_cells=cells, ground_height_model=16.0)
    assert info["mode"] == "inject_new_egrass_material_shape"
    assert info["injected_material"] is True
    assert info["added_verts"] == 4
    assert info["added_quads"] == 1

    new_doc = NsbmdDocument.from_bytes(edited)
    assert new_doc.n_materials == 2
    assert new_doc.n_shapes == 2
    gshp = new_doc.find_grass_shape()
    assert gshp is not None and gshp.material_name == "egrass"
    # Original ground shape display list must remain 100% byte-identical
    orig_dl0 = bmd_no_grass[orig_doc.shapes[0].dl_offset_abs : orig_doc.shapes[0].dl_offset_abs + orig_doc.shapes[0].dl_size]
    new_dl0 = edited[new_doc.shapes[0].dl_offset_abs : new_doc.shapes[0].dl_offset_abs + new_doc.shapes[0].dl_size]
    assert orig_dl0 == new_dl0

