"""Headless CLI exposing the exact same business functions as PDSMS-MCP without an agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pdsms_mcp.integrations.hg_engine import apply_bundle_to_narc, verify_narc_against_bundle
from pdsms_mcp.io.workspace import ProjectAliasConfig, ProjectAllowlist
from pdsms_mcp.models import PdsmsError
from pdsms_mcp.server import PdsmsServerApp


def _build_app(args: argparse.Namespace) -> tuple[PdsmsServerApp, str | None]:
    if getattr(args, "rom", None):
        ws = Path(args.workspace).resolve() if getattr(args, "workspace", None) else (Path.cwd() / ".pdsms-mcp")
        allow = ProjectAllowlist(
            {
                "cli": ProjectAliasConfig(
                    alias="cli",
                    rom_path=Path(args.rom).resolve(),
                    workspace_root=ws,
                    ruleset=getattr(args, "ruleset", "pkhg_re_r7_r8"),
                )
            }
        )
        app = PdsmsServerApp(allowlist=allow)
        res = app.call_tool("pdsms_open_project", {"project_alias": "cli"})
        if res["isError"]:
            print(json.dumps(res["structuredContent"], indent=2), file=sys.stderr)
            sys.exit(1)
        return app, res["structuredContent"]["project_ref"]["project_id"]

    if getattr(args, "config", None):
        allow = ProjectAllowlist.from_json_file(args.config)
    else:
        allow = ProjectAllowlist.from_env()
    return PdsmsServerApp(allowlist=allow), None


def _print_result(res: dict[str, Any]) -> None:
    print(json.dumps(res["structuredContent"], indent=2, sort_keys=True, ensure_ascii=False))
    if res.get("isError"):
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="pdsms-cli", description="PDSMS-MCP headless CLI")
    parser.add_argument("--rom", help="Path to read-only HGSS ROM (local CLI mode)")
    parser.add_argument("--workspace", help="Staging workspace root (default ./.pdsms-mcp)")
    parser.add_argument("--config", help="Path to projects.json allowlist")
    parser.add_argument("--ruleset", default="pkhg_re_r7_r8", help="Badge ruleset")

    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("health", help="Show server health and available backends")

    p_find = sub.add_parser("find-map", help="Find maps by name or ID")
    p_find.add_argument("query", nargs="?", default="")
    p_find.add_argument("--limit", type=int, default=20)

    p_insp = sub.add_parser("inspect-map", help="Inspect a map by header_id and matrix_id")
    p_insp.add_argument("--header", type=int, required=True)
    p_insp.add_argument("--matrix", type=int, default=0)
    p_insp.add_argument("--neighbors", action="store_true")

    p_h = sub.add_parser("get-height", help="Inspect BDHC height candidates at global tile (x, z)")
    p_h.add_argument("--matrix", type=int, default=0)
    p_h.add_argument("--x", type=int, required=True)
    p_h.add_argument("--z", type=int, required=True)

    p_ren = sub.add_parser("render", help="Render 2D/3D view of a map")
    p_ren.add_argument("--header", type=int, required=True)
    p_ren.add_argument("--matrix", type=int, default=0)
    p_ren.add_argument("--mode", choices=["2d", "3d", "both"], default="2d")
    p_ren.add_argument("--layers", nargs="*", default=None)
    p_ren.add_argument("--land-id", type=int, default=None)

    p_place = sub.add_parser("find-placement", help="Find ranked valid placements for grass/prop")
    p_place.add_argument("--header", type=int, required=True)
    p_place.add_argument("--matrix", type=int, default=0)
    p_place.add_argument("--intent", choices=["place_grass", "place_prop"], default="place_grass")
    p_place.add_argument("--width", type=int, default=3)
    p_place.add_argument("--height", type=int, default=2)

    p_apply = sub.add_parser("apply-narc", help="Apply an exported bundle to a target LandData NARC")
    p_apply.add_argument("--bundle", required=True)
    p_apply.add_argument("--narc", required=True)
    p_apply.add_argument("--dry-run", action="store_true")

    p_ver = sub.add_parser("verify-narc", help="Verify a target NARC against an exported bundle")
    p_ver.add_argument("--bundle", required=True)
    p_ver.add_argument("--narc", required=True)
    p_ver.add_argument("--baseline", default=None)

    p_sch = sub.add_parser("export-schemas", help="Export strict JSON Schemas for all MCP tools")
    p_sch.add_argument("--out", default="schemas")

    args = parser.parse_args(argv)

    if args.cmd == "apply-narc":
        try:
            res = apply_bundle_to_narc(args.bundle, args.narc, dry_run=args.dry_run)
            print(json.dumps(res, indent=2, sort_keys=True))
        except PdsmsError as exc:
            print(json.dumps({"error": exc.to_dict()}, indent=2), file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "verify-narc":
        try:
            res = verify_narc_against_bundle(args.bundle, args.narc, baseline_narc_path=args.baseline)
            print(json.dumps(res, indent=2, sort_keys=True))
            if not res["ok"]:
                sys.exit(1)
        except PdsmsError as exc:
            print(json.dumps({"error": exc.to_dict()}, indent=2), file=sys.stderr)
            sys.exit(1)
        return

    if args.cmd == "export-schemas":
        app = PdsmsServerApp(allowlist=ProjectAllowlist({}))
        written = app.export_tool_schemas(Path(args.out))
        print(json.dumps({"exported": len(written), "files": written}, indent=2))
        return

    app, pid = _build_app(args)
    if args.cmd == "health":
        _print_result(app.call_tool("pdsms_health", {}))
        return

    assert pid is not None, "Pass --rom <path> for local CLI map commands"
    if args.cmd == "find-map":
        _print_result(app.call_tool("pdsms_find_map", {"project_id": pid, "query": args.query, "limit": args.limit}))
    elif args.cmd == "inspect-map":
        _print_result(
            app.call_tool(
                "pdsms_inspect_map",
                {
                    "project_id": pid,
                    "map_ref": {"header_id": args.header, "matrix_id": args.matrix},
                    "include_neighbors": args.neighbors,
                },
            )
        )
    elif args.cmd == "get-height":
        _print_result(
            app.call_tool(
                "pdsms_get_height",
                {
                    "project_id": pid,
                    "tile_ref": {"matrix_id": args.matrix, "world_x": args.x, "world_z": args.z},
                },
            )
        )
    elif args.cmd == "render":
        _print_result(
            app.call_tool(
                "pdsms_render",
                {
                    "project_id": pid,
                    "map_ref": {"header_id": args.header, "matrix_id": args.matrix},
                    "mode": args.mode,
                    "layers": args.layers,
                    "land_id": args.land_id,
                },
            )
        )
    elif args.cmd == "find-placement":
        _print_result(
            app.call_tool(
                "pdsms_find_placement",
                {
                    "project_id": pid,
                    "map_ref": {"header_id": args.header, "matrix_id": args.matrix},
                    "intent": args.intent,
                    "footprint": [args.width, args.height],
                },
            )
        )


if __name__ == "__main__":
    main()
