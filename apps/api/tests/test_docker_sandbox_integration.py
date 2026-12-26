"""Live Docker integration & security-proof tests (Phase 4 Slice 4.1 exit gates)."""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import docker
import pytest

from repomedic.core.config import SandboxSettings
from repomedic.modules.agent.patching import RunWorkspaceState
from repomedic.modules.sandbox import (
    SANDBOX_RUN_ID_LABEL,
    DockerSandboxAdapter,
)

pytestmark = pytest.mark.integration

COMMIT_SHA = "b" * 40


def _make_fixture_repo(tmp_path: Path) -> Path:
    snap = tmp_path / "fixture_repo"
    (snap / "pkg").mkdir(parents=True)
    (snap / "tests").mkdir(parents=True)
    (snap / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "tests" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (snap / "pkg" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a - b\n",
        encoding="utf-8",
        newline="\n",
    )
    (snap / "tests" / "test_math_ops.py").write_text(
        "from pkg.math_ops import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    return snap


def _list_run_containers(run_id: uuid.UUID) -> list[str]:
    client = docker.from_env()
    containers = client.containers.list(
        all=True,
        filters={"label": f"{SANDBOX_RUN_ID_LABEL}={run_id}"},
    )
    return [c.id or "" for c in containers]


async def test_live_repro_base_vs_repro_patched_and_commands(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    original_source = (snap / "pkg" / "math_ops.py").read_text(encoding="utf-8")
    overlay = RunWorkspaceState(
        files={
            "pkg/math_ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n",
        }
    )
    adapter = DockerSandboxAdapter(settings=SandboxSettings())
    run_id = uuid.uuid4()

    base_res = await adapter.run_tests(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        stage="repro_base",
        test_paths=["tests/test_math_ops.py"],
        pytest_args=["-q"],
        timeout_seconds=30,
        snapshot_root=snap,
        workspace_state=overlay,
    )
    assert base_res.exit_code != 0
    assert base_res.failed == 1
    assert base_res.passed == 0
    assert base_res.timed_out is False

    patched_res = await adapter.run_tests(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        stage="repro_patched",
        test_paths=["tests/test_math_ops.py"],
        pytest_args=["-q"],
        timeout_seconds=30,
        snapshot_root=snap,
        workspace_state=overlay,
    )
    assert patched_res.exit_code == 0
    assert patched_res.passed == 1
    assert patched_res.failed == 0
    assert patched_res.errors == 0
    assert patched_res.timed_out is False

    # snapshot_root must remain strictly unmodified.
    assert (snap / "pkg" / "math_ops.py").read_text(encoding="utf-8") == original_source

    compile_res = await adapter.run_command(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        command="python -m py_compile",
        args=["pkg/math_ops.py"],
        timeout_seconds=30,
        snapshot_root=snap,
        workspace_state=overlay,
    )
    assert compile_res.exit_code == 0
    assert compile_res.timed_out is False

    status_res = await adapter.run_command(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        command="git status",
        args=["--short"],
        timeout_seconds=30,
        snapshot_root=snap,
        workspace_state=overlay,
    )
    assert status_res.exit_code == 0
    assert "pkg/math_ops.py" in status_res.stdout

    diff_res = await adapter.run_command(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        command="git diff",
        args=["--stat"],
        timeout_seconds=30,
        snapshot_root=snap,
        workspace_state=overlay,
    )
    assert diff_res.exit_code == 0
    assert "pkg/math_ops.py" in diff_res.stdout
    assert _list_run_containers(run_id) == []


async def test_live_security_invariants_network_ro_secrets_and_uid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_values = {
        "DATABASE_URL": "postgresql+asyncpg://secret:secret@localhost/secret",
        "REDIS_URL": "redis://localhost:6379/9",
        "GEMINI_API_KEY": "gm-secret-token-value",
        "XAI_API_KEY": "xai-secret-token-value",
        "GITHUB_WEBHOOK_SECRET": "gh-webhook-secret-value",
    }
    for key, val in secret_values.items():
        monkeypatch.setenv(key, val)

    snap = _make_fixture_repo(tmp_path)
    security_test = (
        "import os\n"
        "import socket\n"
        "from pathlib import Path\n\n"
        "def test_network_blocked() -> None:\n"
        "    try:\n"
        "        socket.getaddrinfo('example.com', 80)\n"
        "        raise AssertionError('DNS lookup unexpectedly succeeded')\n"
        "    except OSError:\n"
        "        pass\n"
        "    try:\n"
        "        sock = socket.create_connection(('1.1.1.1', 53), timeout=2)\n"
        "        sock.close()\n"
        "        raise AssertionError('Outbound TCP unexpectedly succeeded')\n"
        "    except OSError:\n"
        "        pass\n\n"
        "def test_filesystem_read_only_except_tmp() -> None:\n"
        "    for target in ('/pwn.txt', '/home/sandbox/pwn.txt', '/workspace/pwn.txt'):\n"
        "        try:\n"
        "            Path(target).write_text('x', encoding='utf-8')\n"
        "            raise AssertionError(f'Write unexpectedly succeeded: {target}')\n"
        "        except OSError:\n"
        "            pass\n"
        "    tmp_file = Path('/tmp/repomedic_ok.txt')\n"
        "    tmp_file.write_text('ok', encoding='utf-8')\n"
        "    assert tmp_file.read_text(encoding='utf-8') == 'ok'\n\n"
        "def test_secrets_absent_from_env() -> None:\n"
        "    forbidden = (\n"
        "        'DATABASE_URL',\n"
        "        'REDIS_URL',\n"
        "        'GEMINI_API_KEY',\n"
        "        'XAI_API_KEY',\n"
        "        'GITHUB_WEBHOOK_SECRET',\n"
        "    )\n"
        "    present = [k for k in forbidden if k in os.environ]\n"
        "    assert present == [], f'Leaked env vars: {present}'\n\n"
        "def test_non_root_uid_gid() -> None:\n"
        "    assert os.getuid() == 10001\n"
        "    assert os.getgid() == 10001\n"
    )
    (snap / "tests" / "test_security.py").write_text(
        security_test,
        encoding="utf-8",
        newline="\n",
    )

    run_id = uuid.uuid4()
    adapter = DockerSandboxAdapter(settings=SandboxSettings())
    res = await adapter.run_tests(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        stage="repro_base",
        test_paths=["tests/test_security.py"],
        pytest_args=["-q"],
        timeout_seconds=30,
        snapshot_root=snap,
        workspace_state=RunWorkspaceState(),
    )

    assert res.exit_code == 0, f"stdout:\n{res.stdout}\nstderr:\n{res.stderr}"
    assert res.passed == 4
    assert res.failed == 0
    assert res.errors == 0
    assert res.timed_out is False
    assert _list_run_containers(run_id) == []


async def test_live_timeout_kills_runaway_test_and_leaves_no_containers(tmp_path: Path) -> None:
    snap = _make_fixture_repo(tmp_path)
    (snap / "tests" / "test_hang.py").write_text(
        "import time\n\ndef test_hang() -> None:\n    time.sleep(30)\n",
        encoding="utf-8",
        newline="\n",
    )

    run_id = uuid.uuid4()
    adapter = DockerSandboxAdapter(settings=SandboxSettings())
    started = time.monotonic()
    res = await adapter.run_tests(
        run_id=run_id,
        commit_sha=COMMIT_SHA,
        stage="repro_base",
        test_paths=["tests/test_hang.py"],
        pytest_args=["-q"],
        timeout_seconds=2,
        snapshot_root=snap,
        workspace_state=RunWorkspaceState(),
    )
    elapsed = time.monotonic() - started

    assert res.timed_out is True
    assert elapsed < 15.0
    assert _list_run_containers(run_id) == []
