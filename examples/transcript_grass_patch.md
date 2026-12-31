# Example Transcript 3 — Native 3×2 Playable Tall Grass Patch (T07 / T11)

## 1. Rank Flat, Unshared, Non-Blocking 3×2 Locations on Route 29
```json
{
  "tool": "pdsms_find_placement",
  "arguments": {
    "project_id": "<project_id>",
    "map_ref": {"header_id": 33, "matrix_id": 0},
    "intent": "place_grass",
    "footprint": [3, 2],
    "max_candidates": 3
  }
}
```
Automatically skips shared Chunk 1 (referenced by Matrix 0 and Matrix 1), warps, NPC movement ranges, existing props, slopes, and multi-surface tiles, returning ranked 3×2 rectangles on Route 29's unshared chunks (`land_id` 2 or 3).

## 2. Stage `place_grass` (Coupled NSBMD Geometry + `0x0002` Permissions)
```json
{
  "tool": "pdsms_stage_ops",
  "arguments": {
    "project_id": "<project_id>",
    "tx_id": "<tx_id>",
    "expected_tx_revision": 0,
    "idempotency_key": "route29-grass-3x2-v1",
    "operations": [
      {
        "op": "place_grass",
        "map_ref": {"header_id": 33, "matrix_id": 0},
        "region": {"kind": "rect", "x_min": 620, "z_min": 396, "x_max": 622, "z_max": 397},
        "elevation_policy": "preserve_existing_flat_surface",
        "encounter_policy": "preserve_existing_nonzero_bank"
      }
    ]
  }
}
```
Appends a native `egrass` quad (`+68` bytes, `+4` verts, `Y = ground + 2.0`, `Z_shift = +2.0`, 16 texels/tile UV repeat) into the chunk's existing `egrass` GX display list AND sets all 6 tiles' permission words to `0x0002`, keeping `BDHC`, `BLD`, `extra`, and all other NSBMD shapes byte-identical.

## 3. Preview, Validate (with Nds4j 3D Oracle), Export, and Apply to `hg-engine`
```json
{"tool": "pdsms_preview_diff", "arguments": {"project_id": "<project_id>", "tx_id": "<tx_id>", "expected_tx_revision": 1, "include_3d": true}}
{"tool": "pdsms_validate", "arguments": {"project_id": "<project_id>", "tx_id": "<tx_id>", "expected_tx_revision": 1}}
{"tool": "pdsms_export_patch", "arguments": {"project_id": "<project_id>", "tx_id": "<tx_id>", "validation_digest": "<digest>", "target": "hg_engine"}}
```
Apply idempotently to an isolated `hg-engine` NARC copy:
```bash
pdsms-cli apply-narc --bundle .pdsms-mcp/bundles/<bundle_id> --narc /path/to/base/root/a/0/6/5
pdsms-cli verify-narc --bundle .pdsms-mcp/bundles/<bundle_id> --narc /path/to/base/root/a/0/6/5 --baseline /path/to/clean_a065.narc
```
