from __future__ import annotations

import base64
import json
import os
import socket
import stat
import subprocess
from pathlib import Path
from threading import Lock
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from systemai.contracts.models import ActionIntent, CapabilityTokenClaims
from systemai.security.signing import CapabilityVerifier, action_hash, hash_payload


class SigningAuthorityUnavailable(RuntimeError):
    pass


class IsolatedCapabilitySigner:
    """The Rust child owns the key. Only this parent receives its IPC endpoint."""

    FRAME_LIMIT = 262_144

    def __init__(self, binary: Path) -> None:
        if not binary.is_absolute():
            raise ValueError("SYSTEMAI_SIGNER_BINARY must be an absolute path")
        binary = binary.resolve(strict=True)
        info = binary.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in {0, os.geteuid()}
                or info.st_mode & 0o022 or not os.access(binary, os.X_OK)):
            raise ValueError("the signer must be a trusted, executable file")

        self._lock = Lock()
        self._socket, peer = socket.socketpair()
        try:
            with peer:
                self._process = subprocess.Popen(
                    [str(binary), "--signer"], stdin=peer, stdout=peer, stderr=subprocess.DEVNULL,
                    close_fds=True, env={},
                )
        except BaseException:
            self._socket.close()
            raise
        self._socket.settimeout(2)
        self._input = self._socket.makefile("rb")
        try:
            hello = self._exchange({"op": "hello"})
            key_id = hello["key_id"]
            if hello.get("protocol") != 1 or not isinstance(key_id, str) or not key_id.startswith("rust-"):
                raise ValueError("unsupported signing protocol")
            self.key_id = key_id
            self._public = Ed25519PublicKey.from_public_bytes(base64.b64decode(hello["public_key"], validate=True))
        except BaseException:
            self.close()
            raise

    @property
    def available(self) -> bool:
        return self._socket.fileno() >= 0 and self._process.poll() is None

    def public_key_pem(self) -> bytes:
        return self._public.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)

    def issue(
        self, *, action: ActionIntent, session_id: str, executor_id: str, device_id: str = "local",
        audience: str = "systemai-executor", approval_id: str | None = None, ttl_seconds: int = 60,
        provenance_constraints: list[str] | None = None,
    ) -> tuple[str, CapabilityTokenClaims]:
        if audience != "systemai-executor":
            raise ValueError("isolated signer supports only executor capabilities")
        binding = {
            "executor_id": executor_id, "device_id": device_id, "session_id": session_id, "task_id": action.task_id,
            "node_id": action.node_id, "action_id": action.action_id, "action_hash": action_hash(action),
            "capability_name": action.capability,
            "resource_scope": [scope.model_dump(mode="json") for scope in action.resource_scope],
            "parameter_hash": hash_payload(action.parameters), "approval_id": approval_id,
            "provenance_constraints": provenance_constraints or [],
        }
        try:
            token = self._exchange({"op": "issue", "binding": binding, "ttl_seconds": ttl_seconds})["token"]
            claims = CapabilityVerifier(self._public, executor_id=executor_id, device_id=device_id).verify(
                token, action=action, consume=False,
            )
            if (claims.key_id != self.key_id or claims.session_id != session_id or claims.approval_id != approval_id
                    or claims.task_id != action.task_id or claims.node_id != action.node_id
                    or claims.resource_scope != action.resource_scope
                    or claims.provenance_constraints != binding["provenance_constraints"]
                    or claims.version != 1 or claims.max_uses != 1
                    or not 0 < (claims.expires_at - claims.issued_at).total_seconds() <= ttl_seconds):
                raise ValueError("invalid signer claims")
        except (InvalidSignature, KeyError, AttributeError, TypeError, ValueError) as exc:
            self.close()
            raise SigningAuthorityUnavailable("Capability signer returned an invalid response") from exc
        return token, claims

    def _exchange(self, request: dict[str, Any]) -> dict[str, Any]:
        frame = json.dumps(request, separators=(",", ":")).encode() + b"\n"
        if len(frame) > self.FRAME_LIMIT:
            raise SigningAuthorityUnavailable("Capability signing request is too large")
        with self._lock:
            try:
                self._socket.sendall(frame)
                answer = self._input.readline(self.FRAME_LIMIT + 1)
                if len(answer) > self.FRAME_LIMIT or not answer.endswith(b"\n"):
                    raise ValueError("invalid signing frame")
                response = json.loads(answer)
                if not isinstance(response, dict):
                    raise ValueError("invalid signing response")
            except (OSError, ValueError) as exc:
                self._close()
                raise SigningAuthorityUnavailable("Capability signer is unavailable") from exc
            if "error" in response:
                raise SigningAuthorityUnavailable("Capability signer rejected the request")
            return response

    def close(self) -> None:
        with self._lock:
            self._close()

    def _close(self) -> None:
        self._input.close()
        self._socket.close()
        try:
            self._process.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
