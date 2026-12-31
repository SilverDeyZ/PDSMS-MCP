# Example Transcript 2 — Transactional Prop Placement (T05 / T06)

## 1. List Compatible Props for Route 29 (Area 2)
```json
{
  "tool": "pdsms_find_assets",
  "arguments": {
    "project_id": "<project_id>",
    "map_ref": {"header_id": 33, "matrix_id": 0},
    "kind": "exterior_building",
    "only_compatible": true
  }
}
```
Returns only building models present in `AreaBuildingList[0]` (`a/0/4/3`) whose textures & palettes all exist in `a/0/7/0[0]` (e.g., `model_id: 32`). Attempting an incompatible model (e.g., `model_id: 0`) is rejected with `TEXTURE_MISSING` or `ASSET_INCOMPATIBLE`.

## 2. Find an Unshared Placement & Stage `place_prop`
```json
{"tool": "pdsms_find_placement", "arguments": {"project_id": "<project_id>", "map_ref": {"header_id": 33, "matrix_id": 0}, "intent": "place_prop", "footprint": [1, 1]}}
{"tool": "pdsms_begin_edit", "arguments": {"project_id": "<project_id>", "base_revision": "<rom_sha256>", "title": "Add Route 29 sign prop"}}
{
  "tool": "pdsms_stage_ops",
  "arguments": {
    "project_id": "<project_id>",
    "tx_id": "<tx_id>",
    "expected_tx_revision": 0,
    "idempotency_key": "r29-prop-v1",
    "operations": [
      {
        "op": "place_prop",
        "map_ref": {"header_id": 33, "matrix_id": 0},
        "model_id": 32,
        "world_x": 620,
        "world_z": 395,
        "footprint_policy": "solid_obstacle"
      }
    ]
  }
}
```

## 3. Validate & Export
```json
{"tool": "pdsms_validate", "arguments": {"project_id": "<project_id>", "tx_id": "<tx_id>", "expected_tx_revision": 1}}
{"tool": "pdsms_export_patch", "arguments": {"project_id": "<project_id>", "tx_id": "<tx_id>", "validation_digest": "<digest>", "target": "hg_engine"}}
```
Validation confirms exact 48-byte `BLD` append, quantized `fx16.16` position + error report, preserved `extra`/`nsbmd`/`bdhc` sections, and intact directional reachability.
