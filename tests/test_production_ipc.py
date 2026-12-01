from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil
import pytest
from cryptography.exceptions import InvalidSignature

from systemai.api.local_server import create_app
from systemai.api.run import _remove_stale_socket
from systemai.config import Settings
from systemai.contracts.models import ActionIntent, ActionTarget, ResourceScope
from systemai.security.isolated_signer import SigningAuthorityUnavailable
from systemai.security.kernel import SecurityContext
from systemai.security.signing import CapabilityVerifier

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def signer_binary() -> Path:
    binary = os.environ.get("SYSTEMAI_TEST_SIGNER")
    if not binary:
        pytest.skip("run make ipc-test with the compiled Rust signer")
    return Path(binary).resolve(strict=True)


def test_unix_startup_refuses_a_missing_signer(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, api_transport="unix", data_dir=tmp_path)
    with pytest.raises(ValueError, match="SYSTEMAI_SIGNER_BINARY"):
        create_app(settings=settings)
    assert not (tmp_path / "keys" / "capability-ed25519.pem").exists()


def test_unix_startup_does_not_replace_regular_files(tmp_path: Path) -> None:
    path = tmp_path / "api.sock"
    path.write_text("keep")
    with pytest.raises(RuntimeError, match="Refusing to replace"):
        _remove_stale_socket(path)
    assert path.read_text() == "keep"


def test_rust_signer_binding_loss_and_rotation(tmp_path: Path, signer_binary: Path) -> None:
    settings = Settings(_env_file=None, api_transport="unix", signer_binary=signer_binary, data_dir=tmp_path)
    app = create_app(settings=settings)
    runtime = app.state.runtime
    signer = runtime.security_kernel.signer
    file_path = tmp_path / "fixture"
    file_path.write_text("test")
    action = ActionIntent(
        task_id="test", capability="file.read", target=ActionTarget(path=str(file_path)), expected_result="read fixture",
        resource_scope=[ResourceScope(kind="filesystem", value=str(file_path), permissions=["read"])],
    )
    try:
        token, claims = signer.issue(action=action, session_id="session", executor_id="filesystem",
                                      provenance_constraints=["fixture"])
        verifier = CapabilityVerifier.from_pem(signer.public_key_pem(), executor_id="filesystem", device_id="local")
        assert verifier.verify(token, action=action) == claims
        assert claims.resource_scope == action.resource_scope
        assert claims.provenance_constraints == ["fixture"]
        with pytest.raises(SigningAuthorityUnavailable, match="rejected"):
            signer.issue(action=action, session_id="session", executor_id="filesystem", ttl_seconds=61)
        assert signer.available
        with pytest.raises(ValueError, match="replay"):
            verifier.verify(token, action=action)
        signer._process.kill()
        signer._process.wait(timeout=5)
        authorization = runtime.security_kernel.authorize(action, SecurityContext(
            actor_id="test", session_id="session", task_id=action.task_id, executor_id="filesystem",
            allowed_roots=(tmp_path,), autonomy_mode="standard_auto",
        ))
        assert authorization.decision.decision == "deny"
        assert authorization.capability_token is None
        assert "signer" in authorization.decision.reason.lower()
    finally:
        runtime.close()
    restored = create_app(settings=settings).state.runtime
    try:
        new_signer = restored.security_kernel.signer
        assert new_signer.key_id != claims.key_id
        with pytest.raises(InvalidSignature):
            CapabilityVerifier.from_pem(new_signer.public_key_pem()).verify(token, action=action)
        assert not (tmp_path / "keys" / "capability-ed25519.pem").exists()
    finally:
        restored.close()


def free_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


@contextmanager
def service(argv, *, cwd, env, log):
    with log.open("w") as stream:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=stream, stderr=stream)
        try:
            yield process
        except Exception:
            print(log.read_text()[-6000:])
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def wait_for(client, path, process, status=200):
    for _ in range(100):
        assert process.poll() is None, f"service exited with {process.returncode}"
        try:
            response = client.get(path)
            if response.status_code == status:
                return response
        except httpx.TransportError:
            pass
        time.sleep(0.05)
    raise AssertionError(f"{path} did not return {status}")


def test_unix_api_bridge_and_signed_project_approval(signer_binary: Path) -> None:
    # macOS limits filesystem socket addresses to 104 bytes, including the terminator.
    with tempfile.TemporaryDirectory(prefix="sai-ipc-", dir="/tmp") as temp:
        root = Path(temp)
        project, data_dir = root / "project", root / "runtime"
        (project / ".systemai").mkdir(parents=True)
        data_dir.mkdir()
        path = data_dir / "api.sock"
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(path))
        with socket.socket() as api_port_reservation:
            api_port_reservation.bind(("127.0.0.1", 0))
            api_port = api_port_reservation.getsockname()[1]
            bridge_port = free_port()
        port = free_port()
        while port in {api_port, bridge_port}:
            port = free_port()
        pid_file = project / "fixture.pid"
        (project / "fixture.py").write_text(
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "import os\nfrom pathlib import Path\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def do_GET(self):\n        self.send_response(200); self.end_headers(); self.wfile.write(b'ipc fixture healthy')\n"
            f"server = HTTPServer(('127.0.0.1', {port}), H)\n"
            f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "server.serve_forever()\n"
        )
        (project / ".systemai/project.json").write_text(json.dumps({
            "name": "ipc", "start": [sys.executable, str(project / "fixture.py")], "expected_port": port,
            "health_url": f"http://127.0.0.1:{port}/health",
        }))
        key = "systemai-ipc-fixture-" + "a" * 32
        env = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR", "LANG") if name in os.environ}
        env.update(PYTHONPATH=str(ROOT / "src"), SYSTEMAI_DATA_DIR=str(data_dir), SYSTEMAI_API_TRANSPORT="unix",
                   SYSTEMAI_API_PORT=str(api_port), SYSTEMAI_API_TOKEN=key, SYSTEMAI_SIGNER_BINARY=str(signer_binary),
                   SYSTEMAI_ALLOWED_ROOTS=str(root), SYSTEMAI_BRIDGE_PORT=str(bridge_port), SYSTEMAI_CHROME_CDP_URL="",
                   SYSTEMAI_MCP_CONFIG=str(root / "unused.json"))
        headers = {"Authorization": "Bearer " + key}
        argv = [sys.executable, "-m", "systemai.api.run"]
        try:
            with service(argv, cwd=root, env=env, log=root / "api.log") as api:
                with httpx.Client(transport=httpx.HTTPTransport(uds=str(path)), base_url="http://127.0.0.1",
                                  timeout=5, trust_env=False) as direct:
                    wait_for(direct, "/ready", api, status=401)
                    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
                    assert stat.S_IMODE(path.stat().st_mode) == 0o600
                    assert direct.get("/ready", headers=headers).status_code == 200
                    assert direct.get("/health").status_code == 401
                    assert direct.options("/tasks/developer-diagnosis").status_code == 401
                    with socket.socket() as no_tcp:
                        assert no_tcp.connect_ex(("127.0.0.1", api_port)) != 0
                    duplicate = subprocess.run(argv, env=env, cwd=root, capture_output=True, text=True, timeout=10)
                    assert duplicate.returncode != 0 and "Another SystemAI runtime" in duplicate.stderr
                    assert direct.get("/ready", headers=headers).is_success
                    with service(["node", str(ROOT / "jarvis-main/bridge/server.mjs")], cwd=root, env=env,
                                 log=root / "bridge.log") as bridge:
                        with httpx.Client(base_url=f"http://127.0.0.1:{bridge_port}", trust_env=False, timeout=30) as ui:
                            wait_for(ui, "/api/auth/check", bridge, status=401)
                            assert ui.get("/api/auth/check", headers=headers).json()["authenticated"]
                            assert ui.get("/api/auth/check", headers={"Authorization": key}).status_code == 401
                            assert ui.get("/api/openapi.json", headers=headers).status_code == 404
                            assert ui.get("/api/tasks", headers={**headers, "Origin": "https://example.test"}).status_code == 403
                            auth = {**headers, "Origin": "http://127.0.0.1:5802"}
                            media = ui.post("/authenticate", headers=auth).json()["media_token"]
                            assert ui.get(f"/api/tasks?media_token={media}").status_code == 401
                            assert ui.options("/api/tasks/developer-diagnosis", headers={
                                "Origin": auth["Origin"], "Access-Control-Request-Method": "POST",
                            }).status_code == 204
                            response = ui.post("/api/tasks/developer-diagnosis", headers=auth, json={"project_root": str(project)})
                            assert response.status_code == 200, response.text
                            task = response.json()
                            assert task["state"] == "waiting_for_approval" and not pid_file.exists()
                            action, approval = next(iter(task["pending_approvals"].items()))
                            summary = ui.get(f"/api/approvals/{approval}", headers=headers).json()["canonical_summary"]
                            assert "process.start" in summary
                            result = ui.post(f"/api/tasks/{task['task_id']}/approval", headers=auth,
                                             json={"action_id": action, "approved": True})
                            assert result.json()["state"] == "completed", result.text
                            assert httpx.get(f"http://127.0.0.1:{port}/health", timeout=5, trust_env=False).status_code == 200
                            assert direct.get("/health", headers=headers).json()["event_chain_valid"] is True
            assert not path.exists()
            assert not (data_dir / "keys" / "capability-ed25519.pem").exists()
        finally:
            if pid_file.exists():
                try:
                    process = psutil.Process(int(pid_file.read_text()))
                    if str(project / "fixture.py") in process.cmdline():
                        process.terminate()
                except psutil.NoSuchProcess:
                    pass
