"""Allowlisted project resolution, safe path containment, atomic staging workspace & crash-safe locks."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import socket
import sys
import tempfile
import time
import uuid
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


# ---- Cross-platform (Linux / WSL / Windows) process identity & liveness helpers ----


def get_host_boot_id() -> str | None:
    """Return a boot-unique identifier to detect dead locks surviving a host reboot."""
    if os.name == "posix":
        boot_file = Path("/proc/sys/kernel/random/boot_id")
        try:
            if boot_file.is_file():
                return boot_file.read_text(encoding="ascii").strip()
        except OSError:
            pass
        return None
    if os.name == "nt":
        try:
            get_tick64 = ctypes.windll.kernel32.GetTickCount64  # type: ignore[attr-defined]
            get_tick64.restype = ctypes.c_ulonglong
            uptime_sec = get_tick64() / 1000.0
            return f"win_boot:{int(round(time.time() - uptime_sec))}"
        except Exception:
            return None
    return None


def _boot_ids_match(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return True
    if a == b:
        return True
    # Windows boot epoch derived from GetTickCount64 can jitter by a few seconds with clock sync
    if a.startswith("win_boot:") and b.startswith("win_boot:"):
        try:
            ta = int(a.split(":", 1)[1])
            tb = int(b.split(":", 1)[1])
            return abs(ta - tb) <= 15
        except ValueError:
            return False
    return False


def get_process_identity(pid: int) -> tuple[bool, str | None]:
    """Check whether `pid` is currently alive (non-zombie) and return `(alive, start_id)`.

    - On Linux / WSL: inspects `/proc/<pid>/stat` (handles zombie state 'Z' and returns
      field 22 `starttime` ticks so recycled PIDs never match a dead holder!).
    - On Windows: inspects `OpenProcess` + `GetExitCodeProcess` + `GetProcessTimes`
      creation FILETIME so recycled PIDs never match a dead holder.
    """
    if pid <= 0:
        return False, None

    if os.name == "posix":
        stat_path = Path(f"/proc/{pid}/stat")
        if Path("/proc").is_dir():
            try:
                raw = stat_path.read_text(encoding="ascii", errors="replace")
            except FileNotFoundError:
                return False, None
            except PermissionError:
                # Process exists and is owned by another user -> alive, unknown start_id
                return True, None
            except OSError:
                return False, None
            rparen = raw.rfind(")")
            if rparen < 0:
                return True, None
            fields = raw[rparen + 2 :].split()
            if len(fields) < 20:
                return True, None
            proc_state = fields[0]
            if proc_state in ("Z", "X", "x"):
                # Zombie / dead process waiting to be reaped is NOT holding live execution
                return False, None
            start_ticks = fields[19]
            return True, f"linux_ticks:{start_ticks}"

        # Non-procfs POSIX fallback (e.g. macOS)
        try:
            os.kill(pid, 0)
            return True, None
        except ProcessLookupError:
            return False, None
        except PermissionError:
            return True, None

    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            if err == ERROR_ACCESS_DENIED:
                return True, None
            return False, None
        try:
            exit_code = ctypes.c_ulong(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                if exit_code.value != STILL_ACTIVE:
                    return False, None
            class _FILETIME(ctypes.Structure):
                _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]
            creation = _FILETIME()
            exit_t = _FILETIME()
            kernel_t = _FILETIME()
            user_t = _FILETIME()
            if kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_t),
                ctypes.byref(kernel_t),
                ctypes.byref(user_t),
            ):
                ft = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
                return True, f"win_ft:{ft}"
            return True, None
        finally:
            kernel32.CloseHandle(handle)

    return True, None


def current_lock_metadata(lock_token: str) -> dict[str, Any]:
    pid = os.getpid()
    _alive, start_id = get_process_identity(pid)
    return {
        "schema": 1,
        "lock_token": lock_token,
        "pid": pid,
        "host": socket.gethostname(),
        "boot_id": get_host_boot_id(),
        "process_start_id": start_id,
        "acquired_at": time.time(),
        "platform": sys.platform,
    }


def classify_lock_file(
    lock_file: Path,
    *,
    corrupt_grace_sec: float = 0.5,
    remote_stale_ttl_sec: float = 3600.0,
) -> tuple[str, str, dict[str, Any] | None]:
    """Classify an existing lock file as `('live', reason, meta)` or `('stale', reason, meta)`.

    NEVER classifies a provably live lock as stale. Handles:
    - Dead / SIGKILLed processes (including unreaped zombies)
    - Recycled PIDs (start time mismatch)
    - Host reboots (boot_id mismatch)
    - Legacy plain-PID lock files from earlier P0 versions
    """
    try:
        st = lock_file.stat()
        raw = lock_file.read_text(encoding="utf-8", errors="replace").strip()
    except FileNotFoundError:
        return "missing", "gone", None
    except OSError:
        return "live", "unreadable_io", None

    age = max(0.0, time.time() - st.st_mtime)
    if not raw:
        if age < corrupt_grace_sec:
            return "live", "initializing_empty", None
        return "stale", "empty_corrupt_lock", None

    meta: dict[str, Any] | None = None
    if raw.startswith("{"):
        try:
            meta = json.loads(raw)
        except json.JSONDecodeError:
            if age < corrupt_grace_sec:
                return "live", "initializing_json", None
            return "stale", "corrupt_json_lock", None
    else:
        # Backward compatibility with legacy P0 plain "<pid>\n" lock files
        try:
            legacy_pid = int(raw.splitlines()[0].strip())
            meta = {"pid": legacy_pid, "host": socket.gethostname(), "legacy": True}
        except ValueError:
            if age < corrupt_grace_sec:
                return "live", "initializing_legacy", None
            return "stale", "corrupt_legacy_lock", None

    lock_host = meta.get("host")
    cur_host = socket.gethostname()
    if lock_host and lock_host != cur_host:
        acq = float(meta.get("acquired_at", st.st_mtime))
        if time.time() - acq > remote_stale_ttl_sec:
            return "stale", "remote_host_ttl_expired", meta
        return "live", "remote_host_holder", meta

    # Same host: check reboot first
    cur_boot = get_host_boot_id()
    lock_boot = meta.get("boot_id")
    if lock_boot and cur_boot and not _boot_ids_match(lock_boot, cur_boot):
        return "stale", "host_rebooted", meta

    pid = meta.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return "stale", "invalid_pid", meta

    alive, actual_start_id = get_process_identity(pid)
    if not alive:
        return "stale", "process_dead", meta

    recorded_start_id = meta.get("process_start_id")
    if recorded_start_id and actual_start_id and recorded_start_id != actual_start_id:
        return "stale", "pid_reused", meta

    return "live", "process_alive", meta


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

    def _try_create_lock(self, lock_file: Path, payload_bytes: bytes) -> bool:
        """Atomically publish a pre-populated lock file (zero empty-file race window on POSIX)."""
        tmp_path = self.locks_root / f".tmp_lock_{uuid.uuid4().hex}"
        try:
            fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, payload_bytes)
                os.fsync(fd)
            finally:
                os.close(fd)

            try:
                os.link(str(tmp_path), str(lock_file))
                return True
            except FileExistsError:
                return False
            except OSError as exc:
                if exc.errno not in (errno.EPERM, errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EACCES):
                    raise
                # Fallback for filesystems without hardlinks (e.g. FAT/some Windows shares)
                try:
                    lfd = os.open(str(lock_file), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    return False
                try:
                    os.write(lfd, payload_bytes)
                    os.fsync(lfd)
                finally:
                    os.close(lfd)
                return True
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _evict_stale_lock_safely(self, lock_file: Path, expected_meta: dict[str, Any] | None) -> bool:
        """Evict a provably stale lock without ever deleting a concurrently acquired live lock."""
        expected_token = expected_meta.get("lock_token") if expected_meta else None
        try:
            st_before = lock_file.stat()
        except FileNotFoundError:
            return True

        # Atomically move the lock file out of the active slot into a private tombstone
        tombstone = self.locks_root / f".reaped_{lock_file.name}_{uuid.uuid4().hex[:8]}"
        try:
            os.rename(str(lock_file), str(tombstone))
        except FileNotFoundError:
            return True
        except OSError:
            return False

        try:
            # Verify the moved file is the exact stale lock we inspected (token / inode match)
            st_moved = tombstone.stat()
            if expected_token is not None:
                try:
                    moved_meta = json.loads(tombstone.read_text(encoding="utf-8"))
                except Exception:
                    moved_meta = {}
                if moved_meta.get("lock_token") != expected_token:
                    # Microscopic race: a new live holder took the slot right before rename -> restore it!
                    try:
                        os.link(str(tombstone), str(lock_file))
                    except OSError:
                        pass
                    return False
            elif st_moved.st_ino != st_before.st_ino and os.name == "posix":
                try:
                    os.link(str(tombstone), str(lock_file))
                except OSError:
                    pass
                return False
            return True
        finally:
            try:
                tombstone.unlink(missing_ok=True)
            except OSError:
                pass

    def _release_lock_owned(self, lock_file: Path, my_token: str) -> None:
        """Unlink `lock_file` ONLY if it still carries our `my_token`."""
        try:
            raw = lock_file.read_text(encoding="utf-8")
            meta = json.loads(raw)
            if meta.get("lock_token") != my_token:
                return
        except Exception:
            return
        try:
            lock_file.unlink(missing_ok=True)
        except OSError:
            pass

    @contextmanager
    def acquire_lock(
        self,
        lock_name: str,
        *,
        wait_timeout_sec: float = 0.0,
    ) -> Iterator[dict[str, Any]]:
        """Acquire an exclusive crash-safe lock with dead-holder recovery.

        - Never breaks a provably live lock (raises `TX_CONFLICT` when held by a live holder).
        - Automatically recovers locks orphaned by SIGKILL, zombies, PID reuse, or host reboot.
        - Optional `wait_timeout_sec > 0` waits briefly for short commit locks held by live peers.
        """
        lock_file = ensure_contained_path(self.locks_root, self.locks_root / f"{lock_name}.lock")
        my_token = uuid.uuid4().hex
        meta = current_lock_metadata(my_token)
        payload = (json.dumps(meta, sort_keys=True) + "\n").encode("utf-8")
        deadline = time.monotonic() + max(0.0, wait_timeout_sec)

        acquired = False
        recovered_stale_reason: str | None = None
        for _attempt in range(64):
            if self._try_create_lock(lock_file, payload):
                acquired = True
                break

            state, reason, existing_meta = classify_lock_file(lock_file)
            if state == "missing":
                continue
            if state == "stale":
                if self._evict_stale_lock_safely(lock_file, existing_meta):
                    recovered_stale_reason = reason
                    continue
                # Lost recovery race to another worker; re-check!
                continue

            # Existing lock is LIVE
            if time.monotonic() < deadline:
                time.sleep(0.02)
                continue
            raise PdsmsError(
                ErrorCode.TX_CONFLICT,
                f"Concurrent live operation holds lock {lock_name!r}",
                details={
                    "lock_name": lock_name,
                    "holder_pid": existing_meta.get("pid") if existing_meta else None,
                    "holder_host": existing_meta.get("host") if existing_meta else None,
                    "reason": reason,
                },
            )

        if not acquired:
            raise PdsmsError(
                ErrorCode.TX_CONFLICT,
                f"Could not acquire lock {lock_name!r} after contention retries",
                details={"lock_name": lock_name},
            )

        info = {**meta, "recovered_stale_reason": recovered_stale_reason}
        try:
            yield info
        finally:
            self._release_lock_owned(lock_file, my_token)
