"""Annotated 2D Pillow map renderer + optional Nds4j 3D textured renderer.

Every render explicitly carries:
- Numeric world_x / world_z coordinate ticks
- North arrow (N ↑, -Z at top)
- Chunk boundary lines
- Stable legend & provenance watermark (SIMULATED_2D_OVERLAY or NDS4J_3D_SOFTWARE_RENDER;
  never falsely labeled as an in-game capture).
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from pdsms_mcp.hgss.permissions import decode_permission_word
from pdsms_mcp.integrations.java_worker import Java3dWorker
from pdsms_mcp.models import ErrorCode, MapRef, PdsmsError
from pdsms_mcp.world.index import WorldIndex, world_to_local

# Distinct, high-contrast RGBA palette for semantic permission overlay
PERM_COLORS: dict[str, tuple[int, int, int, int]] = {
    "tall_grass": (38, 158, 62, 255),
    "very_tall_grass": (24, 118, 46, 255),
    "walkable_ground": (152, 212, 146, 255),
    "walkable_plain": (214, 198, 146, 255),
    "solid_obstacle": (68, 72, 80, 255),
    "headbutt_tree": (34, 88, 42, 255),
    "water": (56, 132, 224, 255),
    "ledge": (168, 112, 62, 255),
    "rock_climb": (186, 82, 46, 255),
    "warp": (228, 70, 196, 255),
    "other": (130, 130, 145, 255),
}


def _color_for_permission(word: int) -> tuple[int, int, int, int]:
    dec = decode_permission_word(word)
    if dec.behavior_byte == 0x02:
        return PERM_COLORS["tall_grass"]
    if dec.behavior_byte == 0x03:
        return PERM_COLORS["very_tall_grass"]
    if dec.behavior_byte == 0x06:
        return PERM_COLORS["headbutt_tree"]
    if dec.surfable:
        return PERM_COLORS["water"]
    if dec.behavior_byte in (0x38, 0x39, 0x3A, 0x3B):
        return PERM_COLORS["ledge"]
    if dec.behavior_byte in (0x4B, 0x4C):
        return PERM_COLORS["rock_climb"]
    if dec.behavior_byte in (0x5E, 0x5F, 0x62, 0x63, 0x69, 0x6E):
        return PERM_COLORS["warp"]
    if dec.solid:
        return PERM_COLORS["solid_obstacle"]
    if word == 0x0400:
        return PERM_COLORS["walkable_ground"]
    if word == 0x0000:
        return PERM_COLORS["walkable_plain"]
    return PERM_COLORS["other"]


def _color_for_height(h_model: float | None, h_min: float, h_max: float) -> tuple[int, int, int, int]:
    if h_model is None:
        return (40, 40, 48, 255)
    span = max(16.0, h_max - h_min)
    t = max(0.0, min(1.0, (h_model - h_min) / span))
    # Viridis-like perceptual gradient (deep blue -> teal -> yellow-orange)
    r = int(35 + 215 * t)
    g = int(65 + 165 * (1.0 - abs(t - 0.55)))
    b = int(190 - 150 * t)
    return (max(0, min(255, r)), max(0, min(255, g)), max(0, min(255, b)), 255)


class MapRenderer:
    """Produces annotated 2D PNGs and optional 3D software renders / glTF exports."""

    def __init__(self, world: WorldIndex, java_worker: Java3dWorker | None = None) -> None:
        self.world = world
        self.java_worker = java_worker or Java3dWorker()

    def render_2d_annotated(
        self,
        map_ref: MapRef,
        out_path: Path,
        *,
        viewport: tuple[int, int, int, int] | None = None,
        layers: list[str] | None = None,
        tile_px: int = 16,
        overrides: dict[int, bytes] | None = None,
        highlight_tiles: set[tuple[int, int]] | None = None,
        diff_tiles: set[tuple[int, int]] | None = None,
        title_suffix: str = "",
    ) -> dict[str, Any]:
        """Render an annotated top-down 2D PNG with X/Z axes, North arrow, grid, events, props & legend."""
        layer_set = set(layers or ["permissions", "grid", "events", "props", "chunk_borders"])
        hdr = self.world.get_header(map_ref.header_id)
        mat = self.world.get_matrix(hdr.matrix_id)
        cells = mat.cells_for_header(hdr.header_id)
        if not cells:
            raise PdsmsError(ErrorCode.NOT_FOUND, f"Map {hdr.header_id} has no matrix cells")

        if viewport is not None:
            x0, z0, x1, z1 = viewport
        else:
            x0 = min(mx for mx, _, _ in cells) * 32
            z0 = min(mz for _, mz, _ in cells) * 32
            x1 = (max(mx for mx, _, _ in cells) + 1) * 32 - 1
            z1 = (max(mz for _, mz, _ in cells) + 1) * 32 - 1

        cols = x1 - x0 + 1
        rows = z1 - z0 + 1
        if cols <= 0 or rows <= 0 or cols > 160 or rows > 160:
            raise PdsmsError(
                ErrorCode.OUT_OF_BOUNDS,
                f"Viewport {cols}x{rows} tiles out of allowed render range (1..160)",
            )

        # Margins for coordinate ticks, title banner, and legend
        margin_left = 48
        margin_top = 42
        margin_right = 175
        margin_bottom = 28
        img_w = margin_left + cols * tile_px + margin_right
        img_h = margin_top + rows * tile_px + margin_bottom

        img = Image.new("RGBA", (img_w, img_h), (24, 26, 32, 255))
        draw = ImageDraw.Draw(img)

        # Pre-gather heights if height layer requested
        mode_height = "height" in layer_set or "bdhc" in layer_set
        height_grid: dict[tuple[int, int], tuple[float | None, int]] = {}
        h_vals: list[float] = []
        if mode_height:
            for wz in range(z0, z1 + 1):
                for wx in range(x0, x1 + 1):
                    mx, mz, lx, lz = world_to_local(wx, wz)
                    if not (0 <= mx < mat.width and 0 <= mz < mat.height):
                        continue
                    lid = mat.get_land_id(mx, mz)
                    if lid == 0xFFFF:
                        continue
                    bdhc = self.world.get_bdhc(lid, overrides=overrides)
                    cands = bdhc.query_candidates(lx, lz, matrix_altitude_tiles=mat.get_altitude(mx, mz))
                    h = cands[-1].height_model if cands else None
                    height_grid[(wx, wz)] = (h, len(cands))
                    if h is not None:
                        h_vals.append(h)
        h_min = min(h_vals) if h_vals else 0.0
        h_max = max(h_vals) if h_vals else 16.0

        # Draw tiles
        for wz in range(z0, z1 + 1):
            for wx in range(x0, x1 + 1):
                px = margin_left + (wx - x0) * tile_px
                py = margin_top + (wz - z0) * tile_px
                mx, mz, lx, lz = world_to_local(wx, wz)
                if not (0 <= mx < mat.width and 0 <= mz < mat.height):
                    continue
                lid = mat.get_land_id(mx, mz)
                if lid == 0xFFFF:
                    continue
                chunk = self.world.get_chunk(lid, overrides=overrides)
                if mode_height:
                    h, n_surf = height_grid.get((wx, wz), (None, 0))
                    fill = _color_for_height(h, h_min, h_max)
                    draw.rectangle([px, py, px + tile_px - 1, py + tile_px - 1], fill=fill)
                    if n_surf > 1:
                        # Diagonal hatch marks multi-surface (e.g. bridge over water)
                        draw.line([px, py, px + tile_px - 1, py + tile_px - 1], fill=(255, 255, 255, 210), width=1)
                else:
                    word = chunk.parse_permissions().get(lx, lz)
                    fill = _color_for_permission(word)
                    draw.rectangle([px, py, px + tile_px - 1, py + tile_px - 1], fill=fill)
                    # Subtle blade markers on tall grass tiles
                    if (word & 0xFF) == 0x02 and tile_px >= 10:
                        draw.line([px + 3, py + tile_px - 4, px + 5, py + 4], fill=(16, 84, 30, 255))
                        draw.line([px + tile_px - 5, py + tile_px - 4, px + tile_px - 3, py + 4], fill=(16, 84, 30, 255))

                if "grid" in layer_set:
                    draw.rectangle([px, py, px + tile_px - 1, py + tile_px - 1], outline=(0, 0, 0, 55))

                if highlight_tiles and (wx, wz) in highlight_tiles:
                    draw.rectangle([px + 1, py + 1, px + tile_px - 2, py + tile_px - 2], outline=(255, 240, 60, 255), width=2)
                if diff_tiles and (wx, wz) in diff_tiles:
                    draw.rectangle([px + 1, py + 1, px + tile_px - 2, py + tile_px - 2], outline=(255, 64, 64, 255), width=2)

        # Draw chunk boundaries
        if "chunk_borders" in layer_set:
            for wx in range(x0, x1 + 2):
                if wx % 32 == 0:
                    px = margin_left + (wx - x0) * tile_px
                    draw.line([px, margin_top, px, margin_top + rows * tile_px], fill=(255, 210, 60, 220), width=2)
            for wz in range(z0, z1 + 2):
                if wz % 32 == 0:
                    py = margin_top + (wz - z0) * tile_px
                    draw.line([margin_left, py, margin_left + cols * tile_px, py], fill=(255, 210, 60, 220), width=2)

        # Draw props (BLD)
        if "props" in layer_set:
            for mx, mz, lid in cells:
                chunk = self.world.get_chunk(lid, overrides=overrides)
                for bld in chunk.parse_buildings():
                    blx, blz = bld.local_tile_approx
                    wx, wz = mx * 32 + blx, mz * 32 + blz
                    if x0 <= wx <= x1 and z0 <= wz <= z1:
                        px = margin_left + (wx - x0) * tile_px
                        py = margin_top + (wz - z0) * tile_px
                        draw.rectangle(
                            [px + 2, py + 2, px + tile_px - 3, py + tile_px - 3],
                            fill=(245, 160, 40, 220),
                            outline=(255, 255, 255, 255),
                        )

        # Draw events (warps + NPCs + movement ranges)
        if "events" in layer_set:
            ev = self.world.get_events(hdr.events_bank)
            for o in ev.object_events:
                for rx, rz in o.movement_tiles():
                    if x0 <= rx <= x1 and z0 <= rz <= z1:
                        px = margin_left + (rx - x0) * tile_px
                        py = margin_top + (rz - z0) * tile_px
                        draw.rectangle([px + 1, py + 1, px + tile_px - 2, py + tile_px - 2], outline=(90, 220, 255, 190))
                if x0 <= o.x <= x1 and z0 <= o.z <= z1:
                    px = margin_left + (o.x - x0) * tile_px
                    py = margin_top + (o.z - z0) * tile_px
                    draw.ellipse([px + 2, py + 2, px + tile_px - 3, py + tile_px - 3], fill=(40, 200, 255, 255), outline=(0, 0, 0, 255))
            for w in ev.warp_events:
                if x0 <= w.x <= x1 and z0 <= w.z <= z1:
                    px = margin_left + (w.x - x0) * tile_px
                    py = margin_top + (w.z - z0) * tile_px
                    draw.rectangle([px + 2, py + 2, px + tile_px - 3, py + tile_px - 3], fill=(235, 60, 210, 255), outline=(255, 255, 255, 255))

        # Coordinate ticks every 4 tiles
        step = 4 if max(cols, rows) <= 48 else 8
        for wx in range(x0, x1 + 1, step):
            px = margin_left + (wx - x0) * tile_px
            draw.line([px, margin_top - 4, px, margin_top], fill=(220, 225, 235, 255))
            draw.text((px + 1, margin_top - 16), str(wx), fill=(210, 220, 230, 255))
        for wz in range(z0, z1 + 1, step):
            py = margin_top + (wz - z0) * tile_px
            draw.line([margin_left - 4, py, margin_left, py], fill=(220, 225, 235, 255))
            draw.text((6, py), str(wz), fill=(210, 220, 230, 255))

        # Header banner & North arrow
        title = f"{hdr.name} (hdr={hdr.header_id}, mat={hdr.matrix_id}) [{x0}..{x1}, {z0}..{z1}] {title_suffix}".strip()
        draw.text((margin_left, 6), title, fill=(245, 248, 255, 255))

        # Right-hand legend + North arrow + provenance tag
        lx_leg = margin_left + cols * tile_px + 12
        draw.text((lx_leg, margin_top), "NORTH ( -Z )", fill=(255, 230, 90, 255))
        ax = lx_leg + 92
        draw.line([ax, margin_top + 16, ax, margin_top + 2], fill=(255, 230, 90, 255), width=2)
        draw.polygon([(ax, margin_top), (ax - 5, margin_top + 7), (ax + 5, margin_top + 7)], fill=(255, 230, 90, 255))

        y_cur = margin_top + 26
        if mode_height:
            draw.text((lx_leg, y_cur), f"BDHC Y: {h_min:.0f}..{h_max:.0f}", fill=(220, 230, 240, 255))
            y_cur += 16
            draw.text((lx_leg, y_cur), "Hatch = multi-surface", fill=(200, 210, 220, 255))
        else:
            legend_items = [
                ("Tall grass (0x0002)", PERM_COLORS["tall_grass"]),
                ("Walk ground (0x0400)", PERM_COLORS["walkable_ground"]),
                ("Walk path (0x0000)", PERM_COLORS["walkable_plain"]),
                ("Headbutt tree", PERM_COLORS["headbutt_tree"]),
                ("Solid obstacle", PERM_COLORS["solid_obstacle"]),
                ("Water / Surf", PERM_COLORS["water"]),
                ("Ledge (1-way)", PERM_COLORS["ledge"]),
                ("Rock Climb", PERM_COLORS["rock_climb"]),
                ("Prop (BLD)", (245, 160, 40, 255)),
                ("NPC / Warp", (40, 200, 255, 255)),
                ("Diff / Edit", (255, 64, 64, 255)),
            ]
            for label, col in legend_items:
                draw.rectangle([lx_leg, y_cur + 2, lx_leg + 10, y_cur + 12], fill=col, outline=(255, 255, 255, 160))
                draw.text((lx_leg + 15, y_cur), label, fill=(220, 228, 238, 255))
                y_cur += 16

        draw.text((margin_left, img_h - 18), "SIMULATED_2D_OVERLAY (not an in-game emulator capture)", fill=(165, 175, 190, 255))

        out_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(out_path, format="PNG")
        png_bytes = out_path.read_bytes()
        return {
            "output_png": str(out_path.resolve()),
            "sha256": hashlib.sha256(png_bytes).hexdigest(),
            "width_px": img_w,
            "height_px": img_h,
            "viewport_tiles": {"x_min": x0, "z_min": z0, "x_max": x1, "z_max": z1},
            "layers": sorted(layer_set),
            "render_mode": "SIMULATED_2D_OVERLAY",
            "is_in_game_capture": False,
        }

    def render_3d_chunk(
        self,
        map_ref: MapRef,
        land_id: int,
        out_png: Path,
        *,
        out_gltf: Path | None = None,
        width: int = 512,
        height: int = 512,
        yaw_deg: float = 0.0,
        pitch_deg: float = -60.0,
        overrides: dict[int, bytes] | None = None,
    ) -> dict[str, Any]:
        """Render a textured 3D chunk PNG (+ optional glTF) via headless Nds4j Java worker."""
        if not self.java_worker.available:
            return {
                "ok": False,
                "render_mode": "NDS4J_3D_UNAVAILABLE",
                "is_in_game_capture": False,
                "warning": "Java Nds4j worker not configured; 2D annotated render available.",
            }
        hdr = self.world.get_header(map_ref.header_id)
        area = self.world.areas.get(hdr.area_data_bank)
        chunk = self.world.get_chunk(land_id, overrides=overrides)
        btx_bytes = (
            self.world.map_tex_narc.members[area.map_tileset]
            if (area and area.map_tileset < len(self.world.map_tex_narc.members))
            else None
        )
        res = self.java_worker.render_nsbmd(
            chunk.nsbmd_raw,
            btx_bytes,
            out_png,
            width=width,
            height=height,
            yaw_deg=yaw_deg,
            pitch_deg=pitch_deg,
            flip_north_up=True,
        )
        if res.get("ok") and out_png.is_file():
            res["sha256"] = hashlib.sha256(out_png.read_bytes()).hexdigest()
            res["render_mode"] = "NDS4J_3D_SOFTWARE_RENDER"
            res["is_in_game_capture"] = False
            if out_gltf is not None:
                gres = self.java_worker.export_gltf(chunk.nsbmd_raw, btx_bytes, out_gltf)
                res["gltf"] = gres
        return res
