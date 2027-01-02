"""The ``mcp-understudy`` command.

Exit codes: 0 when all is well, 1 when ``verify`` finds drift, and 2 when the command could not
do its job, whatever the reason. CI can therefore tell a changed server from one that is down.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import shlex
import shutil
import signal
import sys
import threading
import traceback
from collections import Counter
from contextlib import contextmanager, suppress
from dataclasses import asdict
from enum import StrEnum
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Final, NoReturn

import typer
from rich import box
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typer.core import TyperGroup

from mcp_understudy import _sdk
from mcp_understudy.capture import CallSaver, capture_calls
from mcp_understudy.differ import Severity, diff_contracts
from mcp_understudy.mocker import HTTP_PATH, MockError, fits_schema, serve_http, serve_stdio
from mcp_understudy.models import (
    DEFAULT_CONTRACT_PATH,
    Contract,
    ContractError,
    ToolCall,
    ToolResponse,
    escape_invisible,
    load_contract,
    save_contract,
)
from mcp_understudy.recorder import (
    DEFAULT_START_TIMEOUT,
    DEFAULT_TIMEOUT,
    CallFailure,
    CallSkipped,
    HttpTarget,
    RecordError,
    StdioTarget,
    Target,
    load_calls,
    record_contract,
    replay_contract,
    split_url,
)
from mcp_understudy.redact import Masked, Redactor, Withheld
from mcp_understudy.replay import diff_replay

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from pydantic import JsonValue

    from mcp_understudy.differ import Change, DriftReport
    from mcp_understudy.models import JsonObject, SampleCall
    from mcp_understudy.recorder import ReplayOutcome

EXIT_INCOMPLETE: Final = 1
EXIT_ERROR: Final = 2
EXIT_INTERRUPTED: Final = 130

REPORT_FORMAT_VERSION: Final = 1
"""Format of ``verify --json``. Bumped only for incompatible changes, not for new fields."""

_STYLES: Final = {
    Severity.BREAKING: "bold red",
    Severity.WARNING: "yellow",
    Severity.INFO: "dim",
}


class _Commands(TyperGroup):
    """Runs the commands so that no failure can be taken for drift, which exits with 1."""

    def main(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _show_any_text()
        return super().main(*args, **kwargs)

    def invoke(self, ctx: Any) -> Any:  # noqa: ANN401
        try:
            return super().invoke(ctx)
        except KeyboardInterrupt:
            raise typer.Exit(EXIT_INTERRUPTED) from None
        except SystemExit as error:  # Rich and uvicorn stop the program themselves.
            raise typer.Exit(EXIT_ERROR if error.code else 0) from None
        except Exception as error:
            if hasattr(error, "exit_code"):  # The exceptions that Typer handles.
                raise
            if _is_closed_pipe(error):
                _give_up_output()
                raise typer.Exit(EXIT_ERROR) from None
            # Without the text of the error, which could hold a credential.
            _fail(
                f"unexpected {type(error).__name__} at {_last_place(error)}. "
                "Please report it at https://github.com/quant-vivek/mcp-understudy/issues"
            )


def _is_closed_pipe(error: Exception) -> bool:
    if isinstance(error, ExceptionGroup):
        return error.subgroup(BrokenPipeError) is not None
    return isinstance(error, BrokenPipeError)


def _give_up_output() -> None:
    """Keep Python from writing the rest of the output on exit, and from reporting that it cannot.

    The MCP SDK writes to a copy of stdout that is out of reach here, hence the hook.
    """
    with suppress(OSError):
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    report = sys.unraisablehook

    def report_others(problem: sys.UnraisableHookArgs) -> None:
        if not isinstance(problem.exc_value, BrokenPipeError):
            report(problem)

    sys.unraisablehook = report_others


def _last_place(error: Exception) -> str:
    """The last line of this package that was running when an error was raised."""
    folder = Path(__file__).parent
    places = [
        f"{Path(frame.filename).name}:{frame.lineno}"
        for frame in traceback.extract_tb(error.__traceback__)
        if Path(frame.filename).parent == folder
    ]
    return places[-1]


def _show_any_text() -> None:
    """Write characters that the encoding of the output does not have as escapes.

    On Windows that is most of them as soon as the output goes to a file or a pipe.
    """
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


# Without this, Python would print what the other modules log even if no command asked for it.
# ``mock`` does, and shows it through the root logger.
logging.getLogger("mcp_understudy").addHandler(logging.NullHandler())

app = typer.Typer(
    cls=_Commands,
    add_completion=False,
    no_args_is_help=True,
    # Local variables can hold credentials passed as headers or environment variables.
    pretty_exceptions_show_locals=False,
    help="Record MCP servers, mock them offline, and find out when they change.",
)

# Without these the result is not what the user wanted, and few servers have them too.
_MISPLACED: Final = frozenset(
    {
        "--contract",
        "--description-threshold",
        "--json",
        "--keep-samples",
        "--no-redact",
        "--output",
        "--redact",
        "--redact-pattern",
        "--replay",
        "--replay-all",
        "--seed",
        "--strict",
    }
)

# Everything after the first word of TARGET belongs to the server's own command line.
_TARGET_LAST: Final = {"allow_interspersed_args": False}


class ClientTransport(StrEnum):
    """How to talk to a server given as a URL."""

    AUTO = "auto"
    HTTP = "http"
    SSE = "sse"


class ServerTransport(StrEnum):
    """How the mock server is reached."""

    STDIO = "stdio"
    HTTP = "http"


TargetArgument = Annotated[
    list[str],
    typer.Argument(
        metavar="TARGET...",
        help="The server: a URL, or the command that starts it. Goes after all options.",
        show_default=False,
    ),
]
EnvOption = Annotated[
    list[str] | None,
    typer.Option(
        "--env",
        "-e",
        metavar="NAME[=VALUE]",
        help="Environment variable for a server started by command. Without a value, it is "
        "passed on from the current environment. Repeatable.",
        show_default=False,
    ),
]
HeaderOption = Annotated[
    list[str] | None,
    typer.Option(
        "--header",
        "-H",
        metavar="'NAME: VALUE'",
        help="HTTP header for a server given as a URL. Repeatable.",
        show_default=False,
    ),
]
TransportOption = Annotated[
    ClientTransport,
    typer.Option(
        "--transport",
        help="Transport for a URL. 'auto' means SSE if the path ends in /sse, and otherwise "
        "Streamable HTTP.",
    ),
]
RedactOption = Annotated[
    list[str] | None,
    typer.Option(
        "--redact",
        metavar="NAME",
        help="Also mask the fields with this name in recorded results. Repeatable.",
        show_default=False,
    ),
]
RedactPatternOption = Annotated[
    list[str] | None,
    typer.Option(
        "--redact-pattern",
        metavar="REGEX",
        help="Also mask what this regular expression matches in recorded results. Repeatable.",
        show_default=False,
    ),
]
NoRedactOption = Annotated[
    bool,
    typer.Option(
        "--no-redact",
        help="Do not mask passwords, API keys and other common secrets. Only what --redact "
        "and --redact-pattern name is masked then.",
    ),
]
TimeoutOption = Annotated[
    float | None,
    typer.Option(
        "--timeout",
        min=0.1,
        help="Seconds to wait for each answer.",
        show_default=f"{DEFAULT_TIMEOUT:g}, and {DEFAULT_START_TIMEOUT:g} for the first answer of "
        "a server started by command",
    ),
]


def _print_version(requested: bool) -> None:
    if requested:
        typer.echo(f"mcp-understudy {version('mcp-understudy')} (mcp {version('mcp')})")
        raise typer.Exit


@app.callback()
def main(
    _version: Annotated[
        bool,
        typer.Option(
            "--version", help="Show the version and exit.", callback=_print_version, is_eager=True
        ),
    ] = False,
) -> None:
    """Record MCP servers, mock them offline, and find out when they change."""


@app.command(context_settings=_TARGET_LAST)
def record(
    context: typer.Context,
    target: TargetArgument,
    output: Annotated[
        Path, typer.Option("--output", "-o", help="Contract file to write.")
    ] = DEFAULT_CONTRACT_PATH,
    seed: Annotated[
        Path | None,
        typer.Option(
            "--seed",
            "-s",
            help="YAML or JSON file with tool calls to execute and record. They really run.",
        ),
    ] = None,
    keep_samples: Annotated[
        bool,
        typer.Option(
            "--keep-samples",
            help="Keep the sample calls that the file has already, without running them. Calls in "
            "the seed file replace the same ones.",
        ),
    ] = False,
    redact: RedactOption = None,
    redact_pattern: RedactPatternOption = None,
    no_redact: NoRedactOption = False,
    env: EnvOption = None,
    header: HeaderOption = None,
    transport: TransportOption = ClientTransport.AUTO,
    timeout: TimeoutOption = None,
) -> None:
    """Snapshot a live MCP server into a contract file.

    Exits with 1 if a sample call was left out. The rest is saved all the same.
    """
    if seed is None and not keep_samples and (redact or redact_pattern or no_redact):
        raise typer.BadParameter(
            "--redact, --redact-pattern and --no-redact only apply to sample calls, from --seed or "
            "--keep-samples."
        )
    server = _parse_target(target, env or [], header or [], transport)
    _warn_about_misplaced_options(context, target)
    try:
        redactor = Redactor(redact or (), redact_pattern or (), built_in=not no_redact)
    except ValueError as error:
        _fail(error)
    failed_calls: list[tuple[ToolCall, str]] = []
    try:
        # Read first, so that a file that cannot be used stops this before it is overwritten.
        kept = load_contract(output).samples if keep_samples and output.exists() else []
        calls = load_calls(seed) if seed else []
        contract = asyncio.run(
            record_contract(
                server,
                calls=calls,
                timeout=timeout,
                on_failed_call=lambda call, reason: failed_calls.append((call, reason)),
            )
        )
        contract, gone = _with_samples(contract, kept)
        # Outside of the event loop, where Ctrl-C can stop a pattern that takes forever.
        masking = _Masking(redactor)
        contract = masking.apply(contract)
        left_out = masking.explain(failed_calls)
        dropped = 0 if seed or keep_samples else _count_samples(output)
        save_contract(contract, output)
    except (ContractError, RecordError, OSError) as error:
        _fail(error)

    console = _console()
    console.print(Text(f"Recorded {_summary(contract)} to {output}", style="green"), soft_wrap=True)
    if failed := [sample.tool for sample in contract.samples if sample.response.is_error]:
        names = escape_invisible(", ".join(dict.fromkeys(failed)))
        message = f"{len(failed)} sample call(s) returned an error, recorded as is: {names}"
        console.print(Text(message, style="yellow"), soft_wrap=True)
    if dropped:
        message = (
            f"Dropped {dropped} sample call(s) from the previous file. Use --keep-samples to keep "
            "them, or --seed to record them again."
        )
        console.print(Text(message, style="yellow"), soft_wrap=True)
    if gone:
        names = escape_invisible(", ".join(dict.fromkeys(sample.tool for sample in gone)))
        message = (
            f"Dropped {len(gone)} sample call(s), because the server no longer has their tools: "
            f"{names}"
        )
        console.print(Text(message, style="yellow"), soft_wrap=True)
    for message in masking.summary():
        console.print(Text(escape_invisible(message), style="yellow"), soft_wrap=True)
    for reason, calls_left_out in (
        ("got no usable answer and were left out", left_out),
        (
            "were left out, because they would not work with a masked value",
            masking.withheld,
        ),
    ):
        if calls_left_out:
            lines = [f"{len(calls_left_out)} sample call(s) {reason}:", *calls_left_out]
            _say("\n  ".join(escape_invisible(line) for line in lines), style="bold red")
    if left_out or masking.withheld:
        raise typer.Exit(EXIT_INCOMPLETE)


class _Masking:
    """Masks the sample calls of a contract, and remembers what to tell about it."""

    def __init__(self, redactor: Redactor) -> None:
        self._redactor = redactor
        self._found: Counter[str] = Counter()
        self._unfit: list[str] = []
        self.withheld: list[str] = []
        """Each call that was left out, with the reason but without the value."""

    def apply(self, contract: Contract) -> Contract:
        schemas = {tool.name: tool.output_schema for tool in contract.tools}
        samples: list[SampleCall] = []
        for sample in contract.samples:
            result = self._redact(sample, sample.response)
            if result is None:
                continue
            samples.append(sample.model_copy(update={"response": result.response}))
            self._found.update(result.found)
            schema, value = schemas[sample.tool], result.response.structured_content
            is_changed = value != sample.response.structured_content
            if schema is not None and is_changed and not fits_schema(schema, value):
                self._unfit.append(sample.tool)
        return contract.model_copy(update={"samples": samples})

    def explain(self, failed: list[tuple[ToolCall, str]]) -> list[str]:
        """Say why calls failed. The reason comes from the server, which may repeat a secret."""
        lines = []
        for call, reason in failed:
            answer = ToolResponse(content=[{"type": "text", "text": reason}])
            if result := self._redact(call, answer):
                lines.append(f"{call.tool}: {result.response.content[0]['text']}")
        return lines

    def _redact(self, call: ToolCall, response: ToolResponse) -> Masked | None:
        result = self._redactor.redact(call, response)
        if isinstance(result, Withheld):
            where = "the arguments" if result.where == "arguments" else "the name of a field"
            self.withheld.append(f"{call.tool}: {', '.join(result.found)} in {where}")
            return None
        return result

    def summary(self) -> Iterator[str]:
        if self._found:
            rules = ", ".join(f"{rule} ({count})" for rule, count in self._found.items())
            yield (
                f"Masked {self._found.total()} value(s): {rules}. Masking can miss secrets, so "
                "check the file before you share it."
            )
        if self._unfit:
            names = ", ".join(dict.fromkeys(self._unfit))
            yield (
                f"{len(self._unfit)} masked result(s) do not fit the output schema of the tool, so "
                f"clients may refuse them: {names}"
            )


@app.command(context_settings=_TARGET_LAST)
def verify(
    context: typer.Context,
    target: TargetArgument,
    contract: Annotated[
        Path, typer.Option("--contract", "-c", help="Contract file to compare with.")
    ] = DEFAULT_CONTRACT_PATH,
    strict: Annotated[
        bool, typer.Option("--strict", help="Fail on warnings as well as breaking changes.")
    ] = False,
    description_threshold: Annotated[
        float,
        typer.Option(
            min=0.0,
            max=1.0,
            help="Report changed descriptions as info up to this drift score, from 0 to 1.",
        ),
    ] = 0.0,
    replay: Annotated[
        bool,
        typer.Option(
            "--replay",
            help="Also repeat the recorded sample calls to tools that are marked as read-only, and "
            "compare the shape of the results. They really run.",
        ),
    ] = False,
    replay_all: Annotated[
        bool,
        typer.Option(
            "--replay-all",
            help="Like --replay, but for all tools, side effects included.",
        ),
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the result as JSON instead of a table.")
    ] = False,
    env: EnvOption = None,
    header: HeaderOption = None,
    transport: TransportOption = ClientTransport.AUTO,
    timeout: TimeoutOption = None,
) -> None:
    """Compare a live MCP server with a contract file. Exits with 1 if it has drifted."""
    if target[0].endswith(".json") and shutil.which(target[0]) is None and _is_file(target[0]):
        _fail(
            f"{target[0]!r} is a file and not a server. To compare with it, use --contract "
            "before the server."
        )
    server = _parse_target(target, env or [], header or [], transport)
    _warn_about_misplaced_options(context, target)
    try:
        baseline = load_contract(contract)
        recorded_over = baseline.server.protocol_version
        replay = replay or replay_all
        repeated = baseline if replay else baseline.model_copy(update={"samples": []})
        current, outcomes = asyncio.run(
            replay_contract(server, repeated, timeout=timeout, replay_all=replay_all)
        )
    except (ContractError, RecordError) as error:
        _fail(error)

    report = diff_contracts(baseline, current, description_threshold=description_threshold)
    if replay:
        _print_replayed(baseline, outcomes)
        report = report.including(diff_replay(baseline, outcomes))
    exit_code = report.exit_code(strict=strict)
    if exit_code and recorded_over and not _sdk.can_speak(recorded_over):
        _fail(
            f"cannot tell whether the server has changed. The contract was recorded over MCP "
            f"protocol {recorded_over}, which the installed MCP SDK ({_sdk.SDK_VERSION}) does "
            "not speak, and a server can offer other tools over another protocol. Either run "
            "this command where mcp 2 or later is installed, for example with uvx, or record "
            "the contract again here. Both SDK versions can check that one."
        )
    if as_json:
        replayed = _describe_replay(baseline, outcomes) if replay else None
        typer.echo(_report_json(report, replayed, exit_code=exit_code))
    else:
        _print_report(report, failed=exit_code != 0)
    raise typer.Exit(exit_code)


@app.command(context_settings=_TARGET_LAST)
def capture(
    context: typer.Context,
    target: TargetArgument,
    output: Annotated[
        Path,
        typer.Option(
            "--output", "-o", help="Contract file to add the calls to. It has to exist already."
        ),
    ] = DEFAULT_CONTRACT_PATH,
    redact: RedactOption = None,
    redact_pattern: RedactPatternOption = None,
    no_redact: NoRedactOption = False,
    env: EnvOption = None,
    header: HeaderOption = None,
    transport: TransportOption = ClientTransport.AUTO,
) -> None:
    """Stand between an agent and a live MCP server, and save the agent's tool calls.

    Put this command in the configuration of the agent, in place of that of the server. It talks to
    the agent over stdio. Calls that the contract has already are not changed.
    """
    server = _parse_target(target, env or [], header or [], transport)
    _warn_about_misplaced_options(context, target)
    _log_to_stderr()
    try:
        redactor = Redactor(redact or (), redact_pattern or (), built_in=not no_redact)
        saver = CallSaver(output, redactor)
        contract = saver.read()
    except ValueError as error:  # A ``ContractError`` is one too.
        _fail(error)
    _say(f"Passing everything on to {server}, and adding new calls to {output}")
    if sys.stdin.isatty():
        _say(
            f"Waiting for an MCP client of {escape_invisible(contract.server.name)} to write to "
            "stdin. Press Ctrl-C to stop."
        )
    with _stopping_at_once():
        asyncio.run(_capture(server, saver))


async def _capture(server: Target, saver: CallSaver) -> None:
    async with _sdk.stdio_server() as client:
        try:
            await capture_calls(server, client, saver)
        except RecordError as error:
            _say(f"error: {escape_invisible(str(error))}", style="bold red")
            sys.stderr.flush()
            # The thread that reads stdin cannot be interrupted, and would keep this process, and
            # so the client, waiting for a server that is gone.
            os._exit(EXIT_ERROR)


def _log_to_stderr() -> None:
    """Show the log of this package. Over stdio, stdout is for the protocol alone."""
    logging.basicConfig(level=logging.WARNING, format="mcp-understudy: %(message)s")
    logging.getLogger("mcp_understudy").setLevel(logging.INFO)


@app.command()
def mock(
    contract: Annotated[
        Path, typer.Argument(help="Contract file to serve.")
    ] = DEFAULT_CONTRACT_PATH,
    transport: Annotated[
        ServerTransport, typer.Option("--transport", "-t", help="How clients connect.")
    ] = ServerTransport.STDIO,
    host: Annotated[
        str,
        typer.Option(help="Address to listen on, for HTTP. Only loopback is private."),
    ] = "127.0.0.1",
    port: Annotated[
        int, typer.Option("--port", "-p", min=1, max=65535, help="Port to listen on, for HTTP.")
    ] = 8000,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict", help="Answer what was not recorded with an error, not made-up data."
        ),
    ] = False,
) -> None:
    """Serve a contract file as a local MCP server, without the real one."""
    _log_to_stderr()
    # Version 1 of the SDK logs a traceback here whenever an HTTP client simply disconnects.
    logging.getLogger("mcp.server.streamable_http").setLevel(logging.CRITICAL)
    try:
        loaded = load_contract(contract)
        if transport is ServerTransport.STDIO:
            if sys.stdin.isatty():
                _say(
                    f"Serving {_summary(loaded)} over stdio, and waiting for an MCP client to "
                    "write to stdin. Press Ctrl-C to stop."
                )
            with _stopping_at_once():
                asyncio.run(serve_stdio(loaded, strict=strict))
        else:
            asyncio.run(_check_port(host, port))
            address = f"[{host}]" if ":" in host else host
            _say(f"Serving {_summary(loaded)} at http://{address}:{port}{HTTP_PATH}")
            asyncio.run(serve_http(loaded, host=host, port=port, strict=strict))
    except (ContractError, MockError) as error:
        _fail(error)


@contextmanager
def _stopping_at_once() -> Iterator[None]:
    """Let Ctrl-C end the process without Python's help.

    The thread that reads stdin cannot be interrupted, so Python would wait for input first.
    There is nothing to clean up.
    """
    if threading.current_thread() is not threading.main_thread():
        yield  # Only the main thread may change this, and only it gets a Ctrl-C.
        return
    previous = signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        yield
    finally:
        signal.signal(signal.SIGINT, previous)


async def _check_port(host: str, port: int) -> None:
    """Fail if the address cannot be listened on, which uvicorn reports only as an error number."""
    try:
        server = await asyncio.get_running_loop().create_server(
            asyncio.Protocol, host, port, start_serving=False
        )
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            _fail(f"port {port} is already in use. Use --port to choose another one.")
        _fail(f"cannot listen on {host}, port {port}: {error}")
    server.close()


# -- targets --------------------------------------------------------------------------


def _parse_target(
    words: list[str], env: list[str], headers: list[str], transport: ClientTransport
) -> Target:
    first = words[0].strip()
    if scheme := re.match(r"([a-z][a-z0-9+.-]*)://", first, re.IGNORECASE):
        if scheme[1].lower() not in ("http", "https"):
            _fail("only http and https URLs are supported")
        if len(words) > 1:
            # The text itself is not repeated, because it may be a credential.
            raise typer.BadParameter("nothing can follow the URL. Options go before it.")
        if env:
            raise typer.BadParameter("--env only applies to a server started by command.")
        parts = split_url(first)
        if parts is None:
            _fail("the URL is not valid")
        is_sse = transport is ClientTransport.SSE or (
            transport is ClientTransport.AUTO and parts.path.rstrip("/").endswith("/sse")
        )
        return HttpTarget(first, dict(map(_parse_header, headers)), "sse" if is_sse else "http")

    if headers or transport is not ClientTransport.AUTO:
        raise typer.BadParameter("--header and --transport only apply to a server given as a URL.")
    first = words[0]
    if len(words) == 1 and shutil.which(first) is None:
        # A whole command line in one argument, as in `mcp-understudy record "python server.py"`.
        try:
            words = split_command(first, is_windows=os.name == "nt") or words
        except ValueError:
            _fail("a quote in the server command is not closed")
    return StdioTarget(words[0], tuple(words[1:]), dict(map(_parse_env, env)))


def split_command(text: str, *, is_windows: bool) -> list[str]:
    """Take a command line apart, and drop the quotes around its parts.

    On Windows a backslash separates folders, so it does not escape anything there.

    Raises:
        ValueError: A quote is not closed.
    """
    lexer = shlex.shlex(text, posix=True, punctuation_chars=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if is_windows:
        lexer.escape = ""
    return list(lexer)


def _warn_about_misplaced_options(context: typer.Context, target: list[str]) -> None:
    """Point out arguments of the server that may have been meant for this command."""
    options = {name for item in context.command.get_params(context) for name in item.opts}
    options &= _MISPLACED
    names = [word.partition("=")[0] for word in target[1:]]
    if misplaced := [name for name in dict.fromkeys(names) if name in options]:
        _say(
            f"warning: {', '.join(misplaced)} came after the server command, and was passed on to "
            f"the server. If that was meant for {context.command.name}, put it before the server.",
            style="yellow",
        )


def _is_file(name: str) -> bool:
    try:
        return Path(name).is_file()
    except (OSError, ValueError):  # Python raises these for names that no file can have.
        return False


def _parse_env(text: str) -> tuple[str, str]:
    name, separator, value = text.partition("=")
    if not name:
        # The text itself is not repeated, because it may be a credential.
        raise typer.BadParameter("--env must look like 'NAME' or 'NAME=VALUE'.")
    if separator:
        return name, value
    if name not in os.environ:
        raise typer.BadParameter(f"--env {name}: there is no such variable in the environment.")
    return name, os.environ[name]


def _parse_header(text: str) -> tuple[str, str]:
    name, separator, value = text.partition(":")
    if not separator or not name.strip():
        # The text itself is not repeated, because it may be a credential.
        raise typer.BadParameter("--header must look like 'Name: value'.")
    return name.strip(), value.strip()


# -- output ---------------------------------------------------------------------------


def _console(*, stderr: bool = False) -> Console:
    console = Console(stderr=stderr, highlight=False)
    if not console.is_terminal and "COLUMNS" not in os.environ:
        console.width = 140  # CI logs are wider than the 80 columns that would be assumed.
    return console


def _say(message: str, *, style: str = "none") -> None:
    """Print a message on stderr, which keeps stdout for the result."""
    _console(stderr=True).print(Text(message, style=style), soft_wrap=True)


def _fail(error: Exception | str) -> NoReturn:
    message = Text("error: ", style="bold red").append(escape_invisible(str(error)), style="none")
    _console(stderr=True).print(message, soft_wrap=True)
    raise typer.Exit(EXIT_ERROR) from (error if isinstance(error, Exception) else None)


def _with_samples(contract: Contract, kept: list[SampleCall]) -> tuple[Contract, list[SampleCall]]:
    """Add older samples to a new contract. Also returns those of tools that are gone."""
    tools = {tool.name for tool in contract.tools}
    new = {sample.key: sample for sample in contract.samples}
    samples = [new.pop(sample.key, sample) for sample in kept if sample.tool in tools]
    gone = [sample for sample in kept if sample.tool not in tools]
    return contract.model_copy(update={"samples": [*samples, *new.values()]}), gone


def _count_samples(path: Path) -> int:
    """How many samples a contract file holds, treating an unreadable one as empty."""
    try:
        return len(load_contract(path).samples)
    except ContractError:
        return 0


def _summary(contract: Contract) -> str:
    counts = {
        "tool": len(contract.tools),
        "resource": len(contract.resources),
        "resource template": len(contract.resource_templates),
        "prompt": len(contract.prompts),
        "sample call": len(contract.samples),
    }
    parts = [
        f"{count} {noun}{'' if count == 1 else 's'}"
        for noun, count in counts.items()
        if count or noun == "tool"
    ]
    return f"{escape_invisible(contract.server.name)} ({', '.join(parts)})"


def _report_json(report: DriftReport, replayed: JsonObject | None = None, *, exit_code: int) -> str:
    """The report as JSON in visible ASCII, which is safe to print whatever the server sent."""
    data = {
        "formatVersion": REPORT_FORMAT_VERSION,
        "failed": exit_code != 0,
        "exitCode": exit_code,
        "counts": {severity: len(report.of(severity)) for severity in Severity},
        "replay": replayed,
        "changes": [asdict(change) for change in report.changes],
    }
    # A server can send NaN and infinities, which are not JSON. They become strings.
    data = json.loads(json.dumps(data), parse_constant=str)
    text = json.dumps(data, indent=2, allow_nan=False)
    # "##" starts a command in the logs of some CI systems, even in the middle of a line. It can
    # only occur inside strings, where escapes are allowed.
    return text.replace("##", "#\\u0023")


def _describe_replay(baseline: Contract, outcomes: list[ReplayOutcome]) -> JsonObject:
    """What the JSON report says about the sample calls, apart from changes in their results."""
    skipped: list[JsonValue] = [
        {"path": f"samples[{index}]", "tool": sample.tool}
        for index, (sample, outcome) in enumerate(zip(baseline.samples, outcomes, strict=True))
        if isinstance(outcome, CallSkipped)
    ]
    return {"samples": len(outcomes), "replayed": _count_replayed(outcomes), "skipped": skipped}


def _count_replayed(outcomes: list[ReplayOutcome]) -> int:
    return sum(isinstance(outcome, (ToolResponse, CallFailure)) for outcome in outcomes)


def _print_replayed(baseline: Contract, outcomes: list[ReplayOutcome]) -> None:
    """Say how many sample calls were made, and why others were not."""
    if not outcomes:
        _say(
            "Nothing was replayed: the contract has no sample calls. "
            "Use record --seed to add some.",
            style="yellow",
        )
        return
    replayed = _count_replayed(outcomes)
    message = f"Replayed {replayed} of {len(outcomes)} sample calls."
    if gone := sum(outcome is None for outcome in outcomes):
        message += f" Left out {gone}, because the server no longer has their tools."
    pairs = zip(baseline.samples, outcomes, strict=True)
    if skipped := [sample.tool for sample, outcome in pairs if isinstance(outcome, CallSkipped)]:
        names = list(dict.fromkeys(skipped))
        shown = ", ".join([*names[:_MAX_NAMES], *(["…"] if len(names) > _MAX_NAMES else [])])
        message += (
            f" Skipped {len(skipped)}, because their tools are not marked as read-only: "
            f"{escape_invisible(shown)}. Use --replay-all to run those too, side effects included."
        )
    _say(message, style="none" if replayed == len(outcomes) else "yellow")


def _print_report(report: DriftReport, *, failed: bool) -> None:
    console = _console()
    if not report.changes:
        console.print(Text("No drift: the server matches the contract.", style="green"))
        return

    table = Table(box=box.ROUNDED, header_style="bold")
    table.add_column("Severity", no_wrap=True)
    for title, ratio in (("Item", 2), ("Location", 3), ("Change", 4), ("Before", 3), ("After", 3)):
        table.add_column(title, ratio=ratio, overflow="fold")
    previous: Severity | None = None
    rows = _join_equal(report.changes)
    for change, names in rows:
        if previous not in (None, change.severity):
            table.add_section()
        previous = change.severity
        before, after = _show_values(change)
        # `Text`, because server-supplied strings must not be read as Rich markup.
        table.add_row(
            Text(change.severity.upper(), style=_STYLES[change.severity]),
            Text(escape_invisible(_name_items(change.subject, names))),
            Text(escape_invisible(change.path)),
            Text(escape_invisible(change.message)),
            Text(before),
            Text(after),
        )
    console.print(table)
    if len(rows) < len(report.changes):
        console.print(
            f"Equal changes share a row: {len(rows)} row{'' if len(rows) == 1 else 's'} "
            f"for {len(report.changes)} changes. Use --json to list each one.",
            soft_wrap=True,
        )

    counts = ", ".join(f"{len(report.of(severity))} {severity}" for severity in Severity)
    verdict = Text("FAILED", style="bold red") if failed else Text("PASSED", style="bold green")
    console.print(verdict.append(f"  {counts}", style="none"))


_MAX_NAMES: Final = 5
_MAX_SHOWN: Final = 240
_CONTEXT: Final = 30


def _join_equal(changes: Iterable[Change]) -> list[tuple[Change, list[str]]]:
    """Join changes that only differ in the name of the tool, with the names of all of them.

    Each stands where the first of them was, so the most severe ones stay first.
    """
    rows: dict[str, tuple[Change, list[str]]] = {}
    for change in changes:
        where = [change.severity, change.subject, change.path]
        key = json.dumps([*where, change.message, change.before, change.after])
        _, names = rows.setdefault(key, (change, []))
        if change.name not in names:
            names.append(change.name)
    return list(rows.values())


def _name_items(subject: str, names: list[str]) -> str:
    if len(names) == 1:
        return f"{subject} {names[0]}"
    shown = ", ".join([*names[:_MAX_NAMES], *(["…"] if len(names) > _MAX_NAMES else [])])
    return f"{len(names)} {subject}s: {shown}"


def _show_values(change: Change) -> tuple[str, str]:
    before, after = change.before, change.after
    if isinstance(before, str) and isinstance(after, str):
        before, after = _crop_to_difference(before, after)
    return _show(before), _show(after)


def _crop_to_difference(before: str, after: str) -> tuple[str, str]:
    """Cut away what two long texts share, so that an edit near the end stays visible."""
    if max(len(before), len(after)) <= _MAX_SHOWN:
        return before, after
    start = _shared_length(before, after)
    rest_before, rest_after = before[start:], after[start:]
    shared_end = _shared_length(rest_before[::-1], rest_after[::-1])

    def crop(text: str) -> str:
        first = max(0, start - _CONTEXT)
        last = min(len(text), len(text) - shared_end + _CONTEXT)
        return f"{'…' if first else ''}{text[first:last]}{'…' if last < len(text) else ''}"

    return crop(before), crop(after)


def _shared_length(first: str, second: str) -> int:
    """The number of characters two texts have in common at the start."""
    pairs = enumerate(zip(first, second, strict=False))
    return next((i for i, (a, b) in pairs if a != b), min(len(first), len(second)))


def _show(value: JsonValue) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = escape_invisible(text)
    return text if len(text) <= _MAX_SHOWN else f"{text[:_MAX_SHOWN]}…"
