from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from pathlib import Path

import httpx
import psutil
import pytest
from cryptography.exceptions import InvalidSignature

from systemai.api.local_server import create_app
from systemai.api.run import _remove_stale_socket
from systemai.config import Settings
from systemai.contracts.models import ActionIntent, ActionTarget, ResourceScope, RiskLevel, SourceProvenance
from systemai.core.capabilities import default_capabilities
from systemai.security.isolated_signer import SigningAuthorityUnavailable
from systemai.security.kernel import SecurityContext
from systemai.security.signing import CapabilityVerifier

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
TRANSPORT = "pipe" if WINDOWS else "unix"


@pytest.fixture
def signer_binary() -> Path:
    binary = os.environ.get("SYSTEMAI_TEST_SIGNER")
    if not binary:
        pytest.skip("run make ipc-test with the compiled Rust signer")
    return Path(binary).resolve(strict=True)


def test_production_startup_refuses_a_missing_authority(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, api_transport=TRANSPORT, data_dir=tmp_path)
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
    settings = Settings(_env_file=None, api_transport=TRANSPORT, signer_binary=signer_binary, data_dir=tmp_path)
    app = create_app(settings=settings)
    runtime = app.state.runtime
    signer = runtime.security_kernel.signer
    file_path = tmp_path / "fixture"
    file_path.write_text("test")
    action = ActionIntent(
        task_id="test", capability="file.read", target=ActionTarget(path=str(file_path)), expected_result="read café",
        resource_scope=[ResourceScope(kind="filesystem", value=str(file_path), permissions=["read"])],
        provenance=[SourceProvenance(trust_class="untrusted", sensitivity="sensitive")],
    )
    context = SecurityContext(actor_id="test", session_id="session", task_id=action.task_id,
                              executor_id="filesystem", allowed_roots=(tmp_path,), autonomy_mode="standard_auto")
    try:
        authorization = signer.authorize(action, context)
        assert authorization.decision.decision == "allow"
        token = authorization.capability_token
        verifier = CapabilityVerifier.from_pem(signer.public_key_pem(), executor_id="filesystem", device_id="local")
        claims = verifier.verify(token, action=action)
        assert claims.resource_scope == action.resource_scope
        assert claims.provenance_constraints == ["contains_untrusted_provenance", "sensitivity:sensitive"]
        with pytest.raises(SigningAuthorityUnavailable, match="rejected"):
            signer._exchange({"op": "issue"})
        assert signer.available
        with pytest.raises(ValueError, match="replay"):
            verifier.verify(token, action=action)
        signer._process.kill()
        signer._process.wait(timeout=5)
        authorization = runtime.security_kernel.authorize(action, context)
        assert authorization.decision.decision == "deny"
        assert authorization.capability_token is None
        assert "authority" in authorization.decision.reason.lower()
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


def test_rust_capability_catalog_matches_runtime() -> None:
    embedded = json.loads((ROOT / "native/security-kernel/src/capabilities.json").read_text())
    assert embedded == {definition.name: {
        "risk": definition.risk.value, "executor": definition.executor, "reversible": definition.reversible,
    } for definition in default_capabilities().list()}


def test_rust_policy_independently_binds_scope_risk_and_approval(tmp_path, signer_binary):
    runtime = create_app(settings=Settings(_env_file=None, api_transport=TRANSPORT, signer_binary=signer_binary,
                                           data_dir=tmp_path / "runtime")).state.runtime
    kernel = runtime.security_kernel
    root = tmp_path / "project"
    root.mkdir()
    context = SecurityContext(actor_id="test", task_id="task", session_id="session", executor_id="filesystem",
                              autonomy_mode="standard_auto", allowed_roots=(root,))
    read = ActionIntent(task_id=context.task_id, capability="file.read", expected_result="inspect",
                        target=ActionTarget(path=str(root / "fixture")), risk=RiskLevel.OBSERVE)
    authorize = kernel.signer.authorize
    try:
        assert authorize(read, replace(context, autonomy_mode="observe")).decision.decision == "allow"
        for updates, bound_context, rule in (
            ({"task_id": "other"}, context, "task-binding"),
            ({}, replace(context, executor_id="process"), "executor-binding"),
            ({"capability": "credential.extract"}, context, "hard-deny"),
            ({"capability": "unknown.name"}, context, "unregistered-capability"),
            ({"target": ActionTarget(path=str(tmp_path / "outside"))}, context, "scope-denied"),
            ({"capability": "file.move", "parameters": {"destination": str(tmp_path / "outside")}}, context, "scope-denied"),
            ({"capability": "git.inspect", "target": None, "parameters": {"project_root": str(tmp_path)}},
             replace(context, executor_id="diagnostic"), "scope-denied"),
            ({"capability": "browser.navigate", "target": ActionTarget(url="https://allowed.test"),
              "parameters": {"url": "https://other.test"}}, replace(context, executor_id="browser",
              allowed_browser_origins=("https://allowed.test",)), "scope-denied"),
            ({"capability": "window.observe", "target": ActionTarget(bundle_id="org.example.other")},
             replace(context, executor_id="computer", allowed_applications=("org.example.allowed",)), "scope-denied"),
            ({"capability": "application.launch", "target": ActionTarget(bundle_id="org.example.allowed"),
              "parameters": {"bundle_id": "org.example.other"}},
             replace(context, executor_id="computer", allowed_applications=("org.example.allowed",)), "scope-denied"),
            ({"capability": "file.write"}, replace(context, autonomy_mode="observe"), "observe-only"),
        ):
            decision = authorize(read.model_copy(update=updates), bound_context)
            assert decision.decision.decision == "deny" and decision.decision.policy_ids == [rule]
            assert decision.capability_token is None
        if not WINDOWS:
            (root / "link").symlink_to(tmp_path, target_is_directory=True)
            action = read.model_copy(update={"target": ActionTarget(path=str(root / "link" / "outside"))})
            assert authorize(action, context).decision.decision == "deny"

        start = read.model_copy(update={
            "action_id": "start", "capability": "process.start", "target": ActionTarget(path=str(root)),
            "provenance": [SourceProvenance(trust_class="untrusted")],
        })
        process_context = replace(context, executor_id="process")
        assert authorize(start, replace(process_context, approval_id="made-up")).decision.decision == "require_approval"
        assert authorize(start.model_copy(update={"provenance": []}), process_context).decision.decision == "allow"
        delete = read.model_copy(update={"action_id": "delete", "capability": "file.delete",
                                         "parameters": {"mode": "permanent"}, "risk_hint": RiskLevel.OBSERVE})
        request = kernel.authorize(delete, context)
        assert request.decision.decision == "require_approval"
        assert request.decision.risk == RiskLevel.HIGH and not request.decision.canonical_reversible
        approved_context = replace(context, approval_id=request.approval_id)
        assert authorize(delete, approved_context).decision.decision == "require_approval"
        kernel.approvals.decide(request.approval_id, approved=True, approved_by="test")
        signed = authorize(delete, approved_context)
        assert signed.decision.decision == "allow" and signed.approval_id == request.approval_id
        changed = delete.model_copy(update={"parameters": {"mode": "trash"}})
        assert authorize(changed, approved_context).decision.decision == "require_approval"
        changed = delete.model_copy(update={"task_id": "other"})
        assert authorize(changed, replace(approved_context, task_id="other")).decision.decision == "require_approval"
    finally:
        runtime.close()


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


class DirectPipeClient:
    def __init__(self, env):
        self.env = env

    def request(self, method, path, headers=None):
        result = subprocess.run(["node", "--input-type=module", "-e", """
            import {apiRequest} from './jarvis-main/bridge/config.mjs';
            const [method, path, headers] = process.argv.slice(1);
            const response = await apiRequest(path, {method, headers: JSON.parse(headers),
                signal: AbortSignal.timeout(1500)});
            console.log(JSON.stringify([response.status, await response.text()]));
        """, method, path, json.dumps(headers or {})], cwd=ROOT, env=self.env, timeout=5,
            capture_output=True, text=True, encoding="utf-8")
        if result.returncode:
            if any(code in result.stderr for code in ("ENOENT", "ECONNREFUSED", "ECONNRESET", "EBUSY")):
                raise httpx.ConnectError(result.stderr)
            raise AssertionError(result.stderr)
        status, body = json.loads(result.stdout)
        return httpx.Response(status, text=body)

    def get(self, path, headers=None):
        return self.request("GET", path, headers)

    def options(self, path):
        return self.request("OPTIONS", path)


def assert_windows_acl(data_dir, pipe):
    import win32con
    import win32file
    import win32security

    from systemai.security.windows_access import owner_dacl

    sid, _ = owner_dacl()
    info = win32security.DACL_SECURITY_INFORMATION
    kind = win32security.SE_FILE_OBJECT
    descriptors = [(path.name, win32security.GetNamedSecurityInfo(str(path), kind, info))
                   for path in (data_dir, data_dir / "keys/local-api-token", data_dir / "api-pipe")]
    handle = win32file.CreateFile(pipe, win32con.READ_CONTROL, 0, None, win32con.OPEN_EXISTING, 0, None)
    try:
        descriptors.append(("named pipe", win32security.GetSecurityInfo(handle, win32security.SE_KERNEL_OBJECT, info)))
    finally:
        handle.Close()
    for name, descriptor in descriptors:
        dacl = descriptor.GetSecurityDescriptorDacl()
        assert dacl is not None, name
        entries = [dacl.GetAce(index) for index in range(dacl.GetAceCount())]
        principals = [win32security.ConvertSidToStringSid(entry[2]) for entry in entries]
        assert principals and set(principals) == {win32security.ConvertSidToStringSid(sid)}, (name, principals)


def test_local_ipc_bridge_and_signed_project_approval(signer_binary: Path) -> None:
    # macOS limits filesystem socket addresses to 104 bytes, including the terminator.
    with tempfile.TemporaryDirectory(prefix="sai-ipc-", dir=None if WINDOWS else "/tmp") as temp:
        root = Path(temp).resolve() if WINDOWS else Path(temp)
        project, data_dir = root / "project", root / "runtime"
        (project / ".systemai").mkdir(parents=True)
        data_dir.mkdir()
        path = data_dir / ("api-pipe" if WINDOWS else "api.sock")
        old_pipe = r"\\.\pipe\systemai-" + "a" * 32
        if WINDOWS:
            path.write_text(old_pipe)
        else:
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
        env = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR", "LANG", "SYSTEMROOT", "USERPROFILE",
                                                  "TEMP", "TMP", "LOCALAPPDATA") if name in os.environ}
        env.update(PYTHONPATH=str(ROOT / "src"), SYSTEMAI_DATA_DIR=str(data_dir), SYSTEMAI_API_TRANSPORT=TRANSPORT,
                   SYSTEMAI_API_PORT=str(api_port), SYSTEMAI_API_TOKEN="", SYSTEMAI_SIGNER_BINARY=str(signer_binary),
                   SYSTEMAI_ALLOWED_ROOTS=str(root), SYSTEMAI_BRIDGE_PORT=str(bridge_port), SYSTEMAI_CHROME_CDP_URL="",
                   SYSTEMAI_MCP_CONFIG=str(root / "unused.json"))
        argv = [sys.executable, "-m", "systemai.api.run"]
        try:
            with service(argv, cwd=root, env=env, log=root / "api.log") as api:
                direct_client = nullcontext(DirectPipeClient(env)) if WINDOWS else httpx.Client(
                    transport=httpx.HTTPTransport(uds=str(path)), base_url="http://127.0.0.1", timeout=5, trust_env=False)
                with direct_client as direct:
                    wait_for(direct, "/ready", api, status=401)
                    key = (data_dir / "keys/local-api-token").read_text().strip()
                    headers = {"Authorization": "Bearer " + key}
                    if WINDOWS:
                        new_pipe = path.read_text().strip()
                        assert new_pipe != old_pipe
                        assert_windows_acl(data_dir, new_pipe)
                    else:
                        assert stat.S_IMODE(data_dir.stat().st_mode) == 0o700
                        assert stat.S_IMODE(path.stat().st_mode) == 0o600
                    assert direct.get("/ready", headers=headers).status_code == 200
                    assert direct.get("/health").status_code == 401
                    assert direct.get("/ready", headers={"Authorization": "Bearer wrong"}).status_code == 401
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
            if WINDOWS:
                with service(argv, cwd=root, env=env, log=root / "api-restart.log") as restarted:
                    direct = DirectPipeClient(env)
                    wait_for(direct, "/ready", restarted, status=401)
                    assert path.read_text().strip() != new_pipe
                    assert direct.get("/ready", headers=headers).status_code == 200
                    assert direct.get(f"/tasks/{task['task_id']}", headers=headers).json()["state"] == "completed"
            else:
                assert not path.exists()
            assert not (data_dir / "keys" / "capability-ed25519.pem").exists()
        finally:
            if pid_file.exists():
                try:
                    process = psutil.Process(int(pid_file.read_text()))
                    if any(Path(argument).resolve() == (project / "fixture.py").resolve()
                           for argument in process.cmdline()[1:]):
                        process.terminate()
                        process.wait(timeout=5)
                except psutil.NoSuchProcess:
                    pass
