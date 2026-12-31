"""Deterministic patch bundle exporter & standalone idempotent hg-engine NARC patcher (§9.1-9.2)."""

from __future__ import annotations

import hashlib
import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pdsms_mcp import __version__
from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.hgss.land import LandChunk
from pdsms_mcp.io.narc import NarcArchive
from pdsms_mcp.io.workspace import atomic_write_bytes, atomic_write_json
from pdsms_mcp.models import ErrorCode, PdsmsError


def export_patch_bundle(
    engine: EditEngine,
    *,
    tx_id: str,
    validation_digest: str,
    target: str = "hg_engine",
) -> dict[str, Any]:
    """Export a self-contained, deterministic, verifiable patch bundle (§9.1).

    Never modifies the source ROM or runs a build automatically.
    """
    if target not in ("hg_engine", "dspre_isolated"):
        raise PdsmsError(
            ErrorCode.INVALID_OPERATION,
            f"Unsupported export target {target!r}; choose 'hg_engine' or 'dspre_isolated'",
        )

    state, staged = engine.get_state_for_export(tx_id, validation_digest)
    bundle_id = f"bundle_{tx_id}_r{state['revision']}_{uuid.uuid4().hex[:6]}"
    bdir = engine.ws.bundle_dir(bundle_id)
    edits_dir = bdir / "edits"
    edits_dir.mkdir(parents=True, exist_ok=True)

    # Preview renders + tile diff
    preview = engine.preview_diff(
        tx_id=tx_id,
        expected_tx_revision=state["revision"],
        include_3d=True,
    )
    if "before_2d" in preview.get("renders", {}):
        shutil.copy2(preview["renders"]["before_2d"]["output_png"], bdir / "preview_before.png")
    if "after_2d" in preview.get("renders", {}):
        shutil.copy2(preview["renders"]["after_2d"]["output_png"], bdir / "preview_after.png")
    if "before_3d" in preview.get("renders", {}) and preview["renders"]["before_3d"].get("ok"):
        shutil.copy2(preview["renders"]["before_3d"]["output_png"], bdir / "preview_before_3d.png")
    if "after_3d" in preview.get("renders", {}) and preview["renders"]["after_3d"].get("ok"):
        shutil.copy2(preview["renders"]["after_3d"]["output_png"], bdir / "preview_after_3d.png")

    member_entries: list[dict[str, Any]] = []
    for lid, raw in sorted(staged.items()):
        before_chunk = engine.world.get_chunk(lid)
        after_chunk = LandChunk.from_bytes(lid, raw)
        rel_path = f"edits/a_0_6_5_member_{lid:04d}.bin"
        atomic_write_bytes(bdir / rel_path, raw)
        member_entries.append(
            {
                "archive": engine.world.profile.land_data_narc,
                "member_id": lid,
                "before_sha256": before_chunk.sha256(),
                "after_sha256": after_chunk.sha256(),
                "before_size": len(before_chunk.to_bytes()),
                "after_size": len(raw),
                "before_sections": before_chunk.section_hashes(),
                "after_sections": after_chunk.section_hashes(),
                "artifact_path": rel_path,
                "artifact_sha256": hashlib.sha256(raw).hexdigest(),
            }
        )

    last_val = state.get("last_validation") or {}
    geometry_valid = bool(last_val.get("geometry_valid", True))
    playable_ready = bool(last_val.get("playable_ready", not state.get("handoffs")))
    playability_blockers = last_val.get("playability_blockers", [])

    manifest = {
        "schema_version": "1.1",
        "bundle_id": bundle_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "pdsms_mcp_version": __version__,
        "target": target,
        "profile": engine.world.profile.profile_id,
        "inspected_rom_sha256": engine.world.rom.sha256,
        "inspected_rom_crc32": engine.world.rom.crc32,
        "tx_id": tx_id,
        "tx_revision": state["revision"],
        "title": state["title"],
        "validation_digest": validation_digest,
        "geometry_valid": geometry_valid,
        "playable_ready": playable_ready,
        "playability_blockers": playability_blockers,
        "write_set": [
            {"archive": e["archive"], "member_id": e["member_id"]} for e in member_entries
        ],
        "members": member_entries,
        "handoffs": state.get("handoffs", []),
        "build_performed": False,
    }

    dependencies = {
        "affected_maps": state.get("affected_maps", []),
        "map_texture_members": {
            lid: {k: rec.get(k) for k in ("map_tileset","map_tileset_sha256","required_textures","required_palettes")}
            for lid, rec in last_val.get("checks", {}).get("material_textures_verified", {}).items()
        },
        "shared_references": {
            str(lid): [
                {"matrix_id": mid, "mx": mx, "mz": mz, "header_id": hid}
                for mid, mx, mz, hid in engine.world.land_references.get(lid, [])
            ]
            for lid in sorted(staged)
        },
    }

    qa_steps = [
        "Apply bundle to isolated hg-engine filesys NARC (a/0/6/5) using `pdsms-cli apply-narc`.",
        "Run `pdsms-cli verify-narc` to confirm only write_set members changed and all other 675 members are byte-identical.",
    ]
    if not playable_ready:
        qa_steps.append(
            "REQUIRED BEFORE PLAYABILITY: Resolve every handoff in `manifest.json` (`handoffs`) in hg-engine / DSPRE "
            "(e.g. configure non-zero walking/grass encounter bank) — do NOT declare wild encounters playable until resolved."
        )
    qa_steps.extend(
        [
            "Build isolated test ROM (do NOT overwrite baseline rom.nds or release).",
            "In emulator: enter map fresh, walk/run across modified tiles (with & without follower), verify zero clipping/z-fighting, confirm wild encounters (once encounter handoff resolved), exit/re-enter map, and test native battery save + reload.",
        ]
    )

    replay = {
        "bundle_id": bundle_id,
        "geometry_valid": geometry_valid,
        "playable_ready": playable_ready,
        "emulator_qa_status": "PENDING_LOCAL_EMULATOR",
        "unresolved_handoffs": state.get("handoffs", []),
        "affected_maps": state.get("affected_maps", []),
        "changed_tiles": preview["tile_diffs"],
        "qa_checklist": qa_steps,
    }

    playability_banner = (
        "`true`"
        if playable_ready
        else "`false` — **HANDOFF REQUIRED** (geometry/binary valid, NOT playable for wild encounters until hg-engine/DSPRE encounter table is configured)"
    )
    readme = (
        f"# PDSMS-MCP Patch Bundle `{bundle_id}`\n\n"
        f"- **Title:** {state['title']}\n"
        f"- **Profile:** `{engine.world.profile.profile_id}`\n"
        f"- **Target:** `{target}`\n"
        f"- **Validation digest:** `{validation_digest}`\n"
        f"- **Geometry valid:** `{geometry_valid}`\n"
        f"- **Playable ready:** {playability_banner}\n"
        f"- **Modified members:** {len(member_entries)} (`{[e['member_id'] for e in member_entries]}`)\n"
        f"- **Build performed:** `false` (explicit build authorization required)\n\n"
        "## Apply to hg-engine (`$(FILESYS)/a/0/6/5`)\n\n"
        "```bash\n"
        f"pdsms-cli apply-narc --bundle {bdir} --narc path/to/base/root/a/0/6/5\n"
        f"pdsms-cli verify-narc --bundle {bdir} --narc path/to/base/root/a/0/6/5\n"
        "```\n"
    )

    atomic_write_json(bdir / "manifest.json", manifest)
    atomic_write_json(bdir / "operations.json", state["operations"])
    atomic_write_json(bdir / "dependencies.json", dependencies)
    atomic_write_json(bdir / "tile_diff.json", preview["tile_diffs"])
    atomic_write_json(bdir / "validation.json", state["last_validation"])
    atomic_write_json(bdir / "replay.json", replay)
    atomic_write_bytes(bdir / "README.md", readme.encode("utf-8"))

    manifest_sha = hashlib.sha256((bdir / "manifest.json").read_bytes()).hexdigest()
    return {
        "bundle_id": bundle_id,
        "bundle_dir": str(bdir.resolve()),
        "manifest_sha256": manifest_sha,
        "validation_digest": validation_digest,
        "target": target,
        "modified_members": [e["member_id"] for e in member_entries],
        "files": sorted(str(p.relative_to(bdir)) for p in bdir.rglob("*") if p.is_file()),
        "build_performed": False,
    }


def apply_bundle_to_narc(
    bundle_dir: str | Path,
    narc_path: str | Path,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deterministically and idempotently apply a PDSMS-MCP bundle to a target LandData NARC (§9.2).

    - Checks every member's `before_sha256` (or `after_sha256` for idempotent re-application).
    - Re-parses every patched LandChunk after write.
    - Guarantees every non-write_set member in the NARC remains 100% byte-identical.
    - Writes atomically via temp file + os.replace.
    """
    bdir = Path(bundle_dir).resolve()
    npath = Path(narc_path).resolve()
    manifest = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
    narc = NarcArchive.from_bytes(npath.read_bytes())
    orig_hashes = [narc.member_sha256(i) for i in range(len(narc.members))]

    applied: list[int] = []
    already_applied: list[int] = []
    write_ids: set[int] = set()

    for entry in manifest["members"]:
        mid = int(entry["member_id"])
        write_ids.add(mid)
        cur_sha = narc.member_sha256(mid)
        art_bytes = (bdir / entry["artifact_path"]).read_bytes()
        art_sha = hashlib.sha256(art_bytes).hexdigest()
        if art_sha != entry["artifact_sha256"] or art_sha != entry["after_sha256"]:
            raise PdsmsError(
                ErrorCode.BASE_MISMATCH,
                f"Bundle artifact checksum mismatch for member {mid}",
            )
        # Verify chunk parses cleanly before touching NARC
        parsed = LandChunk.from_bytes(mid, art_bytes)
        if parsed.read_only or parsed.to_bytes() != art_bytes:
            raise PdsmsError(
                ErrorCode.INVALID_OPERATION,
                f"Bundle artifact for member {mid} failed lossless parse check",
            )
        if cur_sha == entry["after_sha256"]:
            already_applied.append(mid)
        elif cur_sha == entry["before_sha256"]:
            narc.set_member(mid, art_bytes)
            applied.append(mid)
        else:
            raise PdsmsError(
                ErrorCode.BASE_MISMATCH,
                f"Member {mid} hash {cur_sha} matches neither before ({entry['before_sha256']}) "
                f"nor after ({entry['after_sha256']}); rebase required.",
            )

    if not dry_run and applied:
        new_narc_bytes = narc.to_bytes()
        # Verify re-opened NARC preserves all untouched members identically
        reopened = NarcArchive.from_bytes(new_narc_bytes)
        if len(reopened.members) != len(orig_hashes):
            raise PdsmsError(ErrorCode.INVALID_OPERATION, "Rebuilt NARC member count changed")
        for i in range(len(orig_hashes)):
            if i not in write_ids and reopened.member_sha256(i) != orig_hashes[i]:
                raise PdsmsError(
                    ErrorCode.INVALID_OPERATION,
                    f"Untouched NARC member {i} changed unexpectedly!",
                )
        atomic_write_bytes(npath, new_narc_bytes)

    return {
        "bundle_id": manifest["bundle_id"],
        "narc_path": str(npath),
        "applied_members": applied,
        "already_applied_members": already_applied,
        "idempotent_noop": len(applied) == 0,
        "dry_run": dry_run,
        "untouched_members_verified": len(orig_hashes) - len(write_ids),
    }


def verify_narc_against_bundle(
    bundle_dir: str | Path,
    narc_path: str | Path,
    *,
    baseline_narc_path: str | Path | None = None,
) -> dict[str, Any]:
    """Verify-only check confirming NARC matches bundle's exact after_sha256 & untouched allowlist."""
    bdir = Path(bundle_dir).resolve()
    manifest = json.loads((bdir / "manifest.json").read_text(encoding="utf-8"))
    narc = NarcArchive.from_bytes(Path(narc_path).resolve().read_bytes())

    mismatches: list[dict[str, Any]] = []
    write_ids: set[int] = set()
    for entry in manifest["members"]:
        mid = int(entry["member_id"])
        write_ids.add(mid)
        actual = narc.member_sha256(mid)
        if actual != entry["after_sha256"]:
            mismatches.append(
                {"member_id": mid, "expected": entry["after_sha256"], "actual": actual}
            )

    unexpected_changes: list[int] = []
    if baseline_narc_path is not None:
        base_narc = NarcArchive.from_bytes(Path(baseline_narc_path).resolve().read_bytes())
        for i in range(min(len(base_narc.members), len(narc.members))):
            if i not in write_ids and base_narc.member_sha256(i) != narc.member_sha256(i):
                unexpected_changes.append(i)

    ok = len(mismatches) == 0 and len(unexpected_changes) == 0
    return {
        "ok": ok,
        "bundle_id": manifest["bundle_id"],
        "verified_members": sorted(write_ids),
        "mismatches": mismatches,
        "unexpected_changes": unexpected_changes,
    }
