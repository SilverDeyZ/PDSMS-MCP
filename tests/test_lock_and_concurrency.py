"""Lot 2 concurrency, SIGKILL dead-lock recovery, PID-reuse/reboot, and crash-point atomicity tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.io.workspace import TransactionWorkspace, current_lock_metadata
from pdsms_mcp.models import ErrorCode, PdsmsError
from pdsms_mcp.world.index import WorldIndex
from tests.synthetic_rom import build_synthetic_hgss_rom


def _python_env() -> dict[str, str]:
    env = dict(os.environ)
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = str(repo_root / "src")
    prev = env.get("PYTHONPATH", "")
    parts = [str(repo_root), src_dir]
    if prev:
        parts.append(prev)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def test_dead_lock_recovery_after_real_sigkill(tmp_path: Path) -> None:
    """Reproduces the exact Dragon SIGKILL scenario: killed holder leaves lock file, next worker recovers safely."""
    ws_root = tmp_path / ".pdsms-mcp"
    ws = TransactionWorkspace(ws_root)

    holder_code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from pdsms_mcp.io.workspace import TransactionWorkspace\n"
        f"ws = TransactionWorkspace(Path({str(ws_root)!r}))\n"
        "with ws.acquire_lock('test_lock'):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(60)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED", f"Child failed to acquire lock: {proc.stderr.read() if proc.stderr else ''}"
        lock_file = ws.locks_root / "test_lock.lock"
        assert lock_file.is_file()

        # Brutally kill the holder (SIGKILL on POSIX, TerminateProcess on Windows)
        proc.kill()
        proc.wait(timeout=5)
        assert lock_file.is_file(), "Orphaned lock file should still exist on disk right after SIGKILL"

        # New instance MUST deterministically recover the dead lock!
        ws2 = TransactionWorkspace(ws_root)
        with ws2.acquire_lock("test_lock") as info:
            assert info["recovered_stale_reason"] == "process_dead"
            assert info["pid"] == os.getpid()
        assert not lock_file.exists(), "Clean release must remove our lock file"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_live_lock_is_never_broken(tmp_path: Path) -> None:
    """A lock held by a provably live process MUST NOT be evicted; contender gets TX_CONFLICT."""
    ws_root = tmp_path / ".pdsms-mcp"
    ws = TransactionWorkspace(ws_root)
    release_flag = tmp_path / "release.flag"

    holder_code = (
        "import time\n"
        "from pathlib import Path\n"
        "from pdsms_mcp.io.workspace import TransactionWorkspace\n"
        f"ws = TransactionWorkspace(Path({str(ws_root)!r}))\n"
        f"flag = Path({str(release_flag)!r})\n"
        "with ws.acquire_lock('live_lock'):\n"
        "    print('LOCKED', flush=True)\n"
        "    while not flag.exists():\n"
        "        time.sleep(0.02)\n"
        "print('RELEASED', flush=True)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "LOCKED"
        lock_file = ws.locks_root / "live_lock.lock"
        before_raw = lock_file.read_text(encoding="utf-8")

        with pytest.raises(PdsmsError) as ei:
            ws.acquire_lock("live_lock").__enter__()
        assert ei.value.code == ErrorCode.TX_CONFLICT
        # Verify the live lock file was completely untouched
        assert lock_file.read_text(encoding="utf-8") == before_raw

        # Let child release gracefully
        release_flag.write_text("go", encoding="utf-8")
        assert proc.stdout.readline().strip() == "RELEASED"
        proc.wait(timeout=5)

        # Now acquisition succeeds cleanly
        with ws.acquire_lock("live_lock") as info:
            assert info["recovered_stale_reason"] is None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_pid_reuse_and_reboot_dead_lock_recovery(tmp_path: Path) -> None:
    """Locks with matching live PID but mismatched process_start_id (PID reuse) or boot_id (reboot) recover safely."""
    ws = TransactionWorkspace(tmp_path / ".pdsms-mcp")
    lock_file = ws.locks_root / "reuse_lock.lock"

    # Case 1: PID reuse (current live PID, different process_start_id)
    reused_meta = current_lock_metadata("stale_token_reuse")
    reused_meta["process_start_id"] = "linux_ticks:999999999999" if os.name == "posix" else "win_ft:1"
    lock_file.write_text(json.dumps(reused_meta), encoding="utf-8")

    with ws.acquire_lock("reuse_lock") as info:
        assert info["recovered_stale_reason"] == "pid_reused"

    # Case 2: Host reboot (current live PID, different boot_id)
    reboot_meta = current_lock_metadata("stale_token_reboot")
    reboot_meta["boot_id"] = "00000000-0000-0000-0000-000000000000" if os.name == "posix" else "win_boot:1000"
    lock_file.write_text(json.dumps(reboot_meta), encoding="utf-8")

    with ws.acquire_lock("reuse_lock") as info:
        assert info["recovered_stale_reason"] == "host_rebooted"


def test_crash_points_preserve_atomic_revision_and_idempotency(tmp_path: Path) -> None:
    """Crashing right before or right after state.json commit never exposes partial state and stays idempotent."""
    rom_path = build_synthetic_hgss_rom(tmp_path / "syn.nds")
    ws_root = tmp_path / ".pdsms-mcp"
    world = WorldIndex.open_rom(str(rom_path), project_alias="syn", workspace_root=str(ws_root))

    base_engine = EditEngine(world)
    tx = base_engine.begin_edit(base_revision=world.rom.sha256, title="Crash atomicity")
    op = [
        {
            "op": "place_grass",
            "map_ref": {"header_id": 33, "matrix_id": 0},
            "region": {"kind": "rect", "x_min": 14, "z_min": 14, "x_max": 16, "z_max": 15},
        }
    ]

    # 1. Crash BEFORE atomic state.json commit -> revision stays at 0, reader sees clean base, retry commits r1!
    def crash_before(point: str) -> None:
        if point == "before_state_commit":
            raise RuntimeError("SIMULATED_CRASH_BEFORE_STATE_COMMIT")

    crashing_engine_1 = EditEngine(world, crash_hook=crash_before)
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_BEFORE_STATE_COMMIT"):
        crashing_engine_1.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=0,
            idempotency_key="idem-crash-1",
            operations=op,
        )

    # Fresh reader after crash observes clean revision 0 (zero partial chunks!)
    observer = EditEngine(world)
    assert observer.get_staged_overrides(tx["tx_id"]) == {}
    # Retrying with same idempotency_key succeeds cleanly!
    res1 = observer.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=0,
        idempotency_key="idem-crash-1",
        operations=op,
    )
    assert res1["revision"] == 1
    assert observer.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=1).status == "valid"

    # 2. Crash AFTER atomic state.json commit for op2 -> r2 IS published; retry returns exact cached result!
    op2 = [
        {
            "op": "place_prop",
            "map_ref": {"header_id": 33, "matrix_id": 0},
            "model_id": 0,
            "world_x": 20,
            "world_z": 20,
        }
    ]

    def crash_after(point: str) -> None:
        if point == "after_state_commit":
            raise RuntimeError("SIMULATED_CRASH_AFTER_STATE_COMMIT")

    crashing_engine_2 = EditEngine(world, crash_hook=crash_after)
    with pytest.raises(RuntimeError, match="SIMULATED_CRASH_AFTER_STATE_COMMIT"):
        crashing_engine_2.stage_ops(
            tx_id=tx["tx_id"],
            expected_tx_revision=1,
            idempotency_key="idem-crash-2",
            operations=op2,
        )

    # Fresh engine after crash retries exact same call -> gets identical r2 result idempotently!
    recovered = EditEngine(world)
    res2_retry = recovered.stage_ops(
        tx_id=tx["tx_id"],
        expected_tx_revision=1,
        idempotency_key="idem-crash-2",
        operations=op2,
    )
    assert res2_retry["revision"] == 2
    assert res2_retry["total_operations"] == 2
    assert recovered.validate_tx(tx_id=tx["tx_id"], expected_tx_revision=2).status == "valid"


def test_two_simultaneous_workers_same_land_id_deterministic_conflict(tmp_path: Path) -> None:
    """Two simultaneous subprocess workers staging on the SAME land_id -> exactly 1 succeeds, 1 gets TX_CONFLICT."""
    rom_path = build_synthetic_hgss_rom(tmp_path / "syn.nds")
    ws_root = tmp_path / ".pdsms-mcp"
    go_flag = tmp_path / "go.flag"

    # Pre-create two separate open transactions targeting the same ROM
    world = WorldIndex.open_rom(str(rom_path), project_alias="syn", workspace_root=str(ws_root))
    eng = EditEngine(world)
    tx_a = eng.begin_edit(base_revision=world.rom.sha256, title="Worker A")["tx_id"]
    tx_b = eng.begin_edit(base_revision=world.rom.sha256, title="Worker B")["tx_id"]

    worker_script = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from pdsms_mcp.world.index import WorldIndex\n"
        "from pdsms_mcp.edit.engine import EditEngine\n"
        "from pdsms_mcp.models import PdsmsError\n"
        "rom_p, ws_p, go_p, tx_id, x_min = sys.argv[1:6]\n"
        "w = WorldIndex.open_rom(rom_p, project_alias='syn', workspace_root=ws_p)\n"
        "e = EditEngine(w)\n"
        "print('READY', flush=True)\n"
        "while not Path(go_p).exists():\n"
        "    time.sleep(0.005)\n"
        "try:\n"
        "    r = e.stage_ops(tx_id=tx_id, expected_tx_revision=0, idempotency_key='race-' + tx_id, operations=[{\n"
        "        'op': 'place_grass', 'map_ref': {'header_id': 33, 'matrix_id': 0},\n"
        "        'region': {'kind': 'rect', 'x_min': int(x_min), 'z_min': 14, 'x_max': int(x_min)+1, 'z_max': 15}\n"
        "    }])\n"
        "    print(json.dumps({'status': 'ok', 'tx_id': tx_id, 'revision': r['revision']}), flush=True)\n"
        "except PdsmsError as err:\n"
        "    print(json.dumps({'status': 'error', 'tx_id': tx_id, 'code': err.code.value}), flush=True)\n"
    )

    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_script, str(rom_path), str(ws_root), str(go_flag), tx_a, "14"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_script, str(rom_path), str(ws_root), str(go_flag), tx_b, "18"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    try:
        assert p1.stdout is not None and p2.stdout is not None
        assert p1.stdout.readline().strip() == "READY"
        assert p2.stdout.readline().strip() == "READY"
        # Release both workers simultaneously!
        go_flag.write_text("go", encoding="utf-8")
        r1 = json.loads(p1.stdout.readline())
        r2 = json.loads(p2.stdout.readline())
        p1.wait(timeout=10)
        p2.wait(timeout=10)

        statuses = sorted([r1["status"], r2["status"]])
        assert statuses == ["error", "ok"], f"Expected exactly 1 ok and 1 TX_CONFLICT, got: {r1}, {r2}"
        winner = r1 if r1["status"] == "ok" else r2
        loser = r1 if r1["status"] == "error" else r2
        assert loser["code"] == ErrorCode.TX_CONFLICT.value

        # Winning transaction must validate cleanly with zero corruption
        rep = EditEngine(world).validate_tx(tx_id=winner["tx_id"], expected_tx_revision=1)
        assert rep.status == "valid"
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)


def test_two_simultaneous_workers_disjoint_land_ids_both_succeed(tmp_path: Path) -> None:
    """Two simultaneous subprocess workers staging on DISJOINT land_ids (0 vs 1) BOTH succeed cleanly."""
    rom_path = build_synthetic_hgss_rom(tmp_path / "syn.nds")
    ws_root = tmp_path / ".pdsms-mcp"
    go_flag = tmp_path / "go_disjoint.flag"

    world = WorldIndex.open_rom(str(rom_path), project_alias="syn", workspace_root=str(ws_root))
    eng = EditEngine(world)
    tx_a = eng.begin_edit(base_revision=world.rom.sha256, title="Disjoint A")["tx_id"]
    tx_b = eng.begin_edit(base_revision=world.rom.sha256, title="Disjoint B")["tx_id"]

    worker_script = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from pdsms_mcp.world.index import WorldIndex\n"
        "from pdsms_mcp.edit.engine import EditEngine\n"
        "rom_p, ws_p, go_p, tx_id, x_min = sys.argv[1:6]\n"
        "w = WorldIndex.open_rom(rom_p, project_alias='syn', workspace_root=ws_p)\n"
        "e = EditEngine(w)\n"
        "print('READY', flush=True)\n"
        "while not Path(go_p).exists():\n"
        "    time.sleep(0.005)\n"
        "r = e.stage_ops(tx_id=tx_id, expected_tx_revision=0, idempotency_key='dis-' + tx_id, operations=[{\n"
        "    'op': 'place_grass', 'map_ref': {'header_id': 33, 'matrix_id': 0},\n"
        "    'region': {'kind': 'rect', 'x_min': int(x_min), 'z_min': 14, 'x_max': int(x_min)+1, 'z_max': 15}\n"
        "}])\n"
        "print(json.dumps({'status': 'ok', 'chunks': r['modified_chunks']}), flush=True)\n"
    )
    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_script, str(rom_path), str(ws_root), str(go_flag), tx_a, "14"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_script, str(rom_path), str(ws_root), str(go_flag), tx_b, "36"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_python_env(),
    )
    try:
        assert p1.stdout is not None and p2.stdout is not None
        assert p1.stdout.readline().strip() == "READY"
        assert p2.stdout.readline().strip() == "READY"
        go_flag.write_text("go", encoding="utf-8")
        r1 = json.loads(p1.stdout.readline())
        r2 = json.loads(p2.stdout.readline())
        p1.wait(timeout=10)
        p2.wait(timeout=10)
        assert r1 == {"status": "ok", "chunks": [0]}
        assert r2 == {"status": "ok", "chunks": [1]}
    finally:
        for p in (p1, p2):
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)
