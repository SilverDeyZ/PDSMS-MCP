"""Typed subprocess bridge to optional headless worker-java (Nds4j 3D renderer & oracle)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


class Java3dWorker:
    """Strictly typed, timeout-bounded wrapper around PdsmsWorker (never invokes a shell)."""

    def __init__(
        self,
        *,
        nds4j_classes: Path | None = None,
        worker_classes: Path | None = None,
        timeout_sec: float = 30.0,
    ) -> None:
        self.java_bin = shutil.which("java")
        self.nds4j_classes = nds4j_classes or (
            Path(os.environ["PDSMS_NDS4J_CLASSES"]).resolve()
            if os.environ.get("PDSMS_NDS4J_CLASSES")
            else None
        )
        self.worker_classes = worker_classes or (
            Path(os.environ["PDSMS_JAVA_WORKER_CLASSES"]).resolve()
            if os.environ.get("PDSMS_JAVA_WORKER_CLASSES")
            else None
        )
        self.timeout_sec = timeout_sec

    @property
    def available(self) -> bool:
        return bool(
            self.java_bin
            and self.nds4j_classes
            and self.nds4j_classes.is_dir()
            and self.worker_classes
            and self.worker_classes.is_dir()
        )

    def _classpath(self) -> str:
        sep = ";" if os.name == "nt" else ":"
        return f"{self.nds4j_classes}{sep}{self.worker_classes}"

    def _run(self, args: list[str]) -> dict[str, Any]:
        if not self.available or not self.java_bin:
            return {"ok": False, "error": "java_worker_unavailable"}
        cmd = [
            self.java_bin,
            "-Djava.awt.headless=true",
            "-cp",
            self._classpath(),
            "PdsmsWorker",
            *args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=self.timeout_sec,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"java_worker_timeout_{self.timeout_sec}s"}
        out = proc.stdout.strip().splitlines()
        if not out:
            return {"ok": False, "error": proc.stderr.strip() or f"exit_{proc.returncode}"}
        try:
            return json.loads(out[-1])
        except json.JSONDecodeError:
            return {"ok": False, "error": f"non_json_output: {out[-1][:200]}"}

    def health(self) -> dict[str, Any]:
        if not self.available:
            return {
                "available": False,
                "reason": "PDSMS_NDS4J_CLASSES / PDSMS_JAVA_WORKER_CLASSES not configured",
            }
        res = self._run(["health"])
        return {"available": bool(res.get("ok")), **res}

    def render_nsbmd(
        self,
        bmd_bytes: bytes,
        btx_bytes: bytes | None,
        out_png: Path,
        *,
        width: int = 512,
        height: int = 512,
        yaw_deg: float = 0.0,
        pitch_deg: float = -60.0,
        flip_north_up: bool = True,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="pdsms_j3d_") as td:
            td_p = Path(td)
            bmd_p = td_p / "chunk.nsbmd"
            bmd_p.write_bytes(bmd_bytes)
            btx_arg = ""
            if btx_bytes is not None:
                btx_p = td_p / "tileset.nsbtx"
                btx_p.write_bytes(btx_bytes)
                btx_arg = str(btx_p)
            return self._run(
                [
                    "render",
                    str(bmd_p),
                    btx_arg,
                    str(out_png),
                    str(width),
                    str(height),
                    str(yaw_deg),
                    str(pitch_deg),
                    "true" if flip_north_up else "false",
                ]
            )

    def export_gltf(
        self,
        bmd_bytes: bytes,
        btx_bytes: bytes | None,
        out_gltf: Path,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="pdsms_gltf_") as td:
            td_p = Path(td)
            bmd_p = td_p / "chunk.nsbmd"
            bmd_p.write_bytes(bmd_bytes)
            btx_arg = ""
            if btx_bytes is not None:
                btx_p = td_p / "tileset.nsbtx"
                btx_p.write_bytes(btx_bytes)
                btx_arg = str(btx_p)
            return self._run(["gltf", str(bmd_p), btx_arg, str(out_gltf)])

    def verify_nsbmd_edit(
        self,
        orig_bmd: bytes,
        edited_bmd: bytes,
        allowed_shape_index: int | list[int],
        *,
        btx_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="pdsms_ver_") as td:
            td_p = Path(td)
            orig_p = td_p / "orig.nsbmd"
            edit_p = td_p / "edit.nsbmd"
            orig_p.write_bytes(orig_bmd)
            edit_p.write_bytes(edited_bmd)
            args = ["verify", str(orig_p), str(edit_p), ",".join(map(str,allowed_shape_index)) if isinstance(allowed_shape_index,list) else str(allowed_shape_index)]
            if btx_bytes is not None:
                btx_p = td_p / "tileset.nsbtx"
                btx_p.write_bytes(btx_bytes)
                args.append(str(btx_p))
            return self._run(args)
