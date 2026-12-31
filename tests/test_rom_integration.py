"""Real HeartGold US / pkHG-Re ROM integration tests (T01-T13).

Automatically skipped in CI when PDSMS_ROM_PATH is not set; never commits any ROM data.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.integrations.hg_engine import (
    apply_bundle_to_narc,
    export_patch_bundle,
    verify_narc_against_bundle,
)
from pdsms_mcp.integrations.java_worker import Java3dWorker
from pdsms_mcp.models import ErrorCode, MapRef, PdsmsError
from pdsms_mcp.world.index import WorldIndex
from pdsms_mcp.world.reachability import analyze_map_reachability

ROM_PATH = os.environ.get("PDSMS_ROM_PATH")
pytestmark = pytest.mark.skipif(
    not ROM_PATH or not Path(ROM_PATH).is_file(),
    reason="Set PDSMS_ROM_PATH to a local HeartGold US / pkHG-Re ROM to run real-ROM integration tests",
)


@pytest.fixture()
def real_world(tmp_path: Path) -> WorldIndex:
    assert ROM_PATH is not None
    return WorldIndex.open_rom(
        ROM_PATH,
        project_alias="hg_local",
        workspace_root=str(tmp_path / ".pdsms-mcp"),
    )


def test_t01_index_routes_29_30_31_45_46(real_world: WorldIndex) -> None:
    mat0 = real_world.get_matrix(0)
    assert (mat0.width, mat0.height) == (47, 17)
    expected = {
        33: [(18, 12, 1), (19, 12, 2), (20, 12, 3)],
        34: [(17, 9, 6), (17, 10, 7), (17, 11, 8)],
        35: [(16, 8, 9), (17, 8, 10)],
        47: [(20, 6, 108), (20, 7, 109), (20, 8, 110), (20, 9, 111), (20, 10, 112)],
        48: [(19, 10, 113), (19, 11, 114)],
    }
    for hid, exp_cells in expected.items():
        actual = sorted(mat0.cells_for_header(hid))
        assert actual == sorted(exp_cells), f"Header {hid} mismatch: {actual}"


def test_t02_noop_all_676_land_chunks_byte_exact(real_world: WorldIndex) -> None:
    n = len(real_world.land_narc.members)
    assert n == 676
    supported = 0
    for lid in range(n):
        orig = real_world.land_narc.members[lid]
        ch = LandChunk.from_bytes(lid, orig)
        assert ch.to_bytes() == orig, f"Chunk {lid} no-op mismatch!"
        if not ch.read_only:
            supported += 1
            # Also verify BDHC round-trip byte-exact
            bdhc = ch.parse_bdhc()
            assert bdhc.to_bytes() == ch.bdhc_raw
    assert supported == 676


def test_t03_chunk_1_112_113_exact_section_sizes(real_world: WorldIndex) -> None:
    c1 = real_world.get_chunk(1)
    assert c1.section_sizes() == {"extra": 0, "permissions": 2048, "buildings": 48, "nsbmd": 13676, "bdhc": 66}
    c112 = real_world.get_chunk(112)
    assert c112.section_sizes() == {"extra": 96, "permissions": 2048, "buildings": 0, "nsbmd": 61132, "bdhc": 1050}
    c113 = real_world.get_chunk(113)
    assert c113.section_sizes() == {"extra": 0, "permissions": 2048, "buildings": 48, "nsbmd": 46592, "bdhc": 210}


def test_t04_route46_axew_summit_and_route45_bridge_bdhc(real_world: WorldIndex) -> None:
    rc_start = real_world.query_tile(0, 631, 343)
    summit = real_world.query_tile(0, 638, 340)
    assert rc_start.land_id == 113 and summit.land_id == 113
    assert rc_start.selected_height_model == pytest.approx(32.0)
    assert summit.selected_height_model == pytest.approx(112.0)
    assert summit.selected_height_model - rc_start.selected_height_model == pytest.approx(80.0)

    # Route 45 bridge chunk 112 has overlapping multi-surface tiles (+24 water / +48 bridge)
    bridge_tile = real_world.query_tile(0, 20 * 32 + 13, 10 * 32 + 18)
    assert bridge_tile.land_id == 112
    assert len(bridge_tile.surface_candidates) >= 2
    heights = sorted(c.height_model for c in bridge_tile.surface_candidates)
    assert heights == [24.0, 48.0]


def test_t05_t06_route29_prop_and_incompatibility(real_world: WorldIndex) -> None:
    engine = EditEngine(real_world)
    tx = engine.begin_edit(base_revision=real_world.rom.sha256, title="Route 29 prop")

    # T06: model_id=0 is NOT in Area 2's building list (or incompatible)
    with pytest.raises(PdsmsError) as ei:
        engine.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=0,
            idempotency_key="bad-r29-prop",
            operations=[
                {
                    "op": "place_prop",
                    "map_ref": {"header_id": 33, "matrix_id": 0},
                    "model_id": 0,
                    "world_x": 597,
                    "world_z": 391,
                }
            ],
        )
    assert ei.value.code in (ErrorCode.TEXTURE_MISSING, ErrorCode.ASSET_INCOMPATIBLE)

    # Shared-chunk safety check: land_id=1 is referenced by Matrix 0 (18,12) AND Matrix 1 (0,0)
    with pytest.raises(PdsmsError) as ei_shared:
        engine.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=0,
            idempotency_key="shared-r29-prop",
            operations=[
                {
                    "op": "place_prop",
                    "map_ref": {"header_id": 33, "matrix_id": 0},
                    "model_id": 32,
                    "world_x": 597,
                    "world_z": 391,
                }
            ],
        )
    assert ei_shared.value.code == ErrorCode.SHARED_RESOURCE

    # T05: pick an unshared flat tile on Route 29 (land_id 2 or 3) and place compatible model_id=32
    r29 = MapRef(header_id=33, matrix_id=0)
    spot = real_world.find_placements(r29, intent="place_prop", footprint=(1, 1), max_candidates=1)["candidates"][0]
    wx, wz = spot["region"]["x_min"], spot["region"]["z_min"]
    engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="ok-r29-prop",
        operations=[
            {
                "op": "place_prop",
                "map_ref": {"header_id": 33, "matrix_id": 0},
                "model_id": 32,
                "world_x": wx,
                "world_z": wz,
            }
        ],
    )
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid"
    assert set(rep.member_diffs[0].preserved_sections) == {"extra", "nsbmd", "bdhc"}


def test_t07_t11_route29_native_3x2_grass_patch_full_pipeline(
    real_world: WorldIndex, tmp_path: Path
) -> None:
    jw = Java3dWorker()
    engine = EditEngine(real_world, java_worker=jw)
    r29 = MapRef(header_id=33, matrix_id=0)

    # 1. Discover valid 3x2 flat placement on Route 29
    placements = real_world.find_placements(r29, intent="place_grass", footprint=(3, 2), max_candidates=3)
    assert placements["candidates"], "Expected at least 3 valid flat 3x2 placements on Route 29"
    chosen = placements["candidates"][0]["region"]

    # 2. Begin transaction & stage place_grass (3x2 = 6 tiles)
    tx = engine.begin_edit(base_revision=real_world.rom.sha256, title="T07 Route 29 3x2 native grass")
    staged = engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="t07-r29-grass-v1",
        operations=[
            {
                "op": "place_grass",
                "map_ref": {"header_id": 33, "matrix_id": 0},
                "region": chosen,
                "elevation_policy": "preserve_existing_flat_surface",
                "encounter_policy": "preserve_existing_nonzero_bank",
            }
        ],
    )
    assert staged["diagnostics"][0]["encounter_walk_rate"] == 25

    # 3. Validate (runs binary, BDHC, DS budget, reachability, AND Nds4j 3D oracle if configured!)
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid", f"Unexpected blockers: {rep.blockers}"
    assert rep.validation_digest is not None
    diff = rep.member_diffs[0]
    # BDHC, buildings, extra MUST be preserved byte-exact; permissions + nsbmd MUST both change!
    assert "bdhc" in diff.preserved_sections
    assert "buildings" in diff.preserved_sections
    assert "extra" in diff.preserved_sections
    assert diff.before_sections["permissions"] != diff.after_sections["permissions"]
    assert diff.before_sections["nsbmd"] != diff.after_sections["nsbmd"]
    if jw.available:
        oracle = rep.checks["java_nds4j_oracle"][str(diff.member_id)]
        assert oracle["ok"] is True
        assert oracle["vertex_count_exact"] is True
        assert oracle["unexpected_changed_meshes"] == 0

    # 4. Preview diff + export bundle + idempotent apply & verify on isolated NARC copy (T11)
    bundle = export_patch_bundle(engine, tx_id=tx["tx_id"], validation_digest=rep.validation_digest)
    base_narc = tmp_path / "base_a065.narc"
    work_narc = tmp_path / "work_a065.narc"
    raw_narc = real_world.rom.read_file("a/0/6/5")
    base_narc.write_bytes(raw_narc)
    work_narc.write_bytes(raw_narc)

    a1 = apply_bundle_to_narc(bundle["bundle_dir"], work_narc)
    assert a1["applied_members"] == [diff.member_id]
    assert a1["untouched_members_verified"] == 675
    a2 = apply_bundle_to_narc(bundle["bundle_dir"], work_narc)
    assert a2["idempotent_noop"] is True

    ver = verify_narc_against_bundle(bundle["bundle_dir"], work_narc, baseline_narc_path=base_narc)
    assert ver["ok"] is True
    assert ver["unexpected_changes"] == []


def test_t13_route46_rock_climb_badge_ruleset_regression(real_world: WorldIndex) -> None:
    r46 = MapRef(header_id=48, matrix_id=0)
    # Without Plain badge (Whitney): Rock Climb tiles are NOT walkable
    r_no_plain = analyze_map_reachability(real_world, r46, badges=["zephyr", "hive"], ruleset="pkhg_re_r7_r8")
    # With Plain badge (pkHG-Re R7/R8 unlocks Rock Climb after Whitney): walkable tiles increase by the 5 Rock Climb tiles!
    r_with_plain = analyze_map_reachability(real_world, r46, badges=["zephyr", "hive", "plain"], ruleset="pkhg_re_r7_r8")
    assert r_with_plain.walkable_tile_count == r_no_plain.walkable_tile_count + 5


def test_p01_cherrygrove_city_egrass_injection_handoff_and_narc_verify(
    real_world: WorldIndex, tmp_path: Path
) -> None:
    """Lot 1 primary target: Cherrygrove City Chunk 5 (no native egrass, walk_rate=0 -> injection + explicit handoff)."""
    jw = Java3dWorker()
    engine = EditEngine(real_world, java_worker=jw)
    cg = MapRef(header_id=67, matrix_id=0)

    # Confirm Cherrygrove Chunk 5 has no native egrass and walk_rate == 0
    info = real_world.inspect_map(cg)
    assert info["encounters"]["walk_rate"] == 0
    ch5_meta = next(c for c in info["chunks"] if c["chunk_ref"]["land_id"] == 5)
    assert ch5_meta["is_shared"] is False
    assert ch5_meta["nsbmd_summary"]["has_native_egrass"] is False

    # find_placements must discover injectable candidates on Cherrygrove (excluding fenced-off isolated areas)
    placements = real_world.find_placements(cg, intent="place_grass", footprint=(3, 2), max_candidates=5)
    assert placements["candidates"]
    assert all(c["grass_backend_mode"] == "inject_new_egrass_material_shape" for c in placements["candidates"])

    # Chosen clean southwest lawn (3x2 = 6 tiles: x=546..548, z=405..406, off main roads/warps/NPCs/flowers)
    region = {"kind": "rect", "x_min": 546, "z_min": 405, "x_max": 548, "z_max": 406}
    tx = engine.begin_edit(base_revision=real_world.rom.sha256, title="P0.1 Cherrygrove 3x2 grass")

    # 1. With preserve_existing_nonzero_bank -> MUST block with ENCOUNTER_BANK_INVALID (never fabricate table!)
    with pytest.raises(PdsmsError) as ei:
        engine.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=0,
            idempotency_key="cg-strict-fail",
            operations=[
                {
                    "op": "place_grass",
                    "map_ref": {"header_id": 67, "matrix_id": 0},
                    "region": region,
                    "encounter_policy": "preserve_existing_nonzero_bank",
                }
            ],
        )
    assert ei.value.code == ErrorCode.ENCOUNTER_BANK_INVALID
    assert ei.value.details["handoff"]["handoff_type"] == "encounter_table_update"

    # 2. With require_handoff -> stages real NSBMD material+shape+SBC injection + 0x0002 permissions + handoff!
    staged = engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="cg-grass-p01-v1",
        operations=[
            {
                "op": "place_grass",
                "map_ref": {"header_id": 67, "matrix_id": 0},
                "region": region,
                "encounter_policy": "require_handoff",
            }
        ],
    )
    assert staged["modified_chunks"] == [5]
    diag = staged["diagnostics"][0]
    assert diag["playable_without_handoff"] is False
    assert diag["chunks"][0]["mesh_edit"]["mode"] == "inject_new_egrass_material_shape"
    assert len(staged["handoffs"]) == 1

    # 3. Validate: geometry_valid MUST be True, playable_ready MUST be False (explicit handoff distinction!)
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid"
    assert rep.geometry_valid is True
    assert rep.playable_ready is False
    assert any(b.code == ErrorCode.ENCOUNTER_HANDOFF_REQUIRED.value for b in rep.playability_blockers)
    assert rep.validation_digest is not None

    diff = rep.member_diffs[0]
    assert diff.member_id == 5
    assert set(diff.preserved_sections) == {"extra", "buildings", "bdhc"}
    assert diff.before_sections["permissions"] != diff.after_sections["permissions"]
    assert diff.before_sections["nsbmd"] != diff.after_sections["nsbmd"]

    mat_chk = rep.checks["material_textures_verified"]["5"]
    assert mat_chk["missing_textures"] == [] and mat_chk["missing_palettes"] == []
    assert mat_chk["after_materials"] == mat_chk["before_materials"] + 1
    assert mat_chk["after_shapes"] == mat_chk["before_shapes"] + 1

    if jw.available:
        oracle = rep.checks["java_nds4j_oracle"]["5"]
        assert oracle["ok"] is True
        assert oracle["orig_verts"] == 1876 and oracle["edit_verts"] == 1880
        assert oracle["vertex_count_exact"] is True
        assert oracle["untouched_other_meshes"] == 20
        assert oracle["unexpected_changed_meshes"] == 0
        assert oracle["missing_textures"] == 0 and oracle["missing_palettes"] == 0
        assert oracle["edited_material"] == "egrass"
        assert oracle["edited_texture"] == "egrass"
        assert oracle["edited_palette"] == "egrass_pl"

    # 4. Export bundle + idempotent NARC apply/verify (675/675 other members untouched!)
    bundle = export_patch_bundle(engine, tx_id=tx["tx_id"], validation_digest=rep.validation_digest)
    base_narc = tmp_path / "base_a065.narc"
    work_narc = tmp_path / "work_a065.narc"
    raw_narc = real_world.rom.read_file("a/0/6/5")
    base_narc.write_bytes(raw_narc)
    work_narc.write_bytes(raw_narc)

    a1 = apply_bundle_to_narc(bundle["bundle_dir"], work_narc)
    assert a1["applied_members"] == [5] and a1["untouched_members_verified"] == 675
    a2 = apply_bundle_to_narc(bundle["bundle_dir"], work_narc)
    assert a2["idempotent_noop"] is True
    ver = verify_narc_against_bundle(bundle["bundle_dir"], work_narc, baseline_narc_path=base_narc)
    assert ver["ok"] is True and ver["unexpected_changes"] == []


def test_p01_second_control_region_route46_chunk113_injection(real_world: WorldIndex) -> None:
    """Lot 1 second control region: Route 46 Chunk 113 (Area 9, no native egrass, walk_rate=25 -> playable_ready=True)."""
    jw = Java3dWorker()
    engine = EditEngine(real_world, java_worker=jw)
    r46 = MapRef(header_id=48, matrix_id=0)

    # Restrict placement search to Chunk 113 (x=608..639, z=320..351) which has NO native egrass shape!
    placements = real_world.find_placements(
        r46, intent="place_grass", footprint=(3, 2), rect=(608, 320, 639, 351), max_candidates=3
    )
    assert placements["candidates"]
    cand = placements["candidates"][0]
    assert cand["chunk"]["land_id"] == 113
    assert cand["grass_backend_mode"] == "inject_new_egrass_material_shape"

    tx = engine.begin_edit(base_revision=real_world.rom.sha256, title="P0.1 control Route 46 Chunk 113")
    engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="r46-ch113-control-v1",
        operations=[
            {
                "op": "place_grass",
                "map_ref": {"header_id": 48, "matrix_id": 0},
                "region": cand["region"],
                "encounter_policy": "preserve_existing_nonzero_bank",
            }
        ],
    )
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid"
    assert rep.geometry_valid is True
    assert rep.playable_ready is True
    assert rep.playability_blockers == []
    assert set(rep.member_diffs[0].preserved_sections) == {"extra", "buildings", "bdhc"}
    if jw.available:
        oracle = rep.checks["java_nds4j_oracle"]["113"]
        assert oracle["ok"] is True
        assert oracle["orig_verts"] == 2932 and oracle["edit_verts"] == 2936
        assert oracle["untouched_other_meshes"] == 20
        assert oracle["unexpected_changed_meshes"] == 0
        assert oracle["missing_textures"] == 0 and oracle["missing_palettes"] == 0

