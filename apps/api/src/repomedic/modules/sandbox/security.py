"""Fail-closed Docker container security profile and config validator (ARCHITECTURE.md §7)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, TypeGuard

from repomedic.core.config import SandboxSettings
from repomedic.modules.indexing.snapshot_store import validate_commit_sha

SANDBOX_USER: str = "10001:10001"
SANDBOX_CPU_PERIOD: int = 100_000
SANDBOX_WORKDIR: str = "/workspace"
SANDBOX_LABEL_KEY: str = "repomedic.sandbox"
SANDBOX_RUN_ID_LABEL: str = "repomedic.run_id"
SANDBOX_COMMIT_SHA_LABEL: str = "repomedic.commit_sha"

MINIMAL_CONTAINER_ENV: MappingProxyType[str, str] = MappingProxyType(
    {
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPYCACHEPREFIX": "/tmp/pycache",
        "PYTEST_ADDOPTS": "-o cache_dir=/tmp/.pytest_cache -p no:cacheprovider",
        "PYTHONUNBUFFERED": "1",
    }
)

_SIZE_SPEC_RE: re.Pattern[str] = re.compile(r"^[1-9]\d*[bkmgBKMG]?$")
_FORBIDDEN_MOUNT_SUBSTRINGS: tuple[str, ...] = ("docker.sock", "docker_engine")
_FORBIDDEN_SECURITY_OPTS: tuple[str, ...] = ("unconfined", "label:disable")


class SandboxSecurityError(ValueError):
    """Raised when a sandbox container configuration violates a security invariant."""


def _is_strict_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_size_spec(value: str, *, label: str) -> str:
    if not isinstance(value, str) or _SIZE_SPEC_RE.fullmatch(value) is None:
        raise SandboxSecurityError(f"Invalid {label} specification: {value!r}")
    return value


@dataclass(frozen=True, slots=True)
class SandboxSecurityProfile:
    """Immutable hardened security profile applied to every ephemeral sandbox container."""

    image: str
    network_mode: Literal["none"] = "none"
    user: str = SANDBOX_USER
    read_only: bool = True
    cap_drop: tuple[str, ...] = ("ALL",)
    security_opt: tuple[str, ...] = ("no-new-privileges:true",)
    cpu_period: int = SANDBOX_CPU_PERIOD
    cpu_quota: int = 100_000
    mem_limit: str = "512m"
    memswap_limit: str = "512m"
    pids_limit: int = 128
    tmpfs_size: str = "128m"
    working_dir: str = SANDBOX_WORKDIR

    def __post_init__(self) -> None:
        if not self.image or not self.image.strip():
            raise SandboxSecurityError("Sandbox image must be non-empty")
        if self.network_mode != "none":
            raise SandboxSecurityError(f"network_mode must be 'none', got {self.network_mode!r}")
        if self.user != SANDBOX_USER:
            raise SandboxSecurityError(f"user must be {SANDBOX_USER!r}, got {self.user!r}")
        if self.read_only is not True:
            raise SandboxSecurityError("read_only must be True")
        if self.cap_drop != ("ALL",):
            raise SandboxSecurityError(f"cap_drop must be ('ALL',), got {self.cap_drop!r}")
        if "no-new-privileges:true" not in self.security_opt:
            raise SandboxSecurityError("security_opt must include 'no-new-privileges:true'")
        if not _is_strict_int(self.cpu_period) or self.cpu_period != SANDBOX_CPU_PERIOD:
            raise SandboxSecurityError(
                f"cpu_period must be {SANDBOX_CPU_PERIOD}, got {self.cpu_period!r}"
            )
        if not _is_strict_int(self.cpu_quota) or self.cpu_quota <= 0:
            raise SandboxSecurityError(f"cpu_quota must be positive int, got {self.cpu_quota!r}")
        _validate_size_spec(self.mem_limit, label="mem_limit")
        if self.memswap_limit != self.mem_limit:
            raise SandboxSecurityError(
                f"memswap_limit ({self.memswap_limit!r}) must equal mem_limit ({self.mem_limit!r})"
            )
        if not _is_strict_int(self.pids_limit) or not (16 <= self.pids_limit <= 1024):
            raise SandboxSecurityError(
                f"pids_limit must be in [16, 1024], got {self.pids_limit!r}"
            )
        _validate_size_spec(self.tmpfs_size, label="tmpfs_size")
        if self.working_dir != SANDBOX_WORKDIR:
            raise SandboxSecurityError(
                f"working_dir must be {SANDBOX_WORKDIR!r}, got {self.working_dir!r}"
            )

    @classmethod
    def from_settings(cls, settings: SandboxSettings) -> SandboxSecurityProfile:
        """Build and validate a `SandboxSecurityProfile` from host-side `SandboxSettings`."""
        if settings.read_only_rootfs is not True:
            raise SandboxSecurityError("SandboxSettings.read_only_rootfs must be True")
        return cls(
            image=settings.image,
            network_mode=settings.network_mode,
            cpu_quota=settings.cpu_quota,
            mem_limit=settings.memory_limit,
            memswap_limit=settings.memory_limit,
            pids_limit=settings.pids_limit,
            tmpfs_size=settings.tmpfs_size,
        )


def _validate_tmpfs_config(tmpfs: Any) -> None:
    if not isinstance(tmpfs, Mapping) or set(tmpfs.keys()) != {"/tmp"}:
        raise SandboxSecurityError(f"tmpfs must map only '/tmp', got {tmpfs!r}")
    options_raw = tmpfs["/tmp"]
    if not isinstance(options_raw, str):
        raise SandboxSecurityError(f"tmpfs['/tmp'] must be a string, got {options_raw!r}")
    tokens = [tok.strip() for tok in options_raw.split(",") if tok.strip()]
    token_set = set(tokens)
    required = {"rw", "noexec", "nosuid", "nodev"}
    missing = required - token_set
    if missing:
        raise SandboxSecurityError(f"tmpfs['/tmp'] missing required flags: {sorted(missing)}")
    forbidden = {"exec", "suid", "dev"} & token_set
    if forbidden:
        raise SandboxSecurityError(f"tmpfs['/tmp'] contains forbidden flags: {sorted(forbidden)}")
    size_tokens = [tok for tok in tokens if tok.startswith("size=")]
    if len(size_tokens) != 1:
        raise SandboxSecurityError(
            f"tmpfs['/tmp'] must specify exactly one size=<limit>, got {options_raw!r}"
        )
    _validate_size_spec(size_tokens[0][5:], label="tmpfs size")


def _validate_volumes_config(
    volumes: Any,
    *,
    snapshot_root: Path | None,
) -> None:
    if not isinstance(volumes, Mapping) or not volumes:
        raise SandboxSecurityError("volumes must contain the read-only staged /workspace mount")
    if len(volumes) != 1:
        raise SandboxSecurityError(
            f"Only the single staged /workspace mount is allowed, got {len(volumes)} mounts"
        )

    snap_resolved = snapshot_root.resolve() if snapshot_root is not None else None

    for host_path_raw, spec in volumes.items():
        if not isinstance(host_path_raw, str) or not host_path_raw.strip():
            raise SandboxSecurityError(f"Invalid volume host path: {host_path_raw!r}")
        host_lower = host_path_raw.lower().replace("\\", "/")
        if any(bad in host_lower for bad in _FORBIDDEN_MOUNT_SUBSTRINGS):
            raise SandboxSecurityError(f"Forbidden Docker socket mount blocked: {host_path_raw!r}")

        if not isinstance(spec, Mapping):
            raise SandboxSecurityError(f"Volume spec must be a mapping, got {spec!r}")
        bind = spec.get("bind")
        mode = spec.get("mode")
        if not isinstance(bind, str):
            raise SandboxSecurityError(f"Volume bind target must be a string, got {bind!r}")
        bind_lower = bind.lower().replace("\\", "/")
        if any(bad in bind_lower for bad in _FORBIDDEN_MOUNT_SUBSTRINGS):
            raise SandboxSecurityError(f"Forbidden Docker socket bind target blocked: {bind!r}")
        if bind != SANDBOX_WORKDIR:
            raise SandboxSecurityError(
                f"Volume bind target must be {SANDBOX_WORKDIR!r}, got {bind!r}"
            )
        if mode != "ro":
            raise SandboxSecurityError(f"Workspace volume must be read-only ('ro'), got {mode!r}")

        if snap_resolved is not None:
            host_resolved = Path(host_path_raw).resolve()
            if (
                host_resolved == snap_resolved
                or host_resolved.is_relative_to(snap_resolved)
                or snap_resolved.is_relative_to(host_resolved)
            ):
                raise SandboxSecurityError(
                    "Refusing to mount immutable snapshot_root or its ancestor/descendant "
                    "into sandbox container"
                )


def _validate_environment_config(env: Any) -> None:
    if not isinstance(env, Mapping):
        raise SandboxSecurityError(f"environment must be a mapping, got {type(env).__name__}")
    extra_keys = sorted(str(k) for k in env if k not in MINIMAL_CONTAINER_ENV)
    if extra_keys:
        raise SandboxSecurityError(
            f"Forbidden environment variables in sandbox container: {extra_keys}"
        )
    for key, expected in MINIMAL_CONTAINER_ENV.items():
        actual = env.get(key)
        if actual != expected:
            raise SandboxSecurityError(
                f"Sandbox env {key!r} must equal {expected!r}, got {actual!r}"
            )


def _validate_labels_config(labels: Any) -> None:
    if not isinstance(labels, Mapping):
        raise SandboxSecurityError("labels must be a mapping")
    if labels.get(SANDBOX_LABEL_KEY) != "true":
        raise SandboxSecurityError(f"label {SANDBOX_LABEL_KEY!r} must be 'true'")
    run_id = labels.get(SANDBOX_RUN_ID_LABEL)
    if not isinstance(run_id, str) or not run_id.strip():
        raise SandboxSecurityError(f"label {SANDBOX_RUN_ID_LABEL!r} must be non-empty")
    commit_sha = labels.get(SANDBOX_COMMIT_SHA_LABEL)
    if not isinstance(commit_sha, str):
        raise SandboxSecurityError(f"label {SANDBOX_COMMIT_SHA_LABEL!r} must be a 40-char hex SHA")
    try:
        validate_commit_sha(commit_sha)
    except ValueError as exc:
        raise SandboxSecurityError(
            f"label {SANDBOX_COMMIT_SHA_LABEL!r} must be a valid 40-char hex SHA"
        ) from exc


def validate_container_security_config(
    kwargs: Mapping[str, Any],
    *,
    snapshot_root: Path | None = None,
) -> None:
    """Fail closed if any Docker container create argument violates security invariants."""
    if kwargs.get("privileged"):
        raise SandboxSecurityError("privileged containers are forbidden")
    if kwargs.get("cap_add"):
        raise SandboxSecurityError("cap_add is forbidden in sandbox containers")
    if kwargs.get("devices"):
        raise SandboxSecurityError("devices mounts are forbidden in sandbox containers")
    for ns_mode in ("pid_mode", "ipc_mode", "uts_mode"):
        ns_val = kwargs.get(ns_mode)
        if ns_val is not None and str(ns_val).strip() != "":
            raise SandboxSecurityError(f"{ns_mode} must be unset/empty, got {ns_val!r}")
    if kwargs.get("network_mode") != "none":
        raise SandboxSecurityError(
            f"network_mode must be 'none', got {kwargs.get('network_mode')!r}"
        )
    if kwargs.get("user") != SANDBOX_USER:
        raise SandboxSecurityError(f"user must be {SANDBOX_USER!r}, got {kwargs.get('user')!r}")
    if kwargs.get("read_only") is not True:
        raise SandboxSecurityError("read_only must be True")
    if kwargs.get("working_dir") != SANDBOX_WORKDIR:
        raise SandboxSecurityError(
            f"working_dir must be {SANDBOX_WORKDIR!r}, got {kwargs.get('working_dir')!r}"
        )

    cap_drop = kwargs.get("cap_drop")
    if not isinstance(cap_drop, (list, tuple)) or list(cap_drop) != ["ALL"]:
        raise SandboxSecurityError(f"cap_drop must be ['ALL'], got {cap_drop!r}")

    security_opt = kwargs.get("security_opt")
    if not isinstance(security_opt, (list, tuple)):
        raise SandboxSecurityError("security_opt must be a list/tuple")
    if "no-new-privileges:true" not in security_opt:
        raise SandboxSecurityError("security_opt must contain 'no-new-privileges:true'")
    for opt in security_opt:
        opt_lower = str(opt).lower()
        if any(bad in opt_lower for bad in _FORBIDDEN_SECURITY_OPTS):
            raise SandboxSecurityError(f"Forbidden security_opt entry: {opt!r}")

    cpu_period = kwargs.get("cpu_period")
    if not _is_strict_int(cpu_period) or cpu_period != SANDBOX_CPU_PERIOD:
        raise SandboxSecurityError(f"cpu_period must be {SANDBOX_CPU_PERIOD}, got {cpu_period!r}")
    cpu_quota = kwargs.get("cpu_quota")
    if not _is_strict_int(cpu_quota) or cpu_quota <= 0:
        raise SandboxSecurityError(f"cpu_quota must be positive int, got {cpu_quota!r}")

    mem_limit = kwargs.get("mem_limit")
    memswap_limit = kwargs.get("memswap_limit")
    if not isinstance(mem_limit, str):
        raise SandboxSecurityError(f"mem_limit must be a string, got {mem_limit!r}")
    _validate_size_spec(mem_limit, label="mem_limit")
    if memswap_limit != mem_limit:
        raise SandboxSecurityError(
            f"memswap_limit ({memswap_limit!r}) must equal mem_limit ({mem_limit!r})"
        )

    pids_limit = kwargs.get("pids_limit")
    if not _is_strict_int(pids_limit) or not (16 <= pids_limit <= 1024):
        raise SandboxSecurityError(f"pids_limit must be in [16, 1024], got {pids_limit!r}")

    if kwargs.get("mounts"):
        raise SandboxSecurityError("Direct Docker 'mounts' parameter is forbidden; use 'volumes'")

    _validate_tmpfs_config(kwargs.get("tmpfs"))
    _validate_volumes_config(kwargs.get("volumes"), snapshot_root=snapshot_root)
    _validate_environment_config(kwargs.get("environment"))
    _validate_labels_config(kwargs.get("labels"))

    command = kwargs.get("command")
    if (
        not isinstance(command, (list, tuple))
        or not command
        or not all(isinstance(part, str) for part in command)
    ):
        raise SandboxSecurityError("command must be a non-empty list/tuple of argv strings")

    if kwargs.get("detach") is not True:
        raise SandboxSecurityError("detach must be True")
    if kwargs.get("tty"):
        raise SandboxSecurityError("tty must be False")
    if kwargs.get("stdin_open"):
        raise SandboxSecurityError("stdin_open must be False")


def build_container_create_kwargs(
    *,
    settings: SandboxSettings,
    staged_dir: Path,
    command: Sequence[str],
    run_id: uuid.UUID,
    commit_sha: str,
    snapshot_root: Path | None = None,
) -> dict[str, Any]:
    """Build and fail-closed-validate kwargs for `docker.client.containers.create(...)`."""
    normalized_sha = validate_commit_sha(commit_sha)
    profile = SandboxSecurityProfile.from_settings(settings)
    staged_resolved = staged_dir.resolve()

    kwargs: dict[str, Any] = {
        "image": profile.image,
        "command": list(command),
        "working_dir": profile.working_dir,
        "network_mode": profile.network_mode,
        "user": profile.user,
        "read_only": profile.read_only,
        "cap_drop": list(profile.cap_drop),
        "security_opt": list(profile.security_opt),
        "cpu_period": profile.cpu_period,
        "cpu_quota": profile.cpu_quota,
        "mem_limit": profile.mem_limit,
        "memswap_limit": profile.memswap_limit,
        "pids_limit": profile.pids_limit,
        "tmpfs": {"/tmp": f"rw,noexec,nosuid,nodev,size={profile.tmpfs_size}"},
        "volumes": {str(staged_resolved): {"bind": SANDBOX_WORKDIR, "mode": "ro"}},
        "environment": dict(MINIMAL_CONTAINER_ENV),
        "labels": {
            SANDBOX_LABEL_KEY: "true",
            SANDBOX_RUN_ID_LABEL: str(run_id),
            SANDBOX_COMMIT_SHA_LABEL: normalized_sha,
        },
        "detach": True,
        "stdin_open": False,
        "tty": False,
        "auto_remove": False,
    }
    validate_container_security_config(kwargs, snapshot_root=snapshot_root)
    return kwargs
