"""The mock server, as seen by real MCP clients."""

from __future__ import annotations

import itertools
import json
import subprocess
import time
from contextlib import asynccontextmanager, contextmanager, nullcontext
from functools import partial
from http.client import HTTPConnection
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
import pytest
from jsonschema import Draft202012Validator

from conftest import http_mock
from helpers import EXAMPLE, INTEGER, MCP_UNDERSTUDY, NULL, STRING, contract, obj, tool
from mcp_understudy import _sdk, diff_contracts, load_contract, save_contract
from mcp_understudy.mocker import (
    SYNTHETIC_KEY,
    MockError,
    MockServer,
    SynthesisError,
    fits_schema,
    synthesize,
)
from mcp_understudy.models import ToolCall
from mcp_understudy.recorder import HttpTarget, StdioTarget, Target, record_contract

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

STDIO_MOCK = StdioTarget(MCP_UNDERSTUDY, ("mock", str(EXAMPLE)))


@asynccontextmanager
async def _client(
    *options: str, url: str | None = None, path: Path = EXAMPLE, handshake_only: bool = False
) -> AsyncIterator[_sdk.Connection]:
    """A client connected to the example contract, mocked over stdio unless a URL is given."""
    transport = (
        _sdk.http_transport(url, {})
        if url
        else _sdk.stdio_transport(MCP_UNDERSTUDY, ["mock", *options, str(path)], {}, None)
    )
    async with _sdk.connect(
        transport, timeout=30, client_version="test", handshake_only=handshake_only
    ) as connection:
        yield connection


async def _call(connection: _sdk.Connection, name: str, **arguments: object) -> dict[str, Any]:
    params: Any = {"name": name, "arguments": arguments}
    return await connection.request("tools/call", params)


async def _assert_mock_matches_example(target: Target) -> None:
    original = load_contract(EXAMPLE)
    calls = [ToolCall(tool=item.tool, arguments=item.arguments) for item in original.samples]
    recorded = await record_contract(target, calls=calls)
    changes = [
        change
        for change in diff_contracts(original, recorded).changes
        # Decided between client and server, and SDK version 1 cannot serve a title.
        if (change.subject, change.path) not in {("server", "protocolVersion"), ("server", "title")}
    ]
    assert changes == []
    assert recorded.samples == original.samples


async def test_recording_the_mock_over_stdio_gives_the_contract_back() -> None:
    await _assert_mock_matches_example(STDIO_MOCK)


async def test_recording_the_mock_over_http_gives_the_contract_back(http_mock_url: str) -> None:
    await _assert_mock_matches_example(HttpTarget(http_mock_url))


# -- delays ------------------------------------------------------------------------------


@pytest.fixture
def slow_contract(tmp_path: Path) -> Path:
    """Page one answers at once, page two after a minute, and page three after half a second."""
    answer = {"tool": "t", "response": {"content": [{"type": "text", "text": "recorded"}]}}
    samples = [
        answer,
        {**answer, "arguments": {"cursor": "2"}, "delaySeconds": 60},
        {**answer, "arguments": {"cursor": "3"}, "delaySeconds": 0.5},
    ]
    path = tmp_path / "slow.json"
    save_contract(contract(tools=[tool()], samples=samples), path)
    return path


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_delayed_sample_keeps_only_its_own_caller_waiting(
    transport: str, slow_contract: Path
) -> None:
    async def text(**page: str) -> object:
        return (await _call(connection, "t", **page))["content"][0]["text"]

    with http_mock(slow_contract) if transport == "http" else nullcontext() as url:
        async with _client(url=url, path=slow_contract) as connection:
            async with anyio.create_task_group() as pending:
                pending.start_soon(partial(text, cursor="2"))
                started = time.monotonic()
                assert await text() == "recorded"
                assert await text(cursor="3") == "recorded"
                assert 0.4 < time.monotonic() - started < 20
                pending.cancel_scope.cancel()  # The client gives up on page two.
            assert await text() == "recorded"
            stopping = time.monotonic()
    # A mock that waits for page two would hold up every test suite that uses a long delay.
    assert time.monotonic() - stopping < 20


@contextmanager
def _raw_mock(path: Path, log: Path) -> Iterator[subprocess.Popen[str]]:
    """A mock to talk to by hand: a client of the SDK may cancel a call, or hide a late reply."""
    client = {"name": "test", "version": "1"}
    hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": client}
    with (
        log.open("w", encoding="utf-8") as stderr,
        subprocess.Popen(
            [MCP_UNDERSTUDY, "mock", str(path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=stderr,
            encoding="utf-8",
        ) as mock,
    ):
        _send(mock, id=0, method="initialize", params=hello)
        _receive(mock)
        _send(mock, method="notifications/initialized")
        yield mock


def _send(mock: subprocess.Popen[str], **message: object) -> None:
    assert mock.stdin is not None
    mock.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    mock.stdin.flush()


def _send_call(mock: subprocess.Popen[str], call_id: int | str, page: str) -> None:
    params = {"name": "t", "arguments": {"page": page}}
    _send(mock, id=call_id, method="tools/call", params=params)


def _receive(mock: subprocess.Popen[str]) -> dict[str, Any]:
    assert mock.stdout is not None
    reply: dict[str, Any] = json.loads(mock.stdout.readline())
    return reply


def _save_pages(path: Path, **delays: float) -> None:
    """Save a contract with a call for each page, which answers with the name of the page."""
    samples = [
        {
            "tool": "t",
            "arguments": {"page": page},
            "response": {"content": [{"type": "text", "text": page}]},
            "delaySeconds": delay,
        }
        for page, delay in delays.items()
    ]
    save_contract(contract(tools=[tool()], samples=samples), path)


def test_late_reply_does_not_reach_the_call_after_it(tmp_path: Path) -> None:
    """A client that gave up on a call without cancelling it still gets that reply later on."""
    path, log = tmp_path / "slow.json", tmp_path / "log.txt"
    _save_pages(path, first=0.5, second=1.5)
    with _raw_mock(path, log) as mock:
        _send_call(mock, 1, "first")
        _send_call(mock, 2, "second")
        replies = [_receive(mock), _receive(mock)]
    assert [(reply["id"], reply["result"]["content"][0]["text"]) for reply in replies] == [
        (1, "first"),
        (2, "second"),
    ]
    # Shows that the first reply went out while the second call was waiting.
    assert log.read_text(encoding="utf-8").splitlines() == [
        'mcp-understudy: tool t, request 1: waiting 0.5s before answering {"page": "first"}',
        'mcp-understudy: tool t, request 2: waiting 1.5s before answering {"page": "second"}',
        'mcp-understudy: tool t, request 1: answering {"page": "first"} after 0.5s',
        'mcp-understudy: tool t, request 2: answering {"page": "second"} after 1.5s',
    ]


def test_log_says_when_a_delayed_call_is_cancelled(tmp_path: Path) -> None:
    path, log = tmp_path / "slow.json", tmp_path / "log.txt"
    _save_pages(path, slow=60, quick=0, short=0.5)
    with _raw_mock(path, log) as mock:
        _send_call(mock, 1, "slow")
        _send_call(mock, 2, "quick")
        assert _receive(mock)["id"] == 2  # So the slow call is waiting by now.
        _send(mock, method="notifications/cancelled", params={"requestId": 1})
        _send_call(mock, 3, "short")
        while (reply := _receive(mock))["id"] != 3:
            assert "result" not in reply  # Version 1 of the SDK confirms with an error.
    lines = log.read_text(encoding="utf-8").splitlines()
    assert [line.removeprefix("mcp-understudy: tool t, ") for line in lines] == [
        'request 1: waiting 60s before answering {"page": "slow"}',
        'request 1: not answering {"page": "slow"}, cancelled or disconnected',
        'request 3: waiting 0.5s before answering {"page": "short"}',
        'request 3: answering {"page": "short"} after 0.5s',
    ]


def test_log_tells_two_equal_calls_apart(tmp_path: Path) -> None:
    path, log = tmp_path / "slow.json", tmp_path / "log.txt"
    _save_pages(path, same=0.5)
    with _raw_mock(path, log) as mock:
        _send_call(mock, 1, "same")
        _send_call(mock, "b\n", "same")
        assert {_receive(mock)["id"], _receive(mock)["id"]} == {1, "b\n"}
    # Sorted, because both are answered at almost the same time.
    assert sorted(log.read_text(encoding="utf-8").splitlines()) == [
        'mcp-understudy: tool t, request "b\\n": answering {"page": "same"} after 0.5s',
        'mcp-understudy: tool t, request "b\\n": waiting 0.5s before answering {"page": "same"}',
        'mcp-understudy: tool t, request 1: answering {"page": "same"} after 0.5s',
        'mcp-understudy: tool t, request 1: waiting 0.5s before answering {"page": "same"}',
    ]


# -- tool calls --------------------------------------------------------------------------


async def test_tool_calls() -> None:
    example = load_contract(EXAMPLE)
    output_schema = next(t for t in example.tools if t.name == "get_forecast").output_schema
    assert output_schema is not None
    async with _client() as connection:
        # Argument order and number notation do not matter.
        golden = await _call(connection, "get_forecast", days=2.0, city="London")
        assert golden["structuredContent"]["location"] == "London, GB"
        assert SYNTHETIC_KEY not in golden.get("_meta", {})

        recorded_failure = await _call(connection, "get_forecast", city="Atlantis")
        assert recorded_failure["isError"] is True

        synthetic = await _call(connection, "get_forecast", city="Oslo")
        assert synthetic["_meta"][SYNTHETIC_KEY] is True
        assert not synthetic.get("isError")
        Draft202012Validator(output_schema).validate(synthetic["structuredContent"])
        assert json.loads(synthetic["content"][0]["text"]) == synthetic["structuredContent"]

        without_schema = await _call(connection, "save_favourite", city="Oslo")
        assert without_schema["_meta"][SYNTHETIC_KEY] is True
        assert "structuredContent" not in without_schema

        invalid = await _call(connection, "get_forecast", city="Oslo", days=100)
        assert invalid["isError"] is True
        assert "$.days: 100 is greater than the maximum" in invalid["content"][0]["text"]


@pytest.mark.parametrize("options", [(), ("--strict",)], ids=["default", "strict"])
@pytest.mark.parametrize(
    ("method", "params", "message"),
    [
        ("tools/call", {"name": "nope", "arguments": {}}, "Unknown tool: nope"),
        ("resources/read", {"uri": "other://x"}, "Unknown resource: other://x"),
        ("prompts/get", {"name": "nope"}, "Unknown prompt: nope"),
        ("prompts/get", {"name": "plan_trip", "arguments": {}}, "Missing required arguments: city"),
    ],
)
async def test_invalid_requests(
    method: str, params: dict[str, Any], message: str, options: tuple[str, ...]
) -> None:
    async with _client(*options) as connection:
        with pytest.raises(_sdk.ProtocolError, match=message) as caught:
            await connection.request(method, params)
    assert _sdk.error_code(caught.value) == _sdk.INVALID_PARAMS


async def test_resources_and_prompts_get_placeholders() -> None:
    async with _client() as connection:
        for uri in ("weather://units", "weather://stations/42"):
            result: Any = await connection.request("resources/read", {"uri": uri})
            assert result["_meta"][SYNTHETIC_KEY] is True
            assert uri in result["contents"][0]["text"]
        prompt: Any = await connection.request(
            "prompts/get", {"name": "plan_trip", "arguments": {"city": "Oslo"}}
        )
        assert prompt["_meta"][SYNTHETIC_KEY] is True
        assert "Oslo" in prompt["messages"][0]["content"]["text"]


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_strict_mode_makes_nothing_up(transport: str, strict_http_mock_url: str) -> None:
    url = strict_http_mock_url if transport == "http" else None
    async with _client("--strict", url=url) as connection:
        golden = await _call(connection, "get_forecast", city="London", days=2)
        assert golden["structuredContent"]["location"] == "London, GB"

        recorded_failure = await _call(connection, "get_forecast", city="Atlantis")
        assert "no response was recorded" not in recorded_failure["content"][0]["text"]

        invalid = await _call(connection, "get_forecast", city="Oslo", days=100)
        assert "$.days: 100 is greater than the maximum" in invalid["content"][0]["text"]

        for name in ("get_forecast", "save_favourite"):  # With an output schema and without.
            unrecorded = await _call(connection, name, city="Oslo")
            assert unrecorded["isError"] is True
            assert "structuredContent" not in unrecorded
            assert SYNTHETIC_KEY not in unrecorded.get("_meta", {})
            text = unrecorded["content"][0]["text"]
            assert f"no response was recorded for {name} with these arguments" in text
            assert "Add the call to a seed file and record again" in text

        requests: list[tuple[str, dict[str, Any], str]] = [
            ("resources/read", {"uri": "weather://units"}, "contents of weather://units"),
            ("resources/read", {"uri": "weather://stations/42"}, "weather://stations/42"),
            ("prompts/get", {"name": "plan_trip", "arguments": {"city": "Oslo"}}, "plan_trip"),
        ]
        for method, params, subject in requests:
            with pytest.raises(_sdk.ProtocolError, match=f"{subject} .*never recorded") as caught:
                await connection.request(method, params)
            assert _sdk.error_code(caught.value) == _sdk.INTERNAL_ERROR


def test_http_rejects_requests_addressed_to_another_host(http_mock_url: str) -> None:
    address = urlsplit(http_mock_url)
    connection = HTTPConnection(address.netloc, timeout=10)
    headers = {"Host": "attacker.test", "Content-Type": "application/json"}
    connection.request("POST", address.path, body=b"{}", headers=headers)
    status = connection.getresponse().status
    connection.close()
    assert status in {403, 421}


# -- contracts that are hard to serve ----------------------------------------------------


async def _respond(declared: dict[str, Any], *, strict: bool = False, **arguments: Any) -> Any:
    server = MockServer(contract(tools=[declared]), strict=strict)
    return await server._call_tool({"name": declared["name"], "arguments": arguments})


async def test_output_that_cannot_be_made_up_is_an_error() -> None:
    result = await _respond(tool(outputSchema=obj("x", x={**STRING, "pattern": "^z$"})))
    assert _sdk._dump(result)["isError"] is True
    assert "Record a sample call" in result.content[0].text


async def test_strict_mode_logs_the_call_and_never_tries_to_make_up_output(
    caplog: pytest.LogCaptureFixture,
) -> None:
    declared = tool(outputSchema=obj("x", x={**STRING, "pattern": "^z$"}))
    result = await _respond(declared, strict=True, city="Oslo")
    assert "no response was recorded for t" in result.content[0].text
    assert 'tool t: no recorded response for {"city": "Oslo"}, returning an error' in caplog.text


async def test_required_parameter_with_a_default_can_be_left_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    level = {"type": "string", "default": "info"}
    nested = obj("level", "name", level=level, name=STRING)
    declared = tool(inputSchema=obj("level", "filter", level=level, filter=nested))

    accepted: Any = _sdk._dump(await _respond(declared, filter={"name": "a"}))
    assert accepted["isError"] is False
    assert "'level' is a required property" in caplog.text
    assert "has a default" in caplog.text

    rejected: Any = _sdk._dump(await _respond(declared, filter={}))
    assert rejected["isError"] is True
    assert "$.filter: 'name' is a required property" in rejected["content"][0]["text"]


async def test_defaults_never_make_a_valid_call_invalid() -> None:
    # Without its required parameter the first option would fit as well, and oneOf allows one.
    options = [obj("a", a={"type": "string", "default": "x"}), obj("b", b=STRING)]
    result = await _respond(tool(inputSchema={"type": "object", "oneOf": options}), b="y")
    assert _sdk._dump(result)["isError"] is False


async def test_resource_placeholders_have_the_declared_type() -> None:
    declared = contract(
        resources=[
            {"uri": "http://example.com", "name": "a", "mimeType": "application/json"},
            {"uri": "x://plain", "name": "b"},
        ],
        resourceTemplates=[
            {"uriTemplate": "doc://{id}", "name": "c", "mimeType": "text/markdown"},
            {"uriTemplate": "mix://{id}", "name": "d", "mimeType": "text/markdown"},
            {"uriTemplate": "mix://{id}/raw", "name": "e", "mimeType": "text/plain"},
        ],
    )
    server = MockServer(declared)
    expected = {
        _sdk.received_uri("http://example.com"): "application/json",
        "x://plain": None,
        "doc://7": "text/markdown",
        "mix://7": None,  # Could come from either template.
    }
    for uri, mime_type in expected.items():
        result: Any = _sdk._dump(await server._read_resource({"uri": uri}))
        assert result["contents"][0].get("mimeType") == mime_type, uri


async def test_unusable_input_schema_does_not_block_the_tool() -> None:
    result = await _respond(tool(inputSchema={"type": "nonsense"}), anything=1)
    assert _sdk._dump(result)["isError"] is False


async def test_pattern_from_another_language_disables_only_itself() -> None:
    name = {**STRING, "pattern": r"^\p{L}+$", "maxLength": 5}
    closed = {"patternProperties": {r"^\p{L}": STRING}, "additionalProperties": False}
    declared = tool(inputSchema=obj("name", name=name, tags={"type": "object", **closed}))
    for arguments, is_error in (
        ({"name": "Zoë"}, False),
        ({"name": "Zoë", "tags": {"é": "x"}}, False),
        ({}, True),
        ({"name": 3}, True),
        ({"name": "too long"}, True),
    ):
        result = _sdk._dump(await _respond(declared, **arguments))
        assert result["isError"] is is_error, arguments


@pytest.mark.parametrize(
    ("schema", "value", "is_error"),
    [
        ({"oneOf": [{"pattern": r"^\p{L}+$"}, {"pattern": r"^\d+$"}]}, "123", False),
        ({"oneOf": [{"pattern": r"^\p{L}$"}, {"pattern": r"^\p{N}$"}]}, "1", False),
        ({"not": {"pattern": r"\p{C}"}}, "abc", False),
        ({"if": {"pattern": r"\p{L}"}, "then": {"maxLength": 1}}, "123", False),
        ({"type": "array", "contains": {"pattern": r"\p{L}"}, "maxContains": 1}, ["a", "1"], False),
        ({"const": {"pattern": r"\p{L}"}}, {"pattern": r"\p{L}"}, False),
        ({"patternProperties": {r"^\p{L}": STRING}, "additionalProperties": False}, {"é": 3}, True),
        ({"oneOf": [{"pattern": r"^\p{L}+$"}, {"type": "integer"}]}, None, False),
    ],
)
async def test_unreadable_pattern_never_rejects_what_could_be_valid(
    schema: dict[str, Any], value: object, is_error: bool
) -> None:
    result = _sdk._dump(await _respond(tool(inputSchema=obj("x", x=schema)), x=value))
    assert result["isError"] is is_error


async def test_default_behind_references_that_multiply_is_looked_up_quickly() -> None:
    definitions: dict[str, Any] = {
        f"D{i}": {"allOf": [{"$ref": f"#/$defs/D{i + 1}"}] * 2} for i in range(30)
    }
    schema = {**obj("x", x={"$ref": "#/$defs/D0"}), "$defs": {**definitions, "D30": STRING}}
    started = time.monotonic()
    assert _sdk._dump(await _respond(tool(inputSchema=schema)))["isError"] is True
    assert time.monotonic() - started < 2


async def test_default_behind_a_reference_counts_as_well() -> None:
    schema = {**obj("x", x={"$ref": "#/$defs/D"}), "$defs": {"D": {**STRING, "default": "a"}}}
    assert _sdk._dump(await _respond(tool(inputSchema=schema)))["isError"] is False


async def test_recorded_links_keep_their_exact_address(tmp_path: Path) -> None:
    link = {"type": "resource_link", "name": "a", "uri": "HTTP://Example.com"}
    sample = {"tool": "t", "arguments": {}, "response": {"content": [link]}}
    path = tmp_path / "contract.json"
    save_contract(contract(tools=[tool()], samples=[sample]), path)
    async with _client(path=path) as connection:
        assert (await _call(connection, "t"))["content"] == [link]


@pytest.mark.parametrize("handshake_only", [True, False])
async def test_fields_that_the_sdk_does_not_know_are_served(
    tmp_path: Path, handshake_only: bool
) -> None:
    declared = tool(
        annotations={"readOnlyHint": True, "category": "x"},
        vendor={"a": None},
        _meta={"b": None},
    )
    prompt = {"name": "p", "arguments": [{"name": "a", "default": "x"}]}
    response: dict[str, Any] = {
        "content": [{"type": "text", "text": "hi", "vendor": 1}],
        "structuredContent": {"n": None},
        "isError": False,
        "_meta": {"c": None, "d": {"e": None}},
    }
    sample = {"tool": "t", "response": response}
    path = tmp_path / "contract.json"
    save_contract(contract(tools=[declared], prompts=[prompt], samples=[sample]), path)

    async with _client(path=path, handshake_only=handshake_only) as connection:
        tools = await connection.request("tools/list")
        prompts = await connection.request("prompts/list")
        result: Any = await _call(connection, "t")
    assert tools["tools"] == [declared]
    assert prompts["prompts"] == [prompt]
    meta = {**result["_meta"], **response["_meta"]}
    assert {key: result[key] for key in response} == {**response, "_meta": meta}
    assert meta == result["_meta"]
    if _sdk.IS_V2 and not handshake_only:
        # What the protocol itself wants in a result is still there.
        assert result["resultType"] == tools["resultType"] == "complete"
        assert result["_meta"][_sdk.SERVER_INFO_KEY]["name"] == "test"


async def test_remote_references_are_never_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_arguments: object, **_options: object) -> None:
        pytest.fail("tried to use the network")

    monkeypatch.setattr("socket.socket.connect", refuse)
    remote = {"$ref": "http://127.0.0.1:9/schema.json"}
    result = await _respond(tool(inputSchema=obj(x=remote)), x=1)
    assert _sdk._dump(result)["isError"] is False


def test_contract_that_the_sdk_cannot_express_fails_at_startup() -> None:
    sample = {"tool": "t", "response": {"content": [{"type": "hologram"}]}}
    with pytest.raises(MockError, match="does not fit the installed MCP SDK"):
        MockServer(contract(tools=[tool()], samples=[sample]))


def test_empty_contract_can_be_served() -> None:
    MockServer(contract()).build()


# -- made-up values ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (STRING, "mock"),
        ({**STRING, "minLength": 6}, "mockxx"),
        ({**STRING, "maxLength": 2}, "mo"),
        ({**STRING, "format": "date"}, "2025-01-01"),
        ({**STRING, "examples": ["sunny"]}, "sunny"),
        ({**STRING, "default": "metric"}, "metric"),
        ({**INTEGER, "default": "not an integer"}, 0),
        ({"const": 7}, 7),
        ({"enum": ["a", "b"]}, "a"),
        ({"type": "boolean"}, False),
        (NULL, None),
        ({"type": ["string", "null"], "default": None}, "mock"),
        ({"anyOf": [INTEGER, STRING]}, 0),
        ({"allOf": [STRING, {"maxLength": 3}]}, "moc"),
        ({"type": "array", "items": STRING}, ["mock"]),
        ({"type": "array", "items": STRING, "minItems": 2}, ["mock", "mock"]),
        ({"type": "array", "items": STRING, "maxItems": 0}, []),
        ({"type": "array", "prefixItems": [STRING, INTEGER], "items": False}, ["mock", 0]),
        (obj("a", a=STRING, b=INTEGER), {"a": "mock", "b": 0}),
        ({"type": "object", "required": ["undescribed"]}, {"undescribed": "mock"}),
        ({"type": "object"}, {}),
        ({}, "mock"),
    ],
)
def test_synthesize(schema: dict[str, Any], expected: object) -> None:
    assert synthesize(schema) == expected


NULLABLE: dict[str, Any] = {"type": ["string", "null"]}
EITHER = {"oneOf": [{"required": ["a"]}, {"required": ["b"]}]}
NO_ERROR = {
    "if": {"properties": {"failed": {"const": False}}},
    "then": {"properties": {"error": NULL}},
}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({**obj(a=STRING, b=STRING), **EITHER}, {"a": "mock"}),
        (obj("a", a=STRING, b={**STRING, "pattern": "^z+$"}), {"a": "mock"}),
        (
            {**obj("failed", "error", failed={"type": "boolean"}, error=NULLABLE), **NO_ERROR},
            {"failed": False, "error": None},
        ),
        (
            {
                **obj("failed", "error", failed={"type": "boolean"}, error=NULLABLE, a=STRING),
                **NO_ERROR,
                "not": {"required": ["a"]},
            },
            {"failed": False, "error": None},
        ),
    ],
    ids=["one-of-two", "optional-pattern", "null-if-not-failed", "both"],
)
def test_synthesize_tries_again_with_less(schema: dict[str, Any], expected: object) -> None:
    assert synthesize(schema) == expected


def test_synthesize_prefers_a_full_answer() -> None:
    assert synthesize(obj(a=STRING, b=NULLABLE)) == {"a": "mock", "b": "mock"}


def test_all_attempts_to_synthesize_share_one_limit() -> None:
    def schema(size: int) -> dict[str, Any]:
        names = [f"p{number}" for number in range(size)]
        return {**obj(*names, **dict.fromkeys([*names, "a", "b"], STRING)), **EITHER}

    assert "b" not in str(synthesize(schema(10)))
    with pytest.raises(SynthesisError, match="valid under each of"):
        synthesize(schema(2600))  # Enough steps for one attempt, but not for two.


def test_synthesize_ends_recursive_schemas() -> None:
    this = {"$ref": "#/$defs/Node"}
    children = {"type": "array", "items": this}
    node = obj("next", "children", next={"anyOf": [this, NULL]}, children=children)
    schema: dict[str, Any] = {**this, "$defs": {"Node": node}}
    Draft202012Validator(schema).validate(synthesize(schema))


@pytest.mark.parametrize(
    "schema",
    [
        {**STRING, "pattern": "^z+$"},
        {**STRING, "minLength": 10**12},
        {"type": "array", "minItems": 10**9},
        {"$ref": "#/$defs/N", "$defs": {"N": obj("n", n={"$ref": "#/$defs/N"})}},
        {"properties": []},
        {"not": {}},
        {**INTEGER, "minimum": 2, "maximum": 1},
    ],
    ids=["pattern", "long-text", "long-array", "endless", "malformed", "nothing", "empty-range"],
)
def test_synthesize_gives_up_quickly(schema: dict[str, Any]) -> None:
    started = time.monotonic()
    with pytest.raises(SynthesisError):
        synthesize(schema)
    assert time.monotonic() - started < 10


@pytest.mark.parametrize("kind", ["integer", "number"])
def test_synthesize_finds_a_number_whenever_there_is_one(kind: str) -> None:
    bounds = [None, -7, -0.05, 0, 0.05, 3.2, 7]
    keywords = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf")
    grid = [i / 4 for i in range(-60, 61)] + [-0.06, -0.01, 0.01, 0.06, 3.1, 3.3, 6.9]
    for values in itertools.product(bounds, bounds, bounds, bounds, [None, 5, 0.25]):
        limits = {k: v for k, v in zip(keywords, values, strict=True) if v is not None}
        schema: dict[str, Any] = {"type": kind, **limits}
        try:
            synthesize(schema)  # Checks its own answer.
        except SynthesisError:
            validator = Draft202012Validator(schema)
            assert not any(validator.is_valid(number) for number in grid), schema


# -- agents ------------------------------------------------------------------------------


@pytest.mark.parametrize("transport", ["stdio", "http"])
async def test_langgraph_agent_runs_against_the_mock(transport: str, http_mock_url: str) -> None:
    client: Any = pytest.importorskip("langchain_mcp_adapters.client")
    graphs: Any = pytest.importorskip("langgraph.graph")
    prebuilt: Any = pytest.importorskip("langgraph.prebuilt")
    messages: Any = pytest.importorskip("langchain_core.messages")

    server: dict[str, Any] = {"transport": "streamable_http", "url": http_mock_url}
    if transport == "stdio":
        server = {"transport": "stdio", "command": MCP_UNDERSTUDY, "args": ["mock", str(EXAMPLE)]}
    tools = await client.MultiServerMCPClient({"weather": server}).get_tools()

    graph = graphs.StateGraph(graphs.MessagesState)
    graph.add_node("tools", prebuilt.ToolNode(tools))
    graph.set_entry_point("tools")
    graph.set_finish_point("tools")
    request = {"name": "get_forecast", "args": {"city": "London", "days": 2}, "id": "1"}
    state = {"messages": [messages.AIMessage("", tool_calls=[request])]}
    answer = (await graph.compile().ainvoke(state))["messages"][-1]
    assert "London, GB" in str(answer.content)


@pytest.mark.parametrize(
    ("schema", "value", "expected"),
    [
        ({"type": "string"}, "x", True),
        ({"type": "string"}, 1, False),
        ({"type": "nonsense"}, 1, True),  # A schema that cannot be used rules nothing out.
    ],
)
def test_whether_a_value_fits_a_schema(schema: dict[str, Any], value: Any, expected: bool) -> None:
    assert fits_schema(schema, value) is expected
