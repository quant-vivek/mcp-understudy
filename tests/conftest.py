"""Fixtures that run servers over HTTP."""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest

from helpers import EXAMPLE, MCP_UNDERSTUDY, SERVER_SCRIPT

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytest_plugins = ["pytester"]

STARTUP_SECONDS = 30


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


@contextmanager
def _listening(command: list[str], port: int) -> Iterator[None]:
    """Run a server for as long as the block lasts, starting once it accepts connections."""
    process = subprocess.Popen(command, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + STARTUP_SECONDS
        while True:
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                if process.poll() is not None or time.monotonic() > deadline:
                    pytest.fail(f"server did not start: {command}")
                time.sleep(0.05)
        yield
    finally:
        process.terminate()
        process.wait(timeout=10)


@pytest.fixture(scope="session")
def http_server_url() -> Iterator[str]:
    port = _free_port()
    with _listening([sys.executable, str(SERVER_SCRIPT), "streamable-http", str(port)], port):
        yield f"http://127.0.0.1:{port}/mcp"


@pytest.fixture(scope="session")
def sse_server_url() -> Iterator[str]:
    port = _free_port()
    with _listening([sys.executable, str(SERVER_SCRIPT), "sse", str(port)], port):
        yield f"http://127.0.0.1:{port}/sse"


@contextmanager
def http_mock(path: Path, *options: str) -> Iterator[str]:
    """A contract, served by ``mcp-understudy mock --transport http``."""
    port = _free_port()
    command = [MCP_UNDERSTUDY, "mock", str(path), "--transport", "http", "--port", str(port)]
    with _listening([*command, *options], port):
        yield f"http://127.0.0.1:{port}/mcp"


@pytest.fixture(scope="session")
def http_mock_url() -> Iterator[str]:
    """The example contract, served by ``mcp-understudy mock --transport http``."""
    with http_mock(EXAMPLE) as url:
        yield url


@pytest.fixture(scope="session")
def strict_http_mock_url() -> Iterator[str]:
    """Like ``http_mock_url``, with ``--strict``."""
    with http_mock(EXAMPLE, "--strict") as url:
        yield url
