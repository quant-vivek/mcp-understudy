"""Recording a real server, over every transport."""

from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import threading
import time
import traceback
from base64 import b64encode
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any, Literal

import pytest

import raw_server
import rude_server
from helpers import MCP_UNDERSTUDY, RAW_SERVER_SCRIPT, SERVER_SCRIPT, contract
from mcp_understudy import _sdk, recorder
from mcp_understudy.differ import diff_contracts
from mcp_understudy.models import Contract, ToolCall, save_contract
from mcp_understudy.recorder import (
    HttpTarget,
    RecordError,
    StdioTarget,
    load_calls,
    record_contract,
    replay_contract,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

RUDE_SERVER_SCRIPT = str(rude_server.__file__)

LOCAL = StdioTarget(sys.executable, (str(SERVER_SCRIPT),))
RAW = StdioTarget(sys.executable, (str(RAW_SERVER_SCRIPT),))

needs_v2 = pytest.mark.skipif(not _sdk.IS_V2, reason="version 1 only knows the handshake")


async def test_records_everything_the_server_declares() -> None:
    recorded = await record_contract(LOCAL)
    assert (recorded.server.name, recorded.server.version) == ("weather", "1.0")
    assert [tool.name for tool in recorded.tools] == ["fail", "forecast", "read_env"]
    forecast = recorded.tools[1]
    assert forecast.output_schema is not None
    assert forecast.effective_annotations.is_read_only
    assert [resource.name for resource in recorded.resources] == ["site"]
    assert [item.uri_template for item in recorded.resource_templates] == ["note://{note_id}"]
    assert [prompt.name for prompt in recorded.prompts] == ["ask"]
    assert recorded.samples == []


async def test_records_resource_uris_exactly_as_declared(tmp_path: Path) -> None:
    # The client of SDK version 1 would turn this into "http://example.com/".
    declared = contract(resources=[{"uri": "http://example.com", "name": "site"}])
    path = tmp_path / "contract.json"
    save_contract(declared, path)
    recorded = await record_contract(StdioTarget(MCP_UNDERSTUDY, ("mock", str(path))))
    assert recorded.resources == declared.resources


async def test_records_sample_calls_including_failures() -> None:
    calls = [ToolCall(tool="forecast", arguments={"city": "Zürich"}), ToolCall(tool="fail")]
    forecast, failure = (await record_contract(LOCAL, calls=calls)).samples
    assert forecast.response.structured_content == {
        "city": "Zürich",
        "day": "today",
        "temperature": 1.5,
    }
    assert not forecast.response.is_error
    assert failure.response.is_error


async def test_server_sees_only_the_environment_it_is_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NOT_LISTED", "visible")
    target = StdioTarget(LOCAL.command, LOCAL.args, env={"LISTED": "visible"})
    calls = [ToolCall(tool="read_env", arguments={"name": n}) for n in ("NOT_LISTED", "LISTED")]
    samples = (await record_contract(target, calls=calls)).samples
    assert [item.response.content[0]["text"] for item in samples] == ["(not set)", "visible"]


async def test_http_and_sse_give_the_same_contract(
    http_server_url: str, sse_server_url: str
) -> None:
    baseline = await record_contract(LOCAL)
    for target in (HttpTarget(http_server_url), HttpTarget(sse_server_url, transport="sse")):
        changes = diff_contracts(baseline, await record_contract(target)).changes
        assert [change for change in changes if change.path != "protocolVersion"] == []


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (StdioTarget("no-such-command"), "no-such-command"),
        (StdioTarget(sys.executable, ("-c", "pass")), "[Cc]onnection closed"),
        (
            StdioTarget(sys.executable, ("-c", "import time; time.sleep(30)")),
            "timed out: no first answer",
        ),
        (HttpTarget("http://127.0.0.1:9/mcp"), "http://127.0.0.1:9/mcp"),
    ],
    ids=["missing", "exits", "silent", "refused"],
)
async def test_unreachable_servers(target: recorder.Target, message: str) -> None:
    with pytest.raises(RecordError, match=message):
        await record_contract(target, timeout=2)


async def test_calling_an_unknown_tool_is_an_error() -> None:
    with pytest.raises(RecordError, match="no tool named nope"):
        await record_contract(LOCAL, calls=[ToolCall(tool="nope")])


async def test_a_call_without_a_usable_answer_is_an_error_by_default() -> None:
    with pytest.raises(RecordError, match="calling refuse failed: this client cannot do that"):
        await record_contract(RAW, calls=[ToolCall(tool="refuse")])


async def test_a_call_without_a_usable_answer_can_be_left_out() -> None:
    failed: list[tuple[str, str]] = []
    recorded = await record_contract(
        RAW,
        calls=[ToolCall(tool=name) for name in ("refuse", "echo", "garble")],
        on_failed_call=lambda call, reason: failed.append((call.tool, reason)),
    )
    assert [sample.tool for sample in recorded.samples] == ["echo"]
    assert [name for name, _ in failed] == ["refuse", "garble"]
    assert failed[0][1] == "this client cannot do that"
    assert "unexpected answer" in failed[1][1]


async def test_a_server_that_goes_away_is_an_error_even_then() -> None:
    crash = StdioTarget(
        sys.executable,
        ("-c", RAW_SERVER_SCRIPT.read_text().replace("return _call(", "sys.exit(")),
    )
    with pytest.raises(RecordError, match="onnection closed"):
        await record_contract(
            crash, calls=[ToolCall(tool="echo")], on_failed_call=lambda *_: pytest.fail("called")
        )


def _tool_names(recorded: Contract) -> set[str]:
    return {tool.name for tool in recorded.tools} - {"echo", "refuse", "garble"}


@needs_v2
async def test_speaks_the_protocol_it_is_asked_to() -> None:
    newest = await record_contract(RAW)
    assert (newest.server.protocol_version, _tool_names(newest)) == ("2026-07-28", {"new_only"})
    # Any version that starts with a handshake stands for all of them.
    for version in ("2025-11-25", "2025-06-18"):
        older = await record_contract(RAW, protocol_version=version)
        assert (older.server.protocol_version, _tool_names(older)) == ("2025-06-18", {"old_only"})
    same = await record_contract(RAW, protocol_version="2026-07-28")
    assert same == newest


@needs_v2
async def test_uses_the_newest_protocol_if_the_server_gave_up_the_older_one() -> None:
    target = StdioTarget(RAW.command, RAW.args, env={"ONLY_NEW": "1"})
    recorded = await record_contract(target, protocol_version="2025-11-25")
    assert (recorded.server.protocol_version, _tool_names(recorded)) == ("2026-07-28", {"new_only"})


DISCOVER = 'return {"supportedVersions"'
INITIALIZE = 'case "initialize" if ONLY_NEW:'


def _counting_starts(tmp_path: Path, old: str = "", new: str = "") -> StdioTarget:
    """The raw server with a change, which adds a line to a file whenever it is started."""
    script = RAW_SERVER_SCRIPT.read_text()
    assert old in script
    script = script.replace(old, new) if old else new
    path = tmp_path / "server.py"
    path.write_text(f"{script}\n".replace("import sys\n", f"import sys\n{COUNT}\n", 1))
    return StdioTarget(sys.executable, (str(path),), cwd=str(tmp_path))


COUNT = "open('starts', 'a').write('started\\n')"


def _starts(tmp_path: Path) -> int:
    return len((tmp_path / "starts").read_text().splitlines())


async def test_a_server_that_dies_of_the_newest_protocol(tmp_path: Path) -> None:
    # As those do that are built on version 1 of the SDK before 1.9.4.
    target = _counting_starts(tmp_path, DISCOVER, f"sys.exit('unknown method'); {DISCOVER}")
    recorded = await record_contract(target, calls=[ToolCall(tool="echo")])
    assert (recorded.server.protocol_version, _tool_names(recorded)) == ("2025-06-18", {"old_only"})
    assert _starts(tmp_path) == (2 if _sdk.IS_V2 else 1)
    # The contract says which protocol to use, so that checking it takes only one start.
    current, _ = await replay_contract(target, recorded)
    assert current.tools == recorded.tools
    assert _starts(tmp_path) == (3 if _sdk.IS_V2 else 2)


async def test_a_broken_server_is_started_twice_at_most(tmp_path: Path) -> None:
    target = _counting_starts(tmp_path, new="import sys\nsys.exit('no key')")
    with pytest.raises(RecordError, match=r"(?s)onnection closed.*  \| no key$"):
        await record_contract(target)
    assert _starts(tmp_path) == (2 if _sdk.IS_V2 else 1)


@needs_v2
async def test_two_reasons_to_try_the_other_protocol_do_not_add_up(tmp_path: Path) -> None:
    target = _counting_starts(tmp_path, DISCOVER, f"sys.exit('unknown method'); {DISCOVER}")
    target = StdioTarget(target.command, target.args, {"ONLY_NEW": "1"}, target.cwd)
    for version, message in ((None, "unsupported version"), ("2025-06-18", "onnection closed")):
        (tmp_path / "starts").write_text("")
        with pytest.raises(RecordError, match=message):
            await record_contract(target, protocol_version=version)
        assert _starts(tmp_path) == 2


async def test_a_server_that_answered_is_not_started_again(tmp_path: Path) -> None:
    script = f"raise RefusalError(-32601, 'unknown method'); {DISCOVER}"
    target = _counting_starts(tmp_path, DISCOVER, script)
    path = tmp_path / "server.py"
    path.write_text(path.read_text().replace(INITIALIZE, 'case "initialize" if sys.exit("bye"):'))
    with pytest.raises(RecordError, match="onnection closed"):
        await record_contract(target)
    assert _starts(tmp_path) == 1


async def test_records_the_metadata_of_a_result(tmp_path: Path) -> None:
    script = RAW_SERVER_SCRIPT.read_text().replace(
        '"_meta": server_info', '"_meta": {**server_info, "vendor/cost": {"tokens": None}}'
    )
    calls = [ToolCall(tool="echo")]
    target = StdioTarget(sys.executable, ("-c", script))
    recorded = await record_contract(target, calls=calls)
    # The protocol adds the server's identity to every result. The contract has that already.
    assert recorded.samples[0].response.meta == {"vendor/cost": {"tokens": None}}
    assert (await record_contract(RAW, calls=calls)).samples[0].response.meta is None

    path = tmp_path / "contract.json"
    save_contract(recorded, path)
    mock = StdioTarget(MCP_UNDERSTUDY, ("mock", "--strict", str(path)))
    assert (await record_contract(mock, calls=calls)).samples == recorded.samples


# -- servers started by command ------------------------------------------------------------


def _rude(*manners: str) -> StdioTarget:
    return StdioTarget(sys.executable, (RUDE_SERVER_SCRIPT, *manners))


def _printing(text: str, *args: str, env: dict[str, str] | None = None) -> StdioTarget:
    """A server that only writes a text to stdout. Its command does not show that text."""
    script = f"import sys; sys.stdout.buffer.write(bytes.fromhex('{text.encode().hex()}'))"
    return StdioTarget(sys.executable, ("-c", script, *args), env or {})


async def test_messages_during_shutdown_do_not_matter() -> None:
    assert await record_contract(_rude("goodbye")) == await record_contract(RAW)


def _wait_until_gone(pid: int) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the server is still running")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
@pytest.mark.parametrize("manners", [["goodbye"], ["hang"], ["goodbye", "hang"]], ids=" ".join)
async def test_no_process_stays_behind(tmp_path: Path, manners: list[str]) -> None:
    pid_file = tmp_path / "pid"
    server = shlex.join([sys.executable, RUDE_SERVER_SCRIPT, *manners, f"pid={pid_file}"])
    # Like npx, the shell is only the parent of the server.
    recorded = await record_contract(StdioTarget("sh", ("-c", f"{server}; true")))
    assert recorded.tools
    pid = int(pid_file.read_text())
    _wait_until_gone(pid)


async def test_what_was_read_survives_a_failure_to_close(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = _sdk.connect

    @asynccontextmanager
    async def failing_to_close(*args: Any, **options: Any) -> AsyncIterator[_sdk.Connection]:
        async with connect(*args, **options) as connection:
            yield connection
        raise OSError("cannot close")

    monkeypatch.setattr(_sdk, "connect", failing_to_close)
    assert (await record_contract(RAW)).tools


async def test_lines_that_are_no_messages_do_not_matter() -> None:
    assert await record_contract(_rude("banner")) == await record_contract(RAW)


async def test_a_failure_shows_what_the_server_wrote() -> None:
    usage = (
        "Usage: my-server <command>\r\n\n\t\x1b[1mserver\x1b[0m\x1b[2J  Start\n"
        + '{"error": "no key"}\n'
    )
    with pytest.raises(RecordError) as caught:
        await record_contract(_printing(usage))
    _, _, shown = str(caught.value).partition("onnection closed")
    assert shown.splitlines() == [
        ". The server wrote this to stdout, which is not MCP:",
        "  | Usage: my-server <command>",
        "  |         server\\u001b[2J  Start",
        '  | {"error": "no key"}',
    ]


async def test_a_failure_shows_only_the_start_of_a_long_output() -> None:
    with pytest.raises(RecordError) as caught:
        await record_contract(_printing("x" * 5000 + "\n" + "line\n" * 50))
    lines = str(caught.value).splitlines()
    assert len(lines) < 12
    assert max(map(len, lines)) < 250
    assert lines[-1] == "  | …"


async def test_a_server_that_goes_away_later_shows_what_it_wrote() -> None:
    script = RAW_SERVER_SCRIPT.read_text().replace(
        "return _call(", "print('out of memory', flush=True); sys.exit("
    )
    with pytest.raises(
        RecordError,
        match=r"(?s)onnection closed.*  \| out of memory\n.* stderr at the end:\n  \| echo$",
    ):
        await record_contract(
            StdioTarget(sys.executable, ("-c", script)), calls=[ToolCall(tool="echo")]
        )


async def test_other_errors_do_not_show_what_the_server_wrote() -> None:
    with pytest.raises(RecordError, match=r"no tool named nope$"):
        await record_contract(_rude("banner"), calls=[ToolCall(tool="nope")])


@pytest.mark.parametrize(
    ("args", "env"),
    [
        (["--api-key", "x-hidden"], {}),
        (["--api-key", "x-h"], {}),
        (["--api-key=x-h"], {}),
        (["API_KEY=x-h"], {}),
        (["x-hidden-key"], {}),
        (["--header", "Authorization: Bearer x-hidden-token"], {}),
        (["postgres://user:x-h@host/db"], {}),
        (["postgres://user:x%2Dh@host/db"], {}),
        ([], {"API_KEY": "x-h"}),
        ([], {"PRIVATE_KEY": "first line\nx-h\nlast line"}),
    ],
)
async def test_credentials_of_a_command_are_hidden(args: list[str], env: dict[str, str]) -> None:
    hidden = next(
        part
        for text in (*args, *env.values())
        for part in re.split("[ :=@\n]", text.replace("%2D", "-"))
        if part.startswith("x-h")
    )
    with pytest.raises(RecordError) as caught:
        await record_contract(_printing(f"Error: {hidden} is no valid key\n", *args, env=env))
    assert str(caught.value).endswith("  | Error: *** is no valid key")


def _complaining(text: str, *args: str) -> StdioTarget:
    """A server that only writes a text to stderr. Its command does not show that text."""
    script = f"import sys; sys.stderr.buffer.write(bytes.fromhex('{text.encode().hex()}'))"
    return StdioTarget(sys.executable, ("-c", script, *args))


async def test_a_failure_shows_the_end_of_stderr(capfd: pytest.CaptureFixture[str]) -> None:
    text = "line\n" * 50 + "\x1b[31mError\x1b[0m:\tthe key x-hidden-key\x07 is not valid\n\n"
    with pytest.raises(RecordError) as caught:
        await record_contract(_complaining(text, "--api-key", "x-hidden-key"))
    first, *lines = str(caught.value).splitlines()
    assert first.endswith("onnection closed. The server wrote this to stderr at the end:")
    assert lines == ["  | line"] * 19 + ["  | Error:  the key ***\\u0007 is not valid"]
    assert capfd.readouterr() == ("", "")


async def test_a_failure_keeps_the_file_names_in_stderr(tmp_path: Path) -> None:
    script = tmp_path / "my_server.py"
    script.write_text("raise ValueError('no key')")
    with pytest.raises(RecordError) as caught:
        await record_contract(StdioTarget(sys.executable, (str(script),)))
    assert f'File "{script}", line 1' in str(caught.value)
    assert str(caught.value).endswith("  | ValueError: no key")


@pytest.mark.parametrize("waits_for", ["start", "tools/list"])
async def test_stderr_is_passed_on_while_the_server_lets_us_wait(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, waits_for: str
) -> None:
    monkeypatch.setattr(_sdk, "_PATIENCE", 0.5)
    target = _rude("login")
    if waits_for == "tools/list":
        login = f"print({rude_server.LOGIN!r}, file=sys.stderr, flush=True)"
        # The link was there before the first answer, but the login is needed only now.
        script = RAW_SERVER_SCRIPT.read_text().replace(
            "return _tools(",
            "print('Waiting', file=sys.stderr, flush=True); __import__('time').sleep(2)\n"
            "            return _tools(",
        )
        script = script.replace("def main() -> None:", f"{login}\n\ndef main() -> None:")
        target = StdioTarget(sys.executable, ("-c", script))
    assert (await record_contract(target)).tools
    expected = [rude_server.LOGIN, *(["Waiting"] if waits_for == "tools/list" else [])]
    assert capsys.readouterr().err.splitlines() == expected


async def test_what_was_passed_on_is_not_repeated(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_sdk, "_PATIENCE", 0.2)
    with pytest.raises(RecordError, match=r"--timeout to wait longer$"):
        await record_contract(
            _rude("login"), timeout=1, protocol_version=raw_server.HANDSHAKE_VERSION
        )
    assert capsys.readouterr().err == f"{rude_server.LOGIN}\n"


async def test_a_timeout_says_what_to_do() -> None:
    silent = StdioTarget(sys.executable, ("-c", "import time; time.sleep(30)", "do-not-show"))
    with pytest.raises(RecordError) as caught:
        await record_contract(silent, timeout=0.5)
    assert str(caught.value).partition(": ")[2] == (
        "timed out: no first answer from the server within 0.5 seconds. If it was still being "
        "downloaded, as npx and uvx do on the first run, use --timeout to wait longer"
    )


async def test_a_timeout_of_a_later_answer() -> None:
    script = RAW_SERVER_SCRIPT.read_text().replace(
        "return _call(", "__import__('time').sleep(30); return _call("
    )
    target = StdioTarget(sys.executable, ("-c", script))
    with pytest.raises(RecordError) as caught:
        await record_contract(target, calls=[ToolCall(tool="echo")], timeout=3)
    assert str(caught.value).partition(": ")[2] == (
        "calling echo failed: timed out: no answer within 3 seconds. Use --timeout to wait longer"
    )


async def test_a_command_has_more_time_for_its_first_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(recorder, "DEFAULT_TIMEOUT", 0.5)
    monkeypatch.setattr(recorder, "DEFAULT_START_TIMEOUT", 20.0)
    slow_start = "import time; time.sleep(2)\n" + RAW_SERVER_SCRIPT.read_text().replace(
        "from __future__ import annotations", ""
    )
    target = StdioTarget(sys.executable, ("-c", slow_start))
    assert (await record_contract(target)).tools
    # A time that was asked for applies to everything.
    with pytest.raises(RecordError, match="no first answer from the server within 1 seconds"):
        await record_contract(target, timeout=1, protocol_version=raw_server.HANDSHAKE_VERSION)
    slow_call = slow_start.replace("return _call(", "time.sleep(5); return _call(")
    with pytest.raises(RecordError, match=r"calling echo failed: .* within 0\.5 seconds"):
        await record_contract(
            StdioTarget(sys.executable, ("-c", slow_call)), calls=[ToolCall(tool="echo")]
        )


# -- credentials and HTTP errors ---------------------------------------------------------

USER, PASSWORD, QUERY, TOKEN, PATH = (
    "user-x1",
    "password-x2",
    "query-x3",
    "token-x4",
    "path-token-x5",
)
BASIC = b64encode(f"{USER}:{PASSWORD}".encode()).decode()
PRIVATE = (USER, PASSWORD, BASIC, QUERY, TOKEN, PATH, "session-x6")
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


class _Refusing(BaseHTTPRequestHandler):
    """Answers with the HTTP status that the path starts with.

    With ``stream``, clients of the SSE transport are only refused when they send something. With
    ``repeat``, a call gets an error that repeats the credentials, and nothing is refused.
    """

    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:
        if not self.path.startswith("/stream"):
            self._answer(405 if self.path.startswith("/repeat") else None)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"event: endpoint\ndata: /401/messages?id=session-x6\n\n")
        # Version 1 of the SDK sets up logging to stderr when it gets one that it does not know.
        unknown = json.dumps({"jsonrpc": "2.0", "method": "notifications/unknown"})
        self.wfile.write(f"event: message\ndata: {unknown}\n\n".encode())
        self.wfile.flush()
        threading.Event().wait(5)

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if not self.path.startswith("/repeat"):
            self._answer()
            return
        request = json.loads(body)
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": request.get("id")}
        try:
            if request["method"] == "tools/call":
                headers = self.headers["Authorization"]
                raise raw_server.RefusalError(-32603, f"bad {TOKEN} in {headers} for {self.path}")
            reply["result"] = raw_server._answer(request["method"], request.get("params") or {})
            reply["result"] |= {"resultType": "complete", "ttlMs": 0, "cacheScope": "private"}
        except raw_server.RefusalError as refusal:
            reply["error"] = refusal.error
        self._answer(200 if "id" in request else 202, json.dumps(reply).encode())

    def do_DELETE(self) -> None:
        self._answer(405)

    def _answer(self, status: int | None = None, body: bytes = b"") -> None:
        self.send_response(status or int(self.path.split("/")[1]))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


class _ClosingStream(BaseHTTPRequestHandler):
    """An SSE server that closes the stream when it gets a request of the newest protocol.

    If the path starts with ``/401``, it refuses all requests instead.
    """

    answers: queue.Queue[bytes | None]
    streams = 0

    def do_GET(self) -> None:
        cls = type(self)
        cls.answers = queue.Queue()
        cls.streams += 1
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"event: endpoint\ndata: {self.path}\n\n".encode())
        while answer := self.answers.get(timeout=20):
            self.wfile.write(b"event: message\ndata: " + answer + b"\n\n")

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_response(401 if self.path.startswith("/401") else 202)
        self.end_headers()
        if request["method"] == "server/discover":
            self.answers.put(None)
        elif "id" in request:
            result = raw_server._answer(request["method"], request.get("params") or {})
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
            self.answers.put(json.dumps(reply).encode())

    def log_message(self, *_: object) -> None:
        pass


@pytest.mark.parametrize("path", ["/sse", "/401/sse"])
async def test_an_sse_server_that_closes_on_the_newest_protocol(path: str) -> None:
    class Handler(_ClosingStream):
        pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        target = HttpTarget(f"http://127.0.0.1:{server.server_port}{path}", transport="sse")
        try:
            if path == "/sse":
                recorded = await record_contract(target, timeout=10)
                assert recorded.server.protocol_version == "2025-06-18"
                assert Handler.streams == (2 if _sdk.IS_V2 else 1)
            else:
                with pytest.raises(RecordError, match="HTTP status 401"):
                    await record_contract(target, timeout=10)
                assert Handler.streams == 1
        finally:
            server.shutdown()


@pytest.fixture(scope="module")
def refusing_address() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Refusing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def _private_url(address: str, kind: object) -> str:
    return f"http://{USER}:{PASSWORD}@{address}/{kind}/{PATH}/mcp?key={QUERY}"


def _assert_harmless(text: str) -> None:
    assert [value for value in PRIVATE if value in text] == [], text


@contextmanager
def _harmless_error(message: str) -> Iterator[None]:
    """Expect an error that shows no credentials, not even in the traceback of a Python program."""
    with pytest.raises(RecordError, match=message) as caught:
        yield
    # Without the lines of source code, which are those of this file.
    shown = traceback.TracebackException.from_exception(caught.value)
    _assert_harmless("".join(line for line in shown.format() if "in test_" not in line))


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize(
    ("status", "message"),
    [
        (401, r"HTTP status 401 \(Unauthorized\)\. Use --header to pass valid credentials"),
        (403, r"HTTP status 403 \(Forbidden\)\. Use --header to pass valid credentials"),
        (404, r"HTTP status 404 \(Not Found\)$"),
        (500, r"HTTP status 500 \(Internal Server Error\)$"),
        (599, r"HTTP status 599$"),
    ],
)
async def test_http_errors_give_the_status_and_no_credentials(
    refusing_address: str, transport: Literal["http", "sse"], status: int, message: str
) -> None:
    target = HttpTarget(_private_url(refusing_address, status), HEADERS, transport)
    with _harmless_error(f"^cannot record http://{refusing_address}/…/mcp: {message}"):
        await record_contract(target, timeout=5)


def test_logs_of_the_sdk_show_no_credentials(refusing_address: str, tmp_path: Path) -> None:
    command = [MCP_UNDERSTUDY, "record", "--transport", "sse", "--timeout", "2"]
    process = subprocess.run(
        [*command, _private_url(refusing_address, "stream")],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        errors="replace",  # Windows uses another encoding for a pipe.
        timeout=30,
        check=False,
    )
    assert process.returncode == 2
    _assert_harmless(process.stderr)
    assert "HTTP status 401 (Unauthorized)" in process.stderr
    assert len(process.stderr.splitlines()) == 1


async def test_sse_messages_that_are_refused_fail_at_once(refusing_address: str) -> None:
    target = HttpTarget(_private_url(refusing_address, "stream"), HEADERS, "sse")
    with _harmless_error(
        r"HTTP status 401 \(Unauthorized\)\. Use --header to pass valid credentials$"
    ):
        # The server would end the stream after five seconds.
        async with asyncio.timeout(4):
            await record_contract(target, timeout=60)


async def test_answers_that_repeat_credentials_are_cleaned(refusing_address: str) -> None:
    target = HttpTarget(_private_url(refusing_address, "repeat"), HEADERS)
    call = ToolCall(tool="echo")
    with _harmless_error(r"calling echo failed: bad \*\*\* in "):
        await record_contract(target, calls=[call])

    reasons: list[str] = []
    recorded = await record_contract(
        target, calls=[call], on_failed_call=lambda _call, reason: reasons.append(reason)
    )
    sample = {"tool": "echo", "response": {}}
    baseline = Contract.model_validate({**recorded.model_dump(), "samples": [sample]})
    _, (outcome,) = await replay_contract(target, baseline, replay_all=True)
    assert isinstance(outcome, recorder.CallFailure)
    for reason in (*reasons, outcome.message):
        assert reason.startswith("bad *** in ")
        _assert_harmless(reason)


@pytest.mark.parametrize(
    ("url", "headers", "echoed"),
    [
        ("http://do-not-show@h/mcp", {}, b64encode(b"do-not-show:").decode()),
        ("http://u:do%2Dnot-show@h/mcp", {}, "do-not-show do%2Dnot-show"),
        ("http://h/mcp", {"Cookie": "a=1; sid=do-not-show"}, "session do-not-show expired"),
        (
            "http://h/mcp",
            {"Authorization": f"Basic {b64encode(b'name:do-not-show').decode()}"},
            "wrong password do-not-show",
        ),
        ("http://h/mcp?do-not-show=", {}, "do-not-show="),
        ("http://h/mcp?do-not-show==", {}, "do-not-show=="),
        ("http://h/mcp?k=\u00e9do-not-show", {}, "%C3%A9do-not-show"),
        ("http://h/mcp?k=it's-do-not-show", {}, "at http://h/mcp?k=it's-do-not-show"),
        ("http://h/mcp", {}, "at HTTP://u:do-not-show@other/mcp"),
        ("http://h/mcp", {}, "at http://u:#do-not-show@other/mcp"),
    ],
)
def test_every_form_of_a_credential_is_hidden(
    url: str, headers: dict[str, str], echoed: str
) -> None:
    text = recorder._hide_credentials(f"refused: {echoed}", HttpTarget(url, headers))
    assert text.startswith("refused: ")
    assert "***" in text or "at " in text
    for hidden in ("do-not-show", "do%2Dnot-show", b64encode(b"do-not-show:").decode()):
        assert hidden not in text


@pytest.mark.parametrize("is_call", [True, False])
async def test_only_the_status_of_a_request_explains_an_error(is_call: bool) -> None:
    # A client also answers requests of the server, and a refusal of that does not matter.
    class Request:
        method = "POST"

        async def aread(self) -> bytes:
            request = {"id": 1, "method": "ping"} if is_call else {"id": 1, "result": {}}
            return json.dumps(request).encode()

    class Response:
        request = Request()
        status_code = 403

    errors = _sdk.HttpErrors()
    await errors._on_request(Request())
    await errors._on_response(Response())
    assert errors.status(ValueError("city is required")) == (403 if is_call else None)


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize(
    "value", [f"a\n{TOKEN}", f"{TOKEN}\r\n", f"{TOKEN} ", f"{TOKEN}\0", f"{TOKEN}é"]
)
async def test_header_values_that_cannot_be_sent(
    transport: Literal["http", "sse"], value: str
) -> None:
    target = HttpTarget("http://127.0.0.1:9/mcp", {"X-Key": value}, transport)
    with _harmless_error("the value of the header X-Key has a character that is not allowed"):
        await record_contract(target)


async def test_header_names_that_cannot_be_sent() -> None:
    # What is left of "Authorization: Bearer a:b" without the first colon.
    target = HttpTarget("http://127.0.0.1:9/mcp", {f"Authorization Bearer {TOKEN}": "b"})
    with _harmless_error("the name of a header has a character that is not allowed"):
        await record_contract(target)


@pytest.mark.parametrize("transport", ["http", "sse"])
@pytest.mark.parametrize(
    "url",
    [
        "http://[x/mcp",
        "http://host.test:port/mcp",
        # The slash in the password ends the address early, so that part of it looks like a port.
        f"http://{USER}:{PASSWORD}/x@host.test/mcp",
    ],
)
async def test_invalid_urls(transport: Literal["http", "sse"], url: str) -> None:
    with _harmless_error("^cannot record the given URL: the URL is not valid$"):
        await record_contract(HttpTarget(url, transport=transport))


def test_targets_do_not_reveal_credentials() -> None:
    private = "do-not-show"
    remote = HttpTarget(f"https://user:{private}@host/mcp?q={private}", {"X-Auth": private})
    local = StdioTarget("npx", ("--auth", private), {"AUTH": private})
    assert str(remote) == "https://host/mcp"
    assert private not in f"{remote!r} {local}"


def test_targets_do_not_reveal_a_password_with_a_slash() -> None:
    assert str(HttpTarget("https://user:/do-not-show@host/mcp")) == "the given URL"
    for end in ("#x", "/b?c", "?x"):
        assert str(HttpTarget(f"https://do-not-show{end}@host/mcp")) == "the given URL"
    assert str(HttpTarget("https://host/@scope/mcp")) == "https://host/…/mcp"


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("", ""),
        ("/", "/"),
        ("/sse", "/sse"),
        ("/mcp/", "/mcp/"),
        ("/api/do-not-show/mcp", "/…/mcp"),
        ("/do-not-show", "/…"),
        ("/mcp/do-not-show/", "/mcp/…/"),
        ("/mcp-do-not-show", "/…"),
    ],
)
def test_targets_do_not_reveal_a_path_that_may_hold_a_token(path: str, shown: str) -> None:
    assert str(HttpTarget(f"https://[::1]:8000{path}")) == f"https://[::1]:8000{shown}"


class _Pages:
    """Stands in for a connection that answers each request with the next page."""

    def __init__(self, *pages: dict[str, Any]) -> None:
        self._pages = list(pages)
        self.cursors: list[object] = []

    async def request(self, _method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.cursors.append((params or {}).get("cursor"))
        return self._pages.pop(0)


class _Unsupported(_Pages):
    async def request(self, _method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        raise _sdk.protocol_error(_sdk.METHOD_NOT_FOUND, f"Method not found ({params})")


async def _list_tools(pages: _Pages) -> list[Any]:
    connection: Any = pages
    return list(await recorder._list_all(connection, "tools/list", "tools"))


async def test_follows_pages() -> None:
    pages = _Pages({"tools": [{"name": "a"}], "nextCursor": "2"}, {"tools": [{"name": "b"}]})
    assert await _list_tools(pages) == [{"name": "a"}, {"name": "b"}]
    assert pages.cursors == [None, "2"]


async def test_gives_up_on_endless_pages() -> None:
    page = {"tools": [], "nextCursor": "again"}
    with pytest.raises(RecordError, match="never reaches its last page"):
        await _list_tools(_Pages(page, page, page))


async def test_rejects_a_listing_that_is_not_a_list() -> None:
    with pytest.raises(RecordError, match="did not return a list"):
        await _list_tools(_Pages({"tools": "none"}))


async def test_capability_without_its_method_counts_as_empty() -> None:
    assert await _list_tools(_Unsupported()) == []


def test_seed_files(tmp_path: Path) -> None:
    yaml_file, json_file = tmp_path / "seed.yaml", tmp_path / "seed.json"
    yaml_file.write_text("calls:\n  - tool: a\n    arguments: {day: 2026-01-15}\n  - tool: b\n")
    json_file.write_text('{\t"calls": [{"tool": "a", "arguments": {"day": "2026-01-15"}}]}')
    first, second = load_calls(yaml_file)
    assert first.arguments == {"day": "2026-01-15"}  # Not a date object, as YAML would have it.
    assert second.arguments == {}
    assert load_calls(json_file) == [first]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("calls: [", "cannot read seed file"),
        ("calls: []", "calls: List should have at least 1 item"),
        ("calls: [{tol: a}]", "calls.0.tol: Extra inputs are not permitted"),
        ("calls: [{tool: a}, {tool: a}]", "duplicate call"),
        ("[" * 5000, "nested too deeply"),
    ],
)
def test_invalid_seed_files(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "seed.yaml"
    path.write_text(text)
    with pytest.raises(RecordError) as caught:
        load_calls(path)
    assert message in str(caught.value)
