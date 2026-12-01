from __future__ import annotations

import asyncio
import logging
import os
from asyncio.windows_utils import PipeHandle
from contextlib import suppress
from uuid import uuid4

import uvicorn
import win32con
import win32pipe

from systemai.api.local_server import create_app
from systemai.config import Settings
from systemai.security.windows_access import pipe_security

logger = logging.getLogger("uvicorn.error")


class PipeListener:
    def __init__(self, name, protocol_factory, on_failure):
        self.name = name
        self.protocol_factory = protocol_factory
        self.on_failure = on_failure
        self.loop = asyncio.get_running_loop()
        self.security = pipe_security()
        self.pending = self._instance(first=True)
        self.task = self.loop.create_task(self._accept())

    def _instance(self, *, first=False):
        flags = win32pipe.PIPE_ACCESS_DUPLEX | win32con.FILE_FLAG_OVERLAPPED
        if first:
            flags |= 0x00080000  # FILE_FLAG_FIRST_PIPE_INSTANCE
        # Byte mode with PIPE_REJECT_REMOTE_CLIENTS.
        handle = win32pipe.CreateNamedPipe(self.name, flags, 0x8, 255, 65536, 65536, 0, self.security)
        return PipeHandle(handle.Detach())

    async def _accept(self):
        try:
            while True:
                pipe = self.pending
                self.pending = self._instance()
                try:
                    await self.loop._proactor.accept_pipe(pipe)
                    self.loop._make_duplex_pipe_transport(pipe, self.protocol_factory())
                except OSError as exc:
                    pipe.close()
                    if getattr(exc, "winerror", None) not in {109, 232, 233} and not isinstance(
                        exc, (BrokenPipeError, ConnectionResetError)
                    ):
                        raise
                except BaseException:
                    pipe.close()
                    raise
        except Exception:
            logger.exception("Windows API pipe listener failed")
            self.on_failure()
        finally:
            self.pending.close()

    def close(self):
        self.task.cancel()
        self.pending.close()

    async def wait_closed(self):
        with suppress(asyncio.CancelledError):
            await self.task


class NamedPipeServer(uvicorn.Server):
    def __init__(self, app, name, publish):
        super().__init__(uvicorn.Config(app, http="h11", proxy_headers=False))
        self.name = name
        self.publish = publish

    async def startup(self, sockets=None):
        await self.lifespan.startup()
        if self.lifespan.should_exit:
            self.should_exit = True
            return

        def protocol_factory():
            return self.config.http_protocol_class(
                config=self.config, server_state=self.server_state, app_state=self.lifespan.state,
            )

        def on_failure():
            self.should_exit = True

        listener = PipeListener(self.name, protocol_factory, on_failure)
        try:
            self.publish()
        except BaseException:
            listener.close()
            await listener.wait_closed()
            raise
        self.servers = [listener]
        self.started = True
        logger.info("SystemAI API is listening on an authenticated Windows named pipe")


def run_windows_pipe(settings: Settings) -> None:
    directory = settings.data_dir.expanduser().resolve()
    discovery = directory / "api-pipe"
    nonce = uuid4().hex
    name = rf"\\.\pipe\systemai-{nonce}"
    temporary = directory / f".api-pipe-{nonce}"
    published = False

    def publish():
        nonlocal published
        try:
            with temporary.open("x", encoding="ascii") as output:
                output.write(name + "\n")
            os.replace(temporary, discovery)
            published = True
        finally:
            temporary.unlink(missing_ok=True)

    def remove_discovery():
        if published:
            discovery.unlink(missing_ok=True)

    app = create_app(settings=settings, cleanup_endpoint=remove_discovery)
    try:
        with asyncio.Runner(loop_factory=asyncio.ProactorEventLoop) as runner:
            runner.run(NamedPipeServer(app, name, publish).serve())
    finally:
        try:
            if not app.state.runtime._closed:
                remove_discovery()
        finally:
            app.state.runtime.close()
