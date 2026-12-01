from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path


class RuntimeOwnership:
    """Only the lock holder may initialize or recover this runtime directory."""

    def __init__(self, directory: Path) -> None:
        path = directory / "runtime.lock"
        self.fd = None
        self.handle = None
        if os.name == "nt":
            import pywintypes
            import win32con
            import win32file

            try:
                self.handle = win32file.CreateFile(
                    str(path), win32con.GENERIC_WRITE, 0, None, win32con.OPEN_ALWAYS,
                    win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
                )
                if win32file.GetFileInformationByHandle(self.handle)[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
                    self.close()
                    raise RuntimeError("Invalid runtime lock file")
            except pywintypes.error as exc:
                raise RuntimeError("Another SystemAI runtime owns this data directory or the lock is unavailable") from exc
            return
        import fcntl
        self.fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self.fd)
            self.fd = None
            raise RuntimeError("Another SystemAI runtime owns this data directory; use its API or stop it first") from exc

    def close(self) -> None:
        if self.handle is not None:
            self.handle.Close()
            self.handle = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def protect_local_path(path: Path, *, directory: bool) -> None:
    if os.name != "nt":
        path.chmod(0o700 if directory else 0o600)
        return
    from systemai.security.windows_access import protect_path
    protect_path(path, directory=directory)


def local_api_token(directory: Path, configured: str = "") -> str:
    if configured:
        if len(configured) < 32 or any(not 33 <= ord(char) <= 126 for char in configured):
            raise ValueError("SYSTEMAI_API_TOKEN must contain at least 32 printable non-whitespace ASCII characters")
        return configured
    directory = directory / "keys"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    protect_local_path(directory, directory=True)
    path = directory / "local-api-token"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("Invalid local API access-key file")
        protect_local_path(path, directory=False)
        token = path.read_text().strip()
        if len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
            raise ValueError("Invalid local API access-key file")
        return token
    with os.fdopen(fd, "w") as output:
        token = secrets.token_hex(32)
        output.write(token + "\n")
        output.flush()
        os.fsync(output.fileno())
    return token
