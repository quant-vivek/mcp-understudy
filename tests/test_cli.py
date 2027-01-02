"""The command line: exit codes, messages and output."""

from __future__ import annotations

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import fields
from typing import TYPE_CHECKING, Any

import pytest
from typer.testing import CliRunner

import rude_server
from helpers import EXAMPLE, MCP_UNDERSTUDY, RAW_SERVER_SCRIPT, SERVER_SCRIPT, contract, tool
from mcp_understudy import (
    Change,
    ChangeKind,
    DriftReport,
    Severity,
    _sdk,
    load_contract,
    save_contract,
)
from mcp_understudy import cli as cli_module
from mcp_understudy.cli import _crop_to_difference, _report_json, app, split_command

if TYPE_CHECKING:
    from pathlib import Path

SERVER = (sys.executable, str(SERVER_SCRIPT))
RAW_SERVER = (sys.executable, str(RAW_SERVER_SCRIPT))


def run(*arguments: object) -> Any:
    """Run the command in this process."""
    return CliRunner().invoke(app, [str(argument) for argument in arguments])


def _write(path: Path, *tools: dict[str, Any]) -> Path:
    save_contract(contract(tools=list(tools)), path)
    return path


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A contract recorded from the real test server."""
    path = tmp_path_factory.mktemp("recorded") / "contract.json"
    result = run("record", "--output", path, *SERVER)
    assert result.exit_code == 0, result.output
    return path


# -- exit codes of verify ----------------------------------------------------------------


def test_verify_passes_for_an_unchanged_server(recorded: Path) -> None:
    result = run("verify", "--strict", "-c", recorded, *SERVER)
    assert result.exit_code == 0, result.output
    assert "No drift" in result.output


def test_verify_fails_for_a_drifted_server(recorded: Path) -> None:
    result = run("verify", "-c", recorded, "--env", "DRIFTED=1", *SERVER)
    assert result.exit_code == 1, result.output
    for text in ("BREAKING", "required parameter added", "no longer", "FAILED  2 breaking"):
        assert text in result.output


def test_verify_over_http_and_sse(
    recorded: Path, http_server_url: str, sse_server_url: str
) -> None:
    # The transport of a URL is worked out from its path.
    for url in (http_server_url, sse_server_url):
        result = run("verify", "-c", recorded, "-H", "X-Test: 1", url)
        assert result.exit_code == 0, result.output


def _raw_contract(path: Path, protocol_version: str, *names: str) -> Path:
    """What a client that uses this protocol version would have recorded from the raw server."""
    server = {"name": "raw", "version": "1", "protocolVersion": protocol_version}
    tools = [tool(name) for name in ("echo", "refuse", "garble", *names)]
    save_contract(contract(server=server, tools=tools), path)
    return path


@pytest.mark.parametrize("options", [(), ("--replay",)], ids=["declared", "replay"])
def test_verify_compares_over_the_protocol_of_the_contract(
    tmp_path: Path, options: tuple[str, ...]
) -> None:
    path = _raw_contract(tmp_path / "contract.json", "2025-06-18", "old_only")
    result = run("verify", "--strict", *options, "-c", path, *RAW_SERVER)
    assert result.exit_code == 0, result.output
    assert "No drift" in result.output


def test_verify_when_the_contract_uses_a_newer_protocol(tmp_path: Path) -> None:
    path = _raw_contract(tmp_path / "contract.json", "2026-07-28", "new_only")
    result = run("verify", "-c", path, *RAW_SERVER)
    if _sdk.IS_V2:
        assert result.exit_code == 0, result.output
        return
    # The server shows this client other tools. That says nothing about whether it has changed.
    assert result.exit_code == 2, result.output
    assert result.stdout == ""
    assert "recorded over MCP protocol 2026-07-28" in result.stderr
    assert "BREAKING" not in result.output


def test_verify_passes_over_an_older_protocol_if_nothing_differs(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    assert run("record", "-o", path, *SERVER).exit_code == 0
    data = json.loads(path.read_text())
    data["server"]["protocolVersion"] = "2026-07-28"
    path.write_text(json.dumps(data))
    result = run("verify", "--strict", "-c", path, *SERVER)
    assert result.exit_code == 0, result.output


def test_warnings_fail_only_when_strict(tmp_path: Path) -> None:
    before = _write(tmp_path / "before.json", tool(description="Returns one two three four."))
    after = _write(tmp_path / "after.json", tool(description="Returns one two three five."))
    verify = ("verify", "-c", before)
    mock = (MCP_UNDERSTUDY, "mock", after)
    assert run(*verify, *mock).exit_code == 0
    assert run(*verify, "--strict", *mock).exit_code == 1
    assert run(*verify, "--strict", "--description-threshold", "0.9", *mock).exit_code == 0


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("verify", "-c", "missing.json", "server"), "cannot read missing.json"),
        (("record", "no-such-command"), "no-such-command"),
        (("record", sys.executable, "-c", "pass"), "onnection closed"),
        (("record", "http://127.0.0.1:9/mcp"), "cannot record http://127.0.0.1:9/mcp"),
        (("mock", "missing.json"), "cannot read missing.json"),
    ],
)
def test_exit_code_2_when_the_command_cannot_do_its_job(
    arguments: tuple[str, ...],
    message: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    result = run(*arguments)
    assert result.exit_code == 2, result.output
    assert message in result.output
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("verify",),
        ("record", "http://host.test/mcp", "-o", "after-the-url.json"),
        ("record", "--header", "no colon", "http://host.test/mcp"),
        ("record", "--header", "X-Test: 1", "python"),
        ("record", "--transport", "sse", "python"),
        ("record", "--env", "A=1", "http://host.test/mcp"),
        ("record", "--env", "NOT_IN_THE_ENVIRONMENT", "python"),
        ("record", "--env", "=1", "python"),
        ("record", "--timeout", "0", "python"),
        ("verify", "--description-threshold", "2", "python"),
        ("mock", "--port", "0"),
    ],
)
def test_usage_errors(arguments: tuple[str, ...]) -> None:
    assert run(*arguments).exit_code == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ("--header", "do-not-show", "http://host.test/mcp"),
        ("http://host.test/mcp", "--header=X-Key: do-not-show"),
        ("http://host.test/mcp", "-HX-Key: do-not-show"),
        ("http://host.test/mcp", "X-Key: do-not-show"),
        ("--env", "=do-not-show", "python"),
    ],
)
def test_usage_errors_do_not_repeat_credentials(arguments: tuple[str, ...]) -> None:
    result = run("record", *arguments)
    assert result.exit_code == 2
    assert "do-not-show" not in result.output


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("python 'server.py", "quote"),
        ("http://[x/mcp", "the URL is not valid"),
        ("http://host.test:port/mcp", "the URL is not valid"),
        ("wss://user:do-not-show@host.test/mcp", "only http and https"),
        (" HTTP://user:do-not-show@127.0.0.1:9/mcp?q=do-not-show", "http://127.0.0.1:9/mcp: "),
    ],
)
@pytest.mark.parametrize("command", ["record", "verify"])
def test_targets_that_make_no_sense(command: str, target: str, message: str) -> None:
    options = ("-c", EXAMPLE) if command == "verify" else ()
    result = run(command, *options, target)
    _assert_one_line_error(result, message)
    assert "do-not-show" not in result.stderr


@pytest.mark.parametrize("command", ["mock", "verify"])
def test_deeply_nested_contract_file(command: str, tmp_path: Path) -> None:
    path = _write(tmp_path / "deep.json", tool(inputSchema={"x": "?"}))
    path.write_text(path.read_text().replace('"?"', "[" * 100_000 + "]" * 100_000))
    arguments = (path,) if command == "mock" else ("-c", path, *SERVER)
    _assert_one_line_error(run(command, *arguments), "nested too deeply")


@pytest.mark.parametrize("number", ["nan", "inf"])
def test_record_of_a_server_that_sends_numbers_json_does_not_have(
    number: str, tmp_path: Path
) -> None:
    script = RAW_SERVER_SCRIPT.read_text().replace(
        '"inputSchema": {"type": "object"}',
        f'"inputSchema": {{"type": "object", "maximum": float("{number}")}}',
    )
    path = _write(tmp_path / "contract.json", tool())
    before = path.read_bytes()
    _assert_one_line_error(run("record", "-o", path, sys.executable, "-c", script), "NaN")
    assert path.read_bytes() == before


def _assert_one_line_error(result: Any, message: str) -> None:
    assert result.exit_code == 2, result.output
    (line,) = result.stderr.splitlines()
    assert line.startswith("error: ")
    assert message in line


@pytest.mark.parametrize(
    ("error", "exit_code", "message"),
    [
        (RecursionError("do-not-show"), 2, "unexpected RecursionError at cli.py:"),
        (ExceptionGroup("do-not-show", [ValueError("do-not-show")]), 2, "unexpected ExceptionG"),
        (SystemExit(1), 2, ""),
        (BrokenPipeError(), 2, ""),
        # What a shell reports for a command that was stopped with Ctrl-C.
        (KeyboardInterrupt(), 130, ""),
    ],
    ids=["exception", "group", "exit", "pipe", "interrupt"],
)
def test_nothing_unexpected_looks_like_drift(
    error: BaseException,
    exit_code: int,
    message: str,
    recorded: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: object, **__: object) -> None:
        raise error

    monkeypatch.setattr(cli_module, "diff_contracts", fail)
    result = run("verify", "-c", recorded, *SERVER)
    assert result.exit_code == exit_code, result.output
    assert message in result.stderr
    assert "do-not-show" not in result.output  # It could hold a credential.
    assert "Traceback" not in result.output


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX shell")
@pytest.mark.parametrize("options", ["", "--json"])
def test_a_closed_pipe_does_not_look_like_drift(recorded: Path, options: str) -> None:
    verify = f"'{MCP_UNDERSTUDY}' verify {options} -c '{recorded}' '{SERVER[0]}' '{SERVER[1]}'"
    # The reader is gone long before there is a report.
    process = subprocess.run(
        ["/bin/sh", "-c", f'{{ {verify}; echo "exit $?" >&2; }} | true'],
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    assert "exit 2" in process.stderr
    assert "Traceback" not in process.stderr
    assert "BrokenPipe" not in process.stderr


def test_verify_with_the_contract_as_target(
    recorded: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for target in ((recorded, *SERVER), (recorded,)):
        result = run("verify", *target)
        _assert_one_line_error(result, "To compare with it, use --contract")
    # Only a file that is there can have been meant as the contract.
    monkeypatch.chdir(tmp_path)
    result = run("verify", "-c", recorded, "missing.json")
    assert result.exit_code == 2
    assert "--contract" not in result.output


@pytest.mark.parametrize("options", [(), ("--replay",)], ids=["declared", "replay"])
def test_errors_of_verify_do_not_speak_of_recording(
    recorded: Path, options: tuple[str, ...]
) -> None:
    result = run("verify", *options, "-c", recorded, sys.executable, "-c", "pass")
    assert result.exit_code == 2
    assert "cannot check command" in result.stderr
    assert "cannot record" not in result.stderr


def test_options_after_the_server_command_are_passed_on_with_a_warning(
    recorded: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    script = tmp_path / "server.py"
    script.write_text(
        f"import runpy, sys\nprint(*sys.argv[1:], file=open('arguments.txt', 'w'))\n"
        f"sys.argv[1:] = []\nrunpy.run_path({SERVER[1]!r}, run_name='__main__')\n"
    )
    verify = ("verify", "--json", "-c", recorded, sys.executable, script)
    result = run(*verify, "--strict", "--contract=x", "--own-option", "value")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["failed"] is False
    (line,) = (line for line in result.stderr.splitlines() if line.startswith("warning: "))
    assert "--strict, --contract" in line
    assert "If that was meant for verify, put it before the server." in line
    assert "own-option" not in line
    passed_on = (tmp_path / "arguments.txt").read_text()
    assert passed_on == "--strict --contract=x --own-option value\n"

    result = run("record", sys.executable, script, "--output", "x.json")
    assert result.exit_code == 0, result.output
    assert "warning: --output " in result.stderr
    assert "If that was meant for record" in result.stderr

    # Options of `record`, options that servers often have too, and a quoted command line.
    for target in (
        (sys.executable, script, "--output", "--strictly"),
        (sys.executable, script, "--transport", "stdio", "--timeout=5", "--header", "a: b"),
        (sys.executable, script, "-e", "KEY", "-c", "--env", "KEY", "--help", "--version"),
        (f'"{sys.executable}" "{script}" --strict',),
    ):
        result = run("verify", "-c", recorded, *target)
        assert result.exit_code == 0, result.output
        assert "warning: " not in result.stderr


def test_version() -> None:
    result = run("--version")
    assert result.exit_code == 0
    assert result.output.startswith("mcp-understudy ")


# -- verify --json -----------------------------------------------------------------------


def test_json_for_an_unchanged_server(recorded: Path) -> None:
    result = run("verify", "--json", "--strict", "-c", recorded, *SERVER)
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "formatVersion": 1,
        "failed": False,
        "exitCode": 0,
        "counts": {"breaking": 0, "warning": 0, "info": 0},
        "replay": None,
        "changes": [],
    }


def test_json_lists_every_field_of_every_change(tmp_path: Path) -> None:
    before = _write(tmp_path / "before.json", tool(description="One two three."), tool("gone"))
    after = _write(tmp_path / "after.json", tool(description="One two four."))
    verify = ("verify", "--json", "-c", before)
    mock = (MCP_UNDERSTUDY, "mock", after)
    result = run(*verify, *mock)
    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)
    assert (report["failed"], report["exitCode"]) == (True, 1)
    assert report["counts"]["breaking"] == 1
    assert report["counts"]["warning"] == 1
    assert sum(report["counts"].values()) == len(report["changes"])
    assert all(set(c) == {field.name for field in fields(Change)} for c in report["changes"])
    removed, reworded = report["changes"][:2]
    assert (removed["severity"], removed["kind"], removed["name"]) == (
        "breaking",
        "removed",
        "gone",
    )
    assert (reworded["before"], reworded["after"]) == ("One two three.", "One two four.")
    assert 0 < reworded["drift"] < 1


def test_json_follows_strict_and_the_description_threshold(tmp_path: Path) -> None:
    before = _write(tmp_path / "before.json", tool(description="Returns one two three four."))
    after = _write(tmp_path / "after.json", tool(description="Returns one two three five."))
    mock = (MCP_UNDERSTUDY, "mock", after)
    for options, code in (
        ((), 0),
        (("--strict",), 1),
        (("--strict", "--description-threshold", "0.9"), 0),
    ):
        result = run("verify", "--json", "-c", before, *options, *mock)
        report = json.loads(result.stdout)
        assert (result.exit_code, report["exitCode"], report["failed"]) == (code, code, bool(code))


def test_json_leaves_stdout_empty_when_the_comparison_fails(tmp_path: Path) -> None:
    result = run("verify", "--json", "-c", tmp_path / "missing.json", "server")
    assert (result.exit_code, result.stdout) == (2, "")
    assert "cannot read" in result.stderr


def test_json_is_harmless_and_lossless_for_hostile_text() -> None:
    # Escape sequences, invisible characters, a lone surrogate, and the ``##`` that starts a
    # command in the logs of GitHub Actions and Azure Pipelines, wherever it is on the line.
    text = (
        "\x1b[2J \x7f \x9b \u200b \u3164 \U000e0041 \ud800 \n::error::x\r##[error] ###vso[x] \\##"
    )
    change = Change(
        Severity.INFO, ChangeKind.ADDED, "tool", text, text, text, {text: [text]}, float("nan")
    )
    output = _report_json(DriftReport((change,)), exit_code=0)
    assert output.replace("\n", "").isprintable()
    assert output.isascii()
    assert "##" not in output
    assert not any(line.lstrip().startswith("::") for line in output.splitlines())

    (shown,) = json.loads(output, parse_constant=pytest.fail)["changes"]
    assert [shown["name"], shown["path"], shown["message"]] == [text] * 3
    assert shown["before"] == {text: [text]}
    assert shown["after"] == "NaN"  # JSON has no such number.


# -- verify --replay ---------------------------------------------------------------------


@pytest.fixture
def two_forecasts(tmp_path: Path) -> Path:
    """A contract with two recorded calls to one tool."""
    seed, output = tmp_path / "seed.yaml", tmp_path / "sampled.json"
    seed.write_text(
        "calls:\n  - {tool: forecast, arguments: {city: Oslo}}\n"
        "  - {tool: forecast, arguments: {city: Bergen}}\n"
    )
    result = run("record", "-o", output, "--seed", seed, *SERVER)
    assert result.exit_code == 0, result.output
    return output


def test_replay_of_an_unchanged_server(two_forecasts: Path) -> None:
    result = run("verify", "--replay", "--strict", "-c", two_forecasts, *SERVER)
    assert result.exit_code == 0, result.output
    assert "Replayed 2 of 2 sample calls" in result.output
    assert "No drift" in result.output


@pytest.fixture
def changed_forecast(two_forecasts: Path, tmp_path: Path) -> Path:
    """The same contract, but the second result has lost a field."""
    changed = tmp_path / "changed.json"
    text = two_forecasts.read_text()
    arguments, response = '"city": "Bergen"\n', '"city": "Bergen",\n'
    assert text.count(arguments) == text.count(response) == 1
    changed.write_text(text.replace(response, ""))
    return changed


def test_replay_finds_a_changed_result(two_forecasts: Path, changed_forecast: Path) -> None:
    verify = ("verify", "-c", two_forecasts)
    mock = (MCP_UNDERSTUDY, "mock", changed_forecast)
    # Only running the calls shows it, and that has to be asked for.
    assert run(*verify, *mock).exit_code == 0
    result = run(*verify, "--replay", *mock)
    assert result.exit_code == 1, result.output
    assert "samples[1]" in result.output
    assert "samples[0]" not in result.output
    assert "Bergen" not in result.output


def test_replay_with_json(two_forecasts: Path, changed_forecast: Path) -> None:
    mock = (MCP_UNDERSTUDY, "mock", changed_forecast)
    result = run("verify", "--json", "--replay", "-c", two_forecasts, *mock)
    assert result.exit_code == 1, result.output
    report = json.loads(result.stdout)  # Fails if anything else is on stdout.
    assert "Replayed 2 of 2 sample calls" in result.stderr
    (change,) = (change for change in report["changes"] if change["kind"] == "behaviour")
    assert (change["severity"], change["name"]) == ("breaking", "forecast")
    assert change["path"].startswith("samples[1]")


def test_replay_skips_tools_that_are_gone(two_forecasts: Path, tmp_path: Path) -> None:
    other = _write(tmp_path / "other.json", tool("other"))
    result = run("verify", "--replay", "-c", two_forecasts, MCP_UNDERSTUDY, "mock", other)
    assert result.exit_code == 1, result.output
    assert "Replayed 0 of 2 sample calls" in result.output
    assert "tool removed" in result.output


def test_replay_without_samples_says_so(recorded: Path) -> None:
    result = run("verify", "--replay", "-c", recorded, *SERVER)
    assert result.exit_code == 0, result.output
    assert "Nothing was replayed" in result.output


def test_replay_of_an_unreachable_server(two_forecasts: Path) -> None:
    result = run("verify", "--replay", "-c", two_forecasts, sys.executable, "-c", "pass")
    assert result.exit_code == 2, result.output


@pytest.fixture
def mixed_samples(tmp_path: Path) -> Path:
    """A contract with recorded calls to a read-only tool and to one that does not say."""
    seed, output = tmp_path / "seed.yaml", tmp_path / "mixed.json"
    seed.write_text(
        "calls:\n  - {tool: read_env, arguments: {name: HOME}}\n"
        "  - {tool: forecast, arguments: {city: Oslo}}\n"
        "  - {tool: read_env, arguments: {name: NOPE}}\n"
    )
    result = run("record", "-o", output, "--seed", seed, *SERVER)
    assert result.exit_code == 0, result.output
    return output


def test_replay_runs_only_read_only_tools(mixed_samples: Path) -> None:
    result = run("verify", "--replay", "-c", mixed_samples, *SERVER)
    assert result.exit_code == 0, result.output
    assert "Replayed 1 of 3 sample calls" in result.output
    assert "Skipped 2" in result.output
    assert result.output.count("read_env") == 1
    assert "--replay-all" in result.output


@pytest.mark.parametrize("options", [("--replay-all",), ("--replay", "--replay-all")])
def test_replay_all_runs_every_tool(mixed_samples: Path, options: tuple[str, ...]) -> None:
    result = run("verify", *options, "-c", mixed_samples, *SERVER)
    assert result.exit_code == 0, result.output
    assert "Replayed 3 of 3 sample calls" in result.output
    assert "Skipped" not in result.output


def test_json_says_what_was_replayed(mixed_samples: Path) -> None:
    verify = ("verify", "--json", "-c", mixed_samples)
    report = json.loads(run(*verify, "--replay", *SERVER).stdout)
    assert report["replay"] == {
        "samples": 3,
        "replayed": 1,
        "skipped": [
            {"path": "samples[0]", "tool": "read_env"},
            {"path": "samples[2]", "tool": "read_env"},
        ],
    }
    assert json.loads(run(*verify, "--replay-all", *SERVER).stdout)["replay"] == {
        "samples": 3,
        "replayed": 3,
        "skipped": [],
    }
    assert json.loads(run(*verify, *SERVER).stdout)["replay"] is None


# -- record ------------------------------------------------------------------------------


@pytest.fixture
def sampled(tmp_path: Path) -> Path:
    """A contract with a call to each of two tools, one of them changed by hand."""
    seed, output = tmp_path / "seed.yaml", tmp_path / "sampled.json"
    seed.write_text("calls:\n  - {tool: forecast, arguments: {city: Oslo}}\n  - {tool: fail}\n")
    assert run("record", "-o", output, "--seed", seed, *SERVER).exit_code == 0
    data = json.loads(output.read_text())
    data["samples"][0] |= {"response": {"structuredContent": {"password": "x"}}, "delaySeconds": 9}
    output.write_text(json.dumps(data))
    return output


def test_record_keeps_samples_without_running_them(sampled: Path) -> None:
    before = load_contract(sampled).samples
    result = run("record", "--keep-samples", "--no-redact", "-o", sampled, *SERVER)
    assert result.exit_code == 0, result.output
    assert load_contract(sampled).samples == before
    assert "Dropped" not in result.output


def test_record_masks_the_samples_it_keeps(sampled: Path) -> None:
    result = run("record", "--keep-samples", "-o", sampled, *SERVER)
    assert result.exit_code == 0, result.output
    first, _ = load_contract(sampled).samples
    assert first.response.structured_content == {"password": "[redacted]"}
    assert first.delay_seconds == 9


def test_seeded_calls_replace_the_samples_that_are_kept(sampled: Path, tmp_path: Path) -> None:
    seed = tmp_path / "more.yaml"
    seed.write_text(
        "calls:\n  - {tool: forecast, arguments: {city: Bergen}}\n"
        "  - {tool: forecast, arguments: {city: Oslo}}\n"
    )
    result = run("record", "--keep-samples", "--seed", seed, "-o", sampled, *SERVER)
    assert result.exit_code == 0, result.output
    oslo, failed, bergen = load_contract(sampled).samples
    assert oslo.delay_seconds is None
    assert oslo.response.structured_content is not None
    assert (failed.tool, bergen.arguments) == ("fail", {"city": "Bergen"})


def test_samples_of_tools_that_are_gone_are_dropped(sampled: Path, tmp_path: Path) -> None:
    other = _write(tmp_path / "other.json", tool("fail"))
    command = ("record", "--keep-samples", "-o", sampled, MCP_UNDERSTUDY, "mock", other)
    result = run(*command)
    assert result.exit_code == 0, result.output
    assert [sample.tool for sample in load_contract(sampled).samples] == ["fail"]
    assert "no longer has their tools: forecast" in result.output


def test_a_file_that_cannot_be_read_is_not_overwritten(tmp_path: Path) -> None:
    output = tmp_path / "broken.json"
    output.write_text("{")
    assert run("record", "--keep-samples", "-o", output, *SERVER).exit_code == 2
    assert output.read_text() == "{"
    missing = tmp_path / "missing.json"
    assert run("record", "--keep-samples", "-o", missing, *SERVER).exit_code == 0


def test_record_with_a_seed_file(tmp_path: Path) -> None:
    seed, output = tmp_path / "seed.yaml", tmp_path / "new" / "contract.json"
    seed.write_text(
        "calls:\n  - tool: forecast\n    arguments: {city: Oslo, day: 2026-01-15}\n  - tool: fail\n"
    )
    result = run("record", "-o", output, "--seed", seed, *SERVER)
    assert result.exit_code == 0, result.output
    assert "2 sample calls" in result.output
    assert "1 sample call(s) returned an error, recorded as is: fail" in result.output
    assert [sample.tool for sample in load_contract(output).samples] == ["forecast", "fail"]

    result = run("record", "-o", output, *SERVER)
    assert "Dropped 2 sample call(s) from the previous file" in result.output
    assert load_contract(output).samples == []


def test_record_keeps_everything_but_the_call_that_got_no_answer(tmp_path: Path) -> None:
    seed, output = tmp_path / "seed.yaml", tmp_path / "contract.json"
    seed.write_text("calls: [{tool: refuse}, {tool: echo}]")
    result = run("record", "-o", output, "--seed", seed, *RAW_SERVER)
    assert result.exit_code == 1, result.output
    assert "1 sample call)" in result.stdout
    assert "1 sample call(s) got no usable answer and were left out" in result.stderr
    assert "refuse: this client cannot do that" in result.stderr
    assert [sample.tool for sample in load_contract(output).samples] == ["echo"]


# Put together here, so that no scanner takes it for a real one.
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"


def _secretive_server(result: dict[str, Any], tool_fields: dict[str, Any] | None = None) -> Any:
    """The command for a raw server whose tools return the given result."""
    script = RAW_SERVER_SCRIPT.read_text()
    for old, new in (
        ('{"content": [{"type": "text", "text": "fine"}]}', repr(result)),
        ('{"name": name, ', f'{{"name": name, **{tool_fields or {}!r}, '),
        ('"this client cannot do that"', f'"no access with {AWS_KEY}"'),
    ):
        assert old in script
        script = script.replace(old, new)
    return sys.executable, "-c", script


def _seed(tmp_path: Path, *calls: dict[str, Any]) -> Path:
    path = tmp_path / "seed.json"
    path.write_text(json.dumps({"calls": list(calls)}))
    return path


def _secrets() -> dict[str, Any]:
    value = {"password": "hunter2", "pin": 1234, "note": f"key {AWS_KEY}, id C-77", "token": "t1"}
    return {
        "content": [{"type": "text", "text": json.dumps(value)}],
        "structuredContent": value,
    }


def test_record_masks_secrets_by_default(tmp_path: Path) -> None:
    path, server = tmp_path / "contract.json", _secretive_server(_secrets())
    result = run("record", "--seed", _seed(tmp_path, {"tool": "echo"}), "-o", path, *server)
    assert result.exit_code == 0, result.output
    value = {"password": "[redacted]", "pin": 1234, "note": "key [redacted], id C-77"}
    (sample,) = load_contract(path).samples
    assert sample.response.structured_content == {**value, "token": "t1"}
    assert json.loads(sample.response.content[0]["text"]) == {**value, "token": "t1"}  # type: ignore[arg-type]
    for shown in (path.read_text(), result.output):
        assert "hunter2" not in shown
        assert AWS_KEY not in shown
    assert "Masked 4 value(s): password (2), AWS access key (2)." in result.stdout
    assert "check the file" in result.stdout

    replayed = run("verify", "--replay", "--strict", "-c", path, *server)
    assert replayed.exit_code == 0, replayed.output
    assert "No drift" in replayed.output


def test_record_masks_names_and_patterns_of_the_user(tmp_path: Path) -> None:
    path, seed = tmp_path / "contract.json", _seed(tmp_path, {"tool": "echo"})
    own = ("--redact", "PIN", "--redact", "token", "--redact-pattern", r"C-\d+")
    result = run("record", "-s", seed, "-o", path, *own, *_secretive_server(_secrets()))
    assert result.exit_code == 0, result.output
    masked = {"password": "[redacted]", "pin": 0, "token": "[redacted]"}
    note = "key [redacted], id [redacted]"
    assert load_contract(path).samples[0].response.structured_content == {**masked, "note": note}
    assert "PIN (2)" in result.stdout
    assert "pattern 1 (2)" in result.stdout


def test_record_without_the_built_in_rules(tmp_path: Path) -> None:
    path, seed = tmp_path / "contract.json", _seed(tmp_path, {"tool": "echo"})
    record = ("record", "-s", seed, "-o", path, "--no-redact")
    result = run(*record, *_secretive_server(_secrets()))
    assert result.exit_code == 0, result.output
    assert (
        load_contract(path).samples[0].response.structured_content
        == (_secrets()["structuredContent"])
    )
    assert "Masked" not in result.output
    assert run(*record, "--redact", "pin", *_secretive_server(_secrets())).exit_code == 0
    assert load_contract(path).samples[0].response.structured_content == {
        **_secrets()["structuredContent"],
        "pin": 0,
    }


def test_record_leaves_out_calls_that_masking_would_break(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    calls = (
        {"tool": "echo", "arguments": {"password": "hunter2"}},
        {"tool": "refuse", "arguments": {"api_key": "hunter2"}},
        {"tool": "refuse"},
        {"tool": "echo"},
    )
    server = _secretive_server({"content": [{"type": "text", "text": "fine"}]})
    result = run("record", "--seed", _seed(tmp_path, *calls), "-o", path, *server)
    assert result.exit_code == 1, result.output
    assert [sample.arguments for sample in load_contract(path).samples] == [{}]
    assert result.stderr.splitlines() == [
        "1 sample call(s) got no usable answer and were left out:",
        "  refuse: no access with [redacted]",
        "2 sample call(s) were left out, because they would not work with a masked value:",
        "  echo: password in the arguments",
        "  refuse: api_key in the arguments",
    ]
    assert "hunter2" not in result.output + path.read_text()

    server = _secretive_server({"structuredContent": {AWS_KEY: 1}, "content": []})
    result = run("record", "--seed", _seed(tmp_path, {"tool": "echo"}), "-o", path, *server)
    assert result.exit_code == 1, result.output
    assert load_contract(path).samples == []
    assert "  echo: AWS access key in the name of a field" in result.stderr
    assert AWS_KEY not in result.output + path.read_text()


@pytest.mark.parametrize(("limit", "is_reported"), [(7, True), (20, False)])
def test_record_reports_masked_results_that_do_not_fit_the_schema(
    limit: int, is_reported: bool, tmp_path: Path
) -> None:
    password = {"type": "string", "maxLength": limit}
    # Python cannot read the pattern. The mock logs that, but here it would only confuse.
    properties = {"password": password, "other": {"pattern": r"\p{L}"}}
    schema = {"type": "object", "properties": properties}
    server = _secretive_server(
        {"content": [], "structuredContent": {"password": "hunter2"}}, {"outputSchema": schema}
    )
    path, seed = tmp_path / "contract.json", _seed(tmp_path, {"tool": "echo"})
    # In a process of its own, because pytest changes what happens to log messages.
    command = [MCP_UNDERSTUDY, "record", "--seed", str(seed), "-o", str(path), *server]
    result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    message = "1 masked result(s) do not fit the output schema of the tool"
    assert (message in result.stdout) == is_reported
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (("--redact-pattern", "ok", "--redact-pattern", "["), "pattern 2 is not a valid regular"),
        (("--redact", "_"), "cannot be the name of a field"),
    ],
)
def test_record_with_rules_that_make_no_sense(
    options: tuple[str, ...], message: str, tmp_path: Path
) -> None:
    path, seed = tmp_path / "contract.json", _seed(tmp_path, {"tool": "echo"})
    # It is reported before any call runs.
    result = run("record", "--seed", seed, "-o", path, *options, "no-such-command")
    _assert_one_line_error(result, message)
    assert not path.exists()


@pytest.mark.parametrize(
    "options", [("--redact", "x"), ("--redact-pattern", "x"), ("--no-redact",)], ids=" ".join
)
def test_masking_options_need_a_seed_file(options: tuple[str, ...], tmp_path: Path) -> None:
    result = run("record", "-o", tmp_path / "contract.json", *options, *SERVER)
    assert result.exit_code == 2
    # CI has colours, which start and end even within a word.
    assert "--seed" in re.sub(r"\x1b\[[\d;]*m", "", result.stderr)


def test_masking_options_after_the_server_give_a_warning(tmp_path: Path) -> None:
    path = tmp_path / "contract.json"
    script = f"import runpy; runpy.run_path({RAW_SERVER[1]!r}, run_name='__main__')"
    options = ("--redact=x", "--redact-pattern", "x", "--no-redact")
    result = run("record", "-o", path, sys.executable, "-c", script, *options)
    assert result.exit_code == 0, result.output
    assert "warning: --redact, --redact-pattern, --no-redact came after" in result.stderr


def test_record_passes_on_named_environment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PASSED_ON", "from-outside")
    seed, output = tmp_path / "seed.yaml", tmp_path / "contract.json"
    seed.write_text("calls: [{tool: read_env, arguments: {name: PASSED_ON}}]")
    result = run("record", "-o", output, "-s", seed, "-e", "PASSED_ON", *SERVER)
    assert result.exit_code == 0, result.output
    assert "from-outside" in str(load_contract(output).samples[0].response.content)


@pytest.mark.parametrize(
    ("text", "is_windows", "words"),
    [
        (
            "python server.py --name 'a b' \"c d\"",
            False,
            ["python", "server.py", "--name", "a b", "c d"],
        ),
        (r"my\ server # x", False, ["my server", "#", "x"]),
        (
            r'"C:\Program Files\node.exe" D:\a\s.js',
            True,
            [r"C:\Program Files\node.exe", r"D:\a\s.js"],
        ),
        (r'npx.cmd --dir="D:\my files\x" # y', True, ["npx.cmd", r"--dir=D:\my files\x", "#", "y"]),
    ],
)
def test_splitting_a_command_line(text: str, is_windows: bool, words: list[str]) -> None:
    assert split_command(text, is_windows=is_windows) == words


def test_record_accepts_a_command_line_in_one_argument(tmp_path: Path) -> None:
    output = tmp_path / "contract.json"
    result = run("record", "-o", output, f'"{SERVER[0]}" "{SERVER[1]}"')
    assert result.exit_code == 0, result.output


def test_failed_record_leaves_the_old_file_alone(tmp_path: Path) -> None:
    path = _write(tmp_path / "contract.json", tool())
    before = path.read_bytes()
    assert run("record", "-o", path, sys.executable, "-c", "pass").exit_code == 2
    assert path.read_bytes() == before


def test_invalid_seed_file(tmp_path: Path) -> None:
    seed = tmp_path / "seed.yaml"
    seed.write_text("calls: [{tol: forecast}]")
    result = run("record", "-o", tmp_path / "out.json", "--seed", seed, *SERVER)
    assert result.exit_code == 2
    assert "calls.0.tool: Field required" in result.output


# -- output ------------------------------------------------------------------------------


def test_hostile_text_cannot_control_the_terminal(tmp_path: Path) -> None:
    text = "x " * 300
    before = _write(tmp_path / "before.json", tool(description=f"{text}end"))
    hostile = f"{text}end \x1b[31mINJECTED [bold]markup[/bold]\x1b]0;title\x07 \u200b"
    after = _write(tmp_path / "after.json", tool(description=hostile), tool("[red]name\x1b[2J"))
    result = run("verify", "-c", before, MCP_UNDERSTUDY, "mock", after)
    assert result.exit_code == 0, result.output
    assert not {"\x1b", "\x07", "\u200b"} & set(result.stdout)
    # The markup is shown and not applied, and the edit at the far end was not cut off.
    assert "[red]name" in result.stdout
    assert "INJECTED" in result.stdout


def test_cropping_keeps_the_difference() -> None:
    start, end = "a" * 500, "b" * 500
    before, after = _crop_to_difference(start + end, f"{start}EDIT{end}")
    assert "EDIT" in after
    assert after.startswith("…")
    assert after.endswith("…")
    assert max(len(before), len(after)) < 100
    assert _crop_to_difference("short", "text") == ("short", "text")


def test_cropping_when_one_text_continues_the_other() -> None:
    before, after = _crop_to_difference("a" * 300, "a" * 300 + "EDIT")
    assert after.endswith("EDIT")
    assert len(before) < len(after) < 100


def test_mock_strict_refuses_unrecorded_calls(tmp_path: Path) -> None:
    seed, output = tmp_path / "seed.yaml", tmp_path / "contract.json"
    seed.write_text("calls: [{tool: get_forecast, arguments: {city: Oslo}}]")
    mock = (MCP_UNDERSTUDY, "mock", EXAMPLE)
    for options, is_error in (((), False), (("--strict",), True)):
        result = run("record", "-o", output, "--seed", seed, *mock, *options)
        assert result.exit_code == 0, result.output
        assert load_contract(output).samples[0].response.is_error is is_error


def test_mock_keeps_stdout_for_the_protocol() -> None:
    # With no client, stdin ends at once and the server stops without having said anything.
    process = subprocess.run(
        [MCP_UNDERSTUDY, "mock", str(EXAMPLE)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert (process.returncode, process.stdout) == (0, b"")


@pytest.mark.parametrize(
    "options", [("--help",), ("record",), ("verify",), ("verify", "--json"), ("bad\u5929",)]
)
def test_output_that_the_console_cannot_show(options: tuple[str, ...], tmp_path: Path) -> None:
    # What Windows uses by default when the output goes to a file or a pipe.
    script = RAW_SERVER_SCRIPT.read_text()
    for name in ("old_only", "raw"):
        script = script.replace(f'"{name}"', '"\u5929\u6c17"')
    path = _raw_contract(tmp_path / "contract.json", "2025-06-18")
    extra = {"record": ("-o", tmp_path / "new.json"), "verify": ("-c", path)}.get(options[0])
    target = () if extra is None else (*extra, sys.executable, "-c", script)
    process = subprocess.run(
        [MCP_UNDERSTUDY, *options, *map(str, target)],
        env={**os.environ, "PYTHONIOENCODING": "cp1252", "COLUMNS": "140"},
        capture_output=True,
        encoding="cp1252",
        timeout=30,
        check=False,
    )
    assert process.returncode == (2 if extra is None and options != ("--help",) else 0)
    assert "Traceback" not in process.stderr
    if options == ("verify",):
        assert "\\u5929\\u6c17" in process.stdout


@pytest.mark.parametrize("manner", ["banner", "log", "usage"])
def test_what_a_server_writes_is_shown_only_if_it_fails(tmp_path: Path, manner: str) -> None:
    server = [sys.executable, rude_server.__file__, manner]
    process = subprocess.run(
        [MCP_UNDERSTUDY, "record", "-o", str(tmp_path / "contract.json"), *server],
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    if manner != "usage":
        assert (process.returncode, process.stderr) == (0, "")
        assert "Recorded raw" in process.stdout
        return
    assert process.returncode == 2
    first, *rest = process.stderr.splitlines()
    assert first.startswith("error: cannot record command")
    assert first.endswith("The server wrote this to stdout, which is not MCP:")
    assert rest == ["  | Usage: rude <command>"]


def test_help_explains_the_default_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COLUMNS", "200")
    text = " ".join(run("record", "--help").output.replace("\u2502", " ").split())
    assert "60, and 120 for the first answer of a server started by command" in text


# -- mock --------------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
        return port


def test_mock_on_a_port_in_use() -> None:
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        result = run("mock", EXAMPLE, "--transport", "http", "--port", port)
    _assert_one_line_error(result, f"port {port} is already in use. Use --port to choose another")


def test_mock_on_an_address_of_another_machine() -> None:
    # Reserved for documentation, so no machine has it.
    options = ("--transport", "http", "--host", "192.0.2.1", "--port", _free_port())
    _assert_one_line_error(run("mock", EXAMPLE, *options), "cannot listen on 192.0.2.1")


if sys.platform != "win32":
    import fcntl
    import termios

    def _control_terminal() -> None:
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    @pytest.mark.parametrize(
        ("key", "exit_code"), [(b"\x03", -signal.SIGINT), (b"\x04", 0)], ids=["ctrl-c", "ctrl-d"]
    )
    def test_mock_in_a_terminal(key: bytes, exit_code: int) -> None:
        keyboard, terminal = os.openpty()
        # Without an echo of the key, which macOS would want to be read before the process ends.
        settings = termios.tcgetattr(terminal)
        settings[3] &= ~termios.ECHO
        termios.tcsetattr(terminal, termios.TCSANOW, settings)
        process = subprocess.Popen(
            [MCP_UNDERSTUDY, "mock", str(EXAMPLE)],
            stdin=terminal,
            stdout=terminal,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=_control_terminal,
        )
        limit = threading.Timer(20, process.kill)
        limit.start()
        try:
            assert process.stderr is not None
            line = process.stderr.readline().decode()
            assert "weather" in line
            assert "waiting for an MCP client" in line
            time.sleep(0.5)  # It says so right before it starts to read.
            os.write(keyboard, key)
            assert process.wait(timeout=5) == exit_code
            assert process.stderr.read() == b""
        finally:
            limit.cancel()
            process.kill()
            process.communicate()
            os.close(keyboard)
            os.close(terminal)


def test_mock_leaves_the_interrupt_handler_as_it_was() -> None:
    script = (
        "import signal, sys, threading\n"
        "from mcp_understudy.cli import app\n"
        "def mock(): app(['mock', sys.argv[1]], standalone_mode=False)\n"
        "before = signal.getsignal(signal.SIGINT)\n"
        "mock()\n"
        "assert signal.getsignal(signal.SIGINT) is before\n"
    )
    in_thread = (
        "import sys, threading\n"
        "from mcp_understudy.cli import app\n"
        "codes = []\n"
        "def mock(): codes.append(app(['mock', sys.argv[1]], standalone_mode=False))\n"
        "thread = threading.Thread(target=mock)\nthread.start()\nthread.join()\n"
        "assert codes == [None], codes\n"
    )
    for code in (script, in_thread):
        process = subprocess.run(
            [sys.executable, "-c", code, str(EXAMPLE)],
            input=b"",  # Not DEVNULL, which counts as a terminal on Windows.
            capture_output=True,
            timeout=30,
            check=False,
        )
        assert (process.returncode, process.stderr) == (0, b"")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such signals")
@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
def test_mock_stops_on_a_signal(number: signal.Signals) -> None:
    process = subprocess.Popen(
        [MCP_UNDERSTUDY, "mock", str(EXAMPLE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        process.stdin.write(b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n')
        process.stdin.flush()
        assert b'"id":1' in process.stdout.readline()
        process.send_signal(number)
        assert process.wait(timeout=5) == -number
    finally:
        process.kill()
        _, errors = process.communicate()
    assert errors == b""


@pytest.mark.skipif(sys.platform == "win32", reason="Windows reports a closed pipe differently")
def test_mock_whose_client_has_gone_away() -> None:
    process = subprocess.Popen(
        [MCP_UNDERSTUDY, "mock", str(EXAMPLE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert process.stdout is not None
    process.stdout.close()
    _, errors = process.communicate(b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}\n', timeout=30)
    assert (process.returncode, errors) == (2, b"")
