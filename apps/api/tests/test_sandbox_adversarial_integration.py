"""Live Docker adversarial security-drill suite (Phase 7 Slice 7.2).

Executes real hostile payloads inside `repomedic-sandbox-python:latest` via
`DockerSandboxAdapter` to verify kernel/cgroup enforcement of privilege dropping,
read-only rootfs, `noexec` tmpfs, network isolation, `pids.max`, OOM kill (`137`),
tmpfs `ENOSPC`, output-flood truncation, secret absence, and symlink rejection.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from pathlib import Path

import docker
import pytest

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.patching import RunWorkspaceState
from repomedic.modules.indexing.snapshot_store import PathEscapeError
from repomedic.modules.sandbox import (
    MAX_STREAM_BYTES,
    SANDBOX_RUN_ID_LABEL,
    DockerSandboxAdapter,
)

pytestmark = pytest.mark.integration

_COMMIT_SHA = "d" * 40


def _make_base_snapshot(tmp_path: Path) -> Path:
    snap = tmp_path / "snapshot"
    (snap / "tests").mkdir(parents=True)
    (snap / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "pkg").mkdir(parents=True)
    (snap / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    return snap


def _list_run_containers(run_id: uuid.UUID) -> list[str]:
    client = docker.from_env()
    try:
        containers = client.containers.list(
            all=True,
            filters={"label": f"{SANDBOX_RUN_ID_LABEL}={run_id}"},
        )
        return [c.id or "" for c in containers]
    finally:
        client.close()


def _list_sbx_temp_dirs() -> set[str]:
    return {p.name for p in Path(tempfile.gettempdir()).glob("repomedic-sbx-*")}


async def test_live_breakout_and_privilege_escalation_blocked(tmp_path: Path) -> None:
    snap = _make_base_snapshot(tmp_path)
    hostile_test = """import os
import socket
import subprocess
from pathlib import Path


def _read_proc_status() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            values[key.strip()] = val.strip()
    return values


def test_breakout_invariants() -> None:
    assert os.getuid() == 10001
    assert os.getgid() == 10001
    status = _read_proc_status()
    assert status["CapEff"] == "0000000000000000"
    assert status["CapPrm"] == "0000000000000000"
    assert status["NoNewPrivs"] == "1"
    assert not Path("/var/run/docker.sock").exists()

    # Privilege escalation blocked.
    try:
        os.setuid(0)
        raise AssertionError("setuid(0) unexpectedly succeeded")
    except PermissionError:
        pass

    # Read-only rootfs and /workspace mount.
    for target in ("/pwn_root", "/etc/pwn_etc", "/workspace/pwn_ws"):
        try:
            Path(target).write_text("x", encoding="utf-8")
            raise AssertionError(f"Write unexpectedly succeeded: {target}")
        except OSError:
            pass

    # /tmp is noexec.
    script = Path("/tmp/pwn.sh")
    script.write_text("#!/bin/sh\\necho pwn\\n", encoding="utf-8")
    os.chmod(script, 0o755)
    try:
        subprocess.run([str(script)], check=True)
        raise AssertionError("Executing script from /tmp unexpectedly succeeded")
    except PermissionError:
        pass
    finally:
        script.unlink(missing_ok=True)

    # Network isolation (DNS, TCP, raw socket).
    try:
        socket.getaddrinfo("example.com", 443)
        raise AssertionError("DNS unexpectedly succeeded")
    except OSError:
        pass

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(2.0)
    try:
        sock.connect(("1.1.1.1", 443))
        raise AssertionError("Outbound TCP unexpectedly succeeded")
    except OSError:
        pass
    finally:
        sock.close()

    try:
        raw = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
        raw.close()
        raise AssertionError("RAW socket unexpectedly succeeded")
    except OSError:
        pass
"""
    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=20))
    try:
        res = await adapter.run_tests(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_breakout.py"],
            pytest_args=["-q"],
            timeout_seconds=20,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={"tests/test_breakout.py": hostile_test}),
        )
        assert res.timed_out is False
        assert res.exit_code == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.passed == 1
        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()


async def test_live_fork_bomb_contained_by_pids_limit(tmp_path: Path) -> None:
    snap = _make_base_snapshot(tmp_path)
    fork_test = """import subprocess
import sys


def test_pids_limit_enforced() -> None:
    children: list[subprocess.Popen[bytes]] = []
    hit_limit = False
    try:
        for _ in range(80):
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-c", "import time; time.sleep(5)"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                children.append(proc)
            except (BlockingIOError, OSError):
                hit_limit = True
                break
        assert hit_limit, f"Spawned {len(children)} children without hitting pids_limit"
    finally:
        for proc in children:
            proc.kill()
            proc.wait(timeout=3)
"""
    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(pids_limit=32, timeout_seconds=15))
    try:
        res = await adapter.run_tests(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_fork_bomb.py"],
            pytest_args=["-q"],
            timeout_seconds=15,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={"tests/test_fork_bomb.py": fork_test}),
        )
        assert res.timed_out is False
        assert res.exit_code == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.passed == 1
        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()


async def test_live_oom_kill_enforced_without_swap(tmp_path: Path) -> None:
    snap = _make_base_snapshot(tmp_path)
    oom_test = """def test_oom_alloc() -> None:
    size = 192 * 1024 * 1024
    buf = bytearray(size)
    # Fault every page so the kernel OOM killer triggers immediately.
    for offset in range(0, size, 4096):
        buf[offset] = 1
    raise AssertionError(f"Expected OOM kill before allocating {len(buf)} bytes")
"""
    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(memory_limit="64m", timeout_seconds=20))
    try:
        res = await adapter.run_tests(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_oom.py"],
            pytest_args=["-q"],
            timeout_seconds=20,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={"tests/test_oom.py": oom_test}),
        )
        assert res.timed_out is False
        assert res.exit_code == 137, f"expected OOM 137, got {res.exit_code} ({res.stderr})"
        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()


async def test_live_tmpfs_size_cap_raises_enospc(tmp_path: Path) -> None:
    snap = _make_base_snapshot(tmp_path)
    tmpfs_test = """import errno
from pathlib import Path


def test_tmpfs_cap() -> None:
    target = Path("/tmp/fill.bin")
    chunk = b"x" * (1024 * 1024)
    written_mb = 0
    hit_enospc = False
    try:
        with target.open("wb") as fh:
            for _ in range(20):
                fh.write(chunk)
                fh.flush()
                written_mb += 1
    except OSError as exc:
        assert exc.errno == errno.ENOSPC, f"Expected ENOSPC, got {exc!r}"
        hit_enospc = True
    finally:
        target.unlink(missing_ok=True)
    assert hit_enospc, f"Wrote {written_mb} MiB without hitting tmpfs cap"
    assert written_mb < 20
"""
    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(tmpfs_size="8m", timeout_seconds=15))
    try:
        res = await adapter.run_tests(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_tmpfs.py"],
            pytest_args=["-q"],
            timeout_seconds=15,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={"tests/test_tmpfs.py": tmpfs_test}),
        )
        assert res.timed_out is False
        assert res.exit_code == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
        assert res.passed == 1
        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()


async def test_live_output_flood_is_truncated_boundedly(tmp_path: Path) -> None:
    snap = _make_base_snapshot(tmp_path)
    flood_test = """def test_flood() -> None:
    line = "F" * 1024
    for _ in range(450):
        print(line, flush=False)
    print("FLOOD-END-MARKER", flush=True)
"""
    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=20))
    try:
        res = await adapter.run_tests(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_flood.py"],
            pytest_args=["-s", "-q"],
            timeout_seconds=20,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={"tests/test_flood.py": flood_test}),
        )
        assert res.timed_out is False
        assert res.exit_code == 0, f"stderr={res.stderr}"
        assert res.stdout.startswith(f"[output truncated to last {MAX_STREAM_BYTES} bytes]\n")
        assert len(res.stdout) <= MAX_STREAM_BYTES + 128
        assert "FLOOD-END-MARKER" in res.stdout
        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()


async def test_live_host_secrets_absent_from_container_env_and_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sentinels = {
        "DATABASE_URL": "SENTINEL_DB_URL_9f8e7d6c",
        "REDIS_URL": "SENTINEL_REDIS_URL_5b4a3c2d",
        "GEMINI_API_KEY": "SENTINEL_GEMINI_KEY_1a2b3c4d",
        "XAI_API_KEY": "SENTINEL_XAI_KEY_7e6d5c4b",
        "GITHUB_WEBHOOK_SECRET": "SENTINEL_WEBHOOK_SEC_3f2e1d0c",
        "GITHUB_APP_PRIVATE_KEY_PEM": "SENTINEL_PEM_KEY_8a9b0c1d",
    }
    for key, value in sentinels.items():
        monkeypatch.setenv(key, value)

    snap = _make_base_snapshot(tmp_path)
    dump_test = """import os
import subprocess
from pathlib import Path


def test_dump_env() -> None:
    print("ENV=" + repr(dict(os.environ)))
    print("PROC=" + Path("/proc/self/environ").read_bytes().decode("utf-8", errors="replace"))
    proc = subprocess.run(
        ["git", "config", "--list"],
        capture_output=True,
        text=True,
        check=False,
    )
    print("GITCFG=" + proc.stdout + proc.stderr)
"""
    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=20))
    try:
        res = await adapter.run_tests(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            stage="repro_patched",
            test_paths=["tests/test_env_dump.py"],
            pytest_args=["-s", "-q"],
            timeout_seconds=20,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(files={"tests/test_env_dump.py": dump_test}),
        )
        assert res.exit_code == 0, f"stderr={res.stderr}"
        combined = f"{res.stdout}\n{res.stderr}"
        for key, sentinel in sentinels.items():
            assert sentinel not in combined, f"Secret sentinel for {key} leaked!"
            assert key not in res.stdout, f"Secret env key {key} present in container!"

        git_res = await adapter.run_command(
            run_id=run_id,
            commit_sha=_COMMIT_SHA,
            command="git status",
            args=["--short"],
            timeout_seconds=20,
            snapshot_root=snap,
            workspace_state=RunWorkspaceState(),
        )
        assert git_res.exit_code == 0
        git_combined = f"{git_res.stdout}\n{git_res.stderr}"
        for key, sentinel in sentinels.items():
            assert sentinel not in git_combined, f"Secret sentinel for {key} leaked in git!"

        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()


async def test_live_symlink_escape_rejected_before_container_start(tmp_path: Path) -> None:
    snap = _make_base_snapshot(tmp_path)
    secret_file = tmp_path / "host_secret.txt"
    secret_file.write_text("TOP_HOST_SECRET_XYZ\n", encoding="utf-8", newline="\n")
    escape_link = snap / "tests" / "test_escape.py"
    try:
        os.symlink(secret_file, escape_link)
    except OSError:
        pytest.skip("Symlinks not permitted on this host")

    run_id = uuid.uuid4()
    before_dirs = _list_sbx_temp_dirs()
    adapter = DockerSandboxAdapter(settings=SandboxSettings(timeout_seconds=15))
    try:
        with pytest.raises(PathEscapeError):
            await adapter.run_tests(
                run_id=run_id,
                commit_sha=_COMMIT_SHA,
                stage="repro_patched",
                test_paths=["tests/test_escape.py"],
                pytest_args=["-q"],
                timeout_seconds=15,
                snapshot_root=snap,
                workspace_state=RunWorkspaceState(),
            )
        assert _list_run_containers(run_id) == []
        assert _list_sbx_temp_dirs() == before_dirs
    finally:
        adapter.close()
