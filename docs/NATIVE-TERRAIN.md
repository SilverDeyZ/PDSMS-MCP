# Native Terrain Editing (v0.3)

The first safe native terrain editor intentionally supports a bounded family,
not arbitrary NSBMD polygon editing. Existing tree01 billboards are part of
LandData, not BLD props. The editor recognizes complete native geometry and
never shortens a tree face or guesses its texture UV.

## Supported motifs

* A tree01 single: 2×2 forest-floor cells (32 model units each side),
  one full-width 64-texel front billboard, exact native base anchor, tilt,
  height, normal, texture and palette. The billboard overhangs the footprint;
  isolated native trees need no rear face.
* A native pair: 4×2 forest-floor cells, intact left/right front caps
  (40 units each, UV 0..40 and 24..64) and 16-unit rear filler (UV 24..40).
  A request for half of this motif is not a complete native selection.
* A compatible native grass01/aa_grass01 horizontal, rectangular quad lawn
  donor with single flat BDHC height. The floor can be clipped on an
  eight-unit half-tile lattice; its affine UVs and winding are preserved.

A source motif must be exact, in one unshared chunk; donors are in the same
chunk/height, disjoint, and must resolve their original native materials.
The single identity model/node and supported SBC/GX state are verified.
A selection is data-bound, not a persistent hand-authored arbitrary shape ID.

## MCP workflow

1. Open the read-only project. Use map inspection, annotated 2D/3D render
   and tile query to find candidates. For a complete tree selection call:

```json
{
  "project_id":"<project>",
  "map_ref":{"header_id":33,"matrix_id":0},
  "region":{"kind":"rect","x_min":620,"z_min":404,"x_max":621,"z_max":405},
  "mode":"tree"
}
```

   Tool: `pdsms_inspect_terrain`. The response contains the chunk, complete
   footprint, exact permission words, model bounds, floor and face quad IDs,
   and `selection_digest`. Inspect another equal-size region with
   `mode:"lawn"` for a removal or move, or `mode:"tree"` for replacement.
   A wrong/partial rectangle is refused, not silently resized.

2. Open a transaction (`pdsms_begin_edit`) anchored to the exact ROM hash.
   Stage an operation with both selectors and every affected permission
   explicitly provided. For the Route29 example:

```json
{
  "op":"remove_terrain_motif",
  "map_ref":{"header_id":33,"matrix_id":0},
  "target":{
    "region":{"kind":"rect","x_min":620,"z_min":404,"x_max":621,"z_max":405},
    "selection_digest":"<64 hex characters returned by inspect>"
  },
  "donor":{
    "region":{"kind":"rect","x_min":631,"z_min":402,"x_max":632,"z_max":403},
    "selection_digest":"<64 hex characters returned by inspect>"
  },
  "permissions":[
    {"world_x":620,"world_z":404,"expected_old_word":32774,"new_word":1024},
    {"world_x":621,"world_z":404,"expected_old_word":32774,"new_word":1024},
    {"world_x":620,"world_z":405,"expected_old_word":32774,"new_word":1024},
    {"world_x":621,"world_z":405,"expected_old_word":32774,"new_word":1024}
  ]
}
```

   Numbers are exact raw words: 32774 = 0x8006 native forest;
   1024 = 0x0400 ordinary lawn. The submitted words must match the
   actual donor word mapping. No arbitrary behavior or collision paint.

   * **Remove:** target forest → compatible donor lawn, donor unchanged.
   * **Move:** change op to `move_terrain_motif`. Swap the forest and lawn
     footprints; submit all source and destination words (8 for singles,
     16 for pairs). Destination canopy must be free, including projected
     overhang. In the R9 example, x631–632 z402–403 is a valid lawn donor
     for removal but an unsafe move target; x631–632 z403–404 works.
   * **Replace:** `replace_terrain_motif`, equal-size tree donor remains
     intact. Include target words even if unchanged; the native face/floor
     geometry and UV are copied from the selected donor. An identical
     canopy with a different floor UV phase is permitted.
   * **Narrow a complete pair:** `replace_terrain_motif` with four-by-two
     target, separate two-by-two tree `donor`, separate two-by-two
     `lawn_donor` selection (same schema), and `retained_side:"left"`
     or `"right"`. Submit all 8 target words. Whole pair removed,
     complete single tree copied onto selected half and lawn onto the
     other; no clipping of billboard caps or rear fillers.

3. The transaction publishes an immutable staged revision only when the
   entire preflight succeeds. Re-inspect with `tx_id` before subsequent
   edits: selectors are tied to current chunk bytes and ROM/map context.
   Use `pdsms_preview_diff` to inspect exact tile and mesh hashes and the
   before/after PNGs (independent Nds4j 3D renderer when available).
   `pdsms_validate` applies budget/material/oracle/connectivity tests.
   Undo recomputes from base; undoing an earlier operation with later
   content-bound dependencies may be refused rather than replaying stale
   selections. Validate fresh before exporting. No operation builds a ROM.

## Preflight and known limits

* All affected tile words and floor coverage must match; BDHC, buildings,
  extra bytes, nodes, materials and all unrelated display lists remain
  intact. Unknown or transformed model state, mixed terrain, slope, hidden
  item/warp/NPC/trigger/prop conflicts and new canopy overlaps are rejected.
* To avoid bypasses the native preflight blocks fixed event objects and
  rejects merges of previously disconnected weak **or directed strong**
  components, newly reachable warps and increased perimeter connections,
  with no badges and with Zephyr/Hive/Plain/Fog. Dynamic event flags and
  every story-specific field script are not fully modeled: still perform
  real emulator QA before releasing a gameplay change.
* No arbitrary clipping of front/rear tree strips, no cliff or water
  sculpting, no cross-chunk donor/material injection, no new canopy across
  seams, no arbitrary model importing. A larger native row, non-quad lawn
  donor or mixed projection is deliberately rejected. P0.2 Smart Drawing
  can be applied afterward in the same transaction if the 2D grass halo
  meets its existing flat interior constraints; do not cross seams.
* Only a native floor quad is split via affine UV; canopy editing never
  invents cut textures. The separate reviewed Violet City reference concept
  translates complete native fronts and removes whole rear strips; that
  specialized multi-chunk source recipe is not an automatic v0.3 MCP
  operation and is not included as a ROM change.

## Testing

```bash
pytest -v
PDSMS_ROM_PATH=/path/to/readonly/R7.nds \
PDSMS_TERRAIN_ROM_PATH=/path/to/readonly/R9.nds \
PDSMS_NDS4J_CLASSES=/path/to/nds4j/classes \
PDSMS_JAVA_WORKER_CLASSES=/path/to/worker/classes pytest -v
```

Synthetic acceptance contains no Nintendo assets; tests generate geometry,
permissions, identity node and material references from code. Optional R9
acceptance uses Route29 real native selections, an intact Violet City pair,
and checks half-pair refusal, unchanged binary sections, independent oracle,
validation and undo. Software rendering/oracle is not a DS gameplay test.
