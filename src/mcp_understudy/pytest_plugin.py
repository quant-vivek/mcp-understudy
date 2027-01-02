"""A pytest plugin: the ``mcp_mock`` fixture serves contracts to the agent under test.

Every pytest run in an environment with this package imports this module. So whatever serves the
mock, such as the ``mcp`` SDK and uvicorn, is only imported once a test uses the fixture.
"""

from __future__ import annotations

import sys
import threading
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import pytest
from pydantic import ValidationError

from mcp_understudy.models import (
    Contract,
    ContractError,
    SampleCall,
    ToolCall,
    describe_validation_error,
    load_contract,
)

if TYPE_CHECKING:
    import os
    from collections.abc import Iterator

    from mcp_understudy.mocker import Override

__all__ = ["MockFactory", "MockHandle", "mcp_mock"]


class MockFactory(Protocol):
    """The type of the ``mcp_mock`` fixture."""

    def __call__(self, path: str | os.PathLike[str], *, strict: bool = True) -> MockHandle:
        """Serve a contract until the test ends."""


@pytest.fixture
def mcp_mock(request: pytest.FixtureRequest) -> Iterator[MockFactory]:
    """Serve contract files as MCP servers: mcp_mock("mcp-understudy.json").url"""
    from mcp_understudy.mocker import MockError

    def serve(path: str | os.PathLike[str], *, strict: bool = True) -> MockHandle:
        found = _find(Path(path), request.path.parent, request.config.rootpath)
        try:
            mock = MockHandle(load_contract(found), found, strict=strict)
        except (ContractError, MockError) as error:
            pytest.fail(f"mcp_mock: {error}", pytrace=False)
        mocks.callback(mock._server.stop)
        return mock

    with ExitStack() as mocks:  # Stops each of them, even if another one cannot be stopped.
        yield serve


def _find(path: Path, *folders: Path) -> Path:
    """The contract file that a test means. An absolute path stays as it is."""
    for folder in folders:
        if (folder / path).is_file():
            return folder / path
    places = "" if path.is_absolute() else f" in {' or '.join(map(str, dict.fromkeys(folders)))}"
    pytest.fail(f"mcp_mock: there is no contract {path}{places}", pytrace=False)


class MockHandle:
    """A contract that is being served to the agent under test."""

    def __init__(self, contract: Contract, path: Path, *, strict: bool) -> None:
        from mcp_understudy._background import BackgroundServer
        from mcp_understudy.mocker import create_http_app

        self._tools = [tool.name for tool in contract.tools]
        self._path = path
        self._strict = strict
        self._lock = threading.Lock()  # The server runs in another thread than the test.
        self._calls: list[ToolCall] = []
        self._overrides: dict[tuple[str, str], Override] = {}
        self._server = BackgroundServer(
            partial(create_http_app, contract, strict=strict, on_call=self._on_call)
        )

    @property
    def url(self) -> str:
        """Where the mock listens, for agents that connect over Streamable HTTP."""
        from mcp_understudy.mocker import HTTP_PATH

        return f"{self._server.address}{HTTP_PATH}"

    @property
    def command(self) -> list[str]:
        """The command that serves the same contract over stdio, for agents that need a command.

        It starts another server, which ignores overrides and adds nothing to ``calls``.
        """
        # With -P, modules in the folder of the agent do not get in the way of installed ones.
        command = [sys.executable, "-P", "-m", "mcp_understudy", "mock"]
        return [*command, *(["--strict"] if self._strict else []), str(self._path)]

    @property
    def calls(self) -> list[ToolCall]:
        """The tool calls received so far, in order, including those that could not be answered."""
        with self._lock:
            return list(self._calls)

    def override(
        self,
        tool: str,
        arguments: dict[str, Any],
        *,
        result: dict[str, Any] | None = None,
        error: str | None = None,
        delay_seconds: float | None = None,
    ) -> None:
        """Answer one call differently until the test ends. This does not change the file.

        Args:
            tool: The name of the tool.
            arguments: All arguments that the agent sends. Other calls are answered as usual.
            result: The structured content to return, or a full tool result with ``content``.
            error: The text of a tool error to return, in place of ``result``.
            delay_seconds: How long to wait before answering. On its own, it delays the answer
                that the call would get anyway.

        Raises:
            ValueError: The contract has no such tool, or this cannot be an answer.
        """
        from mcp_understudy import mocker

        if tool not in self._tools:
            known = ", ".join(self._tools) or "none"
            raise ValueError(f"the contract has no tool {tool}, only: {known}")
        if result is not None and error is not None:
            raise ValueError("give a result or an error, not both")
        if result is None and error is None and delay_seconds is None:
            raise ValueError("give a result, error or delay_seconds")
        if result is not None and not isinstance(result, dict):
            raise TypeError(f"result has to be a dict, not {type(result).__name__}")

        response: dict[str, Any] = {}
        if error is not None:
            response = mocker.error_result(error)
        elif result is not None:
            is_full = isinstance(result.get("content"), list) or "structuredContent" in result
            response = result if is_full else mocker.structured_result(result)
        data = {"arguments": arguments, "response": response, "delaySeconds": delay_seconds}
        try:
            sample = SampleCall.model_validate({"tool": tool, **data})
            mocker.build_response(sample.response)  # Fails here and not when the agent calls.
        except ValidationError as problem:
            raise ValueError(
                f"{tool} cannot be overridden like this:\n{describe_validation_error(problem)}"
            ) from problem
        override = mocker.Override(
            response=sample.response if response else None,
            delay_seconds=sample.delay_seconds or 0,
        )
        with self._lock:
            self._overrides[sample.key] = override

    def _on_call(self, call: ToolCall) -> Override | None:
        with self._lock:
            self._calls.append(call)
            return self._overrides.get(call.key)
