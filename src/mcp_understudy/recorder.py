"""Record a live MCP server into a contract."""

from __future__ import annotations

import json
import re
from base64 import b64decode, b64encode
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, TypeAlias, TypeVar
from urllib.parse import quote, unquote, unquote_plus, urlsplit

import yaml
from pydantic import ValidationError

from mcp_understudy import _sdk
from mcp_understudy.models import (
    Contract,
    JsonObject,
    SampleCall,
    SeedFile,
    ServerInfo,
    ToolCall,
    ToolResponse,
    describe_validation_error,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Collection, Mapping, Sequence
    from urllib.parse import SplitResult

    from pydantic import JsonValue

DEFAULT_TIMEOUT: Final = 60.0
"""Seconds to wait for each answer."""

DEFAULT_START_TIMEOUT: Final = 120.0
"""Seconds to wait for the first answer of a command. With npx or uvx, it may download first."""

_MAX_LINE: Final = 200

# A server that never stops handing out cursors would otherwise keep us here forever.
_MAX_PAGES: Final = 1000

# Shorter values are hidden only where they stand alone. They would garble a message otherwise.
_MIN_HIDDEN_ANYWHERE: Final = 8

_T = TypeVar("_T")

_Explain: TypeAlias = Callable[[BaseException], str]
"""Puts an error into words that are safe to show."""


class RecordError(RuntimeError):
    """The server could not be reached, or did not behave like an MCP server."""


@dataclass(frozen=True, slots=True)
class CallFailure:
    """A call that got no usable result at all, not even one that reports an error."""

    message: str


@dataclass(frozen=True, slots=True)
class CallSkipped:
    """A call that was not repeated, because its tool is not marked as read-only."""


ReplayOutcome: TypeAlias = ToolResponse | CallFailure | CallSkipped | None
"""What a sample call gave this time. ``None`` if the server no longer has the tool."""


@dataclass(frozen=True, slots=True)
class StdioTarget:
    """A local server, started as a subprocess.

    The server does not inherit this process's environment, since it may be third-party code.
    Anything it needs beyond basics such as ``PATH`` and ``HOME`` has to be listed in ``env``.
    """

    command: str
    args: Sequence[str] = ()
    env: Mapping[str, str] = field(default_factory=dict, repr=False)
    cwd: str | None = None

    def __str__(self) -> str:
        """The command without its arguments, which may contain credentials."""
        return f"command {self.command!r}"


@dataclass(frozen=True, slots=True)
class HttpTarget:
    """A remote server."""

    url: str = field(repr=False)
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    transport: Literal["http", "sse"] = "http"

    def __str__(self) -> str:
        """The address without the parts that may contain credentials.

        Those are the user info, the query, and the path except for the usual endpoint names.
        """
        parts = split_url(self.url)
        if parts is None or _may_have_credentials_as_host(parts):
            return "the given URL"
        path = re.sub(r"(/(?!(mcp|sse)(/|$))[^/]+)+", "/…", parts.path)
        return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{path}"


Target: TypeAlias = StdioTarget | HttpTarget


async def record_contract(
    target: Target,
    *,
    calls: Sequence[ToolCall] = (),
    timeout: float | None = None,
    protocol_version: str | None = None,
    on_failed_call: Callable[[ToolCall, str], None] | None = None,
) -> Contract:
    """Snapshot what a server declares, and the responses to the given tool calls.

    The calls are really executed, in order. A call that the tool itself reports as failed is
    recorded like any other, because agents have to cope with those too.

    A server can offer other tools to clients of another MCP protocol version. To compare the
    result with an older contract, pass that contract's ``server.protocol_version``. It is used
    as far as the server and the installed SDK support it.

    A call that gets no usable answer at all, such as a protocol error, cannot be recorded. That
    is an error, unless ``on_failed_call`` is given: it then receives the call and the reason, and
    the call is left out.

    ``timeout`` is the number of seconds to wait for each answer. Without it, that is 60, and 120
    for the first answer of a server started by command.

    Raises:
        RecordError: The server could not be reached, broke the protocol, or has no tool with
            the name used in one of the calls.
    """

    async def record(connection: _sdk.Connection, explain: _Explain) -> Contract:
        return await _record(connection, calls, on_failed_call, explain)

    return await _with_connection(
        "record", target, timeout, _needs_handshake(protocol_version), record
    )


async def replay_contract(
    target: Target, baseline: Contract, *, timeout: float | None = None, replay_all: bool = False
) -> tuple[Contract, list[ReplayOutcome]]:
    """Snapshot what a server declares, and execute the sample calls of a contract again.

    The calls are really executed, in order, but only those to tools that are marked as read-only
    both in the contract and by the server now. With ``replay_all``, every call is executed, side
    effects included.

    The outcomes are in the order of the samples. A call that fails does not stop the others.
    ``timeout`` works as in ``record_contract``.

    Raises:
        RecordError: The server could not be reached, went away, or broke the protocol in
            anything other than its answer to a call.
    """

    async def replay(
        connection: _sdk.Connection, explain: _Explain
    ) -> tuple[Contract, list[ReplayOutcome]]:
        current = await _record(connection, (), explain=explain)
        tools = {tool.name for tool in current.tools}
        allowed = tools if replay_all else _read_only(baseline) & _read_only(current)
        return current, await _replay(connection, baseline.samples, tools, allowed, explain)

    return await _with_connection(
        "check", target, timeout, _needs_handshake(baseline.server.protocol_version), replay
    )


def _read_only(contract: Contract) -> set[str]:
    """The tools that say they change nothing. One that says nothing may change something."""
    return {tool.name for tool in contract.tools if tool.effective_annotations.is_read_only}


def _needs_handshake(protocol_version: str | None) -> bool:
    return protocol_version is not None and _sdk.starts_with_handshake(protocol_version)


async def _with_connection(
    purpose: str,
    target: Target,
    timeout: float | None,
    handshake_only: bool,
    action: Callable[[_sdk.Connection, _Explain], Awaitable[_T]],
    is_second_try: bool = False,
) -> _T:
    """Connect, run the action, and turn whatever goes wrong into a ``RecordError``."""
    http_errors = _sdk.HttpErrors()
    output = _sdk.ServerOutput()
    each, first = timeout or DEFAULT_TIMEOUT, timeout or _default_start_timeout(target)

    def explain(error: BaseException) -> str:
        if _sdk.is_timeout(error):
            text = _explain_timeout(target, each if is_connected else first, is_connected)
        else:
            text = str(error) or type(error).__name__
        return _explain(error, text, target, http_errors)

    is_connected = False
    results: list[_T] = []
    try:
        async with _sdk.connect(
            _transport(target, each, http_errors, output),
            timeout=each,
            start_timeout=first,
            client_version=version("mcp-understudy"),
            handshake_only=handshake_only,
        ) as connection:
            is_connected = True
            results.append(await action(connection, explain))
    except Exception as error:
        if results:
            return results[0]  # Only closing the connection failed, and there is no more to read.
        cause = _root_cause(error)
        if handshake_only:
            # The server has dropped the older protocol since. Compare over what it speaks now.
            try_other = _sdk.is_handshake_refused(cause)
        else:
            # Version 2 of the SDK first sends a request that some older servers do not survive.
            try_other = (
                _sdk.IS_V2
                and _sdk.is_connection_closed(cause)
                and not output.has_answered
                and http_errors.status(cause) is None
            )
        if try_other and not is_connected and not is_second_try:
            return await _with_connection(
                purpose, target, timeout, not handshake_only, action, is_second_try=True
            )
        if isinstance(cause, RecordError):
            detail = str(cause)
        elif isinstance(cause, ValidationError):
            detail = f"unexpected answer from the server:\n{describe_validation_error(cause)}"
        else:
            detail = explain(cause)
        if isinstance(target, StdioTarget) and (not is_connected or _got_no_answer(cause)):
            detail += _describe_output(output, target)
        # The errors behind this one often have the whole URL in them, and a traceback shows them.
        origin = None if isinstance(target, HttpTarget) else error
        raise RecordError(f"cannot {purpose} {target}: {detail}") from origin
    return results[0]


def _default_start_timeout(target: Target) -> float:
    return DEFAULT_START_TIMEOUT if isinstance(target, StdioTarget) else DEFAULT_TIMEOUT


def _got_no_answer(error: BaseException) -> bool:
    """Whether the reason for an error is that the server went away or took too long."""
    causes = [item for item in (error, error.__cause__) if item is not None]
    return any(_sdk.is_connection_closed(item) or _sdk.is_timeout(item) for item in causes)


def _describe_output(output: _sdk.ServerOutput, target: StdioTarget) -> str:
    """Show what a server wrote besides messages, which often says why it failed."""

    def show(title: str, lines: list[str]) -> str:
        shown = [_sdk.readable(_hide_credentials(line, target)) for line in lines]
        shown = [line if len(line) <= _MAX_LINE else f"{line[:_MAX_LINE]}…" for line in shown]
        return "\n  | ".join((title, *shown))

    parts = []
    if output.stray:
        more = ["…"] if output.has_more_stray else []
        title = "The server wrote this to stdout, which is not MCP:"
        parts.append(show(title, output.stray + more))
    if output.log:
        parts.append(show("The server wrote this to stderr at the end:", output.log))
    return ". " + "\n".join(parts) if parts else ""


def _explain_timeout(target: Target, seconds: float, is_connected: bool) -> str:
    if is_connected:
        return f"timed out: no answer within {seconds:g} seconds. Use --timeout to wait longer"
    text = f"timed out: no first answer from the server within {seconds:g} seconds. "
    if isinstance(target, StdioTarget):
        text += "If it was still being downloaded, as npx and uvx do on the first run, use"
    else:
        text += "Use"
    return f"{text} --timeout to wait longer"


def _explain(error: BaseException, text: str, target: Target, http_errors: _sdk.HttpErrors) -> str:
    if isinstance(target, StdioTarget):
        return text
    text = _hide_credentials(text, target)
    status = http_errors.status(error)
    if status is None:
        return text
    reason = f"HTTP status {status}"
    if status in {known.value for known in HTTPStatus}:
        reason += f" ({HTTPStatus(status).phrase})"
    if not _sdk.says_only_status(error):
        reason += f": {text.rstrip('.')}"
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
        reason += ". Use --header to pass valid credentials"
    return reason


def _hide_credentials(text: str, target: Target) -> str:
    """Cut out what may be a credential, both of the target and in any other URL."""
    # The longest first, because one can be part of another.
    for value in sorted(_credentials(target), key=lambda item: (-len(item), item)):
        pattern = re.escape(value)
        if len(value) < _MIN_HIDDEN_ANYWHERE:
            pattern = rf"(?<!\w){pattern}(?!\w)"
        text = re.sub(pattern, "***", text)
    return re.sub(r"(?i)https?://[^\s'\"<>]+", lambda match: _without_credentials(match[0]), text)


def _credentials(target: Target) -> set[str]:
    """Everything in a target that may be a credential, in each form that a message can have."""
    if isinstance(target, StdioTarget):
        found = _credentials_of_command(target)
    else:
        found = _credentials_of_url(target)
    found |= {form(value) for value in found for form in (unquote, unquote_plus)}
    found |= {quote(value, safe=safe) for value in found for safe in ("", "!$&'()*+,;=:@/?")}
    return {value.strip() for value in found} - {""}


def _credentials_of_command(target: StdioTarget) -> set[str]:
    found = {line for value in target.env.values() for line in value.splitlines()}
    follows_option = False
    for word in target.args:
        name, _, value = word.partition("=")
        if value and re.fullmatch(r"[\w-]+", name):  # Like --name=value or NAME=value.
            found.add(value)
        elif word.startswith("-"):
            follows_option = True
            continue
        else:
            value = word
            if follows_option:
                found.add(word)
            elif _names_a_file(word, target.cwd):  # Errors are hard to understand without it.
                continue
        follows_option = False
        # Shorter ones are more likely to be words, like "server" or "stdio".
        parts = (value, *re.split(r"[\s:=@?&]+", value))
        found |= {part for part in parts if len(part) >= _MIN_HIDDEN_ANYWHERE}
        if user_info := re.search("://([^/]*)@", value):
            found |= {user_info[1], *user_info[1].split(":", 1)}
    return found


def _names_a_file(word: str, cwd: str | None) -> bool:
    try:
        return Path(cwd or "", word).exists()
    except (OSError, ValueError):  # Python raises these for names that no file can have.
        return False


def _credentials_of_url(target: HttpTarget) -> set[str]:
    found: set[str] = set()
    for name, value in target.headers.items():
        scheme, _, rest = value.partition(" ")
        found |= {value, rest}  # Without a scheme such as "Bearer".
        if scheme.lower() == "basic":
            found |= _decode_basic(rest)
        if name.lower() == "cookie":
            found |= {cookie.partition("=")[2] for cookie in value.split(";")}
    if parts := split_url(target.url):
        user_info = parts.netloc.rpartition("@")[0]
        user, _, password = user_info.partition(":")
        found |= {user_info, user, password}
        if user_info:
            # The HTTP client sends it like this, with a colon even if there is no password.
            found.add(b64encode(f"{unquote(user)}:{unquote(password)}".encode()).decode())
        for pair in re.split("[&;]", f"{parts.query}&{parts.fragment}"):
            name, _, value = pair.partition("=")
            found.add(value if value.strip("=") else name)
        # Shorter ones are more likely to be words, like "api" or "weather".
        found |= {part for part in parts.path.split("/") if len(part) >= _MIN_HIDDEN_ANYWHERE}
    return found


def _decode_basic(value: str) -> set[str]:
    try:
        decoded = b64decode(value).decode()
    except ValueError:
        return set()
    return {decoded, *decoded.split(":", 1)}


def _without_credentials(url: str) -> str:
    parts = split_url(url)
    if parts is None or _may_have_credentials_as_host(parts):
        return "…"
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"


def _may_have_credentials_as_host(parts: SplitResult) -> bool:
    """Whether a ``/``, ``?`` or ``#`` in the user info may have ended the address early."""
    return bool(re.search("[^/]@", parts.path)) or "@" in parts.query + parts.fragment


def split_url(url: str) -> SplitResult | None:
    """The parts of a URL, or ``None`` if it is not valid."""
    try:
        parts = urlsplit(url)
        _ = parts.port  # Checked only when it is used.
    except ValueError:
        return None
    return parts if parts.hostname else None


def load_calls(path: Path) -> list[ToolCall]:
    """Read the tool calls to execute from a YAML or JSON seed file."""
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text) if path.suffix == ".json" else yaml.load(text, _SeedLoader)  # noqa: S506
        return SeedFile.model_validate(data).calls
    except ValidationError as error:
        problems = describe_validation_error(error)
        raise RecordError(f"invalid seed file {path}:\n{problems}") from error
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise RecordError(f"cannot read seed file {path}: {error}") from error
    except RecursionError as error:
        raise RecordError(f"cannot read seed file {path}: it is nested too deeply") from error


class _SeedLoader(yaml.SafeLoader):
    """Safe YAML, except that dates stay strings, as they have to be in JSON arguments."""


_SeedLoader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def _transport(
    target: Target, timeout: float | None, errors: _sdk.HttpErrors, output: _sdk.ServerOutput
) -> _sdk.Transport:
    if isinstance(target, StdioTarget):
        return _sdk.stdio_transport(
            target.command, list(target.args), target.env, target.cwd, output
        )
    if split_url(target.url) is None:
        raise RecordError("the URL is not valid")
    _check_headers(target.headers)
    if target.transport == "sse":
        return _sdk.sse_transport(target.url, target.headers, timeout, errors)
    return _sdk.http_transport(target.url, target.headers, errors)


def open_transport(target: Target, errors: _sdk.HttpErrors) -> _sdk.Transport:
    """Connect to a server without a limit to how long its answers take, and show its log."""
    if isinstance(target, StdioTarget):
        return _sdk.open_stdio_transport(target.command, list(target.args), target.env, target.cwd)
    return _transport(target, None, errors, _sdk.ServerOutput())


def describe_error(error: BaseException, target: Target, errors: _sdk.HttpErrors) -> str:
    """Say what went wrong with a connection, in words that are safe to show."""
    cause = _root_cause(error)
    if isinstance(cause, RecordError):
        return str(cause)
    return _explain(cause, str(cause) or type(cause).__name__, target, errors)


def _check_headers(headers: Mapping[str, str]) -> None:
    """Find what the HTTP client would refuse, because its error message repeats the value."""
    for name, value in headers.items():
        if not re.fullmatch(r"[\w!#$%&'*+.^`|~-]+", name, re.ASCII):
            # The name is not repeated, because it may be a credential without its header.
            raise RecordError("the name of a header has a character that is not allowed")
        if value != value.strip() or not re.fullmatch(r"[\t -~]*", value):
            raise RecordError(
                f"the value of the header {name} has a character that is not allowed, "
                "such as a line break or a space at the end"
            )


async def _record(
    connection: _sdk.Connection,
    calls: Sequence[ToolCall],
    on_failed_call: Callable[[ToolCall, str], None] | None = None,
    explain: _Explain = str,
) -> Contract:
    capabilities = connection.capabilities
    tools: list[JsonObject] = []
    resources: list[JsonObject] = []
    templates: list[JsonObject] = []
    prompts: list[JsonObject] = []
    if "tools" in capabilities:
        tools = await _list_all(connection, "tools/list", "tools", explain)
    if "resources" in capabilities:
        resources = await _list_all(connection, "resources/list", "resources", explain)
        templates = await _list_all(
            connection, "resources/templates/list", "resourceTemplates", explain
        )
    if "prompts" in capabilities:
        prompts = await _list_all(connection, "prompts/list", "prompts", explain)

    unknown = {call.tool for call in calls} - {str(tool.get("name")) for tool in tools}
    if unknown:
        raise RecordError(f"the server has no tool named {', '.join(sorted(unknown))}")
    samples: list[SampleCall] = []
    if calls:
        await connection.list_tools_for_calling()
        for call in calls:
            response = await _call(connection, call, explain)
            if isinstance(response, ToolResponse):
                samples.append(
                    SampleCall(tool=call.tool, arguments=call.arguments, response=response)
                )
            elif on_failed_call is None:
                raise RecordError(f"calling {call.tool} failed: {response.message}")
            else:
                on_failed_call(call, response.message)

    info = connection.server_info
    contract: dict[str, Any] = {
        "server": ServerInfo(
            # From protocol 2026-07-28, servers may choose not to identify themselves.
            name=str(info.get("name", "unknown")),
            version=str(info.get("version", "unknown")),
            title=_optional_text(info.get("title")),
            protocol_version=connection.protocol_version,
            instructions=connection.instructions,
        ),
        "tools": tools,
        "resources": resources,
        "resource_templates": templates,
        "prompts": prompts,
        "samples": samples,
    }
    return Contract.model_validate(contract)


async def _list_all(
    connection: _sdk.Connection, method: str, key: str, explain: _Explain = str
) -> list[JsonObject]:
    """Collect every page of a listing."""
    items: list[JsonObject] = []
    seen: set[str] = set()
    cursor: str | None = None
    while True:
        try:
            page = await connection.request(method, {"cursor": cursor} if cursor else None)
        except _sdk.ProtocolError as error:
            # Servers often advertise a capability without implementing all of its methods.
            if _sdk.error_code(error) == _sdk.METHOD_NOT_FOUND:
                return items
            raise RecordError(f"{method} failed: {explain(error)}") from error
        entries = page.get(key)
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise RecordError(f"{method} did not return a list of {key}")
        items.extend(entry for entry in entries if isinstance(entry, dict))

        cursor = _optional_text(page.get("nextCursor"))
        if not cursor:
            return items
        if cursor in seen or len(seen) >= _MAX_PAGES:
            raise RecordError(f"{method} never reaches its last page")
        seen.add(cursor)


async def _replay(
    connection: _sdk.Connection,
    samples: Sequence[SampleCall],
    tools: Collection[str],
    allowed: Collection[str],
    explain: _Explain = str,
) -> list[ReplayOutcome]:
    """Repeat the calls to the tools that are ``allowed``, out of those that the server has."""
    outcomes: list[ReplayOutcome] = []
    if any(sample.tool in allowed for sample in samples):
        await connection.list_tools_for_calling()
    for sample in samples:
        if sample.tool not in tools:
            outcomes.append(None)
        elif sample.tool not in allowed:
            outcomes.append(CallSkipped())
        else:
            outcomes.append(await _call(connection, sample, explain))
    return outcomes


async def _call(
    connection: _sdk.Connection, call: ToolCall, explain: _Explain
) -> ToolResponse | CallFailure:
    """Execute one tool call.

    Raises:
        RecordError: The server is gone, so that nothing more can be learned from it.
    """
    try:
        result = await connection.request(
            "tools/call", {"name": call.tool, "arguments": call.arguments}
        )
    except _sdk.ProtocolError as error:
        if _sdk.is_connection_closed(error):
            raise RecordError(f"calling {call.tool} failed: {explain(error)}") from error
        return CallFailure(explain(error))
    return read_response(call, result)


def read_response(call: ToolCall, result: JsonObject) -> ToolResponse | CallFailure:
    """Take what belongs in a contract from the result of a call, as the server sent it."""
    if result.get("resultType", "complete") != "complete":
        return CallFailure(f"{call.tool} asked for user input, which a recording cannot give")
    try:
        return ToolResponse.model_validate(
            {
                "content": result.get("content", []),
                "structuredContent": result.get("structuredContent"),
                "isError": result.get("isError", False),
                "_meta": _own_metadata(result.get("_meta")),
            }
        )
    except ValidationError as error:
        return CallFailure(f"unexpected answer:\n{describe_validation_error(error)}")


def _own_metadata(meta: JsonValue) -> JsonObject | None:
    """The metadata of a result without the server's identity, which is in the contract already."""
    if not isinstance(meta, dict):
        return None
    return {key: value for key, value in meta.items() if key != _sdk.SERVER_INFO_KEY} or None


def _optional_text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


def _root_cause(error: BaseException) -> BaseException:
    """The error that matters, out of the nested groups that task groups raise."""
    if not isinstance(error, BaseExceptionGroup):
        return error
    causes = [_root_cause(nested) for nested in error.exceptions]
    return next((cause for cause in causes if isinstance(cause, RecordError)), causes[0])
