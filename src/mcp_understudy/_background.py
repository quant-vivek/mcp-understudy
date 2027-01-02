"""Runs HTTP servers in the background of a process, for the pytest plugin."""

from __future__ import annotations

import asyncio
import atexit
import functools
import logging
import socket
import threading
from concurrent.futures import Future
from typing import TYPE_CHECKING, Any, Final

import uvicorn

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from starlette.applications import Starlette

_MAX_SECONDS: Final = 30
"""For starting or stopping a server, which normally takes a fraction of a second."""


class BackgroundServer:
    """An app on a free port of this machine, served until it is stopped."""

    def __init__(self, create_app: Callable[[], Starlette]) -> None:
        # It accepts connections from here on, so nobody else can take the port.
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.address = f"http://127.0.0.1:{self._socket.getsockname()[1]}"
        try:
            _run(self._start(create_app))
        except BaseException:
            self._socket.close()
            raise

    async def _start(self, create_app: Callable[[], Starlette]) -> None:
        config = uvicorn.Config(
            create_app(),
            # Logging is for the tests to set up, and importing websockets causes a warning.
            log_config=None,
            log_level=None,
            access_log=False,
            ws="none",
        )
        self._server = uvicorn.Server(config)
        self._serving = asyncio.create_task(self._server.serve(sockets=[self._socket]))
        while not self._server.started:
            if self._serving.done():
                raise RuntimeError("the mock did not start") from self._serving.exception()
            await asyncio.sleep(0.001)

    def stop(self) -> None:
        _run(self._stop())

    async def _stop(self) -> None:
        self._server.should_exit = True
        while not self._serving.done():
            # Or uvicorn waits for clients that stay connected, and for answers that are delayed.
            for connection in list(self._server.server_state.connections):
                connection.transport.abort()
            await asyncio.sleep(0.01)
        await self._serving


def _run(task: Coroutine[Any, Any, None]) -> None:
    """Run something in the background, and wait until it is done."""
    asyncio.run_coroutine_threadsafe(task, _loop()).result(_MAX_SECONDS)


@functools.cache
def _loop() -> asyncio.AbstractEventLoop:
    """The event loop of all servers, in a thread of its own.

    There is one for the whole process, since sse-starlette before version 3 works in only one.
    """
    started: Future[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = Future()

    async def run() -> None:
        stopping = asyncio.Event()
        started.set_result((asyncio.get_running_loop(), stopping))
        await stopping.wait()

    thread = threading.Thread(target=lambda: asyncio.run(run()), name="mcp-understudy", daemon=True)
    thread.start()
    loop, stopping = started.result(_MAX_SECONDS)
    # Version 1 of the SDK logs a traceback here whenever a client simply disconnects.
    logging.getLogger("mcp.server.streamable_http").addFilter(
        lambda record: record.thread != thread.ident
    )

    def stop() -> None:
        loop.call_soon_threadsafe(stopping.set)
        thread.join(_MAX_SECONDS)

    atexit.register(stop)
    return loop
