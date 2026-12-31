"""Transactional tests covering T05, T06, T08, T09, T10, T11, T12 on synthetic HGSS ROM."""

from __future__ import annotations

from pathlib import Path

import pytest

from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.integrations.hg_engine import (
    apply_bundle_to_narc,
    export_patch_bundle,
    verify_narc_against_bundle,
)
from pdsms_mcp.models import ErrorCode, PdsmsError
from pdsms_mcp.world.index import WorldIndex
from tests.synthetic_rom import build_synthetic_hgss_rom


@pytest.fixture()
def synthetic_world(tmp_path: Path) -> WorldIndex:
    rom_path = build_synthetic_hgss_rom(tmp_path / "syn.nds")
    ws = tmp_path / ".pdsms-mcp"
    return WorldIndex.open_rom(str(rom_path), project_alias="syn", workspace_root=str(ws))


def test_t05_and_t06_prop_placement_and_incompatibility(synthetic_world: WorldIndex) -> None:
    engine = EditEngine(synthetic_world)
    tx = engine.begin_edit(base_revision=synthetic_world.rom.sha256, title="T05/T06 prop test")

    # T06: incompatible model_id=1 must fail with TEXTURE_MISSING / ASSET_INCOMPATIBLE
    with pytest.raises(PdsmsError) as ei:
        engine.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=0,
            idempotency_key="bad-prop",
            operations=[
                {
                    "op": "place_prop",
                    "map_ref": {"header_id": 33, "matrix_id": 0},
                    "model_id": 1,
                    "world_x": 15,
                    "world_z": 15,
                }
            ],
        )
    assert ei.value.code in (ErrorCode.TEXTURE_MISSING, ErrorCode.ASSET_INCOMPATIBLE)

    # T05: compatible model_id=0 succeeds, exact 48B BLD, untouched extra/nsbmd/bdhc
    res = engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="good-prop",
        operations=[
            {
                "op": "place_prop",
                "map_ref": {"header_id": 33, "matrix_id": 0},
                "model_id": 0,
                "world_x": 15,
                "world_z": 15,
            }
        ],
    )
    assert res["revision"] == 1
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid"
    diff0 = rep.member_diffs[0]
    assert set(diff0.preserved_sections) == {"extra", "nsbmd", "bdhc"}


def test_t08_cross_chunk_grass_split_and_slope_and_shared_refusal(synthetic_world: WorldIndex) -> None:
    engine = EditEngine(synthetic_world)
    tx = engine.begin_edit(base_revision=synthetic_world.rom.sha256, title="T08 grass boundary")

    # Cross-chunk 2x2 grass spanning Chunk 0 (x=31) and Chunk 1 (x=32) splits atomically!
    res = engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="split-grass",
        operations=[
            {
                "op": "place_grass",
                "map_ref": {"header_id": 33, "matrix_id": 0},
                "region": {"kind": "rect", "x_min": 31, "z_min": 14, "x_max": 32, "z_max": 15},
            }
        ],
    )
    assert res["modified_chunks"] == [0, 1]
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid"

    # Sloped / non-encounter chunk 3 -> refused cleanly (ENCOUNTER_BANK_INVALID)
    tx2 = engine.begin_edit(base_revision=synthetic_world.rom.sha256, title="T08 slope refusal")
    with pytest.raises(PdsmsError) as ei:
        engine.stage_ops(
            tx_id=tx2["tx_id"],
            expected_tx_revision=0,
            idempotency_key="slope-1",
            operations=[
                {
                    "op": "place_grass",
                    "map_ref": {"header_id": 34, "matrix_id": 0},
                    "region": {"kind": "rect", "x_min": 66, "z_min": 5, "x_max": 67, "z_max": 6},
                }
            ],
        )
    assert ei.value.code == ErrorCode.ENCOUNTER_BANK_INVALID

    # Shared chunk 2 -> refused with SHARED_RESOURCE by default
    with pytest.raises(PdsmsError) as ei2:
        engine.stage_ops(
            tx_id=tx2["tx_id"],
            expected_tx_revision=0,
            idempotency_key="shared-1",
            operations=[
                {
                    "op": "place_grass",
                    "map_ref": {"header_id": 35, "matrix_id": 0},
                    "region": {"kind": "rect", "x_min": 5, "z_min": 35, "x_max": 6, "z_max": 36},
                }
            ],
        )
    assert ei2.value.code == ErrorCode.SHARED_RESOURCE


def test_t09_blocking_corridor_or_warp_blocked(synthetic_world: WorldIndex) -> None:
    engine = EditEngine(synthetic_world)
    tx = engine.begin_edit(base_revision=synthetic_world.rom.sha256, title="T09 disconnect")

    # Placing prop directly on warp (4,4) is blocked at staging
    with pytest.raises(PdsmsError) as ei:
        engine.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=0,
            idempotency_key="warp-block",
            operations=[
                {
                    "op": "place_prop",
                    "map_ref": {"header_id": 33, "matrix_id": 0},
                    "model_id": 0,
                    "world_x": 4,
                    "world_z": 4,
                }
            ],
        )
    assert ei.value.code == ErrorCode.FOOTPRINT_OCCUPIED

    # Placing solid prop in the sole 1-tile bottleneck (10,15) severs Route 29 -> validation BLOCKS!
    engine.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="corridor-block",
        operations=[
            {
                "op": "place_prop",
                "map_ref": {"header_id": 33, "matrix_id": 0},
                "model_id": 0,
                "world_x": 10,
                "world_z": 15,
            }
        ],
    )
    rep = engine.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1)
    assert rep.status == "blocked"
    assert any(b.code == ErrorCode.REGION_DISCONNECTED.value for b in rep.blockers)


def test_t10_t11_t12_concurrency_idempotency_crash_resume_and_narc_apply(
    synthetic_world: WorldIndex, tmp_path: Path
) -> None:
    engine = EditEngine(synthetic_world)
    tx1 = engine.begin_edit(base_revision=synthetic_world.rom.sha256, title="Agent 1")
    tx2 = engine.begin_edit(base_revision=synthetic_world.rom.sha256, title="Agent 2")

    op_c0 = [
        {
            "op": "place_grass",
            "map_ref": {"header_id": 33, "matrix_id": 0},
            "region": {"kind": "rect", "x_min": 14, "z_min": 14, "x_max": 16, "z_max": 15},
        }
    ]
    r1 = engine.stage_ops(tx_id=tx1["tx_id"], expected_tx_revision=0, idempotency_key="k1", operations=op_c0)
    # Same idempotency_key + same payload -> identical result
    assert engine.stage_ops(tx_id=tx1["tx_id"], expected_tx_revision=0, idempotency_key="k1", operations=op_c0) == r1
    # Same idempotency_key + different payload -> IDEMPOTENCY_CONFLICT
    with pytest.raises(PdsmsError) as ei:
        engine.stage_ops(
            tx_id=tx1["tx_id"],
            expected_tx_revision=1,
            idempotency_key="k1",
            operations=[
                {
                    "op": "place_prop",
                    "map_ref": {"header_id": 33, "matrix_id": 0},
                    "model_id": 0,
                    "world_x": 18,
                    "world_z": 18,
                }
            ],
        )
    assert ei.value.code == ErrorCode.IDEMPOTENCY_CONFLICT

    # T10: Second agent targeting the SAME chunk 0 -> TX_CONFLICT
    with pytest.raises(PdsmsError) as ei2:
        engine.stage_ops(tx_id=tx2["tx_id"], expected_tx_revision=0, idempotency_key="k2", operations=op_c0)
    assert ei2.value.code == ErrorCode.TX_CONFLICT

    # Second agent targeting DISJOINT chunk 1 -> succeeds in parallel!
    r2 = engine.stage_ops(
        tx_id=tx2["tx_id"],
        expected_tx_revision=0,
        idempotency_key="k2-disjoint",
        operations=[
            {
                "op": "place_grass",
                "map_ref": {"header_id": 33, "matrix_id": 0},
                "region": {"kind": "rect", "x_min": 35, "z_min": 10, "x_max": 37, "z_max": 11},
            }
        ],
    )
    assert r2["modified_chunks"] == [1]

    # T12: Simulate process restart (fresh EditEngine instance) and resume tx1
    engine_restarted = EditEngine(synthetic_world)
    rep = engine_restarted.validate_tx(tx_id=tx1["tx_id"], expected_tx_revision=1)
    assert rep.status == "valid"
    digest = rep.validation_digest
    assert digest is not None

    # T11: Export bundle & idempotent apply + verify on isolated NARC copy
    bundle = export_patch_bundle(engine_restarted, tx_id=tx1["tx_id"], validation_digest=digest)
    base_narc = tmp_path / "base_a065.narc"
    target_narc = tmp_path / "work_a065.narc"
    narc_bytes = synthetic_world.rom.read_file("a/0/6/5")
    base_narc.write_bytes(narc_bytes)
    target_narc.write_bytes(narc_bytes)

    res_apply1 = apply_bundle_to_narc(bundle["bundle_dir"], target_narc)
    assert res_apply1["applied_members"] == [0]
    assert not res_apply1["idempotent_noop"]

    # Idempotent second apply -> clean no-op
    res_apply2 = apply_bundle_to_narc(bundle["bundle_dir"], target_narc)
    assert res_apply2["idempotent_noop"]
    assert res_apply2["already_applied_members"] == [0]

    ver = verify_narc_against_bundle(bundle["bundle_dir"], target_narc, baseline_narc_path=base_narc)
    assert ver["ok"]
    assert ver["unexpected_changes"] == []

    # Undo invalidates prior validation digest (VALIDATION_STALE!)
    u = engine_restarted.undo(tx_id=tx1["tx_id"], expected_tx_revision=1)
    assert u["revision"] == 2
    with pytest.raises(PdsmsError) as ei3:
        export_patch_bundle(engine_restarted, tx_id=tx1["tx_id"], validation_digest=digest)
    assert ei3.value.code == ErrorCode.VALIDATION_STALE
