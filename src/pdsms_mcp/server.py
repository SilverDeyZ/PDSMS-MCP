"""PDSMS-MCP Server (MCP 2025-11-25 stdio JSON-RPC 2.0 + typed tool registry).

All business logic lives in WorldIndex / EditEngine / AssetCatalog / MapRenderer / hg_engine.
Logs go strictly to stderr; stdout carries only JSON-RPC frames.
"""

from __future__ import annotations

import base64
import json
import platform
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import Field, ValidationError

from pdsms_mcp import __version__
from pdsms_mcp.assets.catalog import AssetCatalog
from pdsms_mcp.edit.engine import EditEngine
from pdsms_mcp.edit.native_terrain import inspect_world
from pdsms_mcp.edit.operations import EditOperation, RectRegion, RegionSpec, expand_region_cells
from pdsms_mcp.integrations.hg_engine import export_patch_bundle
from pdsms_mcp.integrations.java_worker import Java3dWorker
from pdsms_mcp.io.workspace import ProjectAllowlist
from pdsms_mcp.models import ErrorCode, MapRef, PdsmsError, StrictModel, TileRef
from pdsms_mcp.render.renderer import MapRenderer
from pdsms_mcp.world.index import WorldIndex

PROTOCOL_VERSION = "2025-11-25"


# ---- Strict Tool Input Schemas (additionalProperties: false via StrictModel) ----


class HealthInput(StrictModel):
    pass


class OpenProjectInput(StrictModel):
    project_alias: str = Field(min_length=1)
    expected_rom_sha256: str | None = None


class FindMapInput(StrictModel):
    project_id: str
    query: str = ""
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str | None = None


class InspectMapInput(StrictModel):
    project_id: str
    map_ref: MapRef
    include_neighbors: bool = False
    tx_id: str | None = None


class QueryTilesInput(StrictModel):
    project_id: str
    map_ref: MapRef
    tx_id: str | None = None
    region: RegionSpec
    limit: int = Field(default=64, ge=1, le=256)
    cursor: str | None = None


class InspectTerrainInput(StrictModel):
    project_id: str
    map_ref: MapRef
    region: RectRegion
    mode: Literal["tree", "lawn"] = "tree"
    family: Literal["tree01"] = "tree01"
    tx_id: str | None = None


class GetHeightInput(StrictModel):
    project_id: str
    tile_ref: TileRef
    tx_id: str | None = None
    approach_height_model: float | None = None


class FindAssetsInput(StrictModel):
    project_id: str
    map_ref: MapRef
    kind: Literal["all", "exterior_building", "interior_building", "grass_motif"] = "all"
    query: str = ""
    only_compatible: bool = True
    limit: int = Field(default=25, ge=1, le=100)
    cursor: str | None = None


class RenderInput(StrictModel):
    project_id: str
    map_ref: MapRef
    tx_id: str | None = None
    viewport: RectRegion | None = None
    mode: Literal["2d", "3d", "both"] = "2d"
    land_id: int | None = None
    layers: list[str] | None = None
    yaw_deg: float = 0.0
    pitch_deg: float = -60.0
    export_gltf: bool = False
    inline_image: bool = False


class FindPlacementInput(StrictModel):
    project_id: str
    map_ref: MapRef
    smart_drawing: bool = False
    tx_id: str | None = None
    intent: Literal["place_grass", "place_prop"] = "place_grass"
    footprint: tuple[int, int] = (3, 2)
    rect: RectRegion | None = None
    max_candidates: int = Field(default=5, ge=1, le=20)


class BeginEditInput(StrictModel):
    project_id: str
    base_revision: str
    title: str = Field(min_length=1, max_length=200)
    declared_scope: list[int] | None = None


class StageOpsInput(StrictModel):
    project_id: str
    tx_id: str
    expected_tx_revision: int = Field(ge=0)
    idempotency_key: str = Field(min_length=1, max_length=128)
    operations: list[EditOperation] = Field(min_length=1)


class PreviewDiffInput(StrictModel):
    project_id: str
    tx_id: str
    expected_tx_revision: int = Field(ge=0)
    layers: list[str] | None = None
    include_3d: bool = True
    inline_image: bool = False


class ValidateInput(StrictModel):
    project_id: str
    tx_id: str
    expected_tx_revision: int = Field(ge=0)
    badge_profiles: list[list[str]] | None = None


class UndoInput(StrictModel):
    project_id: str
    tx_id: str
    expected_tx_revision: int = Field(ge=0)
    operation_id: str | None = None


class ExportPatchInput(StrictModel):
    project_id: str
    tx_id: str
    validation_digest: str
    target: Literal["hg_engine", "dspre_isolated"] = "hg_engine"


class AbortEditInput(StrictModel):
    project_id: str
    tx_id: str
    expected_tx_revision: int = Field(ge=0)


@dataclass
class _OpenedSession:
    world: WorldIndex
    engine: EditEngine
    catalog: AssetCatalog
    renderer: MapRenderer
    java_worker: Java3dWorker


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_model: type[StrictModel]
    annotations: dict[str, bool]
    handler: Callable[[Any], tuple[dict[str, Any], list[Path]]]


class PdsmsServerApp:
    """Session-isolated PDSMS-MCP application (no global mutable state across instances)."""

    def __init__(self, allowlist: ProjectAllowlist | None = None) -> None:
        self.allowlist = allowlist if allowlist is not None else ProjectAllowlist.from_env()
        self._sessions: dict[str, _OpenedSession] = {}
        self._tools: dict[str, ToolSpec] = self._register_tools()

    def _get_session(self, project_id: str) -> _OpenedSession:
        sess = self._sessions.get(project_id)
        if sess is None:
            raise PdsmsError(
                ErrorCode.NOT_FOUND,
                f"Unknown project_id {project_id!r}; call pdsms_open_project first.",
            )
        return sess

    def _register_tools(self) -> dict[str, ToolSpec]:
        ro = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
        rw_stage = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}
        rw_idem = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
        rw_dest = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False}

        specs = [
            ToolSpec("pdsms_health", "Return server version, profiles, renderer & Java 3D worker availability.", HealthInput, ro, self._tool_health),
            ToolSpec("pdsms_open_project", "Open an allowlisted HGSS ROM read-only and build WorldIndex.", OpenProjectInput, ro, self._tool_open_project),
            ToolSpec("pdsms_find_map", "Search maps by name or header ID and return MapRef + chunk bounds.", FindMapInput, ro, self._tool_find_map),
            ToolSpec("pdsms_inspect_map", "Inspect map headers, chunks, AreaData, encounters, events, props & hashes.", InspectMapInput, ro, self._tool_inspect_map),
            ToolSpec("pdsms_query_tiles", "Query raw + semantic permissions, BDHC surfaces & occupancy for tiles.", QueryTilesInput, ro, self._tool_query_tiles),
            ToolSpec("pdsms_inspect_terrain", "Inspect one native tree01 motif or compatible lawn donor with a content-bound selection digest; refuses ambiguous geometry.", InspectTerrainInput, ro, self._tool_inspect_terrain),
            ToolSpec("pdsms_get_height", "Return all BDHC height candidates, normals, slopes & selected surface.", GetHeightInput, ro, self._tool_get_height),
            ToolSpec("pdsms_find_assets", "List area-compatible building models and native grass motifs.", FindAssetsInput, ro, self._tool_find_assets),
            ToolSpec("pdsms_render", "Render annotated 2D PNG and/or Nds4j 3D textured chunk PNG (+ optional glTF).", RenderInput, ro, self._tool_render),
            ToolSpec("pdsms_find_placement", "Propose ranked flat, unoccupied placements for grass or prop intents.", FindPlacementInput, ro, self._tool_find_placement),
            ToolSpec("pdsms_begin_edit", "Start an isolated persistent staging transaction anchored to ROM SHA-256.", BeginEditInput, rw_stage, self._tool_begin_edit),
            ToolSpec("pdsms_stage_ops", "Atomically stage business edit operations (place_grass, place_prop, etc.) with idempotency.", StageOpsInput, rw_idem, self._tool_stage_ops),
            ToolSpec("pdsms_preview_diff", "Render before/after previews and return exact tile/prop/chunk deltas.", PreviewDiffInput, ro, self._tool_preview_diff),
            ToolSpec("pdsms_validate", "Run binary, geometry, BDHC, budget, Nds4j oracle & reachability checks.", ValidateInput, ro, self._tool_validate),
            ToolSpec("pdsms_undo", "Undo an operation and deterministically recompute staged chunks from base.", UndoInput, rw_stage, self._tool_undo),
            ToolSpec("pdsms_export_patch", "Export a deterministic hg-engine/dspre_isolated patch bundle requiring fresh validation.", ExportPatchInput, rw_stage, self._tool_export_patch),
            ToolSpec("pdsms_abort_edit", "Abort a staged transaction and discard temporary chunks; source ROM intact.", AbortEditInput, rw_dest, self._tool_abort_edit),
        ]
        return {s.name: s for s in specs}

    def list_tools(self) -> list[dict[str, Any]]:
        out = []
        for s in self._tools.values():
            out.append(
                {
                    "name": s.name,
                    "description": s.description,
                    "inputSchema": s.input_model.model_json_schema(),
                    "annotations": s.annotations,
                }
            )
        return out

    def export_tool_schemas(self, out_dir: Path) -> list[str]:
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[str] = []
        for s in self._tools.values():
            p = out_dir / f"{s.name}.schema.json"
            p.write_text(
                json.dumps(s.input_model.model_json_schema(), indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            written.append(str(p))
        return written

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        spec = self._tools.get(name)
        if spec is None:
            return self._error_response(PdsmsError(ErrorCode.NOT_FOUND, f"Unknown tool: {name!r}"))
        try:
            parsed = spec.input_model.model_validate(arguments or {})
            structured, image_paths = spec.handler(parsed)
        except ValidationError as exc:
            return self._error_response(
                PdsmsError(
                    ErrorCode.INVALID_OPERATION,
                    "Invalid tool arguments",
                    details={"validation_errors": exc.errors()},
                )
            )
        except PdsmsError as exc:
            return self._error_response(exc)
        except Exception as exc:  # pragma: no cover - defensive boundary
            return self._error_response(
                PdsmsError(ErrorCode.INVALID_OPERATION, f"Internal error: {exc}")
            )

        content: list[dict[str, Any]] = [
            {"type": "text", "text": json.dumps(structured, sort_keys=True, ensure_ascii=False)}
        ]
        for img_p in image_paths:
            if img_p.is_file():
                b64 = base64.b64encode(img_p.read_bytes()).decode("ascii")
                content.append({"type": "image", "data": b64, "mimeType": "image/png"})
        return {
            "content": content,
            "structuredContent": structured,
            "isError": False,
        }

    @staticmethod
    def _error_response(err: PdsmsError) -> dict[str, Any]:
        payload = {"error": err.to_dict()}
        return {
            "content": [{"type": "text", "text": json.dumps(payload, sort_keys=True)}],
            "structuredContent": payload,
            "isError": True,
        }

    # ---- Handlers ----

    def _tool_health(self, _inp: HealthInput) -> tuple[dict[str, Any], list[Path]]:
        jw = Java3dWorker()
        return (
            {
                "server": "pdsms-mcp",
                "version": __version__,
                "protocol_version": PROTOCOL_VERSION,
                "python_version": platform.python_version(),
                "os": platform.system(),
                "supported_profiles": ["hg_us_ipke", "ss_us_ipge", "hg_engine_ipke"],
                "allowed_project_aliases": self.allowlist.list_aliases(),
                "renderers": {
                    "2d_pillow": True,
                    "3d_nds4j_worker": jw.health(),
                },
                "capabilities": {
                    "native_read": True,
                    "native_prop_edit": True,
                    "native_grass_edit": True,
                    "native_terrain_edit": True,
                    "pdsms_authoring": False,
                    "auto_build": False,
                },
            },
            [],
        )

    def _tool_open_project(self, inp: OpenProjectInput) -> tuple[dict[str, Any], list[Path]]:
        cfg = self.allowlist.get(inp.project_alias)
        world = WorldIndex.open_rom(
            str(cfg.rom_path),
            project_alias=cfg.alias,
            workspace_root=str(cfg.workspace_root),
            expected_rom_sha256=inp.expected_rom_sha256,
            ruleset=cfg.ruleset,
        )
        jw = Java3dWorker(
            nds4j_classes=cfg.nds4j_classes,
            worker_classes=cfg.java_worker_classpath,
        )
        sess = _OpenedSession(
            world=world,
            engine=EditEngine(world, java_worker=jw),
            catalog=AssetCatalog(world),
            renderer=MapRenderer(world, java_worker=jw),
            java_worker=jw,
        )
        self._sessions[world.project_ref.project_id] = sess
        return (
            {
                "project_ref": world.project_ref.model_dump(),
                "index_stats": {
                    "headers": len(world.headers),
                    "matrices": len(world.matrices),
                    "land_chunks": len(world.land_narc.members),
                    "areas": len(world.areas),
                    "exterior_models": len(world.ext_models_narc.members),
                    "zone_events": len(world.events_narc.members),
                    "encounter_banks": len(world.encounters_narc.members),
                },
            },
            [],
        )

    def _tool_find_map(self, inp: FindMapInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        offset = int(inp.cursor) if inp.cursor else 0
        return sess.world.find_maps(inp.query, limit=inp.limit, offset=offset), []

    def _tool_inspect_map(self, inp: InspectMapInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        ov = sess.engine.get_staged_overrides(inp.tx_id) if inp.tx_id else None
        res = sess.world.inspect_map(
            inp.map_ref, include_neighbors=inp.include_neighbors, overrides=ov
        )
        # Also include list of props on the map's chunks
        props = []
        mat = sess.world.get_matrix(inp.map_ref.matrix_id)
        for mx, mz, _lid in mat.cells_for_header(inp.map_ref.header_id):
            for p in sess.world.list_chunk_props(inp.map_ref.matrix_id, mx, mz, overrides=ov):
                props.append(p.model_dump())
        res["props"] = props
        return res, []

    def _tool_query_tiles(self, inp: QueryTilesInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        ov = sess.engine.get_staged_overrides(inp.tx_id) if inp.tx_id else None
        cells = expand_region_cells(inp.region)
        offset = int(inp.cursor) if inp.cursor else 0
        page_cells = cells[offset : offset + inp.limit]
        tiles = [
            sess.world.query_tile(inp.map_ref.matrix_id, wx, wz, overrides=ov).model_dump()
            for wx, wz in page_cells
        ]
        next_cursor = str(offset + inp.limit) if offset + inp.limit < len(cells) else None
        return {"total": len(cells), "tiles": tiles, "next_cursor": next_cursor}, []

    def _tool_inspect_terrain(self, inp: InspectTerrainInput) -> tuple[dict[str, Any], list[Path]]:
        sess=self._get_session(inp.project_id)
        ov=sess.engine.get_staged_overrides(inp.tx_id) if inp.tx_id else None
        return inspect_world(sess.world,inp.map_ref,inp.region,inp.mode,overrides=ov), []

    def _tool_get_height(self, inp: GetHeightInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        ov = sess.engine.get_staged_overrides(inp.tx_id) if inp.tx_id else None
        ti = sess.world.query_tile(
            inp.tile_ref.matrix_id,
            inp.tile_ref.world_x,
            inp.tile_ref.world_z,
            surface_id=inp.tile_ref.surface_id,
            approach_height_model=inp.approach_height_model,
            overrides=ov,
        )
        return (
            {
                "tile_ref": inp.tile_ref.model_dump(),
                "local": {"mx": ti.mx, "mz": ti.mz, "lx": ti.lx, "lz": ti.lz, "land_id": ti.land_id},
                "matrix_altitude": ti.matrix_altitude,
                "candidates": [c.model_dump() for c in ti.surface_candidates],
                "selected_surface_id": ti.selected_surface_id,
                "selected_height_model": ti.selected_height_model,
                "warnings": ti.warnings,
            },
            [],
        )

    def _tool_find_assets(self, inp: FindAssetsInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        offset = int(inp.cursor) if inp.cursor else 0
        return (
            sess.catalog.find_assets(
                inp.map_ref,
                kind=inp.kind,
                query=inp.query,
                only_compatible=inp.only_compatible,
                limit=inp.limit,
                offset=offset,
            ),
            [],
        )

    def _tool_render(self, inp: RenderInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        ov = sess.engine.get_staged_overrides(inp.tx_id) if inp.tx_id else None
        rid = uuid.uuid4().hex[:10]
        rdir = sess.engine.ws.renders_root / rid
        rdir.mkdir(parents=True, exist_ok=True)
        out: dict[str, Any] = {"render_id": rid, "map_ref": inp.map_ref.model_dump()}
        images: list[Path] = []

        if inp.mode in ("2d", "both"):
            vp = (
                (inp.viewport.x_min, inp.viewport.z_min, inp.viewport.x_max, inp.viewport.z_max)
                if inp.viewport
                else None
            )
            p2d = rdir / "render_2d.png"
            out["render_2d"] = sess.renderer.render_2d_annotated(
                inp.map_ref, p2d, viewport=vp, layers=inp.layers, overrides=ov
            )
            if inp.inline_image:
                images.append(p2d)

        if inp.mode in ("3d", "both"):
            lid = inp.land_id
            if lid is None:
                mat = sess.world.get_matrix(inp.map_ref.matrix_id)
                cells = mat.cells_for_header(inp.map_ref.header_id)
                if not cells:
                    raise PdsmsError(ErrorCode.NOT_FOUND, "Map has no chunks to render in 3D")
                lid = cells[0][2]
            p3d = rdir / f"render_3d_chunk_{lid}.png"
            pgltf = (rdir / f"chunk_{lid}.gltf") if inp.export_gltf else None
            out["render_3d"] = sess.renderer.render_3d_chunk(
                inp.map_ref,
                lid,
                p3d,
                out_gltf=pgltf,
                yaw_deg=inp.yaw_deg,
                pitch_deg=inp.pitch_deg,
                overrides=ov,
            )
            if inp.inline_image and p3d.is_file():
                images.append(p3d)
        return out, images

    def _tool_find_placement(self, inp: FindPlacementInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        ov = sess.engine.get_staged_overrides(inp.tx_id) if inp.tx_id else None
        rect = (
            (inp.rect.x_min, inp.rect.z_min, inp.rect.x_max, inp.rect.z_max)
            if inp.rect
            else None
        )
        return (
            sess.world.find_placements(
                inp.map_ref,
                intent=inp.intent,
                footprint=inp.footprint,
                rect=rect,
                max_candidates=inp.max_candidates,
                overrides=ov,
                smart_drawing=inp.smart_drawing,
            ),
            [],
        )

    def _tool_begin_edit(self, inp: BeginEditInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        return (
            sess.engine.begin_edit(
                base_revision=inp.base_revision,
                title=inp.title,
                declared_scope=inp.declared_scope,
            ),
            [],
        )

    def _tool_stage_ops(self, inp: StageOpsInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        return (
            sess.engine.stage_ops(
                tx_id=inp.tx_id,
                expected_tx_revision=inp.expected_tx_revision,
                idempotency_key=inp.idempotency_key,
                operations=[op.model_dump() for op in inp.operations],
            ),
            [],
        )

    def _tool_preview_diff(self, inp: PreviewDiffInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        res = sess.engine.preview_diff(
            tx_id=inp.tx_id,
            expected_tx_revision=inp.expected_tx_revision,
            layers=inp.layers,
            include_3d=inp.include_3d,
        )
        imgs: list[Path] = []
        if inp.inline_image:
            for k in ("before_2d", "after_2d", "before_3d", "after_3d"):
                r = res.get("renders", {}).get(k)
                if isinstance(r, dict) and r.get("output_png"):
                    imgs.append(Path(r["output_png"]))
        return res, imgs

    def _tool_validate(self, inp: ValidateInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        rep = sess.engine.validate_tx(
            tx_id=inp.tx_id,
            expected_tx_revision=inp.expected_tx_revision,
            badge_profiles=inp.badge_profiles,
        )
        return rep.model_dump(), []

    def _tool_undo(self, inp: UndoInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        return (
            sess.engine.undo(
                tx_id=inp.tx_id,
                expected_tx_revision=inp.expected_tx_revision,
                operation_id=inp.operation_id,
            ),
            [],
        )

    def _tool_export_patch(self, inp: ExportPatchInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        return (
            export_patch_bundle(
                sess.engine,
                tx_id=inp.tx_id,
                validation_digest=inp.validation_digest,
                target=inp.target,
            ),
            [],
        )

    def _tool_abort_edit(self, inp: AbortEditInput) -> tuple[dict[str, Any], list[Path]]:
        sess = self._get_session(inp.project_id)
        return (
            sess.engine.abort_edit(
                tx_id=inp.tx_id,
                expected_tx_revision=inp.expected_tx_revision,
            ),
            [],
        )


def handle_jsonrpc_message(app: PdsmsServerApp, msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single MCP JSON-RPC 2.0 request/notification."""
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        client_ver = params.get("protocolVersion", PROTOCOL_VERSION)
        return ok(
            {
                "protocolVersion": client_ver if client_ver in (PROTOCOL_VERSION, "2024-11-05", "2025-03-26", "2025-06-18") else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "pdsms-mcp", "version": __version__},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": app.list_tools()})
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        return ok(app.call_tool(tname, targs))

    if req_id is None:
        return None
    return err(-32601, f"Method not found: {method!r}")


def run_stdio_server(app: PdsmsServerApp | None = None) -> None:
    """Run MCP server over stdio line-delimited JSON-RPC 2.0 (logs strictly to stderr)."""
    server_app = app or PdsmsServerApp()
    print(f"[pdsms-mcp {__version__}] stdio server started", file=sys.stderr, flush=True)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            print(json.dumps(resp), flush=True)
            continue
        resp = handle_jsonrpc_message(server_app, msg)
        if resp is not None:
            print(json.dumps(resp, ensure_ascii=False), flush=True)


def main() -> None:
    run_stdio_server()


if __name__ == "__main__":
    main()
