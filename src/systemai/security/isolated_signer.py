from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from threading import Lock
from typing import TYPE_CHECKING, Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from systemai.contracts.models import ActionIntent, AuthorizationResult
from systemai.security.signing import CapabilityVerifier, _canonical_json

if TYPE_CHECKING:
    from systemai.security.kernel import SecurityContext


class SigningAuthorityUnavailable(RuntimeError):
    pass


class IsolatedCapabilitySigner:
    """The Rust authority owns policy evaluation, approvals verification, and signing."""

    FRAME_LIMIT = 262_144

    def __init__(self, binary: Path, approvals: Path) -> None:
        if not binary.is_absolute():
            raise ValueError("SYSTEMAI_SIGNER_BINARY must be an absolute path")
        binary = binary.resolve(strict=True)
        info = binary.stat()
        if not stat.S_ISREG(info.st_mode) or not os.access(binary, os.X_OK):
            raise ValueError("the authority must be an executable file")
        if os.name == "posix" and (info.st_uid not in {0, os.geteuid()} or info.st_mode & 0o022):
            raise ValueError("the authority must be a trusted executable file")
        self._lock = Lock()
        self._process = subprocess.Popen(
            [str(binary), "--authority", str(approvals), str(Path.home())], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True,
            env={key: os.environ[key] for key in ("SYSTEMROOT",) if key in os.environ},
        )
        self._io = ThreadPoolExecutor(max_workers=1, thread_name_prefix="systemai-authority")
        self._closed = False
        try:
            hello = self._exchange({"op": "hello"})
            key_id = hello["key_id"]
            if hello.get("protocol") != 2 or not isinstance(key_id, str) or not key_id.startswith("rust-"):
                raise ValueError("unsupported Rust authority protocol")
            self.key_id = key_id
            self._public = Ed25519PublicKey.from_public_bytes(base64.b64decode(hello["public_key"], validate=True))
        except BaseException:
            self.close()
            raise

    @property
    def available(self) -> bool:
        return not self._closed and self._process.poll() is None

    def public_key_pem(self) -> bytes:
        return self._public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def authorize(self, action: ActionIntent, context: SecurityContext) -> AuthorizationResult:
        fields = asdict(context)
        del fields["actor_id"]
        payload = _canonical_json(action.model_dump(mode="json", exclude={"created_at"}))
        response = self._exchange({"op": "authorize", "context": fields}, action=payload)
        try:
            result = AuthorizationResult.model_validate(response)
            if result.decision.decision == "allow":
                claims = CapabilityVerifier(self._public, executor_id=context.executor_id, device_id=context.device_id).verify(
                    result.capability_token or "", action=action, consume=False,
                )
                if (claims.key_id != self.key_id or claims.session_id != context.session_id
                        or claims.approval_id != result.approval_id or claims.task_id != action.task_id
                        or claims.node_id != action.node_id or claims.resource_scope != result.decision.allowed_scope
                        or claims.version != 1 or claims.max_uses != 1
                        or not 0 < (claims.expires_at - claims.issued_at).total_seconds() <= 60):
                    raise ValueError("invalid authority claims")
            elif result.capability_token is not None:
                raise ValueError("non-allow result included a capability")
            return result
        except (InvalidSignature, ValueError) as exc:
            self.close()
            raise SigningAuthorityUnavailable("Capability authority returned an invalid response") from exc

    def _exchange(self, request: dict[str, Any], *, action: bytes | None = None) -> dict[str, Any]:
        frame = _canonical_json(request)
        if action is not None:
            frame = frame[:-1] + b',"action":' + action + b"}"
        if len(frame) + 1 > self.FRAME_LIMIT:
            raise SigningAuthorityUnavailable("Capability authority request is too large")
        with self._lock:
            if not self.available:
                raise SigningAuthorityUnavailable("Capability authority is unavailable")
            try:
                answer = self._io.submit(self._request, frame + b"\n").result(timeout=2)
                if len(answer) > self.FRAME_LIMIT or not answer.endswith(b"\n"):
                    raise ValueError("invalid authority frame")
                response = json.loads(answer)
                if not isinstance(response, dict):
                    raise ValueError("invalid authority response")
            except (OSError, ValueError, TimeoutError) as exc:
                self._close(force=True)
                raise SigningAuthorityUnavailable("Capability authority is unavailable") from exc
            if "error" in response:
                raise SigningAuthorityUnavailable("Capability authority rejected the request")
            return response

    def _request(self, frame: bytes) -> bytes:
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.write(frame)
        self._process.stdin.flush()
        return self._process.stdout.readline(self.FRAME_LIMIT + 1)

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self, *, force: bool = False) -> None:
        if self._closed:
            return
        self._closed = True
        assert self._process.stdin is not None and self._process.stdout is not None
        if force:
            self._process.kill()
        else:
            try:
                self._process.stdin.close()
                self._process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                self._process.kill()
        self._process.wait()
        self._io.shutdown()
        self._process.stdin.close()
        self._process.stdout.close()
