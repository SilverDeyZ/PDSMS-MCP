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
