# PDSMS-MCP

**Headless, transactional HGSS map editor & MCP server (`Native Edit` P0) for `pkHG-Re` / Pokémon HeartGold (US `IPKE`).**

PDSMS-MCP enables AI agents and CLI scripts to inspect existing HeartGold maps, verify exact BDHC elevations and directional reachability, stage atomic prop and native tall-grass edits (updating **real 3D NSBMD GX display lists + permissions together**), validate with an independent Java 3D oracle (**Nds4j**), and export deterministic, idempotent patch bundles for `hg-engine` — without ever overwriting `rom.nds`, running builds automatically, or bundling proprietary Nintendo files.

## Key Capabilities (P0.3)

- **Lossless HGSS Codecs (Pure Python):** Read-only NDS ROM + ARM9 BLZ decompression, lossless `NARC`, `MapHeader`, `MapMatrix`, `LandData` (`extra`/`PER`/`BLD`/`BMD0`/`BDHC`), 48-byte `BLD` props, HGSS 16-byte-header `BDHC` multi-surface height evaluator, `AreaData`, `AreaBuildingList`, `ZoneEvents`, `Encounters`, `NSBTX`, and `NSBMD`.
- **Surgical Native 3D Grass Writer:** Appends/removes native `egrass` quads directly in the chunk's `BMD0/MDL0` GX display list (`Y = ground + 2.0`, `Z_shift = +2.0`, 16 texels/tile UV repeat) while preserving **100% of all other shapes, materials, nodes, SBC, BDHC, and `extra` sections byte-for-byte**. Refuses (`MODEL_BACKEND_UNVERIFIED`) if a chunk lacks a verified native `egrass` shape rather than painting permissions alone.
- **Persistent Transactional Engine:** Crash-resumable `.pdsms-mcp/transactions/<tx_id>/`, optimistic concurrency (`expected_tx_revision`), idempotency keys, cross-transaction conflict detection, shared-chunk guard (`SHARED_RESOURCE`), full undo recomputation from base, and fresh `validation_digest` gating before export.
- **Deterministic Validation & Annotated Renders:** Binary round-trip, BDHC integrity, DS vertex/polygon/size budgets, directional reachability (1-way ledges, Surf, Rock Climb under configurable `pkHG-Re` R7/R8 badge ruleset), annotated 2D top-down Pillow overlays (numeric `world_x/world_z`, North arrow, grid, NPCs/warps/props, diff highlights), and optional out-of-process **Nds4j** 3D textured software rendering + glTF 2.0 export.
- **MCP `2025-11-25` Stdio Server & Matching CLI:** 17 strictly typed tools (`additionalProperties: false`), `structuredContent`, `ImageContent`, tool annotations, and matching `pdsms-cli` commands (`apply-narc`, `verify-narc`, `export-schemas`).

**Smart Drawing (P0.2):** enable the optional smart_drawing flag in pdsms_find_placement and place_grass / remove_grass. The tool draws native egrass_u, egrass_v, egrass_ro and egrass_ri edges, convex and concave corners on an 8-unit half-tile grid. Only the 16-unit core tiles receive encounter permissions. Existing grass redraws only its affected halo and the independent oracle checks multiple changed shapes. Flat unshared interior chunks only; cross-chunk halos, incompatible textures, occupied tiles, and mixed smart/core-only edits in the same transaction fail closed. Legacy core-only remains the API default. See docs/INTEGRATION-DOT.md, section 6.

**Native Terrain Editing (P0.3):** inspect and select intact native tree01 motifs and compatible lawn donors using `pdsms_inspect_terrain`. Remove, move or replace whole 2x2 singles and 4x2 native pairs; optionally narrow an intact pair to one native tree plus lawn. Tree billboards are never clipped. Floor repair uses exact native material/UV interpolation, explicit donor-derived permissions, flat BDHC and unrelated mesh preservation. Ambiguous strips, unknown transforms, unsafe topology, shared chunks and new canopy seam overhangs refuse atomically. See [docs/NATIVE-TERRAIN.md](docs/NATIVE-TERRAIN.md) for strict payloads and limitations.

## Installation (Windows / WSL / Linux)

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

Optional: compile the headless Java 3D renderer & independent NSBMD oracle (`worker-java`, JDK 17+) following [worker-java/README.md](worker-java/README.md).

## Configuration

Copy [examples/projects.example.json](examples/projects.example.json) to a local path outside Git and point `PDSMS_PROJECTS_CONFIG` to it (or set `PDSMS_ROM_PATH` for single-ROM local dev). **Never commit ROMs, saves, or extracted Nintendo binaries.**

```bash
export PDSMS_PROJECTS_CONFIG=/path/to/your/projects.json
# Optional Nds4j 3D worker:
export PDSMS_NDS4J_CLASSES=/path/to/worker-java/build/nds4j
export PDSMS_JAVA_WORKER_CLASSES=/path/to/worker-java/build/worker
```

## Running the MCP Server (stdio)

```bash
pdsms-mcp
# or:
python3 -m pdsms_mcp.server
```

Example MCP client entry (adapt to your client's JSON config format):
```json
{
  "command": "python3",
  "args": ["-m", "pdsms_mcp.server"],
  "env": {
    "PDSMS_PROJECTS_CONFIG": "/path/to/projects.json"
  }
}
```

## Running Tests

### Offline CI Suite (no ROM required — synthetic HGSS fixtures + MCP stdio protocol)
```bash
pytest -v
```

### Real HeartGold US / pkHG-Re Integration Suite (T01–T13)
```bash
PDSMS_ROM_PATH=/path/to/readonly/rom.nds \
PDSMS_NDS4J_CLASSES=/path/to/worker-java/build/nds4j \
PDSMS_JAVA_WORKER_CLASSES=/path/to/worker-java/build/worker \
pytest -v
```

## Documentation & Artifacts

- [STATE.md](STATE.md) — Current milestone status, verified proofs, known limitations, and next actions.
- [docs/ADR-001-native-edit-vs-pdsms.md](docs/ADR-001-native-edit-vs-pdsms.md) — Phase 0 spike results & backend decision.
- [docs/FORMATS.md](docs/FORMATS.md) — Verified HGSS binary layouts & coordinate conventions.
- [docs/INTEGRATION-DOT.md](docs/INTEGRATION-DOT.md) — `hg-engine` Makefile hook, `apply-narc`/`verify-narc`, and emulator QA checklist.
- [schemas/](schemas/) — Versioned strict JSON Schemas for all 17 MCP tools.
- [examples/](examples/) — Transcripts for inspection, prop editing, and 3×2 native grass patch editing.
