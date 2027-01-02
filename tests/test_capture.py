"""Standing between an agent and a server, and saving the calls that go by."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import anyio
import pytest

from helpers import MCP_UNDERSTUDY, RAW_SERVER_SCRIPT, SERVER_SCRIPT, contract, tool
from mcp_understudy import _sdk, load_contract, save_contract
from mcp_understudy.capture import CallSaver, _Forwarder, capture_calls
from mcp_understudy.models import ContractError, ToolCall, ToolResponse
from mcp_understudy.recorder import HttpTarget, RecordError, StdioTarget, record_contract
from mcp_understudy.redact import Redactor

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

LOCAL = StdioTarget(sys.executable, (str(SERVER_SCRIPT),))
OSLO: dict[str, Any] = {"name": "forecast", "arguments": {"city": "Oslo"}}


@pytest.fixture
async def path(tmp_path: Path) -> Path:
    """A contract of the weather server, without sample calls."""
    path = tmp_path / "contract.json"
    save_contract(await record_contract(LOCAL), path)
    return path


@pytest.fixture(autouse=True)
def _log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, "mcp_understudy")


@asynccontextmanager
async def _through(target: Any, saver: CallSaver) -> AsyncIterator[Any]:
    """The transport of an agent whose messages go through ``capture_calls``."""
    to_capture, from_agent = anyio.create_memory_object_stream[Any](0)
    to_agent, from_capture = anyio.create_memory_object_stream[Any](0)
    async with anyio.create_task_group() as tasks:

        async def run() -> None:
            async with to_agent:
                await capture_calls(target, (from_agent, to_agent), saver)

        tasks.start_soon(run)
        async with to_capture, from_capture:
            yield from_capture, to_capture


@asynccontextmanager
async def agent(target: Any, saver: CallSaver) -> AsyncIterator[_sdk.Connection]:
    async with _sdk.connect(_through(target, saver), timeout=30, client_version="1") as connection:
        await connection.list_tools_for_calling()
        yield connection


def _saved(path: Path) -> list[dict[str, Any]]:
    samples: list[dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))["samples"]
    return samples


# -- with real servers -------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["stdio", "http", "sse"])
async def test_the_calls_of_an_agent_are_saved(
    kind: str, path: Path, request: pytest.FixtureRequest
) -> None:
    target: Any = LOCAL
    if kind != "stdio":
        url = request.getfixturevalue("http_server_url" if kind == "http" else "sse_server_url")
        target = HttpTarget(url, transport="sse" if kind == "sse" else "http")
    async with agent(target, CallSaver(path)) as connection:
        result = await connection.request("tools/call", OSLO)
        failed = await connection.request("tools/call", {"name": "fail", "arguments": {}})
    assert result["structuredContent"] == {"city": "Oslo", "day": "today", "temperature": 1.5}
    assert failed["isError"] is True

    first, second = _saved(path)
    assert (first["tool"], first["arguments"]) == ("forecast", {"city": "Oslo"})
    assert first["response"]["structuredContent"] == result["structuredContent"]
    assert (second["tool"], second["response"]["isError"]) == ("fail", True)

    # What was saved is what the mock answers, and the same as a recording of that call.
    calls = [ToolCall(tool="forecast", arguments={"city": "Oslo"}), ToolCall(tool="fail")]
    assert load_contract(path).samples == (await record_contract(LOCAL, calls=calls)).samples


async def test_calls_at_the_same_time_are_told_apart(path: Path) -> None:
    cities = [f"City {number}" for number in range(8)]
    async with agent(LOCAL, CallSaver(path)) as connection, anyio.create_task_group() as tasks:

        async def ask(call: dict[str, Any]) -> None:
            await connection.request("tools/call", call)

        for city in cities:
            call: dict[str, Any] = {"name": "forecast", "arguments": {"city": city}}
            tasks.start_soon(ask, call)
    pairs = {
        sample["arguments"]["city"]: sample["response"]["structuredContent"]["city"]
        for sample in _saved(path)
    }
    assert pairs == {city: city for city in cities}


async def test_the_agent_gets_the_secret_and_the_file_does_not(
    path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = json.dumps({"password": "do-not-save", "user": "ada"})
    target = StdioTarget(sys.executable, (str(SERVER_SCRIPT),), env={"ACCOUNT": secret})
    async with agent(target, CallSaver(path)) as connection:
        call: dict[str, Any] = {"name": "read_env", "arguments": {"name": "ACCOUNT"}}
        result = await connection.request("tools/call", call)
    assert "do-not-save" in json.dumps(result)
    saved = json.dumps(_saved(path))
    assert "do-not-save" not in saved + caplog.text
    assert "ada" in saved
    assert "masked" in caplog.text


async def test_a_server_that_cannot_be_started(path: Path) -> None:
    client = anyio.create_memory_object_stream[Any](1)
    with pytest.raises(RecordError, match="lost command 'no-such-command'"):
        await capture_calls(StdioTarget("no-such-command"), (client[1], client[0]), CallSaver(path))


async def test_calls_without_a_usable_answer_are_not_saved(tmp_path: Path) -> None:
    target = StdioTarget(sys.executable, (str(RAW_SERVER_SCRIPT),))
    path = tmp_path / "raw.json"
    save_contract(await record_contract(target), path)
    async with agent(target, CallSaver(path)) as connection:
        with pytest.raises(_sdk.ProtocolError):
            await connection.request("tools/call", {"name": "refuse", "arguments": {}})
        await connection.request("tools/call", {"name": "garble", "arguments": {}})
    assert _saved(path) == []


# -- passing messages on -----------------------------------------------------------------


async def test_unknown_messages_pass_unchanged_in_both_directions(path: Path) -> None:
    from_agent: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 1, "method": "later/invention", "params": {"a": [None, {"b": 1}]}},
        {"jsonrpc": "2.0", "method": "notifications/later", "params": {"ünï": "\u200b"}},
        {"jsonrpc": "2.0", "id": "1", "result": {"roots": [], "extra": None}},
        {"jsonrpc": "2.0", "id": 2, "error": {"code": -1, "message": "no", "data": {"x": 1}}},
    ]
    from_server: list[dict[str, Any]] = [
        # Asks with the id of a request from the agent, which has nothing to do with it.
        {"jsonrpc": "2.0", "id": 1, "method": "sampling/createMessage", "params": {"new": True}},
        {"jsonrpc": "2.0", "id": 1, "result": {"invented": {"c": None}}},
    ]
    client_in, client_read = anyio.create_memory_object_stream[Any](10)
    client_write, client_out = anyio.create_memory_object_stream[Any](10)
    server_in, server_read = anyio.create_memory_object_stream[Any](10)
    server_write, server_out = anyio.create_memory_object_stream[Any](10)
    forwarder = _Forwarder(CallSaver(path), is_http=False)
    async with client_in, client_out, server_in, server_out, anyio.create_task_group() as tasks:
        tasks.start_soon(forwarder.run, (client_read, client_write), (server_read, server_write))
        for data in from_agent:
            await client_in.send(_sdk.build_message(data))
        with anyio.fail_after(10):
            passed = [_sdk.message_data(await server_out.receive()) for _ in from_agent]
        for data in from_server:
            await server_in.send(_sdk.build_message(data))
        with anyio.fail_after(10):
            returned = [_sdk.message_data(await client_out.receive()) for _ in from_server]
        await client_in.aclose()
    assert passed == from_agent
    assert returned == from_server
    assert forwarder.client_has_left
    for stream in (client_read, client_write, server_read, server_write):
        stream.close()


@pytest.mark.skipif(not _sdk.IS_V2, reason="version 1 adds the headers itself")
def test_headers_of_the_newest_protocol() -> None:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {"region": {"type": "string", "x-mcp-header": "R"}},
    }
    headers = _sdk.HeaderStamp()
    headers.on_answer("tools/list", {"tools": [{"name": "t", "inputSchema": schema}, "nonsense"]})
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}
    params: dict[str, Any] = {"name": "t", "arguments": {"region": "eu"}, "_meta": meta}
    call: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    stamped = headers.stamp(_sdk.build_message(call))
    assert _sdk.message_data(stamped) == call
    assert stamped.metadata.headers == {
        "mcp-protocol-version": "2026-07-28",
        "mcp-method": "tools/call",
        "mcp-name": "t",
        "Mcp-Param-R": "eu",
    }


@pytest.mark.skipif(not _sdk.IS_V2, reason="version 1 adds the headers itself")
def test_headers_after_a_handshake() -> None:
    headers = _sdk.HeaderStamp()
    ping = _sdk.build_message({"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert headers.stamp(ping).metadata is None
    headers.on_answer("initialize", {"protocolVersion": "2025-11-25"})
    assert headers.stamp(ping).metadata.headers == {"mcp-protocol-version": "2025-11-25"}


@pytest.mark.skipif(_sdk.IS_V2, reason="version 2 can send it")
def test_version_1_refuses_what_it_cannot_send() -> None:
    ask: dict[str, Any] = {"jsonrpc": "2.0", "id": "a", "method": "server/discover"}
    assert _sdk.is_out_of_reach(ask)
    assert not _sdk.is_out_of_reach({**ask, "method": "initialize"})
    answer: dict[str, Any] = _sdk.message_data(_sdk.refusal(ask))
    assert (answer["id"], answer["error"]["code"]) == ("a", _sdk.METHOD_NOT_FOUND)


# -- saving ------------------------------------------------------------------------------


def _answer(text: str) -> ToolResponse:
    return ToolResponse(content=[{"type": "text", "text": text}])


@pytest.fixture
def small(tmp_path: Path) -> Path:
    """A contract with one call that somebody wrote by hand."""
    path = tmp_path / "small.json"
    by_hand = {"tool": "t", "arguments": {"n": 1}, "response": {}, "delaySeconds": 60}
    save_contract(contract(tools=[tool("t"), tool("u")], samples=[by_hand]), path)
    return path


def test_a_call_in_the_file_is_never_changed(small: Path) -> None:
    saver = CallSaver(small)
    saver.save(ToolCall(tool="t", arguments={"n": 1}), _answer("other"))
    saver.save(ToolCall(tool="t", arguments={"n": 2}), _answer("first"))
    saver.save(ToolCall(tool="t", arguments={"n": 2.0}), _answer("second"))
    by_hand, new = load_contract(small).samples
    assert (by_hand.delay_seconds, by_hand.response) == (60, ToolResponse())
    assert new.response == _answer("first")


def test_calls_to_a_tool_that_the_contract_lacks(
    small: Path, caplog: pytest.LogCaptureFixture
) -> None:
    saver, before = CallSaver(small), small.read_bytes()
    for number in range(3):
        saver.save(ToolCall(tool="new", arguments={"n": number}), _answer("x"))
    assert small.read_bytes() == before
    assert caplog.text.count("--keep-samples") == 1


def test_a_call_with_a_secret_argument_is_left_out(
    small: Path, caplog: pytest.LogCaptureFixture
) -> None:
    before = small.read_bytes()
    saver = CallSaver(small, Redactor(names=["email"]))
    saver.save(ToolCall(tool="t", arguments={"email": "ada@example.com"}), _answer("x"))
    assert small.read_bytes() == before
    assert "email" in caplog.text
    assert "ada@example.com" not in caplog.text


def test_two_agents_add_to_one_file(small: Path) -> None:
    first, second = CallSaver(small), CallSaver(small)
    first.save(ToolCall(tool="t"), _answer("a"))
    second.save(ToolCall(tool="u"), _answer("b"))
    assert [sample.tool for sample in load_contract(small).samples] == ["t", "t", "u"]


def test_a_lost_call_comes_back_with_the_next_one(small: Path) -> None:
    saver, before = CallSaver(small), small.read_bytes()
    saver.save(ToolCall(tool="t"), _answer("a"))
    small.write_bytes(before)  # Another process had read the file before, and wrote it after.
    saver.save(ToolCall(tool="u"), _answer("b"))
    assert [sample.tool for sample in load_contract(small).samples] == ["t", "t", "u"]


def test_a_file_that_cannot_be_used_is_left_alone(
    small: Path, caplog: pytest.LogCaptureFixture
) -> None:
    small.write_text("{ half", encoding="utf-8")
    CallSaver(small).save(ToolCall(tool="t"), _answer("a"))
    assert small.read_text(encoding="utf-8") == "{ half"
    assert "cannot save a call" in caplog.text


def test_nothing_else_is_left_in_the_folder(small: Path) -> None:
    CallSaver(small).save(ToolCall(tool="t"), _answer("a"))
    assert [item.name for item in small.parent.iterdir()] == [small.name]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has neither")
def test_links_and_permissions_stay(small: Path) -> None:
    small.chmod(0o640)
    link = small.with_name("link.json")
    link.symlink_to(small)
    CallSaver(link).save(ToolCall(tool="t"), _answer("a"))
    assert link.is_symlink()
    assert small.stat().st_mode & 0o777 == 0o640
    assert len(load_contract(small).samples) == 2


def test_there_has_to_be_a_contract(tmp_path: Path) -> None:
    with pytest.raises(ContractError, match="mcp-understudy record"):
        CallSaver(tmp_path / "missing.json").read()


# -- the command -------------------------------------------------------------------------


async def test_the_command_in_the_place_of_the_server(path: Path) -> None:
    arguments = ["capture", "--redact", "city", "-o", str(path), sys.executable, str(SERVER_SCRIPT)]
    transport = _sdk.stdio_transport(MCP_UNDERSTUDY, arguments, {}, None)
    async with _sdk.connect(transport, timeout=60, client_version="1") as connection:
        result = await connection.request("tools/call", {"name": "fail", "arguments": {}})
        await connection.request("tools/call", OSLO)  # Its argument is to be masked.
    assert result["isError"] is True
    assert [sample["tool"] for sample in _saved(path)] == ["fail"]


def _capture(path: Path, *server: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [MCP_UNDERSTUDY, "capture", "-o", str(path), *server],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def test_the_command_ends_with_the_server(small: Path) -> None:
    # Stdin stays open, as it does with an agent that waits for an answer.
    process = _capture(small, sys.executable, "-c", "pass")
    assert process.wait(timeout=60) == 2
    assert process.stderr is not None
    assert b"has ended the connection" in process.stderr.read()
    process.communicate()


def test_the_command_ends_with_the_agent(small: Path, tmp_path: Path) -> None:
    script = "import os, sys; open(sys.argv[1], 'w').write(str(os.getpid())); sys.stdin.read()"
    note = tmp_path / "pid"
    process = _capture(small, sys.executable, "-c", script, str(note))
    deadline = time.monotonic() + 60
    while not (note.exists() and note.read_text()):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    _, log = process.communicate(timeout=60)  # Closes stdin.
    assert process.returncode == 0, log
    if sys.platform != "win32":
        with pytest.raises(ProcessLookupError):
            os.kill(int(note.read_text()), 0)


def test_the_command_without_a_contract(tmp_path: Path) -> None:
    process = _capture(tmp_path / "missing.json", sys.executable, "-c", "pass")
    _, log = process.communicate(timeout=60)
    assert process.returncode == 2
    assert b"Create it first" in log
