"""Stand between an agent and a real MCP server, and save the tool calls that the agent makes.

Messages are passed on as they are, including those that this package knows nothing about, so the
agent deals with the real server. The calls end up as samples in a contract that exists already.

The agent comes first. It gets each answer before the call is saved, and whatever goes wrong with
saving is logged and does not end the connection. Only a slow redaction pattern of the user's own
can hold up later messages. A thread would not help, since Python runs nothing else meanwhile.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import anyio
from pydantic import ValidationError

from mcp_understudy import _sdk
from mcp_understudy.models import (
    Contract,
    ContractError,
    SampleCall,
    ToolCall,
    escape_invisible,
    load_contract,
)
from mcp_understudy.recorder import (
    CallFailure,
    HttpTarget,
    RecordError,
    describe_error,
    open_transport,
    read_response,
)
from mcp_understudy.redact import Redactor, Withheld

if TYPE_CHECKING:
    from collections.abc import Mapping

    from mcp_understudy.models import JsonObject, ToolResponse
    from mcp_understudy.recorder import Target

_CANCELLED: Final = "notifications/cancelled"

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CallSaver:
    """Adds calls to the samples of a contract file, as soon as they have been answered.

    A call that the file has already is never changed, so the first answer stays, and so does what
    somebody wrote by hand. The file is read again each time, because other agents can add to it at
    the same time, and written in one step, so that nobody finds half a file.
    """

    path: Path
    redactor: Redactor = field(default_factory=Redactor)
    _saved: dict[tuple[str, str], SampleCall] = field(default_factory=dict, init=False, repr=False)
    """Everything saved so far, in case another process has overwritten it in the meantime."""
    _unknown: set[str] = field(default_factory=set, init=False)

    def read(self) -> Contract:
        """Read the contract that the calls are added to.

        Raises:
            ContractError: The file is missing, or cannot be used.
        """
        if not self.path.exists():
            raise ContractError(
                f"there is no contract at {self.path} to add the calls to. Create it first with "
                "mcp-understudy record"
            )
        return load_contract(self.path)

    def save(self, call: ToolCall, response: ToolResponse) -> None:
        """Save an answered call, or log why not."""
        name = escape_invisible(call.tool)
        try:
            redaction = self.redactor.redact(call, response)
            if isinstance(redaction, Withheld):
                logger.warning(
                    "tool %s: not saving a call, because it has a secret in its %s (%s)",
                    name,
                    redaction.where,
                    _count(redaction.found),
                )
                return
            contract = self.read()
            if call.tool not in {tool.name for tool in contract.tools}:
                if call.tool not in self._unknown:
                    self._unknown.add(call.tool)
                    logger.warning(
                        "tool %s: not saving its calls, because the contract does not have this "
                        "tool. Record again with --keep-samples to add it",
                        name,
                    )
                return
            sample = SampleCall(
                tool=call.tool, arguments=call.arguments, response=redaction.response
            )
            if not self._add(contract, sample):
                return
        except (ContractError, OSError, ValueError, RecursionError) as error:
            logger.warning("tool %s: cannot save a call: %s", name, error)
            return
        masked = f", with {_count(redaction.found)} masked" if redaction.found else ""
        logger.info("tool %s: saved a call%s", name, masked)

    def _add(self, contract: Contract, sample: SampleCall) -> bool:
        """Write the contract with a new sample. Returns whether the call was new."""
        present = {known.key for known in contract.samples}
        if sample.key in present:
            return False
        self._saved[sample.key] = sample
        tools = {tool.name for tool in contract.tools}
        new = [
            saved
            for identity, saved in self._saved.items()
            if identity not in present and saved.tool in tools
        ]
        _replace(contract.model_copy(update={"samples": [*contract.samples, *new]}), self.path)
        return True


def _replace(contract: Contract, path: Path) -> None:
    """Write a contract file in one step."""
    path = path.resolve()  # Otherwise, a link would be replaced by a file.
    text = contract.to_json()
    descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as file:
            file.write(text)
        shutil.copymode(path, temporary)
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _count(found: Mapping[str, int]) -> str:
    return ", ".join(f"{count} {rule}" for rule, count in found.items())


async def capture_calls(target: Target, client: Any, saver: CallSaver) -> None:  # noqa: ANN401
    """Connect a client to a server until either of them ends the connection.

    ``client`` is a pair of streams, as ``_sdk.stdio_server`` gives them.

    Raises:
        RecordError: The server could not be reached, or went away before the client did.
    """
    errors = _sdk.HttpErrors()
    forwarder = _Forwarder(saver, is_http=isinstance(target, HttpTarget))
    try:
        async with open_transport(target, errors) as server:
            await forwarder.run(client, server)
    except Exception as error:
        if forwarder.client_has_left:
            return  # Only closing the connection failed.
        raise RecordError(f"lost {target}: {describe_error(error, target, errors)}") from None
    if not forwarder.client_has_left:
        raise RecordError(f"{target} has ended the connection")


class _Forwarder:
    """Passes messages on in both directions, and pairs the calls with their answers."""

    def __init__(self, saver: CallSaver, *, is_http: bool) -> None:
        self._saver = saver
        self._is_http = is_http
        self._headers = _sdk.HeaderStamp()
        # Ids are compared with their type, because 1 and "1" are different requests.
        self._pending: dict[tuple[type, Any], tuple[str, JsonObject]] = {}
        self.client_has_left = False

    async def run(self, client: Any, server: Any) -> None:  # noqa: ANN401
        async with anyio.create_task_group() as tasks:

            async def from_client() -> None:
                with _sdk.ignoring_closed_streams():
                    await self._pass_requests(client, server)
                    self.client_has_left = True
                tasks.cancel_scope.cancel()

            async def from_server() -> None:
                with _sdk.ignoring_closed_streams():
                    await self._pass_answers(client, server)
                tasks.cancel_scope.cancel()

            tasks.start_soon(from_client)
            tasks.start_soon(from_server)

    async def _pass_requests(self, client: Any, server: Any) -> None:  # noqa: ANN401
        async for item in client[0]:
            if isinstance(item, Exception):
                logger.warning("ignoring something from the client that is not an MCP message")
                continue
            data = _sdk.message_data(item)
            method, params = data.get("method"), data.get("params")
            params = params if isinstance(params, dict) else {}
            if self._is_http and _sdk.is_out_of_reach(data):
                await client[1].send(_sdk.refusal(data))
                continue
            if method == _CANCELLED:
                self._pending.pop(_identify(params.get("requestId")), None)
            elif isinstance(method, str) and "id" in data:
                self._pending[_identify(data["id"])] = method, params
            await server[1].send(self._headers.stamp(item) if self._is_http else item)

    async def _pass_answers(self, client: Any, server: Any) -> None:  # noqa: ANN401
        async for item in server[0]:
            if isinstance(item, Exception):
                logger.warning("ignoring something from the server that is not an MCP message")
                continue
            data = _sdk.message_data(item)
            request = None
            if "method" not in data:
                request = self._pending.pop(_identify(data.get("id")), None)
            result = data.get("result")
            if request is not None and isinstance(result, dict):
                self._headers.on_answer(request[0], result)
            # Saving comes second, so that the client does not wait for it.
            await client[1].send(item)
            if request is not None and request[0] == "tools/call" and isinstance(result, dict):
                self._save(request[1], result)

    def _save(self, params: JsonObject, result: JsonObject) -> None:
        try:
            call = ToolCall.model_validate(
                {"tool": params.get("name"), "arguments": params.get("arguments") or {}}
            )
        except ValidationError:
            return  # The server has accepted something that is not a call.
        response = read_response(call, result)
        if isinstance(response, CallFailure):
            name = escape_invisible(call.tool)
            logger.warning("tool %s: not saving a call: %s", name, response.message)
        else:
            self._saver.save(call, response)


def _identify(request_id: Any) -> tuple[type, Any]:  # noqa: ANN401
    return type(request_id), request_id if isinstance(request_id, (int, str)) else None
