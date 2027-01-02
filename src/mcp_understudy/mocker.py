"""Serve a contract as a local MCP server, so that agents can be tested offline.

A call that matches a recorded sample gets the golden response. Any other valid call gets a
synthetic response that satisfies the tool's output schema, marked with ``SYNTHETIC_KEY`` in
its ``_meta``. Calls with invalid arguments fail as they would on a real server.

In strict mode nothing is made up: whatever was not recorded gets an error instead.
"""

from __future__ import annotations

import itertools
import json
import logging
import math
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING, Any, Final

import anyio
import uvicorn
from jsonschema import exceptions as jsonschema_exceptions
from jsonschema import validators
from pydantic import ValidationError
from referencing import Registry
from referencing.exceptions import Unresolvable
from starlette.applications import Starlette
from starlette.routing import Route

from mcp_understudy import _sdk
from mcp_understudy._schema import (
    MAPS,
    Budget,
    SchemaDocument,
    TooComplexError,
    has_default,
    is_number,
    mapping,
    string_list,
)
from mcp_understudy.models import (
    Contract,
    JsonObject,
    ToolCall,
    ToolContract,
    ToolResponse,
    describe_validation_error,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pydantic import BaseModel, JsonValue

SYNTHETIC_KEY: Final = "mcp-understudy/synthetic"
HTTP_PATH: Final = "/mcp"

# Keywords with values that are data, even if they look like a schema.
_PLAIN_VALUES: Final = frozenset({"enum", "const", "default", "examples"})

# Following references to a default takes a few steps. This stops a hostile schema.
_MAX_LOOKUP_STEPS: Final = 1_000

_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})

logger = logging.getLogger(__name__)


class MockError(RuntimeError):
    """The contract cannot be served."""


@dataclass(frozen=True)
class Override:
    """How to answer one call, in place of what the contract says."""

    response: ToolResponse | None
    """``None`` keeps the usual answer, and changes only the delay."""
    delay_seconds: float = 0


class MockServer:
    """Answers MCP requests from a contract.

    Everything that can be prepared is built, and so checked, when the object is created. A
    contract that cannot be served fails there and not in the middle of an agent's test run.

    With ``strict``, requests that have no recorded answer get an error, not a made-up answer.

    ``on_call`` is told about each tool call before it is checked, and may override the answer.
    """

    def __init__(
        self,
        contract: Contract,
        *,
        strict: bool = False,
        on_call: Callable[[ToolCall], Override | None] | None = None,
    ) -> None:
        self._contract = contract
        self._strict = strict
        self._on_call = on_call
        self._tools = {tool.name: _MockTool(tool, strict=strict) for tool in contract.tools}
        try:
            self._samples = {
                sample.key: build_response(sample.response) for sample in contract.samples
            }
            self._delays = {sample.key: sample.delay_seconds for sample in contract.samples}
            self._listings = {
                method: _sdk.build_unchanged(method, {key: [_dump(item) for item in items]})
                for method, key, items in (
                    ("tools/list", "tools", contract.tools),
                    ("resources/list", "resources", contract.resources),
                    ("resources/templates/list", "resourceTemplates", contract.resource_templates),
                    ("prompts/list", "prompts", contract.prompts),
                )
            }
        except ValidationError as error:
            raise MockError(
                f"the contract does not fit the installed MCP SDK ({_sdk.SDK_VERSION}):\n"
                f"{describe_validation_error(error)}"
            ) from error
        self._resource_types = {
            _sdk.received_uri(item.uri): item.mime_type for item in contract.resources
        }

    def build(self) -> Any:  # noqa: ANN401
        """Create the SDK server that serves this contract."""
        server = self._contract.server
        handlers: dict[str, _sdk.Handler] = {}
        if self._contract.tools:
            handlers |= {"tools/list": self._listing("tools/list"), "tools/call": self._call_tool}
        if self._contract.resources or self._contract.resource_templates:
            handlers |= {
                "resources/list": self._listing("resources/list"),
                "resources/templates/list": self._listing("resources/templates/list"),
                "resources/read": self._read_resource,
            }
        if self._contract.prompts:
            handlers |= {
                "prompts/list": self._listing("prompts/list"),
                "prompts/get": self._get_prompt,
            }
        return _sdk.create_server(
            name=server.name,
            version=server.version,
            title=server.title,
            instructions=server.instructions,
            handlers=handlers,
        )

    def _listing(self, method: str) -> _sdk.Handler:
        async def handle(_params: JsonObject) -> Any:  # noqa: ANN401
            return self._listings[method]

        return handle

    async def _call_tool(self, params: JsonObject) -> Any:  # noqa: ANN401
        call = ToolCall(tool=str(params["name"]), arguments=mapping(params, "arguments"))
        override = self._on_call(call) if self._on_call else None
        tool = self._tools.get(call.tool)
        if tool is None:
            raise _sdk.protocol_error(_sdk.INVALID_PARAMS, f"Unknown tool: {call.tool}")
        answer, delay = self._samples.get(call.key), self._delays.get(call.key)
        if override is not None:
            delay = override.delay_seconds
            if override.response is not None:
                answer = build_response(override.response)
        if delay:
            await _wait(call, delay)
        if answer is not None:
            return answer
        return _sdk.build_result("tools/call", tool.respond(call.arguments))

    async def _read_resource(self, params: JsonObject) -> Any:  # noqa: ANN401
        uri = str(params["uri"])
        # Matching the fixed start of a template is enough to tell a plausible URI from a typo.
        types = {
            template.mime_type
            for template in self._contract.resource_templates
            if uri.startswith(template.uri_template.partition("{")[0])
        }
        if uri in self._resource_types:
            types = {self._resource_types[uri]}
        if not types:
            raise _sdk.protocol_error(_sdk.INVALID_PARAMS, f"Unknown resource: {uri}")
        if self._strict:
            raise _never_recorded(f"contents of {uri}")
        logger.warning("resource %s: contents are not recorded, returning a placeholder", uri)
        contents: JsonObject = {"uri": uri, "text": f"[mcp-understudy mock] contents of {uri}"}
        if len(types) == 1 and (mime_type := types.pop()) is not None:
            contents["mimeType"] = mime_type
        return _sdk.build_result(
            "resources/read", {"contents": [contents], "_meta": {SYNTHETIC_KEY: True}}
        )

    async def _get_prompt(self, params: JsonObject) -> Any:  # noqa: ANN401
        name = str(params["name"])
        prompt = next((prompt for prompt in self._contract.prompts if prompt.name == name), None)
        if prompt is None:
            raise _sdk.protocol_error(_sdk.INVALID_PARAMS, f"Unknown prompt: {name}")
        arguments = mapping(params, "arguments")
        required = [argument.name for argument in prompt.arguments or [] if argument.is_required]
        if missing := [argument for argument in required if argument not in arguments]:
            message = f"Missing required arguments: {', '.join(missing)}"
            raise _sdk.protocol_error(_sdk.INVALID_PARAMS, message)
        if self._strict:
            raise _never_recorded(f"messages of prompt {name}")
        logger.warning("prompt %s: messages are not recorded, returning a placeholder", name)
        text = f"[mcp-understudy mock] prompt {name} {json.dumps(arguments, ensure_ascii=False)}"
        message_data: JsonObject = {"role": "user", "content": {"type": "text", "text": text}}
        return _sdk.build_result(
            "prompts/get", {"messages": [message_data], "_meta": {SYNTHETIC_KEY: True}}
        )


async def serve_stdio(contract: Contract, *, strict: bool = False) -> None:
    """Serve a contract over this process's stdin and stdout until the client disconnects."""
    await _sdk.serve_stdio(MockServer(contract, strict=strict).build())


def create_http_app(
    contract: Contract,
    *,
    local_only: bool = True,
    strict: bool = False,
    on_call: Callable[[ToolCall], Override | None] | None = None,
) -> Starlette:
    """Create an ASGI app that serves a contract over Streamable HTTP at ``HTTP_PATH``.

    With ``local_only``, requests must be addressed to this machine by its loopback name.
    ``on_call`` is the one of ``MockServer``.
    """
    server = MockServer(contract, strict=strict, on_call=on_call).build()
    endpoint = _sdk.HttpEndpoint(server, local_only=local_only)
    return Starlette(
        routes=[Route(HTTP_PATH, endpoint=endpoint)], lifespan=lambda _app: endpoint.run()
    )


async def serve_http(contract: Contract, *, host: str, port: int, strict: bool = False) -> None:
    """Serve a contract over Streamable HTTP until interrupted."""
    app = create_http_app(contract, local_only=host in _LOOPBACK_HOSTS, strict=strict)
    config = uvicorn.Config(app, host=host, port=port, log_level="warning")
    await uvicorn.Server(config).serve()


# --------------------------------------------------------------------------------------
# Responses to calls that were not recorded
# --------------------------------------------------------------------------------------


class _MockTool:
    def __init__(self, tool: ToolContract, *, strict: bool) -> None:
        self._name = tool.name
        self._input_errors = _validator(tool.input_schema)
        self._input_errors_with_defaults = _validator(tool.input_schema, apply_defaults=True)
        self._fallback_kind = "an error" if strict else "a synthetic one"
        self._fallback = self._refusal() if strict else self._synthesize(tool.output_schema)

    def respond(self, arguments: JsonObject) -> JsonObject:
        """Answer a call that has no golden response."""
        if problem := next(self._input_errors(arguments), None):
            if serious := next(self._input_errors_with_defaults(arguments), None):
                return error_result(f"Input validation error: {serious}")
            logger.warning(
                "tool %s: accepting a call although %s, because it has a default. "
                "Some servers reject such calls",
                self._name,
                problem,
            )
        logger.warning(
            "tool %s: no recorded response for %s, returning %s",
            self._name,
            json.dumps(arguments, ensure_ascii=False),
            self._fallback_kind,
        )
        return self._fallback

    def _refusal(self) -> JsonObject:
        return error_result(
            f"[mcp-understudy mock] no response was recorded for {self._name} with these "
            "arguments. Add the call to a seed file and record again."
        )

    def _synthesize(self, schema: JsonObject | None) -> JsonObject:
        if schema is None:
            text = (
                f"[mcp-understudy mock] {self._name} has no recorded response for these arguments"
            )
            return {"content": [{"type": "text", "text": text}], "_meta": {SYNTHETIC_KEY: True}}
        try:
            value = synthesize(schema)
        except SynthesisError as error:
            return error_result(
                f"[mcp-understudy mock] cannot make up a response for {self._name} ({error}). "
                "Record a sample call with these arguments instead."
            )
        result: JsonObject = {
            "content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            "_meta": {SYNTHETIC_KEY: True},
        }
        if isinstance(value, dict) or _sdk.IS_V2:
            result["structuredContent"] = value
        return result


async def _wait(call: ToolCall, delay: float) -> None:
    """Hold back the answer to a call, and log it, so that a test can show what happened when."""
    arguments = json.dumps(call.arguments, ensure_ascii=False)
    # The id tells calls with the same arguments apart.
    request = f"tool {call.tool}, request {json.dumps(_sdk.request_id.get())}"
    logger.info("%s: waiting %gs before answering %s", request, delay, arguments)
    try:
        await anyio.sleep(delay)
    except anyio.get_cancelled_exc_class():
        logger.info("%s: not answering %s, cancelled or disconnected", request, arguments)
        raise
    logger.info("%s: answering %s after %gs", request, arguments, delay)


def build_response(response: ToolResponse) -> Any:  # noqa: ANN401
    """The SDK's result for a response, which the client gets just as it is.

    Raises:
        ValidationError: It is not a tool result for the installed SDK.
    """
    return _sdk.build_unchanged("tools/call", _dump(response))


def structured_result(value: JsonValue) -> JsonObject:
    """A tool result with structured content, and the same as text for clients that need that."""
    text = json.dumps(value, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "structuredContent": value}


def error_result(message: str) -> JsonObject:
    """The result of a tool that failed."""
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _never_recorded(subject: str) -> Exception:
    """Log and build the error for a request that strict mode has no answer to."""
    logger.warning("%s are never recorded, returning an error", subject)
    message = f"[mcp-understudy mock] {subject} are never recorded, and strict mode makes none up"
    return _sdk.protocol_error(_sdk.INTERNAL_ERROR, message)


def _dump(model: BaseModel) -> JsonObject:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


def fits_schema(schema: JsonObject, value: JsonValue) -> bool:
    """Whether a value fits a schema, as far as the mock can check that."""
    return next(_validator(schema)(value), None) is None


def _validator(
    schema: JsonObject, *, apply_defaults: bool = False
) -> Callable[[JsonValue], Iterator[str]]:
    """A function that yields what is wrong with a value.

    With ``apply_defaults``, a required property may be missing if it has a default.

    It yields nothing if the schema itself cannot be used: a real server with a faulty schema
    still answers calls. Remote references are never fetched, since the mock is for offline use.
    """
    patterns = {pattern for pattern in _patterns(schema) if not _is_readable(pattern)}
    if patterns:
        # Most of these are valid in JavaScript, such as "\\p{L}", so the real server can use them.
        names = ", ".join(sorted(patterns))
        logger.warning("not checking patterns that Python cannot read: %s", names)
        loose = _Loosener(schema, patterns).loosen(schema)
        schema = loose if isinstance(loose, dict) else {}
    return _strict_validator(schema, apply_defaults=apply_defaults)


def _strict_validator(
    schema: JsonObject, *, apply_defaults: bool
) -> Callable[[JsonValue], Iterator[str]]:
    validator_class = validators.validator_for(schema, default=validators.Draft202012Validator)
    try:
        validator_class.check_schema(schema)
    except jsonschema_exceptions.SchemaError as error:
        logger.warning("not validating against an invalid schema: %s", error.message)
        return lambda _value: iter(())
    if apply_defaults and (check := validator_class.VALIDATORS.get("required")) is not None:
        checks = {"required": _without_defaults(check, schema)}
        validator_class = validators.extend(validator_class, checks)  # type: ignore[no-untyped-call]
    validator = validator_class(schema, registry=Registry())

    def problems(value: JsonValue) -> Iterator[str]:
        try:
            for error in validator.iter_errors(value):
                yield f"{error.json_path}: {error.message}"
        except (Unresolvable, RecursionError) as error:
            logger.warning("not validating against an unusable schema: %s", error)

    return problems


def _patterns(value: JsonValue, *, is_map: bool = False, only_names: bool = False) -> Iterator[str]:
    """Every regular expression in a schema, or only those for the names of properties."""
    if isinstance(value, list):
        for item in value:
            yield from _patterns(item, only_names=only_names)
    if not isinstance(value, dict):
        return
    if not is_map:
        if isinstance(pattern := value.get("pattern"), str) and not only_names:
            yield pattern
        yield from mapping(value, "patternProperties")
    for key, item in value.items():
        if is_map or key not in _PLAIN_VALUES:
            is_inner_map = not is_map and key in MAPS
            yield from _patterns(item, is_map=is_inner_map, only_names=only_names)


class _Loosener:
    """Makes a schema accept everything that it might accept, whatever its unreadable patterns mean.

    Leaving out a pattern accepts more, but not if it stands where a match makes a value invalid,
    or is counted. There, the whole keyword is left out.
    """

    def __init__(self, root: JsonObject, patterns: set[str]) -> None:
        self._patterns = patterns
        self._has_unclear_names = any(
            pattern in patterns for pattern in _patterns(root, only_names=True)
        )

    def _is_unclear(self, *parts: JsonValue) -> bool:
        """Whether a part depends on such a pattern, or may do so through another keyword."""
        through = ["$ref", *(["unevaluatedProperties"] if self._has_unclear_names else [])]
        return any(
            any(keyword in json.dumps(part) for keyword in through)
            or not self._patterns.isdisjoint(_patterns(part))
            for part in parts
        )

    def loosen(self, value: JsonValue, *, is_map: bool = False) -> JsonValue:
        if isinstance(value, list):
            return [self.loosen(item) for item in value]
        if not isinstance(value, dict):
            return value
        if is_map:
            return {name: self.loosen(item) for name, item in value.items()}

        node = dict(value)
        if node.get("pattern") in self._patterns:
            del node["pattern"]
        for group in (("not",), ("if", "then", "else"), ("contains", "minContains", "maxContains")):
            if group[0] in node and self._is_unclear(node[group[0]]):
                for keyword in group:
                    node.pop(keyword, None)
                node.pop("unevaluatedItems", None)
        if "oneOf" in node and self._is_unclear(node["oneOf"]):
            options = node.pop("oneOf")
            node.setdefault("anyOf", options)
        if self._has_unclear_names:
            node.pop("unevaluatedProperties", None)
        named = mapping(node, "patternProperties")
        if unclear := [named[pattern] for pattern in named if pattern in self._patterns]:
            node["patternProperties"] = {
                pattern: item for pattern, item in named.items() if pattern not in self._patterns
            }
            if "additionalProperties" in node:
                node["additionalProperties"] = {"anyOf": [node["additionalProperties"], *unclear]}
        return {
            key: item if key in _PLAIN_VALUES else self.loosen(item, is_map=key in MAPS)
            for key, item in node.items()
        }


def _is_readable(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except (re.error, OverflowError, RecursionError):
        return False
    return True


def _without_defaults(check: Callable[..., Any], root: JsonObject) -> Callable[..., Any]:
    """The check of the ``required`` keyword, for only those properties that have no default."""
    budget = Budget(0)
    document = SchemaDocument(root, budget)

    def is_needed(schema: Any, name: str) -> bool:  # noqa: ANN401
        budget.refill(_MAX_LOOKUP_STEPS)
        try:
            return not has_default(document, schema, name)
        except (TooComplexError, RecursionError):
            return True

    def required(validator: Any, names: Any, instance: Any, schema: Any) -> Any:  # noqa: ANN401
        needed = [name for name in names if name in instance or is_needed(schema, name)]
        return check(validator, needed, instance, schema)

    return required


# --------------------------------------------------------------------------------------
# Making up values
# --------------------------------------------------------------------------------------

_MAX_STEPS: Final = 10_000
_MAX_OPTIONAL_DEPTH: Final = 4
_MAX_TEXT: Final = 100_000

_TEXT_BY_FORMAT: Final = {
    "date-time": "2025-01-01T00:00:00Z",
    "date": "2025-01-01",
    "time": "00:00:00Z",
    "duration": "P1D",
    "email": "user@example.com",
    "hostname": "example.com",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
    "uri": "https://example.com/",
    "uri-reference": "/",
    "url": "https://example.com/",
    "uuid": "00000000-0000-4000-8000-000000000000",
}


class SynthesisError(ValueError):
    """No valid value could be made up for a schema."""


def synthesize(schema: JsonObject) -> JsonValue:
    """Make up a value that is valid under a schema. The same schema always gives the same value.

    The first attempt says as much as it can. If rules such as "exactly one of these" or "no error
    text on success" do not allow that, others leave out what is optional, or use ``null``.

    Raises:
        SynthesisError: The schema has a rule this does not know how to satisfy, such as a
            ``pattern``, or it is too complex.
    """
    document = SchemaDocument(schema, Budget(_MAX_STEPS))  # One limit for all attempts.
    problems: list[str] = []
    for prefer_null, only_required in itertools.product((False, True), repeat=2):
        synthesizer = _Synthesizer(document, only_required=only_required, prefer_null=prefer_null)
        try:
            value = synthesizer.value(schema, depth=0)
        except SynthesisError as error:
            problems.append(str(error))
        except (TooComplexError, RecursionError):
            problems.append("its output schema is too complex")
        else:
            problem = next(_validator(schema)(value), None)
            if problem is None:
                return value
            problems.append(problem)
    raise SynthesisError(problems[0])


class _Synthesizer:
    def __init__(self, document: SchemaDocument, *, only_required: bool, prefer_null: bool) -> None:
        self._document = document
        self._only_required = only_required
        self._prefer_null = prefer_null

    def value(self, schema: JsonValue, depth: int) -> JsonValue:
        node = self._document.resolve(schema)
        if node is None:
            raise SynthesisError("its output schema is malformed")
        # Not for the whole result, which would then say nothing at all.
        if self._prefer_null and depth and self._is_nullable(node):
            return None
        # A value the author of the schema chose is more realistic than a made-up one.
        examples = node.get("examples")
        candidates = [*examples] if isinstance(examples, list) else []
        if node.get("default") is not None:
            candidates.append(node["default"])
        for candidate in candidates:
            if self._is_valid(candidate, node):
                return candidate

        branches = self._document.branches(node)
        if depth > _MAX_OPTIONAL_DEPTH:
            # Take the quickest way out of a recursive schema.
            branches.sort(key=lambda branch: branch.get("type") != "null")
        return self._branch_value(branches[0], depth)

    def _is_nullable(self, node: JsonObject) -> bool:
        return any(branch.get("type") == "null" for branch in self._document.branches(node))

    def _is_valid(self, value: JsonValue, node: JsonObject) -> bool:
        definitions = {
            key: item
            for key, item in self._document.root.items()
            if key in ("$defs", "definitions")
        }
        return next(_validator({**definitions, **node})(value), None) is None

    def _branch_value(self, branch: JsonObject, depth: int) -> JsonValue:
        choices = branch.get("enum")
        if isinstance(choices, list) and choices:
            return choices[0]
        match branch.get("type"):
            case "object":
                return self._object(branch, depth)
            case "array":
                return self._array(branch, depth)
            case "integer" | "number" as kind:
                return _number(branch, whole=kind == "integer")
            case "boolean":
                return False
            case "null":
                return None
            case _:
                return _text(branch)

    def _object(self, branch: JsonObject, depth: int) -> JsonObject:
        properties, required = mapping(branch, "properties"), string_list(branch, "required")
        names = list(dict.fromkeys([*properties, *required]))
        if self._only_required or depth > _MAX_OPTIONAL_DEPTH:
            names = [name for name in names if name in required]
        return {
            name: self.value(properties.get(name, True), depth + 1)
            for name in names
            if properties.get(name) is not False
        }

    def _array(self, branch: JsonObject, depth: int) -> list[JsonValue]:
        prefix = branch.get("prefixItems")
        items = [self.value(item, depth + 1) for item in prefix] if isinstance(prefix, list) else []
        minimum, maximum = branch.get("minItems"), branch.get("maxItems")
        # One item shows a consumer more than an empty list does.
        wanted = 0 if items or depth > _MAX_OPTIONAL_DEPTH else 1
        if is_number(minimum):
            wanted = max(wanted, int(minimum))
        if is_number(maximum):
            wanted = min(wanted, int(maximum))
        rest = branch.get("items", True)
        while len(items) < wanted and rest is not False:
            items.append(self.value(rest, depth + 1))
        return items


def _number(branch: JsonObject, *, whole: bool) -> int | float:
    """Zero if the schema allows it, and otherwise a valid number close to a bound."""

    def bound(keyword: str, otherwise: float) -> float:
        value = branch.get(keyword)
        return value if is_number(value) else otherwise

    low, above = bound("minimum", -math.inf), bound("exclusiveMinimum", -math.inf)
    high, below = bound("maximum", math.inf), bound("exclusiveMaximum", math.inf)
    lowest, highest = max(low, above), min(high, below)
    step = bound("multipleOf", 0)
    if whole:
        # The whole multiples of p/q, in lowest terms, are the multiples of p.
        step = Fraction(str(step)).numerator if step else 1

    candidates: list[float] = [0]
    if step:
        if math.isfinite(lowest):
            candidates += [math.ceil(lowest / step) * step, (math.floor(lowest / step) + 1) * step]
        if math.isfinite(highest):
            candidates += [
                math.floor(highest / step) * step,
                (math.ceil(highest / step) - 1) * step,
            ]
    else:
        finite = [value for value in (lowest, highest) if math.isfinite(value)]
        candidates += [*finite, *(value + 1 for value in finite), *(value - 1 for value in finite)]
        candidates.append(sum(finite) / max(len(finite), 1))
    value = next((n for n in candidates if low <= n <= high and above < n < below), 0)
    return int(value) if value == int(value) else value


def _text(branch: JsonObject) -> str:
    known = branch.get("format")
    text = _TEXT_BY_FORMAT.get(known, "mock") if isinstance(known, str) else "mock"
    minimum, maximum = branch.get("minLength"), branch.get("maxLength")
    if is_number(minimum):
        if minimum > _MAX_TEXT:
            raise SynthesisError("its output schema asks for a very long text")
        text = text.ljust(math.ceil(minimum), "x")
    if is_number(maximum):
        text = text[: int(maximum)]
    return text
