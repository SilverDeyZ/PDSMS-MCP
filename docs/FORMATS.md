# HGSS Binary Formats Reference (Verified Against HeartGold US `IPKE`)

## 1. Coordinate System

- **Matrix cell:** `(mx, mz) = (floor(world_x / 32), floor(world_z / 32))`, index `mz * width + mx`.
- **Local tile:** `(lx, lz) = (world_x % 32, world_z % 32)`, permission index `lz * 32 + lx`.
- **Chunk-relative tile center:** `tx = (lx + 0.5) - 16.0`, `tz = (lz + 0.5) - 16.0`.
- **Chunk-local model space:** `X = tx * 16.0 = (lx + 0.5) * 16 - 256`, `Z = tz * 16.0 = (lz + 0.5) * 16 - 256`.
- **Height axis:** `Y_model = (Y_bdhc_tiles + matrix_altitude) * 16.0`.

## 2. LandData (`a/0/6/5`, 676 members in HG US)

```
0x00: u32 length_permissions (0x800)
0x04: u32 length_buildings   (multiple of 48)
0x08: u32 length_nsbmd       (starts with "BMD0")
0x0C: u32 length_bdhc        (starts with "BDHC")
0x10: u16 marker             (0x1234)
0x12: u16 length_extra
0x14: extra[length_extra]    (opaque, preserved byte-for-byte; e.g. 96B on Chunk 112)
      permissions[2048]      (1024 x u16 LE)
      buildings[length_buildings]
      nsbmd[length_nsbmd]
      bdhc[length_bdhc]
```

## 3. Permissions (`PER`, 1024 × `u16` LE)

- Low byte (`word & 0xFF`): metatile behavior (`0x02 = tall_grass`, `0x06 = headbutt_tree`, `0x10 = water_river`, `0x15 = water_sea`, `0x38..0x3B = ledges`, `0x4B..0x4C = rock_climb`).
- High byte (`word >> 8`): movement/collision flags (`0x8000 = solid`).
- Verified native words: `0x0002` (tall grass), `0x0400` (walkable meadow), `0x0000` (walkable path), `0x8000` (solid obstacle), `0x8006` (headbutt tree), `0x804C` (Rock Climb E/W).

## 4. Buildings / Props (`BLD`, 48 bytes per record)

```
0x00: u32 model_id
0x04: s32 x_fx16_16   (tile-relative X; 65536 = 1 tile = 16 model units)
0x08: s32 y_fx16_16   (tile-relative Y; 65536 = 16 model units)
0x0C: s32 z_fx16_16   (tile-relative Z)
0x10: u32 rot_x       (low u16 = angle * 65536 / 360)
0x14: u32 rot_y
0x18: u32 rot_z
0x1C: s32 scale_x     (fx20.12; 0x1000 = 1.0)
0x20: s32 scale_y     (fx20.12; 0x1000 = 1.0)
0x24: s32 scale_z     (fx20.12; 0x1000 = 1.0)
0x28: u8[8] tail      (preserved byte-for-byte; all 0x00 in vanilla HG US)
```

## 5. HGSS BDHC (16-byte header)

```
0x00: "BDHC" (4 bytes)
0x04: u16 n_points, n_slopes, n_consts, n_plates, n_strips, n_indices
0x10: points[n_points]   -> (s32 x_fx16, s32 z_fx16)
      slopes[n_slopes]   -> (s32 nx_fx12, s32 ny_fx12, s32 nz_fx12)
      consts[n_consts]   -> (s32 d_fx16)
      plates[n_plates]   -> (u16 pt_a, u16 pt_b, u16 slope_idx, u16 const_idx)
      strips[n_strips]   -> (s32 scanline_z_fx16, u16 count, u16 start_idx)
      indices[n_indices] -> u16 plate_idx
```

Height evaluation for a plate covering `(tx, tz)`:
`y_tiles = (-d - nx * tx - nz * tz) / ny` (with `ny != 0`), `y_model = (y_tiles + matrix_altitude) * 16.0`.

## 6. Native `egrass` Surgical Mesh Edit (`BMD0/MDL0`)

1. **Append to existing `egrass` shape** (e.g. Route 29/30/31/45):
   - Locates the chunk's existing `egrass` material/shape via `MDL0` `ResMat` + `SBC` (`MAT` → `SHP`) traversal.
   - Canonically merges target local cells into minimal rectangles and appends `END_VTXS`, `BEGIN_VTXS(1 = GL_QUADS)`, `NORMAL(0x0007FC00)`, and 4× `(TEXCOORD, VTX_16)` per quad at `Y = ground_height_model + 2.0`, `Z_shift = +2.0`, `16 texels/tile` UV repeat.
   - Shifts `ofs_dl` of subsequent shapes, increments `ModelInfo` counts (`num_vertices`, `num_polygons`, `num_quads`), updates `MDL0.size` and `BMD0.file_size`. All other shapes, materials, nodes, and SBC remain byte-identical.

2. **Full `egrass` material + shape + Patricia `ResDict` + `SBC` injection** (P0.1, e.g. Cherrygrove City Chunk 5, Route 46 Chunk 113):
   - Verifies that the chunk's `AreaData.map_tileset` `BTX0` already contains both `egrass` (texture) and `egrass_pl` (palette) — never mutates shared texture packs silently.
   - Extracts the verbatim 44-byte `egrass` `ResMatData` from a donor chunk sharing the same `AreaData` (falling back to the verified canonical HGSS 44-byte `egrass` `ResMatData`).
   - Rebuilds the four NNS G3D `ResDict` tables (`mat`, `tex_to_mat`, `pal_to_mat`, `shp`) with genuine pre-order **Patricia tries** (self-verified via `patricia_lookup_nns_dict` matching DS runtime `NNS_G3dGetResDataByName`), inserts `MAT(new_mat_idx) SHP(new_shp_idx)` into `SBC` before `SCALEUP (0x2B)` / `RET (0x01)`, and appends the new shape header + GX display list.
   - Preserves **100% of existing nodes, existing `ResMatData` blobs, existing shape GX display lists, `BDHC`, `BLD`, and `extra` sections byte-for-byte**.


## Smart Drawing : contour natif egrass (P0.2)

- Noyau d'herbe : 1 tile = 16×16 unités. Contour : 1 demi-tile = 8×8 unités à Y=sol+2 ; convention Z=0 ou +2 héritée du mesh existant (nouveau chunk +2). Grille de voisinage en demi-tiles ; une cardinalité simple choisit egrass_u (N/S) ou egrass_v (E/W), deux cardinalités perpendiculaires choisissent egrass_ri, une diagonale isolée choisit egrass_ro. Atlas 16×16 avec quadrants 8×8, UV d'après les six chunks donor vérifiés.
- Tous les ResMatData egrass natifs mesurés font 44 octets. Repeat bits (word +20) : 3 core, 1 U, 2 V, 0 pour les deux coins ; texture_name=material_name, palette_name=material_name+"_pl". Injection via Patricia/SBC existante. Les autres shapes sont identiques à l'octet ; les quads grass hors halo conservent leurs attributs. Oracle Java accepte une liste explicite d'indices de shapes autorisés et refuse tout autre changement/append.
