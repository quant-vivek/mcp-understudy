"""Replaying recorded calls: what counts as a change in the shape of a result."""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING, Any

import pytest

from helpers import INTEGER, MCP_UNDERSTUDY, NULL, SERVER_SCRIPT, STRING, contract, obj, tool
from mcp_understudy import Change, ChangeKind, Contract, Severity, _sdk, recorder, save_contract
from mcp_understudy.models import ToolCall, ToolResponse
from mcp_understudy.recorder import (
    CallFailure,
    CallSkipped,
    RecordError,
    StdioTarget,
    record_contract,
    replay_contract,
)
from mcp_understudy.replay import diff_replay

if TYPE_CHECKING:
    from pathlib import Path

BREAKING, WARNING = Severity.BREAKING, Severity.WARNING


def text(value: object) -> dict[str, Any]:
    return {"type": "text", "text": value if isinstance(value, str) else json.dumps(value)}


def answer(*content: dict[str, Any], **fields: Any) -> dict[str, Any]:
    return {"content": list(content), **fields}


def diff(
    before: dict[str, Any],
    after: dict[str, Any] | CallFailure,
    schema: Any = None,
    **arguments: Any,
) -> list[Change]:
    """Compare two answers to the same call."""
    baseline = contract(
        tools=[tool(outputSchema=schema)],
        samples=[{"tool": "t", "arguments": arguments, "response": before}],
    )
    outcome = after if isinstance(after, CallFailure) else ToolResponse.model_validate(after)
    return diff_replay(baseline, [outcome])


def grade(before: object, after: object, schema: Any = None) -> list[tuple[Severity, str, str]]:
    """Compare two structured results: severity, path within the result, and message."""
    changes = diff(answer(structuredContent=before), answer(structuredContent=after), schema)
    root = "samples[0].structuredContent"
    assert all(change.path.startswith(root) for change in changes)
    return [(change.severity, change.path[len(root) :], change.message) for change in changes]


# -- structured results ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ({"at": "2026-01-01", "high": 8}, {"at": "2027-01-01", "high": 9.5}),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}),
        ({"days": [1]}, {"days": [1, 2, 3]}),
        ({"days": [{"a": 1}]}, {"days": []}),
        ({"days": []}, {"days": [{"a": 1}]}),
        ({"a": None}, {"a": None}),
        ({"mixed": [1, "a", None]}, {"mixed": ["b"]}),
        # A field that only some items had was never one to rely on.
        ({"days": [{"a": 1, "note": "x"}, {"a": 2}]}, {"days": [{"a": 3}]}),
    ],
)
def test_other_values_of_the_same_shape_are_not_drift(before: object, after: object) -> None:
    assert grade(before, after) == []


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        ({"a": 1, "b": 1}, {"a": 1}, (BREAKING, ".b", "field removed")),
        ({"a": 1}, {"a": 1, "b": 1}, (WARNING, ".b", "field added")),
        ({"a": 1}, {"a": "1"}, (BREAKING, ".a", "value is now string")),
        ({"a": 1}, {"a": True}, (BREAKING, ".a", "value is now boolean")),
        ({"a": {}}, {"a": []}, (BREAKING, ".a", "value is now array")),
        ({"a": 1}, {"a": None}, (BREAKING, ".a", "value is now null")),
        ({"a": None}, {"a": 1}, (BREAKING, ".a", "value is now number")),
        ({"a": {"b": {"c": 1}}}, {"a": {"b": {}}}, (BREAKING, ".a.b.c", "field removed")),
        ([1], {"a": 1}, (BREAKING, "", "value is now object")),
        # Items of a list are compared together, whatever their number and order.
        ([1, 2], [1, "2"], (BREAKING, "[]", "value is now number | string")),
        ([{"a": 1}, {"a": 2}], [{"b": 1, "a": 1}], (WARNING, "[].b", "field added")),
        ([{"a": 1}], [{"a": 1}, {}], (BREAKING, "[].a", "field missing from some items")),
        ([{"a": 1}], [{}, {}], (BREAKING, "[].a", "field removed")),
        ([{"a": [1]}, {"a": []}], [{"a": ["1"]}], (BREAKING, "[].a[]", "value is now string")),
    ],
)
def test_changed_shapes(before: object, after: object, expected: tuple[Severity, str, str]) -> None:
    assert grade(before, after) == [expected]


@pytest.mark.parametrize(
    ("before", "after", "schema", "severity"),
    [
        # What the output schema spells out is no surprise, and one sample proves little.
        (1, None, {"anyOf": [INTEGER, NULL]}, WARNING),
        (None, 1, {"type": ["integer", "null"]}, WARNING),
        (None, 1.5, {"$ref": "#/$defs/N"}, WARNING),
        (1, "1", {"anyOf": [INTEGER, STRING]}, WARNING),
        (1, None, INTEGER, BREAKING),
        # A schema that allows anything has not told the consumer to expect this.
        (1, None, {}, BREAKING),
        (1, None, {"type": 7}, BREAKING),
    ],
)
def test_types_that_the_output_schema_declares(
    before: object, after: object, schema: Any, severity: Severity
) -> None:
    root = {**obj(x=schema), "$defs": {"N": {"type": ["number", "null"]}}}
    assert [found[0] for found in grade({"x": before}, {"x": after}, root)] == [severity]
    items = obj(x={"type": "array", "items": schema})
    items["$defs"] = root["$defs"]
    assert [found[0] for found in grade({"x": [before]}, {"x": [after]}, items)] == [severity]


@pytest.mark.parametrize(
    ("schema", "severity"),
    [
        (obj("x", x=INTEGER), BREAKING),
        (obj(x=INTEGER), WARNING),
        (obj(y=INTEGER), BREAKING),
        ({"type": "object", "additionalProperties": INTEGER}, WARNING),
        # What an untyped `dict` turns into. It says nothing about the fields.
        ({"type": "object", "additionalProperties": True}, BREAKING),
        (None, BREAKING),
    ],
)
def test_fields_that_the_output_schema_declares_optional(schema: Any, severity: Severity) -> None:
    assert grade({"x": 1}, {}, schema) == [(severity, ".x", "field removed")]


def test_a_schema_that_never_ends_counts_as_none() -> None:
    schema = obj(x={"anyOf": [{"$ref": "#/properties/x"}, NULL]})
    assert grade({"x": 1}, {"x": None}, schema) == [(BREAKING, ".x", "value is now null")]


def test_deeply_nested_results_do_not_crash() -> None:
    deep = '{"a":' * 600 + "1" + "}" * 600
    before, after = answer(text(deep)), answer(text(deep.replace("1", '"1"')))
    (change,) = diff(before, after)
    assert (change.severity, change.message) == (WARNING, "result is too deeply nested to compare")
    beyond_parsing = "[" * 200_000
    assert diff(answer(text(beyond_parsing)), answer(text(beyond_parsing))) == []


# -- failures and content ----------------------------------------------------------------


def test_a_call_that_stops_working_is_breaking() -> None:
    for after in (answer(text("no such city"), isError=True), CallFailure("no such city")):
        (change,) = diff(answer(text("fine"), structuredContent={"a": 1}), after)
        assert change.severity is BREAKING
        assert change.kind is ChangeKind.BEHAVIOUR
        assert (change.subject, change.name, change.path) == ("tool", "t", "samples[0]")
        assert change.message.startswith("call now ")
        assert change.after == "no such city"


def test_a_call_that_starts_working_is_a_warning() -> None:
    (change,) = diff(answer(text("bad"), isError=True), answer(structuredContent={"a": 1}))
    assert (change.severity, change.path) == (WARNING, "samples[0]")
    assert change.message == "call used to fail, and now works"


def test_a_protocol_error_is_breaking_even_if_the_call_used_to_fail() -> None:
    # An agent sees the error of a tool. A protocol error it may not survive.
    (change,) = diff(answer(text("bad"), isError=True), CallFailure("bad"))
    assert change.severity is BREAKING
    failed = answer(text("bad"), isError=True)
    assert diff(failed, answer(text("worse"), isError=True)) == []


def test_structured_content_that_comes_or_goes() -> None:
    plain, structured = answer(text({"a": 1})), answer(text({"a": 1}), structuredContent={"a": 1})
    (gone,) = diff(structured, plain)
    assert (gone.severity, gone.message) == (BREAKING, "structured content removed")
    (new,) = diff(plain, structured)
    assert (new.severity, new.message) == (WARNING, "structured content added")
    assert gone.path == new.path == "samples[0].structuredContent"


def test_kinds_of_content() -> None:
    image = {"type": "image", "data": "", "mimeType": "image/png"}
    (change,) = diff(answer(text("a")), answer(image, text("b"), text("c")))
    assert (change.severity, change.path) == (WARNING, "samples[0].content")
    assert (change.before, change.after) == ("text", "image, text")
    assert diff(answer(text("a"), image), answer(image, text("b"), text("c"))) == []
    # A result that is all gone counts, but not the blocks of an empty structured list.
    assert [change.severity for change in diff(answer(text("a")), answer())] == [WARNING]
    full = answer(text("a"), structuredContent={"result": ["a"]})
    assert diff(full, answer(structuredContent={"result": []})) == []


def test_text_is_compared_when_it_is_json_on_both_sides() -> None:
    (change,) = diff(answer(text({"a": 1, "b": 1})), answer(text({"a": 1})))
    assert (change.severity, change.path) == (BREAKING, "samples[0].content[].text.b")
    # Servers send a list as one block for each item.
    assert diff(answer(text({"a": 1})), answer(text({"a": 1}), text({"a": 2}))) == []
    for before, after in (("3", '"3"'), ({"a": 1}, "sorry"), ("sorry", {"a": 1}), ("{", "[1]")):
        assert diff(answer(text(before)), answer(text(after))) == []


def test_text_is_not_compared_next_to_structured_content() -> None:
    before = answer(text({"a": 1}), structuredContent={"a": 1})
    assert diff(before, answer(text({"b": 1}), structuredContent={"a": 1})) == []


# -- telling samples apart, without giving them away -------------------------------------


def test_each_finding_names_its_sample() -> None:
    baseline = contract(
        tools=[tool("a"), tool("gone")],
        samples=[
            {"tool": "gone", "response": answer(structuredContent={"x": 1})},
            {"tool": "a", "arguments": {"n": 1}, "response": answer(structuredContent={"x": 1})},
            {"tool": "a", "arguments": {"n": 2}, "response": answer(structuredContent={"x": 1})},
        ],
    )
    changed = ToolResponse(structured_content={})
    paths = [change.path for change in diff_replay(baseline, [None, changed, changed])]
    assert paths == ["samples[1].structuredContent.x", "samples[2].structuredContent.x"]


def test_findings_do_not_repeat_arguments_or_results() -> None:
    arguments = {"who": {"name": "do-not-show", "ids": [4711123]}, "n": 1}
    message = "nobody is called 'do-not-show' (4711123), try 1"
    for after in (answer(text(message), isError=True), CallFailure(message)):
        (change,) = diff(answer(text("ok")), after, **arguments)
        assert change.after == "nobody is called '…' (…), try 1"
    before, now = {"a": "do-not-show", "b": 1}, {"a": 1, "c": "do-not-show"}
    changes = diff(answer(structuredContent=before), answer(structuredContent=now))
    assert len(changes) == 3
    assert "do-not-show" not in str(changes)


# -- running the calls -------------------------------------------------------------------

LOCAL = StdioTarget(sys.executable, (str(SERVER_SCRIPT),))

FAULTY_SERVER = """
import asyncio, os
from mcp_understudy import _sdk

TOOLS = [{"name": name, "inputSchema": {"type": "object"}} for name in ("refuse", "crash", "ok")]

async def list_tools(params):
    return _sdk.build_result("tools/list", {"tools": TOOLS})

async def call_tool(params):
    if params["name"] == "refuse":
        raise _sdk.protocol_error(-32000, "not today")
    if params["name"] == "crash":
        os._exit(1)
    return _sdk.build_result("tools/call", {"content": [{"type": "text", "text": "ok"}]})

handlers = {"tools/list": list_tools, "tools/call": call_tool}
server = _sdk.create_server(
    name="faulty", version="1", title=None, instructions=None, handlers=handlers
)
asyncio.run(_sdk.serve_stdio(server))
"""
FAULTY = StdioTarget(sys.executable, ("-c", FAULTY_SERVER))


def _samples(*names: str) -> Contract:
    samples = [{"tool": name, "response": answer(text("ok"))} for name in names]
    return contract(tools=[tool(name) for name in names], samples=samples)


async def test_an_unchanged_server_replays_without_changes() -> None:
    calls = [ToolCall(tool="forecast", arguments={"city": "Oslo"}), ToolCall(tool="fail")]
    baseline = await record_contract(LOCAL, calls=calls)
    current, outcomes = await replay_contract(LOCAL, baseline, replay_all=True)
    assert current.tools == baseline.tools
    assert outcomes == [sample.response for sample in baseline.samples]
    assert diff_replay(baseline, outcomes) == []


async def test_a_changed_result_behind_the_same_declaration(tmp_path: Path) -> None:
    baseline = await record_contract(
        LOCAL, calls=[ToolCall(tool="forecast", arguments={"city": "Oslo"})]
    )
    data = baseline.model_dump(by_alias=True)
    data["samples"][0]["response"]["structuredContent"] = {"city": "Oslo", "temperature": None}
    path = tmp_path / "changed.json"
    save_contract(Contract.model_validate(data), path)

    target = StdioTarget(MCP_UNDERSTUDY, ("mock", str(path)))
    current, outcomes = await replay_contract(target, baseline)
    assert current.tools == baseline.tools
    found = [(change.severity, change.path) for change in diff_replay(baseline, outcomes)]
    assert found == [
        (BREAKING, "samples[0].structuredContent.day"),
        (WARNING, "samples[0].structuredContent.temperature"),  # It may be null.
    ]


@pytest.mark.parametrize(
    ("recorded", "now", "runs"),
    [
        ({"readOnlyHint": True}, {"readOnlyHint": True}, True),
        # Neither an edited contract nor the server alone can declare a call safe.
        ({"readOnlyHint": True}, {"readOnlyHint": False}, False),
        ({"readOnlyHint": False}, {"readOnlyHint": True}, False),
        ({"readOnlyHint": True}, None, False),
        (None, {"readOnlyHint": True}, False),
        ({"destructiveHint": False, "idempotentHint": True}, {"destructiveHint": False}, False),
        (None, None, False),
    ],
)
async def test_only_calls_to_read_only_tools_are_repeated(
    tmp_path: Path, recorded: Any, now: Any, runs: bool
) -> None:
    samples = [{"tool": "t", "response": answer(text("ok"))}]
    path = tmp_path / "now.json"
    save_contract(contract(tools=[tool(annotations=now)], samples=samples), path)
    baseline = contract(tools=[tool(annotations=recorded)], samples=samples)
    target = StdioTarget(MCP_UNDERSTUDY, ("mock", str(path)))
    _, (outcome,) = await replay_contract(target, baseline)
    assert isinstance(outcome, ToolResponse if runs else CallSkipped)
    assert diff_replay(baseline, [outcome]) == []


async def test_replay_goes_on_after_a_protocol_error_and_skips_missing_tools() -> None:
    _, outcomes = await replay_contract(FAULTY, _samples("refuse", "gone", "ok"), replay_all=True)
    failure, skipped, fine = outcomes
    assert failure == CallFailure("not today")
    assert skipped is None
    assert isinstance(fine, ToolResponse)


async def test_recording_still_stops_at_a_protocol_error() -> None:
    with pytest.raises(RecordError, match="calling refuse failed: not today"):
        await record_contract(FAULTY, calls=[ToolCall(tool="refuse")])


async def test_a_server_that_goes_away_is_not_a_finding() -> None:
    with pytest.raises(RecordError, match="calling crash failed: Connection closed"):
        await replay_contract(FAULTY, _samples("crash", "ok"), replay_all=True)


async def test_unusable_answers_are_failures_of_the_call() -> None:
    class Connection:
        async def request(self, _method: str, params: dict[str, Any]) -> dict[str, Any]:
            if params["name"] == "asks":
                return {"resultType": "input_required"}
            return {"content": "not a list"}

        async def list_tools_for_calling(self) -> None:
            pass

    connection: Any = Connection()
    names = {"asks", "malformed"}
    baseline = _samples(*sorted(names))
    asks, malformed = await recorder._replay(connection, baseline.samples, names, names)
    assert isinstance(asks, CallFailure)
    assert "user input" in asks.message
    assert isinstance(malformed, CallFailure)
    assert "content" in malformed.message


def test_connection_closed_is_told_apart_from_server_errors() -> None:
    # Servers use the same code for errors of their own.
    assert _sdk.is_connection_closed(_sdk.protocol_error(-32000, "Connection closed"))
    assert not _sdk.is_connection_closed(_sdk.protocol_error(-32000, "not today"))
