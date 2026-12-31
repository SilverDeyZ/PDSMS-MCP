"""Allowlisted project resolution, safe path containment, atomic staging workspace & file locks."""

from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from pdsms_mcp.models import ErrorCode, PdsmsError


def ensure_contained_path(base_dir: Path, candidate: Path) -> Path:
    """Resolve symlinks and verify candidate stays strictly inside base_dir."""
    base_real = base_dir.resolve()
    cand_real = candidate.resolve()
    try:
        cand_real.relative_to(base_real)
    except ValueError as exc:
        raise PdsmsError(
            ErrorCode.PATH_DENIED,
            f"Path escapes allowed workspace boundary: {candidate}",
        ) from exc
    return cand_real


@dataclass(frozen=True)
class ProjectAliasConfig:
    alias: str
    rom_path: Path
    workspace_root: Path
    source_repo_root: Path | None = None
    ruleset: str = "pkhg_re_r7_r8"
    java_worker_classpath: Path | None = None
    nds4j_classes: Path | None = None


class ProjectAllowlist:
    """Server-side allowlist mapping project aliases to approved ROM & workspace paths.

    Agents NEVER supply arbitrary filesystem paths; they pass an approved project_alias.
    """

    def __init__(self, entries: dict[str, ProjectAliasConfig]) -> None:
        self._entries = dict(entries)

    @classmethod
    def from_json_file(cls, path: str | Path) -> ProjectAllowlist:
        p = Path(path).resolve()
        if not p.is_file():
            raise PdsmsError(ErrorCode.NOT_FOUND, f"Projects config not found: {p}")
        raw = json.loads(p.read_text(encoding="utf-8"))
        entries: dict[str, ProjectAliasConfig] = {}
        for alias, cfg in raw.get("projects", {}).items():
            rom_path = Path(cfg["rom_path"]).expanduser().resolve()
            ws_root = Path(cfg.get("workspace_root", p.parent / ".pdsms-mcp")).expanduser().resolve()
            src_root = (
                Path(cfg["source_repo_root"]).expanduser().resolve()
                if cfg.get("source_repo_root")
                else None
            )
            jcp = (
                Path(cfg["java_worker_classpath"]).expanduser().resolve()
                if cfg.get("java_worker_classpath")
                else None
            )
            nds4j = (
                Path(cfg["nds4j_classes"]).expanduser().resolve()
                if cfg.get("nds4j_classes")
                else None
            )
            entries[alias] = ProjectAliasConfig(
                alias=alias,
                rom_path=rom_path,
                workspace_root=ws_root,
                source_repo_root=src_root,
                ruleset=cfg.get("ruleset", "pkhg_re_r7_r8"),
                java_worker_classpath=jcp,
                nds4j_classes=nds4j,
            )
        return cls(entries)

    @classmethod
    def from_env(cls) -> ProjectAllowlist:
        cfg_path = os.environ.get("PDSMS_PROJECTS_CONFIG")
        if cfg_path:
            return cls.from_json_file(cfg_path)
        rom_path = os.environ.get("PDSMS_ROM_PATH")
        if rom_path:
            ws_root = Path(
                os.environ.get("PDSMS_WORKSPACE_ROOT", str(Path.cwd() / ".pdsms-mcp"))
            ).resolve()
            nds4j_env = os.environ.get("PDSMS_NDS4J_CLASSES")
            jcp_env = os.environ.get("PDSMS_JAVA_WORKER_CLASSES")
            return cls(
                {
                    "default": ProjectAliasConfig(
                        alias="default",
                        rom_path=Path(rom_path).resolve(),
                        workspace_root=ws_root,
                        ruleset=os.environ.get("PDSMS_RULESET", "pkhg_re_r7_r8"),
                        java_worker_classpath=Path(jcp_env).resolve() if jcp_env else None,
                        nds4j_classes=Path(nds4j_env).resolve() if nds4j_env else None,
                    )
                }
            )
        return cls({})

    def list_aliases(self) -> list[str]:
        return sorted(self._entries.keys())

    def get(self, alias: str) -> ProjectAliasConfig:
        if alias not in self._entries:
            raise PdsmsError(
                ErrorCode.PATH_DENIED,
                f"Unknown project_alias {alias!r}. Allowed aliases: {self.list_aliases()}",
                details={"allowed_aliases": self.list_aliases()},
            )
        return self._entries[alias]


def atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def atomic_write_json(target: Path, payload: Any) -> None:
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(target, encoded + b"\n")


class TransactionWorkspace:
    """Manages isolated staging directories under `<workspace_root>/transactions/<tx_id>/`."""

    def __init__(self, workspace_root: Path) -> None:
        self.root = workspace_root.resolve()
        self.tx_root = self.root / "transactions"
        self.bundles_root = self.root / "bundles"
        self.renders_root = self.root / "renders"
        self.locks_root = self.root / "locks"
        for d in (self.tx_root, self.bundles_root, self.renders_root, self.locks_root):
            d.mkdir(parents=True, exist_ok=True)

    def tx_dir(self, tx_id: str) -> Path:
        if not tx_id or "/" in tx_id or "\\" in tx_id or ".." in tx_id:
            raise PdsmsError(ErrorCode.PATH_DENIED, f"Invalid transaction id: {tx_id!r}")
        return ensure_contained_path(self.tx_root, self.tx_root / tx_id)

    def bundle_dir(self, bundle_id: str) -> Path:
        if not bundle_id or "/" in bundle_id or "\\" in bundle_id or ".." in bundle_id:
            raise PdsmsError(ErrorCode.PATH_DENIED, f"Invalid bundle id: {bundle_id!r}")
        return ensure_contained_path(self.bundles_root, self.bundles_root / bundle_id)

    @contextmanager
    def acquire_lock(self, lock_name: str) -> Iterator[None]:
        """Short exclusive lock file for atomic state transitions / patch exports."""
        lock_file = ensure_contained_path(self.locks_root, self.locks_root / f"{lock_name}.lock")
        try:
            fd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise PdsmsError(
                ErrorCode.TX_CONFLICT,
                f"Concurrent operation holds lock {lock_name!r}",
            ) from exc
        try:
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
            yield
        finally:
            try:
                lock_file.unlink(missing_ok=True)
            except OSError:
                pass
