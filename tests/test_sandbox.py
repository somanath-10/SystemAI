import asyncio
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from systemai.contracts.models import ActionIntent, ActionTarget, ResourceScope
from systemai.core.capabilities import default_capabilities
from systemai.execution.sandbox import SandboxExecutor
from systemai.orchestration import EventStore
from systemai.security.approvals import ApprovalStore
from systemai.security.kernel import SecurityContext, SecurityKernel
from systemai.security.signing import CapabilitySigner, CapabilityVerifier


@pytest.fixture
def run_sandbox(tmp_path: Path):
    store = EventStore(tmp_path / "e.sqlite3")
    signer = CapabilitySigner.generate()
    kernel = SecurityKernel(registry=default_capabilities(), signer=signer, approvals=ApprovalStore(tmp_path / "e.sqlite3"))
    verifier = CapabilityVerifier.from_pem(signer.public_key_pem(), executor_id="sandbox", device_id="local")
    executor = SandboxExecutor(verifier=verifier, event_store=store)
    context = SecurityContext(actor_id="u", session_id="s", task_id="t1", executor_id="sandbox",
                              allowed_roots=(tmp_path,), autonomy_mode="standard_auto")

    async def run(script="print('ok')", **options):
        action = ActionIntent(
            task_id="t1",
            capability="sandbox.run",
            target=ActionTarget(path=str(tmp_path)),
            parameters={"argv": ["python3", "-c", script], "cwd": str(tmp_path), "profile": "read_only", **options},
            expected_result="Run a controlled test command",
            resource_scope=[ResourceScope(kind="filesystem", value=str(tmp_path), recursive=True)],
        )
        auth = kernel.authorize(action, context)
        if auth.decision.decision == "require_approval":
            kernel.approvals.decide(auth.approval_id, approved=True, approved_by="u")
            auth = kernel.authorize(action, replace(context, approval_id=auth.approval_id))
        assert auth.capability_token, auth.decision
        return await executor.execute(action, capability_token=auth.capability_token)

    return run


@pytest.mark.asyncio
async def test_sandbox_fails_closed_without_an_isolation_backend(monkeypatch, run_sandbox):
    monkeypatch.setattr("systemai.execution.sandbox.shutil.which", lambda _: None)
    execute = AsyncMock()
    monkeypatch.setattr("systemai.execution.sandbox.asyncio.create_subprocess_exec", execute)

    result = await run_sandbox()

    assert result.status.value == "failed"
    assert "cannot be enforced" in result.error
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_sandbox_passes_task_environment_only_to_the_container(tmp_path, monkeypatch, run_sandbox):
    docker = str(tmp_path / "docker")
    monkeypatch.setattr("systemai.execution.sandbox.shutil.which", lambda _: docker)

    class Process:
        returncode = 0
        stdout = asyncio.StreamReader()
        stderr = asyncio.StreamReader()

        async def wait(self):
            return self.returncode

    proc = Process()
    proc.stdout.feed_eof()
    proc.stderr.feed_eof()
    execute = AsyncMock(return_value=proc)
    monkeypatch.setattr("systemai.execution.sandbox.asyncio.create_subprocess_exec", execute)
    result = await run_sandbox(env={"FIXTURE_SETTING": "test=value", "FIXTURE_TOKEN": "filtered"})

    assert result.status.value == "completed"
    args, kwargs = execute.await_args
    assert args[0] == docker
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("-v") + 1].endswith(":ro")
    assert args[args.index("--env") + 1] == "FIXTURE_SETTING=test=value"
    assert args.count("--env") == 1
    assert "FIXTURE_SETTING" not in kwargs["env"]
    assert "FIXTURE_TOKEN" not in kwargs["env"]


requires_docker = pytest.mark.skipif(os.getenv("SYSTEMAI_TEST_DOCKER") != "1", reason="Docker integration is opt-in")


@requires_docker
@pytest.mark.asyncio
async def test_docker_isolates_workspace_and_network(tmp_path, run_sandbox):
    result = await run_sandbox("""
import errno
import os
import socket
from pathlib import Path

assert [name for _, name in socket.if_nameindex()] == ["lo"]
assert os.environ["FIXTURE_SETTING"] == "fixture"
assert "FIXTURE_TOKEN" not in os.environ
try:
    Path("sandbox-check").write_text("unexpected")
except OSError as exc:
    assert exc.errno == errno.EROFS, exc
else:
    raise AssertionError("workspace mount was writable")
print("sandbox verified")
""", env={"FIXTURE_SETTING": "fixture", "FIXTURE_TOKEN": "filtered"})
    assert result.status.value == "completed", (result.error, result.output)
    assert result.output["stdout"].strip() == "sandbox verified"
    assert not (tmp_path / "sandbox-check").exists()


@requires_docker
@pytest.mark.asyncio
async def test_docker_removes_a_timed_out_container(tmp_path, run_sandbox):
    result = await run_sandbox(
        "from pathlib import Path; import time; Path('started').touch(); time.sleep(60)",
        profile="workspace_write_no_network", timeout=6,
    )
    assert (tmp_path / "started").exists()
    assert result.status.value == "failed"
    assert result.error == "TimeoutError: sandbox command exceeded 6.0s"
    remaining = subprocess.check_output(["docker", "ps", "-aq", "--filter", "name=systemai-"], text=True, timeout=10)
    assert remaining.strip() == ""
