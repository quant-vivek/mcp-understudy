"""The only module that talks to the ``mcp`` SDK, covering both its major versions.

Version 2 renamed or moved much of what version 1 offered. The differences are kept here so
that the recorder and the mock server can be written once. SDK modules are loaded dynamically
and typed as ``Any``, because no single set of annotations describes both versions.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    closing,
    contextmanager,
    suppress,
)
from dataclasses import dataclass, field, fields
from datetime import timedelta
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, Final, TypeAlias

import anyio
from pydantic import AnyUrl, BaseModel, ConfigDict, ValidationError

from mcp_understudy.models import escape_invisible

if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send

    from mcp_understudy.models import JsonObject

SDK_VERSION: Final = version("mcp")
IS_V2: Final = int(SDK_VERSION.partition(".")[0]) >= 2

INVALID_PARAMS: Final = -32602
METHOD_NOT_FOUND: Final = -32601
INTERNAL_ERROR: Final = -32603
UNSUPPORTED_PROTOCOL_VERSION: Final = -32022

# The first version without the ``initialize`` handshake. Versions are dates, so they sort as text.
_FIRST_WITHOUT_HANDSHAKE: Final = "2026-07-28"

SERVER_INFO_KEY: Final = "io.modelcontextprotocol/serverInfo"
"""Where the protocol puts the identity of the server in the ``_meta`` of every result."""

# What the SDK says when all it knows is an HTTP status, which it does not mention.
_STAND_INS_FOR_STATUS: Final = frozenset(
    {"Server returned an error response", "Not Found", "Session terminated", "Connection closed"}
)

# For a connection without a limit to how long an answer may take.
_CONNECT_TIMEOUT: Final = 60.0

_MAX_STRAY_LINES: Final = 8
_MAX_LOG_LINES: Final = 20

_PATIENCE: Final = 3.0
"""Seconds without an answer after which the user gets to see what the server wrote to stderr."""

_types: Any = import_module("mcp.types")
_exceptions: Any = import_module("mcp.shared.exceptions")

ProtocolError: type[Exception] = _exceptions.MCPError if IS_V2 else _exceptions.McpError
"""Raised by the SDK when the other side answers a request with a JSON-RPC error."""

_REQUESTS: Final = {
    "tools/list": "ListToolsRequest",
    "tools/call": "CallToolRequest",
    "resources/list": "ListResourcesRequest",
    "resources/templates/list": "ListResourceTemplatesRequest",
    "resources/read": "ReadResourceRequest",
    "prompts/list": "ListPromptsRequest",
    "prompts/get": "GetPromptRequest",
}
_RESULTS: Final = {method: name.replace("Request", "Result") for method, name in _REQUESTS.items()}


def protocol_error(code: int, message: str) -> Exception:
    """Build the exception that makes the SDK answer a request with a JSON-RPC error."""
    if IS_V2:
        return ProtocolError(code, message)
    return ProtocolError(_types.ErrorData(code=code, message=message))


def error_code(error: BaseException) -> int | None:
    code = getattr(getattr(error, "error", None), "code", None)
    return code if isinstance(code, int) else None


def is_connection_closed(error: BaseException) -> bool:
    """Whether the SDK raised this because the server is gone, and not because it answered.

    The code alone does not tell, since servers may use it for errors of their own.
    """
    return error_code(error) == -32000 and str(error) == "Connection closed"


def is_timeout(error: BaseException) -> bool:
    """Whether the SDK raised this because an answer took too long."""
    text = str(error)
    if IS_V2:
        return error_code(error) == -32001 and bool(re.fullmatch("Request .* timed out", text))
    return error_code(error) == 408 and text.startswith("Timed out while waiting for response")


def starts_with_handshake(protocol_version: str) -> bool:
    """Whether a version of the protocol belongs to those that begin with ``initialize``.

    Servers can offer other tools to clients on the other side of this divide.
    """
    return protocol_version < _FIRST_WITHOUT_HANDSHAKE


def can_speak(protocol_version: str) -> bool:
    """Whether the installed SDK knows this kind of protocol version."""
    return IS_V2 or starts_with_handshake(protocol_version)


def is_handshake_refused(error: BaseException) -> bool:
    """Whether a server answered ``initialize`` by saying that it does not support it."""
    return isinstance(error, ProtocolError) and error_code(error) in (
        METHOD_NOT_FOUND,
        UNSUPPORTED_PROTOCOL_VERSION,
    )


# --------------------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------------------

Transport: TypeAlias = AbstractAsyncContextManager[Any]


@dataclass(slots=True)
class HttpErrors:
    """Keeps the HTTP status of a refused request, which the SDK often does not pass on."""

    refused: anyio.Event = field(default_factory=anyio.Event, init=False)
    """Set once the server has refused a request."""
    _status: int | None = field(default=None, init=False)

    def watch(self, client: Any) -> Any:
        """Follow the requests of an HTTP client, and return that client."""
        client.event_hooks["request"].append(self._on_request)
        client.event_hooks["response"].append(self._on_response)
        return client

    def status(self, error: BaseException) -> int | None:
        """The status behind an error, if the server answered with one that means an error."""
        response = getattr(error, "response", None)
        status = self._status if response is None else response.status_code
        return status if status is not None and status >= 400 else None

    async def _on_request(self, request: Any) -> None:
        if await _expects_answer(request):
            self._status = None

    async def _on_response(self, response: Any) -> None:
        if await _expects_answer(response.request):
            self._status = response.status_code
            if response.status_code >= 400:
                self.refused.set()


async def _expects_answer(request: Any) -> bool:
    """Whether an HTTP request carries an MCP request.

    The others are notifications, answers to the server and optional streams. If the server
    refuses one of those, that does not explain why a later request failed.
    """
    if request.method != "POST":
        return False
    message = json.loads(await request.aread())
    return "method" in message and "id" in message


def says_only_status(error: BaseException) -> bool:
    """Whether an error has nothing to say beyond the HTTP status behind it."""
    return hasattr(error, "response") or str(error) in _STAND_INS_FOR_STATUS


@dataclass(slots=True)
class ServerOutput:
    """What a server started by command wrote that is not a message."""

    stray: list[str] = field(default_factory=list, init=False)
    """The first lines on stdout, where only messages belong."""
    has_more_stray: bool = field(default=False, init=False)
    log: list[str] = field(default_factory=list, init=False)
    """The last lines on stderr that the user has not seen yet, once the server has gone."""
    has_answered: bool = field(default=False, init=False)
    """Whether the server has answered any request, if only with an error."""

    def add_stray(self, error: Exception) -> None:
        """Take the line out of the error that the SDK made of it."""
        if not isinstance(error, ValidationError):
            return
        value = error.errors()[0]["input"]
        line = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if not line.strip():
            return
        if len(self.stray) < _MAX_STRAY_LINES:
            self.stray.append(line)
        else:
            self.has_more_stray = True


class _ServerLog:
    """The stderr of a server, which is held back for as long as the server answers.

    Many servers log a lot there that means nothing to the user. But some ask for something, such
    as to open a link to log in, and do not answer before that is done.
    """

    def __init__(self, folder: str) -> None:
        path = Path(folder) / "stderr"
        self.file = path.open("wb")
        self._reader = path.open("rb")
        self._held = b""
        self._held_since = 0.0

    def close(self) -> None:
        self.file.close()
        self._reader.close()

    def on_answer(self) -> None:
        """Start to wait anew, and keep only the end of what was written so far."""
        self._held = b"".join(line + b"\n" for line in self.last_lines())
        self._held_since = anyio.current_time()

    def last_lines(self) -> list[bytes]:
        self._read()
        return [line for line in self._held.splitlines() if line.strip()][-_MAX_LOG_LINES:]

    async def pass_on_while_waiting(self) -> None:
        while True:
            await anyio.sleep(_PATIENCE / 10)
            self._read()
            if self._held and anyio.current_time() - self._held_since >= _PATIENCE:
                text = self._held.decode(errors="replace")
                print(*map(readable, text.splitlines()), sep="\n", file=sys.stderr, flush=True)
                self._held = b""

    def _read(self) -> None:
        new = self._reader.read()
        if new and not self._held:
            self._held_since = anyio.current_time()
        self._held += new


def readable(line: str) -> str:
    """A line as it can be shown: without colours, and with other control characters as escapes."""
    return escape_invisible(re.sub(r"\x1b\[[\d;]*m", "", line).expandtabs().rstrip())


class _RawResult(BaseModel):
    """Accepts any result unchanged.

    The SDK's own result types would drop fields they do not know (version 2) or rewrite
    resource URIs (version 1), making a contract depend on which SDK recorded it.
    """

    model_config = ConfigDict(extra="allow")


@dataclass(frozen=True, slots=True)
class Connection:
    """An initialised client session."""

    session: Any
    server_info: JsonObject
    capabilities: JsonObject
    instructions: str | None
    protocol_version: str | None
    timeout: float

    async def request(self, method: str, params: JsonObject | None = None) -> JsonObject:
        """Send a request and return the server's result exactly as it was sent."""
        request = getattr(_types, _REQUESTS[method]).model_validate(
            {"method": method, "params": params}
        )
        timeout = self.timeout if IS_V2 else timedelta(seconds=self.timeout)
        result = await self.session.send_request(
            request, _RawResult, request_read_timeout_seconds=timeout
        )
        return dict(result.model_extra or {})

    async def list_tools_for_calling(self) -> None:
        """Let the SDK see the tool list before calling tools.

        From protocol 2026-07-28 a tool can ask for some arguments to be repeated as HTTP
        headers. The SDK does that by itself, but only for tools it has listed.
        """
        if not IS_V2:
            return
        cursor: str | None = None
        while True:
            params = _types.PaginatedRequestParams(cursor=cursor) if cursor else None
            listing = await self.session.list_tools(params=params)
            if not listing.next_cursor or listing.next_cursor == cursor:
                return
            cursor = listing.next_cursor


@asynccontextmanager
async def stdio_transport(
    command: str,
    args: list[str],
    env: Mapping[str, str],
    cwd: str | None,
    output: ServerOutput | None = None,
) -> AsyncIterator[Any]:
    """Start a server as a subprocess. ``env`` is added to a minimal default environment."""
    output = output or ServerOutput()
    stdio: Any = import_module("mcp.client.stdio")
    # Before 2.4, the SDK would end the connection at the first byte that is not UTF-8.
    parameters = stdio.StdioServerParameters(
        command=command,
        args=args,
        env=dict(env),
        cwd=cwd,
        encoding_error_handler="replace",
    )
    with (
        _without_default_logging(),
        # On Windows, a file cannot be deleted while a process that stayed behind has it open.
        TemporaryDirectory(prefix="mcp-understudy-", ignore_cleanup_errors=True) as folder,
        closing(_ServerLog(folder)) as log,
    ):

        def on_answer() -> None:
            output.has_answered = True
            log.on_answer()

        transport = stdio.stdio_client(parameters, errlog=log.file)
        try:
            async with (
                _relay(transport, output.add_stray, on_answer) as streams,
                anyio.create_task_group() as tasks,
            ):
                tasks.start_soon(log.pass_on_while_waiting)
                yield streams
                tasks.cancel_scope.cancel()
        finally:
            output.log = [line.decode(errors="replace") for line in log.last_lines()]


@asynccontextmanager
async def _relay(
    transport: Transport,
    on_stray: Callable[[Exception], None] | None = None,
    on_answer: Callable[[], None] | None = None,
    end: anyio.Event | None = None,
) -> AsyncIterator[Any]:
    """Stand between a transport and the session, and read until the transport has closed.

    The session stops reading earlier. If the server still sends something then, version 1 of
    the SDK fails, and leaves processes behind.

    Args:
        transport: What to connect to.
        on_stray: Takes what is not a message. Without it, the session gets that too.
        on_answer: Called whenever the server has answered a request.
        end: Ends the session when set, as if the server had closed the connection.
    """
    send, receive = anyio.create_memory_object_stream[Any](0)

    async def pass_on(source: Any) -> None:
        async with source, send:
            with suppress(anyio.ClosedResourceError):  # The transport has closed.
                async for message in source:
                    if on_stray is not None and isinstance(message, Exception):
                        on_stray(message)
                        continue
                    if on_answer is not None and _is_answer(message):
                        on_answer()
                    with suppress(anyio.BrokenResourceError):  # The session has ended.
                        await send.send(message)

    async def wait_for(event: anyio.Event) -> None:
        await event.wait()
        await send.aclose()

    async with send, receive, anyio.create_task_group() as tasks:
        async with transport as (read, write):
            # Version 1 closes its own end while it may still have messages to deliver to it.
            tasks.start_soon(pass_on, read if IS_V2 else read.clone())
            if end is not None:
                tasks.start_soon(wait_for, end)
            yield receive, write
        tasks.cancel_scope.cancel()


def _is_answer(item: Any) -> bool:
    """Whether an item from a transport is an answer, and not a request or a notification."""
    message = getattr(item, "message", None)
    return not hasattr(getattr(message, "root", message), "method")


@asynccontextmanager
async def sse_transport(
    url: str, headers: Mapping[str, str], timeout: float | None, errors: HttpErrors
) -> AsyncIterator[Any]:
    """Connect to a server that uses the older HTTP+SSE transport."""
    sse: Any = import_module("mcp.client.sse")
    utilities: Any = import_module("mcp.shared._httpx_utils")

    def create_client(**options: Any) -> Any:
        return errors.watch(utilities.create_mcp_http_client(**options))

    transport: Transport = sse.sse_client(
        url,
        headers=dict(headers),
        timeout=timeout or _CONNECT_TIMEOUT,
        sse_read_timeout=timeout,
        httpx_client_factory=create_client,
    )
    with _without_default_logging():
        # The SDK sends nothing more after a refusal, but would go on waiting for an answer.
        async with _relay(transport, end=errors.refused) as streams:
            yield streams


@asynccontextmanager
async def http_transport(
    url: str, headers: Mapping[str, str], errors: HttpErrors | None = None
) -> AsyncIterator[Any]:
    """Connect to a server that uses the Streamable HTTP transport."""
    errors = errors or HttpErrors()
    http: Any = import_module("mcp.client.streamable_http")
    utilities: Any = import_module("mcp.shared._httpx_utils")
    with _without_default_logging():
        async with (
            errors.watch(utilities.create_mcp_http_client(headers=dict(headers))) as client,
            http.streamable_http_client(url, http_client=client) as streams,
        ):
            yield streams[0], streams[1]


@contextmanager
def _without_default_logging() -> Iterator[None]:
    """Keep the SDK's log off stderr, unless the program has set up logging.

    Python prints warnings there that nobody handles. These can be tracebacks with the whole URL
    in them, and so with its credentials. Whatever goes wrong is raised as well.
    """
    root = logging.getLogger()
    if root.handlers:
        yield
        return
    handler = logging.NullHandler()
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)


@asynccontextmanager
async def connect(
    transport: Transport,
    *,
    timeout: float,
    client_version: str,
    handshake_only: bool = False,
    start_timeout: float | None = None,
) -> AsyncIterator[Connection]:
    """Open a session over a transport and agree on a protocol version.

    That is the newest one both sides know, or with ``handshake_only`` the newest of those that
    begin with ``initialize``. Version 1 of the SDK knows no others.

    ``timeout`` is for each answer, and ``start_timeout`` for the first one if that differs.
    """
    start_timeout = start_timeout or timeout
    client_info = _types.Implementation(name="mcp-understudy", version=client_version)
    if IS_V2:
        client_class: Any = import_module("mcp").Client
        # Results are taken as they are, so there is no need to check them. The option is new in
        # 2.4, and before that the SDK only did so for its own ``call_tool``.
        names = {item.name for item in fields(client_class)}
        unchecked = {"validate_tool_results": False} if "validate_tool_results" in names else {}
        async with client_class(
            transport,
            mode="legacy" if handshake_only else "auto",
            read_timeout_seconds=start_timeout,
            client_info=client_info,
            cache=None,
            **unchecked,
        ) as client:
            session = client.session
            yield Connection(
                session=session,
                server_info=_dump(session.server_info),
                capabilities=_dump(session.server_capabilities),
                instructions=session.instructions,
                protocol_version=session.protocol_version,
                timeout=timeout,
            )
        return

    session_class: Any = import_module("mcp").ClientSession
    async with (
        transport as streams,
        session_class(
            streams[0],
            streams[1],
            read_timeout_seconds=timedelta(seconds=start_timeout),
            client_info=client_info,
        ) as session,
    ):
        handshake = await session.initialize()
        yield Connection(
            session=session,
            server_info=_dump(handshake.serverInfo),
            capabilities=_dump(handshake.capabilities),
            instructions=handshake.instructions,
            protocol_version=str(handshake.protocolVersion),
            timeout=timeout,
        )


def _dump(model: BaseModel | None) -> JsonObject:
    if model is None:
        return {}
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


# --------------------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------------------

Handler: TypeAlias = Callable[["JsonObject"], Awaitable[Any]]
"""Takes a request's params and returns what ``build_result`` or ``build_unchanged`` built."""

request_id: contextvars.ContextVar[int | str] = contextvars.ContextVar("request_id")
"""The id that the client gave to the request that a handler is answering."""

# What a handler of version 2 wants to send as it is, in the request being answered.
_unchanged: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
    "unchanged", default=None
)


@dataclass(frozen=True, slots=True)
class _Unchanged:
    """A result for version 2, and the data that it was built from."""

    result: Any
    data: JsonObject


def build_result(method: str, data: JsonObject) -> Any:
    """Validate the result of a request against the SDK's own type for it."""
    return getattr(_types, _RESULTS[method]).model_validate(data)


def build_unchanged(method: str, data: JsonObject) -> Any:
    """Like ``build_result``, for results that must reach the client just as they are.

    Version 1 rewrites URIs, and version 2 drops fields that it does not know.
    """
    result = build_result(method, data)
    # The empty result type of version 1 accepts any field, so the checked data can be sent.
    return _Unchanged(result, data) if IS_V2 else _types.EmptyResult.model_validate(data)


def received_uri(uri: str) -> str:
    """How a URI looks by the time that a request handler sees it."""
    return uri if IS_V2 else str(AnyUrl(uri))


def create_server(
    *,
    name: str,
    version: str,
    title: str | None,
    instructions: str | None,
    handlers: Mapping[str, Handler],
) -> Any:
    """Create a low-level server. It advertises only what it has handlers for."""
    server_class: Any = import_module("mcp.server.lowlevel").Server
    if IS_V2:
        server = server_class(name, version=version, title=title, instructions=instructions)
        for method, handler in handlers.items():
            request_type = getattr(_types, _REQUESTS[method])
            server.add_request_handler(method, _params_type(request_type), _v2_handler(handler))
        server.middleware.append(_send_unchanged)
        return server

    server = server_class(name, version=version, instructions=instructions)
    for method, handler in handlers.items():
        server.request_handlers[getattr(_types, _REQUESTS[method])] = _v1_handler(handler)
    return server


def _v1_handler(handler: Handler) -> Callable[[Any], Awaitable[Any]]:
    context: Any = import_module("mcp.server.lowlevel.server").request_ctx

    async def handle(request: Any) -> Any:
        request_id.set(context.get().request_id)
        return _types.ServerResult(await handler(_dump(request.params)))

    return handle


def _v2_handler(handler: Handler) -> Callable[[Any, Any], Awaitable[Any]]:
    async def handle(context: Any, params: Any) -> Any:
        request_id.set(context.request_id)
        result = await handler(_dump(params))
        if not isinstance(result, _Unchanged):
            return result
        # The SDK also calls handlers by itself, and needs its own type then.
        if (unchanged := _unchanged.get()) is not None:
            unchanged.append(result.data)
        return result.result

    return handle


async def _send_unchanged(context: Any, call_next: Callable[[Any], Awaitable[Any]]) -> Any:
    """Middleware for version 2 that puts back what the SDK dropped from a result.

    What the SDK added stays, such as the identity of the server in ``_meta``.
    """
    unchanged: list[dict[str, Any]] = []
    token = _unchanged.set(unchanged)
    try:
        result = await call_next(context)
    finally:
        _unchanged.reset(token)
    for data in unchanged:
        meta = {**(result.get("_meta") or {}), **(data.get("_meta") or {})}
        result = {**result, **data} | ({"_meta": meta} if meta else {})
    return result


def _params_type(request_type: Any) -> Any:
    names = {
        "CallToolRequest": "CallToolRequestParams",
        "ReadResourceRequest": "ReadResourceRequestParams",
        "GetPromptRequest": "GetPromptRequestParams",
    }
    return getattr(_types, names.get(request_type.__name__, "PaginatedRequestParams"))


async def serve_stdio(server: Any) -> None:
    """Serve one client over this process's stdin and stdout."""
    stdio: Any = import_module("mcp.server.stdio")
    async with stdio.stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


class HttpEndpoint:
    """ASGI application that serves a server over Streamable HTTP."""

    def __init__(self, server: Any, *, local_only: bool) -> None:
        manager: Any = import_module("mcp.server.streamable_http_manager")
        security: Any = import_module("mcp.server.transport_security")
        # Stops a web page from reaching a server on this machine through DNS rebinding.
        settings = security.TransportSecuritySettings(
            enable_dns_rebinding_protection=local_only,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        )
        self._manager = manager.StreamableHTTPSessionManager(app=server, security_settings=settings)

    def run(self) -> AbstractAsyncContextManager[None]:
        """Keep the sessions of this endpoint alive. Must be entered before it is called."""
        context: AbstractAsyncContextManager[None] = self._manager.run()
        return context

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._manager.handle_request(scope, receive, send)


# --------------------------------------------------------------------------------------
# Passing messages on
# --------------------------------------------------------------------------------------

_PROTOCOL_VERSION_KEY: Final = "io.modelcontextprotocol/protocolVersion"


@asynccontextmanager
async def stdio_server() -> AsyncIterator[Any]:
    """The streams of a client that talks to this process over stdin and stdout."""
    stdio: Any = import_module("mcp.server.stdio")
    async with stdio.stdio_server() as (read, write):
        try:
            yield read, write
        finally:
            await write.aclose()  # The SDK waits for that, and would never return.


@asynccontextmanager
async def open_stdio_transport(
    command: str, args: list[str], env: Mapping[str, str], cwd: str | None
) -> AsyncIterator[Any]:
    """Like ``stdio_transport``, but the server writes straight to the stderr of this process."""
    stdio: Any = import_module("mcp.client.stdio")
    parameters = stdio.StdioServerParameters(
        command=command, args=args, env=dict(env), cwd=cwd, encoding_error_handler="replace"
    )
    with _without_default_logging():
        async with _relay(stdio.stdio_client(parameters, errlog=sys.stderr)) as streams:
            yield streams


def message_data(item: Any) -> JsonObject:
    """What a message from a transport says, as it is on the wire."""
    data: JsonObject = item.message.model_dump(by_alias=True, mode="json", exclude_unset=True)
    return data


def build_message(data: JsonObject) -> Any:
    """The opposite of ``message_data``."""
    message: Any = import_module("mcp.shared.message")
    if IS_V2:
        return message.SessionMessage(_types.jsonrpc_message_adapter.validate_python(data))
    return message.SessionMessage(_types.JSONRPCMessage.model_validate(data))


@contextmanager
def ignoring_closed_streams() -> Iterator[None]:
    """Take a stream that was closed for the end of the conversation."""
    with suppress(anyio.ClosedResourceError, anyio.BrokenResourceError, anyio.EndOfStream):
        yield


def is_out_of_reach(data: JsonObject) -> bool:
    """Whether the installed SDK cannot send a request to a server over HTTP.

    A client of the newest protocol first asks for ``server/discover``. Version 1 does not send the
    headers that go with it, so the server refuses it, and version 1 then ends the connection.
    """
    return not IS_V2 and data.get("method") == "server/discover" and "id" in data


def refusal(data: JsonObject) -> Any:
    """The answer to a request that the server does not know, after which clients try another."""
    error: JsonObject = {"code": METHOD_NOT_FOUND, "message": f"Method not found: {data['method']}"}
    return build_message({"jsonrpc": "2.0", "id": data["id"], "error": error})


class HeaderStamp:
    """Adds the HTTP headers that the protocol wants on a message.

    Version 2 of the SDK leaves that to its client session, which is not there when messages are
    only passed on. Version 1 does it in the transport.
    """

    def __init__(self) -> None:
        self._negotiated: str | None = None
        self._parameters: dict[str, Any] = {}

    def on_answer(self, method: str, result: JsonObject) -> None:
        """Learn from the answer to an earlier request."""
        if method == "initialize" and isinstance(result.get("protocolVersion"), str):
            self._negotiated = str(result["protocolVersion"])
        tools = result.get("tools")
        if IS_V2 and method == "tools/list" and isinstance(tools, list):
            inbound: Any = import_module("mcp.shared.inbound")
            for tool in tools:
                if not isinstance(tool, dict):
                    continue
                schema = tool.get("inputSchema")
                if inbound.find_invalid_x_mcp_header(schema) is None:
                    self._parameters[str(tool.get("name"))] = inbound.x_mcp_header_map(schema)

    def stamp(self, item: Any) -> Any:
        """The message with its headers."""
        if not IS_V2:
            return item
        data = message_data(item)
        method, params = data.get("method"), data.get("params")
        if method == "initialize":
            return item
        params = params if isinstance(params, dict) else {}
        meta = params.get("_meta")
        declared = meta.get(_PROTOCOL_VERSION_KEY) if isinstance(meta, dict) else None
        headers: dict[str, str] = {}
        inbound: Any = import_module("mcp.shared.inbound")
        if isinstance(declared, str) and isinstance(method, str):
            headers[inbound.MCP_PROTOCOL_VERSION_HEADER] = declared
            headers[inbound.MCP_METHOD_HEADER] = method
            name = params.get(inbound.NAME_BEARING_METHODS.get(method, ""))
            if isinstance(name, str):
                headers[inbound.MCP_NAME_HEADER] = inbound.encode_header_value(name)
            if method == "tools/call" and isinstance(name, str) and name in self._parameters:
                arguments = params.get("arguments") or {}
                headers |= inbound.mcp_param_headers(self._parameters[name], arguments)
        elif self._negotiated is not None:
            headers[inbound.MCP_PROTOCOL_VERSION_HEADER] = self._negotiated
        message: Any = import_module("mcp.shared.message")
        metadata = message.ClientMessageMetadata(headers=headers) if headers else None
        return message.SessionMessage(item.message, metadata=metadata)
