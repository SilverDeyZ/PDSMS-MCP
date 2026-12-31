# Third-Party Notices & Reference Attribution

PDSMS-MCP contains clean-room Python codecs, synthetic test fixtures, and an optional out-of-process Java worker bridge. **No proprietary Nintendo ROMs, SDK binaries (e.g., g3dcvtr), or extracted game assets are distributed in this repository.**

## External Libraries & Optional Backends

1. **Nds4j** (`https://github.com/turtleisaac/Nds4j`)
   - **License:** GNU General Public License v3.0 (GPL-3.0)
   - **Pinned commit evaluated in Phase 0:** `d6d1148966367250158101ab40eb8f90fc427a1e`
   - **Usage:** Optional external Java subprocess (`worker-java`) used as an independent 3D software renderer, glTF 2.0 exporter, and NSBMD round-trip oracle. Not vendored into this repository; users build `worker-java` locally against their own checkout of Nds4j if desired. Note GPL-3.0 obligations if distributing combined JVM binaries.

2. **Pydantic** (`https://github.com/pydantic/pydantic`) — MIT License.
3. **Pillow** (`https://github.com/python-pillow/Pillow`) — MIT-CMU License.
4. **Model Context Protocol (MCP) Python SDK** (`https://github.com/modelcontextprotocol/python-sdk`) — MIT License (optional dependency; core server also implements MCP 2025-11-25 stdio JSON-RPC 2.0 directly).

## Technical Format References Consulted (Documentation / Study Only)

- **pret/pokeheartgold** (`https://github.com/pret/pokeheartgold`) — MapHeader, ZoneEvents, MetatileBehavior constants, and map IDs.
- **pret/pokeplatinum** (`https://github.com/pret/pokeplatinum/blob/main/docs/maps/bdhc.md`) — BDHC plane/strip theory.
- **DSPRE** (`https://github.com/DS-Pokemon-Rom-Editor/DSPRE`) — HeartGold US ARM9 MapHeader table offset (`0xF6BE0`) and AreaData layout cross-check.
- **scurest/nsbmd_docs & apicula** (`https://github.com/scurest/nsbmd_docs`) — Nitro 3D BMD0/MDL0/GX display list documentation.
- **Pokémon DS Map Studio (PDSMS)** (`https://github.com/Trifindo/Pokemon-DS-Map-Studio`) — P1 authoring target specification.
