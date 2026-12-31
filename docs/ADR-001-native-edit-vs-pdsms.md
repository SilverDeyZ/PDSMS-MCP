# ADR-001: Native Incremental HGSS Edit vs PDSMS Authoring & 3D Backend Decision

- **Date:** 2026-12-31
- **Status:** Accepted (Phase 0 Spike Validated)
- **Project:** PDSMS-MCP (`pkHG-Re` / Pokémon HeartGold US `IPKE`)

## Context

Pokémon DS Map Studio (PDSMS) and its 3D fork cannot losslessly re-import official Nintendo HGSS maps for incremental edits. At the same time, our primary studio goal (P0) is **surgical modification of existing Johto maps** (adding a 3×2 playable tall grass patch, placing/moving/removing native props, validating permissions & BDHC heights) without corrupting surrounding geometry, vertex colors, normals, materials, palettes, animations, or `extra` sections, and without bypassing `hg-engine`'s reproducible build chain.

## Phase 0 Empirical Findings (HeartGold US `IPKE`, CRC32 `C180A0E9`)

1. **Lossless HGSS Binary Corpus:**
   - `a/0/6/5` (`LandData`): **676 / 676** chunks parsed and serialized with 0-byte diff on no-op (`marker=0x1234`, `PER=2048B`, `BLD % 48 == 0`, `BMD0`, `BDHC`). Chunk 112 `extra=96B` preserved byte-for-byte.
   - `a/0/4/1` (`MapMatrix`): **288 / 288** matrices parsed losslessly; Matrix 0 (`47×17`) matches Route 29/30/31/45/46 cell & header mappings exactly.
   - `BDHC`: **676 / 676** HGSS 16-byte-header BDHC tables parsed losslessly. Route 46 verified at `+32.0` (Rock Climb start `(631,343)`) and `+112.0` (Axew summit `(638,340)`), Δ = `+80.0`. Route 45 Chunk 112 multi-surface bridge overlaps verified (`+24.0` water vs `+48.0` bridge deck).
   - `BLD`: 48-byte records verified across all 676 chunks (`u32 model_id`, `fx16.16 x/y/z` in chunk-relative tiles, `u32 rot_x/y/z`, `fx20.12 scale_x/y/z`, 8B tail preserved byte-for-byte).
   - `a/0/3/2` (`ZoneEvents`): **491 / 491** banks parsed cleanly.
   - `a/0/3/7` (`Encounters`): **142 / 142** banks (`196B` each) parsed cleanly (`Route 29 bank 1 walk_rate=25`).

2. **Native NSBMD (`BMD0/MDL0`) Grass Spike on Route 29 Chunk 1 (`a/0/6/5[1]` + `a/0/4/4[2]`):**
   - `100 / 103` tall-grass chunks in HeartGold US (including all chunks of Routes 29, 30, 31, 45, and Route 46 Chunk 114) already contain a native `egrass` material/shape (`tex=egrass`, `pal=egrass_pl`, `GL_QUADS`, `NORMAL=(0,+1,0)`, `Y = Y_ground + 2.0`, `Z_shift = +2.0`, 16 texels/tile repeat).
   - Surgically appending a 3×2 quad (`+68 bytes`, `+4 verts`, `+1 quad`) directly to `Shape[8]` (`egrass`) while shifting subsequent shape `ofs_dl` and updating `ModelInfo` counts keeps **16 / 16 other shapes 100% byte-identical**.

3. **Independent 3D Oracle Evaluation — Nds4j (`turtleisaac/Nds4j`):**
   - **Pinned commit:** `d6d1148966367250158101ab40eb8f90fc427a1e`
   - **License:** GPL-3.0
   - **Compile:** 84 Java files compile offline on JDK 17/21 with **zero external runtime dependencies** (pure JVM, headless).
   - **Verification:** Confirmed byte-exact `ModelSet.save()`, external `TextureSet` (`a/0/4/4[2]`) resolution, `SoftwareRenderer` before/after textured 3D render (`777` changed pixels at `-55°`, zero z-fighting), `GltfExporter` glTF 2.0 export, and exact vertex count (`992/992`) with `0` unexpected mesh changes.

## Decision

1. **P0 Native Edit Core in Python (`pdsms_mcp`):** Pure-Python lossless HGSS codecs + surgical native `egrass` GX display list writer + transactional staging engine + MCP 2025-11-25 stdio server + `hg-engine` idempotent NARC patcher. Zero proprietary SDK binaries (`g3dcvtr` never required or bundled).
2. **Optional Out-of-Process Java 3D Worker (`worker-java` + pinned Nds4j):** Kept strictly out-of-process behind a typed JSON CLI (`PdsmsWorker.java`) for independent 3D verification, textured software renders, and glTF export. Preserves clean MIT core licensing while respecting Nds4j's GPL-3.0 boundary.
3. **Strict Honesty Gate:** If a target chunk lacks a native `egrass` shape (e.g. Route 46 Chunk 113), `place_grass` refuses with `MODEL_BACKEND_UNVERIFIED` rather than painting permissions without 3D geometry.
4. **P1 PDSMS Authoring:** Deferred to Phase 5 after full in-emulator verification of P0 native edits, using a headless Java CLI over `.pdsmap`/`.pdsts` without GUI automation.
