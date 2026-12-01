from __future__ import annotations

import os
import socket
import stat
from pathlib import Path

import uvicorn

from systemai.api.local_server import create_app
from systemai.config import Settings


def _remove_stale_socket(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise RuntimeError(f"Refusing to replace non-owned socket at {path}")
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            path.unlink()
            return
    raise RuntimeError(f"An API socket is already listening at {path}")


def _run_unix(settings: Settings) -> None:
    path = settings.data_dir.expanduser().resolve() / "api.sock"
    bound_inode = None

    def unlink_socket() -> None:
        try:
            if bound_inode is not None and path.lstat().st_ino == bound_inode:
                path.unlink()
        except FileNotFoundError:
            pass

    app = create_app(settings=settings, cleanup_endpoint=unlink_socket)
    try:
        _remove_stale_socket(path)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            bound_inode = path.lstat().st_ino
            path.chmod(0o600)
            listener.listen()
            uvicorn.Server(uvicorn.Config(app, proxy_headers=False)).run(sockets=[listener])
    finally:
        try:
            if not app.state.runtime._closed:
                unlink_socket()
        finally:
            app.state.runtime.close()


def main() -> None:
    settings = Settings()
    if settings.api_transport == "pipe":
        if os.name != "nt":
            raise ValueError("The pipe transport requires Windows")
        from systemai.api.windows_pipe import run_windows_pipe
        run_windows_pipe(settings)
        return
    if settings.api_transport == "unix":
        if os.name != "posix":
            raise ValueError("The unix transport requires macOS or Linux")
        _run_unix(settings)
        return
    if settings.api_host not in {"127.0.0.1", "::1", "localhost"}:
        raise ValueError("SystemAI API must bind to loopback")
    uvicorn.run("systemai.api.local_server:create_app", factory=True, host=settings.api_host, port=settings.api_port, reload=False)


if __name__ == "__main__":
    main()
