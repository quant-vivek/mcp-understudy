"""The ``mcp_mock`` fixture, as used in the tests of an agent."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
import pytest

from helpers import EXAMPLE, contract, tool
from mcp_understudy import _sdk, load_contract, save_contract
from mcp_understudy.mocker import SYNTHETIC_KEY

if TYPE_CHECKING:
    from pathlib import Path

    from mcp_understudy.pytest_plugin import MockFactory, MockHandle

PAGE_TWO = {"cursor": "page-2"}


@pytest.fixture
def orders_file(tmp_path: Path) -> Path:
    """Orders on two pages, of which only the first is recorded."""
    first_page = {"orders": ["A1"], "nextCursor": "page-2"}
    response = {
        "content": [{"type": "text", "text": json.dumps(first_page)}],
        "structuredContent": first_page,
    }
    schema = {"type": "object", "properties": {"cursor": {"type": "string"}}}
    path = tmp_path / "orders.json"
    save_contract(
        contract(
            tools=[tool("list_orders", inputSchema=schema), tool("slow")],
            samples=[
                {"tool": "list_orders", "response": response},
                {"tool": "slow", "response": response, "delaySeconds": 60},
            ],
        ),
        path,
    )
    return path


@pytest.fixture
def orders(mcp_mock: MockFactory, orders_file: Path) -> MockHandle:
    return mcp_mock(orders_file)


async def _call(url: str, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    async with _sdk.connect(
        _sdk.http_transport(url, {}), timeout=30, client_version="test"
    ) as connection:
        params: Any = {"name": name, "arguments": arguments or {}}
        return await connection.request("tools/call", params)


def _ask(url: str, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call a tool from a test that is not async."""
    return anyio.run(_call, url, name, arguments)


def _text(result: dict[str, Any]) -> str:
    text: str = result["content"][0]["text"]
    return text


def _is_listening(url: str) -> bool:
    address = urlsplit(url)
    assert address.hostname is not None
    assert address.port is not None
    try:
        socket.create_connection((address.hostname, address.port), timeout=5).close()
    except OSError:
        return False
    return True


# -- serving -----------------------------------------------------------------------------


def test_serves_the_recorded_answers(mcp_mock: MockFactory) -> None:
    weather = mcp_mock(EXAMPLE)
    assert weather.url.startswith("http://127.0.0.1:")
    result = _ask(weather.url, "get_alerts", {"country": "GB"})
    assert result["structuredContent"] == {"alerts": []}


async def test_can_be_called_from_an_async_test(orders: MockHandle) -> None:
    result = await _call(orders.url, "list_orders")
    assert result["structuredContent"]["orders"] == ["A1"]
    assert [call.tool for call in orders.calls] == ["list_orders"]


def test_can_be_called_from_another_process(orders: MockHandle) -> None:
    agent = (
        "import sys, anyio\n"
        "from mcp_understudy import _sdk\n"
        "async def main():\n"
        "    transport = _sdk.http_transport(sys.argv[1], {})\n"
        "    async with _sdk.connect(transport, timeout=30, client_version='1') as connection:\n"
        "        params = {'name': 'list_orders', 'arguments': {'cursor': 'page-2'}}\n"
        "        print((await connection.request('tools/call', params))['content'][0]['text'])\n"
        "anyio.run(main)\n"
    )
    orders.override("list_orders", PAGE_TWO, error="timeout")
    command = [sys.executable, "-c", agent, orders.url]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert result.stdout.strip() == "timeout", result.stderr
    assert orders.calls[0].arguments == PAGE_TWO


def test_is_strict_unless_told_otherwise(mcp_mock: MockFactory, orders_file: Path) -> None:
    refused = _ask(mcp_mock(orders_file).url, "list_orders", PAGE_TWO)
    assert refused["isError"]
    made_up = _ask(mcp_mock(orders_file, strict=False).url, "list_orders", PAGE_TWO)
    assert made_up["_meta"][SYNTHETIC_KEY] is True


async def test_two_mocks_of_one_file_are_independent(
    mcp_mock: MockFactory, orders_file: Path
) -> None:
    first, second = mcp_mock(orders_file), mcp_mock(orders_file)
    first.override("list_orders", {}, error="only here")
    answers: dict[str, str] = {}

    async def ask(name: str, url: str) -> None:
        for _ in range(3):
            answers[name] = _text(await _call(url, "list_orders"))

    async with anyio.create_task_group() as group:
        group.start_soon(ask, "first", first.url)
        group.start_soon(ask, "second", second.url)
    assert answers["first"] == "only here"
    assert "A1" in answers["second"]
    assert len(first.calls) == len(second.calls) == 3


# -- calls -------------------------------------------------------------------------------


async def test_calls_lists_everything_the_agent_tried(orders: MockHandle) -> None:
    assert orders.calls == []
    await _call(orders.url, "list_orders")
    await _call(orders.url, "list_orders", {"cursor": 2})  # Not valid.
    with pytest.raises(ExceptionGroup):
        await _call(orders.url, "delete_orders", {"all": True})
    await _call(orders.url, "list_orders", PAGE_TWO)  # Not recorded.
    assert [(call.tool, call.arguments) for call in orders.calls] == [
        ("list_orders", {}),
        ("list_orders", {"cursor": 2}),
        ("delete_orders", {"all": True}),
        ("list_orders", PAGE_TWO),
    ]


async def test_changing_the_list_of_calls_does_not_change_the_mock(orders: MockHandle) -> None:
    await _call(orders.url, "list_orders")
    orders.calls.clear()
    assert len(orders.calls) == 1


# -- overrides ---------------------------------------------------------------------------


@pytest.mark.parametrize("arguments", [{}, PAGE_TWO], ids=["recorded", "not recorded"])
async def test_override_with_an_error(orders: MockHandle, arguments: dict[str, Any]) -> None:
    orders.override("list_orders", arguments, error="timeout")
    result = await _call(orders.url, "list_orders", arguments)
    assert result["isError"] is True
    assert _text(result) == "timeout"


async def test_override_with_structured_content(orders: MockHandle) -> None:
    page = {"orders": ["Ä2"], "nextCursor": None}
    orders.override("list_orders", PAGE_TWO, result=page)
    result = await _call(orders.url, "list_orders", PAGE_TWO)
    assert result["structuredContent"] == page
    assert json.loads(_text(result)) == page
    assert not result.get("isError")


async def test_override_with_a_full_result(orders: MockHandle) -> None:
    content = [{"type": "text", "text": "one"}, {"type": "text", "text": "two"}]
    full = {"content": content, "structuredContent": {"n": 2}, "isError": True, "_meta": {"a": 1}}
    orders.override("list_orders", {}, result=full)
    result = await _call(orders.url, "list_orders")
    assert [block["text"] for block in result["content"]] == ["one", "two"]
    assert result["structuredContent"] == {"n": 2}
    assert result["isError"] is True
    assert result["_meta"]["a"] == 1


async def test_field_named_content_can_be_structured_content(orders: MockHandle) -> None:
    orders.override("list_orders", {}, result={"content": "a text"})
    result = await _call(orders.url, "list_orders")
    assert result["structuredContent"] == {"content": "a text"}


async def test_override_of_one_call_leaves_the_others(orders: MockHandle) -> None:
    orders.override("list_orders", PAGE_TWO, error="timeout")
    assert "A1" in _text(await _call(orders.url, "list_orders"))


async def test_override_only_delays_the_recorded_answer(orders: MockHandle) -> None:
    orders.override("list_orders", {}, delay_seconds=0.5)
    started = time.monotonic()
    assert "A1" in _text(await _call(orders.url, "list_orders"))
    assert time.monotonic() - started > 0.4


async def test_override_can_delay_its_own_answer(orders: MockHandle) -> None:
    orders.override("list_orders", PAGE_TWO, error="too late", delay_seconds=0.5)
    started = time.monotonic()
    assert _text(await _call(orders.url, "list_orders", PAGE_TWO)) == "too late"
    assert time.monotonic() - started > 0.4


async def test_override_delays_a_call_without_a_recorded_answer(orders: MockHandle) -> None:
    orders.override("list_orders", PAGE_TWO, delay_seconds=0.5)
    started = time.monotonic()
    assert (await _call(orders.url, "list_orders", PAGE_TWO))["isError"]
    assert time.monotonic() - started > 0.4


@pytest.mark.parametrize("override", [{"error": "now"}, {"delay_seconds": 0}])
async def test_override_replaces_a_recorded_delay(
    orders: MockHandle, override: dict[str, Any]
) -> None:
    orders.override("slow", {}, **override)
    with anyio.fail_after(30):
        await _call(orders.url, "slow")


async def test_last_override_of_a_call_counts(orders: MockHandle) -> None:
    orders.override("list_orders", {}, error="first")
    assert _text(await _call(orders.url, "list_orders")) == "first"
    orders.override("list_orders", {}, error="second")
    assert _text(await _call(orders.url, "list_orders")) == "second"


def test_override_never_writes_to_the_file(orders: MockHandle, orders_file: Path) -> None:
    before = orders_file.read_bytes()
    orders.override("list_orders", {}, error="timeout")
    _ask(orders.url, "list_orders")
    assert orders_file.read_bytes() == before


async def test_override_keeps_its_own_copy_of_the_result(orders: MockHandle) -> None:
    page: dict[str, Any] = {"orders": ["A2"]}
    orders.override("list_orders", {}, result=page)
    page["orders"].append("A3")
    assert (await _call(orders.url, "list_orders"))["structuredContent"] == {"orders": ["A2"]}


@pytest.mark.parametrize(
    ("name", "options", "message"),
    [
        ("list_order", {"error": "x"}, "no tool list_order.*list_orders, slow"),
        ("list_orders", {}, "result, error or delay_seconds"),
        ("list_orders", {"result": {}, "error": "x"}, "not both"),
        ("list_orders", {"result": ["A1"]}, "dict"),
        ("list_orders", {"result": {"content": [{"kind": "text"}]}}, "content"),
        ("list_orders", {"result": {"content": [], "total": 1}}, "total"),
        ("list_orders", {"result": {"day": object()}}, "not JSON serializable"),
        ("list_orders", {"error": "x", "delay_seconds": -1}, "delaySeconds"),
        ("list_orders", {"delay_seconds": float("inf")}, "delaySeconds"),
    ],
)
def test_unusable_override_fails_at_once(
    orders: MockHandle, name: str, options: dict[str, Any], message: str
) -> None:
    with pytest.raises((ValueError, TypeError), match=message):
        orders.override(name, {}, **options)


def test_override_needs_arguments_that_json_has(orders: MockHandle) -> None:
    arguments: Any = {"cursor": {1, 2}}
    with pytest.raises(ValueError, match="cursor"):
        orders.override("list_orders", arguments, error="x")


# -- the command for stdio ---------------------------------------------------------------


@pytest.mark.parametrize("strict", [True, False])
async def test_command_serves_the_same_contract_over_stdio(
    mcp_mock: MockFactory, orders_file: Path, tmp_path: Path, strict: bool
) -> None:
    command = mcp_mock(orders_file, strict=strict).command
    # An agent may be started in a folder with modules of its own.
    (tmp_path / "mcp").mkdir()
    (tmp_path / "mcp" / "__init__.py").touch()
    transport = _sdk.stdio_transport(command[0], command[1:], {}, str(tmp_path))
    async with _sdk.connect(transport, timeout=60, client_version="test") as connection:
        params: Any = {"name": "list_orders", "arguments": {}}
        recorded: dict[str, Any] = await connection.request("tools/call", params)
        params = {"name": "list_orders", "arguments": PAGE_TWO}
        other = await connection.request("tools/call", params)
    assert recorded["structuredContent"]["orders"] == ["A1"]
    assert bool(other.get("isError")) is strict


# -- in the pytest run of somebody else --------------------------------------------------


@pytest.fixture
def project(pytester: pytest.Pytester) -> pytest.Pytester:
    """A project with the example contract in its root folder, away from our configuration."""
    shutil.copy(EXAMPLE, pytester.path)
    pytester.makeini(
        "[pytest]\nasyncio_mode = auto\nasyncio_default_fixture_loop_scope = function\n"
    )
    return pytester


def _make_test(project: pytest.Pytester, body: str, path: str = "test_agent.py") -> None:
    file = project.path / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(body, encoding="utf-8")


CONNECT = """
import anyio
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def call(url, name, arguments):
    async with (
        streamable_http_client(url) as (read, write, *_),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        result = await session.call_tool(name, arguments)
        return result.model_dump(by_alias=True)
"""


def test_works_in_a_process_of_its_own_and_cleans_up(project: pytest.Pytester) -> None:
    _make_test(
        project,
        CONNECT
        + """
def test_sync(mcp_mock):
    weather = mcp_mock("weather.drift.json")
    weather.override("get_alerts", {"country": "FR"}, error="timeout")
    result = anyio.run(call, weather.url, "get_alerts", {"country": "FR"})
    assert result["isError"]
    assert weather.calls[0].tool == "get_alerts"

async def test_async(mcp_mock):
    weather = mcp_mock("weather.drift.json")
    result = await call(weather.url, "get_alerts", {"country": "GB"})
    assert result["structuredContent"] == {"alerts": []}
""",
    )
    left_open = ["ResourceWarning", "pytest.PytestUnhandledThreadExceptionWarning"]
    options = [option for warning in left_open for option in ("-W", f"error::{warning}")]
    result = project.runpytest_subprocess(*options)
    result.assert_outcomes(passed=2)
    result.stderr.no_fnmatch_line("*Task was destroyed*")


def test_server_stops_when_the_test_fails(project: pytest.Pytester) -> None:
    """Even with a client that is still connected, and waiting for an answer."""
    _make_test(
        project,
        CONNECT
        + """
import threading
import time
from pathlib import Path

def give_up_late(url):
    try:
        anyio.run(call, url, "get_alerts", {"country": "GB"})
    except BaseException:
        pass

def test_fails(mcp_mock):
    first, second = mcp_mock("weather.drift.json"), mcp_mock("weather.drift.json")
    Path("urls.txt").write_text(first.url + "\\n" + second.url)
    first.override("get_alerts", {"country": "GB"}, delay_seconds=300)
    threading.Thread(target=give_up_late, args=[first.url], daemon=True).start()
    while not first.calls:
        time.sleep(0.01)
    assert False, "on purpose"
""",
    )
    started = time.monotonic()
    result = project.runpytest_inprocess()
    assert time.monotonic() - started < 30
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*on purpose*"])
    result.stdout.no_fnmatch_line("*Traceback*")
    result.stdout.no_fnmatch_line("*Captured log teardown*")
    urls = (project.path / "urls.txt").read_text(encoding="utf-8").split()
    assert len(urls) == 2
    assert not any(_is_listening(url) for url in urls)


def test_relative_path_is_looked_up_next_to_the_test_first(project: pytest.Pytester) -> None:
    example = load_contract(EXAMPLE)
    server = example.server.model_copy(update={"version": "next to the test"})
    nearby = project.path / "tests" / "agent" / "weather.drift.json"
    save_contract(example.model_copy(update={"server": server}), nearby)
    shutil.copy(EXAMPLE, project.path / "only-in-root.json")
    _make_test(
        project,
        """
def test_paths(mcp_mock, pytestconfig):
    nearby = mcp_mock("weather.drift.json").command[-1]
    assert "next to the test" in open(nearby, encoding="utf-8").read()
    in_root = mcp_mock("only-in-root.json").command[-1]
    assert in_root == str(pytestconfig.rootpath / "only-in-root.json")
""",
        "tests/agent/test_agent.py",
    )
    project.runpytest_inprocess().assert_outcomes(passed=1)


def test_unusable_file_fails_the_test_with_the_reason(project: pytest.Pytester) -> None:
    (project.path / "broken.json").write_text('{"formatVersion": 1}', encoding="utf-8")
    _make_test(
        project,
        """
import pytest

@pytest.mark.parametrize("name", ["missing.json", "broken.json"])
def test_path(mcp_mock, name):
    mcp_mock(name)
""",
        "tests/test_agent.py",
    )
    result = project.runpytest_inprocess()
    result.assert_outcomes(failed=2)
    result.stdout.fnmatch_lines(
        [
            f"*there is no contract missing.json in *{os.sep}tests or *{project.path.name}",
            f"*{project.path.name}{os.sep}broken.json: *",
        ]
    )
    result.stdout.no_fnmatch_line("*pytest_plugin.py*")


def test_plugin_loads_nothing_heavy_until_the_fixture_is_used(project: pytest.Pytester) -> None:
    _make_test(
        project,
        """
import sys

def test_nothing():
    assert "mcp_understudy.pytest_plugin" in sys.modules
    heavy = {"mcp", "uvicorn", "starlette", "jsonschema", "mcp_understudy.mocker"}
    assert not heavy & set(sys.modules)
""",
    )
    # Other plugins might import these themselves.
    environment = {**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
    command = [sys.executable, "-m", "pytest", "-p", "mcp_understudy.pytest_plugin"]
    result = subprocess.run(
        command,
        cwd=project.path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout
