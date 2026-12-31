"""End-to-end MCP 2025-11-25 stdio JSON-RPC 2.0 protocol tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests.synthetic_rom import build_synthetic_hgss_rom


def _rpc(proc: subprocess.Popen[str], req: dict) -> dict:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(req) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "MCP server closed stdout unexpectedly"
    return json.loads(line)


def test_mcp_stdio_protocol_lifecycle_and_strict_schemas(tmp_path: Path) -> None:
    rom_path = build_synthetic_hgss_rom(tmp_path / "syn.nds")
    env = dict(os.environ)
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}:{prev_pp}" if prev_pp else src_dir
    env["PDSMS_ROM_PATH"] = str(rom_path)
    env["PDSMS_WORKSPACE_ROOT"] = str(tmp_path / ".pdsms-mcp")

    proc = subprocess.Popen(
        [sys.executable, "-m", "pdsms_mcp.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        init = _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
            },
        )
        assert init["result"]["protocolVersion"] == "2025-11-25"
        assert init["result"]["serverInfo"]["name"] == "pdsms-mcp"

        # Send initialized notification (no response expected)
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()

        tools_resp = _rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tools = tools_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert len(tools) == 16
        assert {"pdsms_health", "pdsms_open_project", "pdsms_find_map", "pdsms_stage_ops", "pdsms_export_patch"} <= names
        for t in tools:
            assert t["inputSchema"].get("additionalProperties") is False, f"{t['name']} missing strict additionalProperties:false"
            assert "readOnlyHint" in t["annotations"]

        # Call pdsms_open_project
        opened = _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "pdsms_open_project", "arguments": {"project_alias": "default"}},
            },
        )
        assert not opened["result"]["isError"]
        pid = opened["result"]["structuredContent"]["project_ref"]["project_id"]

        # Reject unknown argument (additionalProperties: false)
        bad_arg = _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "pdsms_find_map", "arguments": {"project_id": pid, "rogue_field": 123}},
            },
        )
        assert bad_arg["result"]["isError"]
        assert bad_arg["result"]["structuredContent"]["error"]["code"] == "INVALID_OPERATION"

        # Find Route 29
        found = _rpc(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "pdsms_find_map", "arguments": {"project_id": pid, "query": "Route 29"}},
            },
        )
        assert not found["result"]["isError"]
        assert found["result"]["structuredContent"]["items"][0]["map_ref"]["header_id"] == 33
    finally:
        proc.terminate()
        proc.wait(timeout=5)
