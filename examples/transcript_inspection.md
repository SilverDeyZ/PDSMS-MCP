# Example Transcript 1 — Map Inspection & BDHC Height Verification

## 1. Open Allowlisted Project
```json
{"tool": "pdsms_open_project", "arguments": {"project_alias": "hg_us_copy"}}
```
Returns `ProjectRef` (`profile: "hg_us_ipke"`, `rom_sha256`, `rom_crc32: "C180A0E9"`) and index stats (`676` LandData chunks, `288` matrices, `491` zone event banks, `142` encounter banks).

## 2. Locate Route 29 & Route 46
```json
{"tool": "pdsms_find_map", "arguments": {"project_id": "<project_id>", "query": "Route 29"}}
```
Returns `header_id=33, matrix_id=0`, cells `(18,12)->1, (19,12)->2, (20,12)->3`.

## 3. Inspect BDHC Elevations on Route 46 (T04)
```json
{"tool": "pdsms_get_height", "arguments": {"project_id": "<project_id>", "tile_ref": {"matrix_id": 0, "world_x": 631, "world_z": 343}}}
{"tool": "pdsms_get_height", "arguments": {"project_id": "<project_id>", "tile_ref": {"matrix_id": 0, "world_x": 638, "world_z": 340}}}
```
Returns `+32.0` (Rock Climb start) and `+112.0` (Axew summit), Δ = `+80.0` model units.

## 4. Render Annotated 2D Overlay + Nds4j 3D Software Render
```json
{
  "tool": "pdsms_render",
  "arguments": {
    "project_id": "<project_id>",
    "map_ref": {"header_id": 33, "matrix_id": 0},
    "mode": "both",
    "land_id": 2,
    "layers": ["permissions", "grid", "events", "props", "chunk_borders"]
  }
}
```
Produces a top-down 2D PNG (`SIMULATED_2D_OVERLAY`) with numeric `world_x/world_z` ticks, North arrow (`-Z`), chunk lines, NPCs/warps/props, and an optional textured 3D PNG (`NDS4J_3D_SOFTWARE_RENDER`).
