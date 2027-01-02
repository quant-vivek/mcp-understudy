"""The script behind the GitHub Action: inputs, outputs, job summary and log."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from helpers import EXAMPLE, MCP_UNDERSTUDY, SERVER_SCRIPT, STRING, contract, obj, tool
from mcp_understudy import save_contract

if TYPE_CHECKING:
    from collections.abc import Callable

SCRIPT = Path(__file__).parent.parent / "action" / "verify.py"
EXAMPLE_MOCK = f'"{MCP_UNDERSTUDY}" mock "{EXAMPLE}"'


@dataclass
class Outcome:
    exit_code: int
    log: str
    summary: str
    outputs: dict[str, str]


@pytest.fixture
def act(tmp_path: Path) -> Callable[..., Outcome]:
    """Run the script as the action does, with the given inputs and environment variables."""

    def run(env: dict[str, str] | None = None, **inputs: str) -> Outcome:
        summary, output = tmp_path / "summary.md", tmp_path / "output.txt"
        for file in (summary, output):
            file.write_text("")
        process = subprocess.run(
            [sys.executable, str(SCRIPT)],
            env={
                **os.environ,
                "GITHUB_ACTIONS": "true",  # Makes Typer use colours, even in a file.
                "RUNNER_TEMP": str(tmp_path),
                "GITHUB_STEP_SUMMARY": str(summary),
                "GITHUB_OUTPUT": str(output),
                **{f"INPUT_{name.upper()}": value for name, value in inputs.items()},
                **(env or {}),
            },
            capture_output=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        lines = output.read_text().splitlines()
        return Outcome(
            process.returncode,
            process.stdout + process.stderr,
            summary.read_text(encoding="utf-8"),
            dict(line.split("=", 1) for line in lines),
        )

    return run


def _write(path: Path, *tools: dict[str, Any]) -> Path:
    save_contract(contract(tools=list(tools)), path)
    return path


def test_unchanged_server(act: Callable[..., Outcome]) -> None:
    # Block scalars in YAML end in a newline.
    result = act(target=f"{EXAMPLE_MOCK}\n", contract=str(EXAMPLE), strict="true")
    assert result.exit_code == 0, result.log
    assert result.outputs["drifted"] == "false"
    assert json.loads(Path(result.outputs["report"]).read_text())["exitCode"] == 0
    assert "PASSED" in result.summary


def test_drifted_server(act: Callable[..., Outcome], tmp_path: Path) -> None:
    before = _write(tmp_path / "before.json", tool("gone"), tool(description="One two."))
    after = _write(tmp_path / "after.json", tool(description="One three."))
    result = act(target=f'"{MCP_UNDERSTUDY}" mock "{after}"', contract=str(before))
    assert result.exit_code == 1, result.log
    assert result.outputs["drifted"] == "true"
    assert json.loads(Path(result.outputs["report"]).read_text())["exitCode"] == 1
    summary = re.sub(r"</?code>", "", unescape(result.summary))
    assert "FAILED" in summary
    assert "1 breaking, 1 warning" in summary
    assert "| BREAKING | tool gone |" in summary
    assert "| One two. | One three. |" in summary


def test_strict_and_description_threshold(act: Callable[..., Outcome], tmp_path: Path) -> None:
    before = _write(tmp_path / "before.json", tool(description="One two three four."))
    after = _write(tmp_path / "after.json", tool(description="One two three five."))
    inputs = {"target": f'"{MCP_UNDERSTUDY}" mock "{after}"', "contract": str(before)}
    assert act(**inputs, strict="false").exit_code == 0
    assert act(**inputs, strict="true").exit_code == 1
    assert act(**inputs, strict="true", description_threshold="0.9").exit_code == 0


def test_replay_only_when_asked_for(act: Callable[..., Outcome]) -> None:
    # The mock answers the recorded calls of the example as they were recorded.
    inputs = {"target": EXAMPLE_MOCK, "contract": str(EXAMPLE)}
    result = act(**inputs, replay="all")
    assert result.exit_code == 0, result.log
    assert re.search(r"Replayed (\d+) of \1 sample calls", result.log)
    assert "skipped" not in result.summary
    for off in ("false", ""):
        result = act(**inputs, replay=off)
        assert result.exit_code == 0, result.log
        assert "eplayed" not in result.log + result.summary


def test_replay_names_the_tools_it_skipped(act: Callable[..., Outcome]) -> None:
    result = act(target=EXAMPLE_MOCK, contract=str(EXAMPLE), replay="true")
    assert result.exit_code == 0, result.log
    assert "Replayed 3 of 4 sample calls" in result.log
    assert "Replayed 3 of 4 sample calls" in result.summary
    assert "<code>save&#95;favourite</code>" in result.summary


def test_headers_and_url(act: Callable[..., Outcome], http_mock_url: str) -> None:
    inputs = {"target": http_mock_url, "contract": str(EXAMPLE)}
    result = act(**inputs, headers="X-First: visible-one\n\nX-Second: visible-two\n")
    assert result.exit_code == 0, result.log
    result = act(**inputs, headers="X-First: visible-one\nvisible-two")
    assert result.exit_code == 2
    assert "--header must look like" in result.log
    assert "visible" not in result.log + result.summary


def test_environment_variables_are_passed_on_by_name(
    act: Callable[..., Outcome], tmp_path: Path
) -> None:
    path = tmp_path / "contract.json"
    server = f'"{sys.executable}" "{SERVER_SCRIPT}"'
    subprocess.run([MCP_UNDERSTUDY, "record", "-o", str(path), server], check=True, timeout=60)
    inputs = {"target": server, "contract": str(path)}
    drifted = {"DRIFTED": "1", "OTHER": "2"}
    result = act(drifted, **inputs)
    assert result.exit_code == 0, result.log
    assert "No drift" in result.summary
    assert act(drifted, **inputs, env_names="OTHER\nDRIFTED\n").exit_code == 1


@pytest.mark.parametrize(
    ("inputs", "message"),
    [
        ({"target": " \n"}, "'target' is empty"),
        ({"strict": "yes"}, "'strict' must be true or false"),
        ({"replay": "yes"}, "'replay' must be true, false or all"),
        ({"env_names": "NAME=visible"}, "'env' takes names"),
        ({"env_names": "NOT_IN_THE_ENVIRONMENT"}, "no such variable"),
        ({"description_threshold": "2"}, "description-threshold"),
        ({"contract": "missing.json"}, "cannot read missing.json"),
        # An option in the target would otherwise change what is checked.
        ({"target": "--help"}, "--help"),
    ],
)
def test_exit_code_2_when_there_is_nothing_to_compare(
    act: Callable[..., Outcome], inputs: dict[str, str], message: str
) -> None:
    result = act(**{"target": "no-such-command", "contract": str(EXAMPLE), **inputs})
    assert result.exit_code == 2, result.log
    assert message in result.log
    assert "visible" not in result.log
    assert "could not be compared" in result.summary
    assert result.outputs == {}


def test_hostile_text_stays_text(act: Callable[..., Outcome], tmp_path: Path) -> None:
    text = (
        "|\\| `code` ``` <img src=x> </code> [a](https://host.test) www.host.test @user #1 **b**\n"
        "\n# Heading\n::error::x\r::warning::y ##[error]z \x1b[31m\u200b\u202e &lt; $x$"
    )
    before = _write(tmp_path / "before.json", tool(description="Plain."))
    after = _write(tmp_path / "after.json", tool(description=text), tool(text))
    result = act(target=f'"{MCP_UNDERSTUDY}" mock "{after}"', contract=str(before), strict="true")
    assert result.exit_code == 1, result.log

    rows = [line for line in result.summary.splitlines() if line.startswith("|")]
    changes = json.loads(Path(result.outputs["report"]).read_text())["changes"]
    assert len(rows) == 2 + len(changes)  # The first two are the header and the separator.
    for row in rows[2:]:
        cells = row.strip("|").split("|")
        assert len(cells) == 6
        for cell in cells:
            # Only letters, digits, spaces and character references inside the code element.
            content = re.sub(r"^ (<code>(.*)</code>)? $", r"\2", cell)
            assert re.fullmatch(r"(\w| |&#\d+;)*", content), cell
    assert "<img src=x>" in unescape(result.summary)
    _assert_no_workflow_commands(result.log)


def test_server_errors_cannot_run_workflow_commands(
    act: Callable[..., Outcome], tmp_path: Path
) -> None:
    server = tmp_path / "server.py"
    server.write_text(
        "import sys\n"
        "sys.stderr.write('started\\n::error::x\\r  ::warning::y\\nz ##[error]z \\x1b[2J\\n')\n"
        "sys.stderr.write('\\x1b[31mcolour\\x1b[0m\\n')\n"
    )
    result = act(target=f'"{sys.executable}" "{server}"', contract=str(EXAMPLE))
    assert result.exit_code == 2
    assert "started" in result.log
    assert "\x1b" not in result.log
    assert "colour" in result.log
    assert "[31m" not in result.log
    _assert_no_workflow_commands(result.log)


def test_log_that_the_console_cannot_show(act: Callable[..., Outcome], tmp_path: Path) -> None:
    server = tmp_path / "server.py"
    server.write_text("import sys\nsys.stderr.buffer.write('\\u5929\\u6c17\\n'.encode())\n")
    target = f'"{sys.executable}" "{server}"'
    result = act({"PYTHONIOENCODING": "cp1252"}, target=target, contract="\u5929.json")
    assert result.exit_code == 2, result.log
    assert "Traceback" not in result.log
    assert "cannot read \u5929.json" in result.log
    result = act({"PYTHONIOENCODING": "cp1252"}, target=target, contract=str(EXAMPLE))
    assert result.exit_code == 2, result.log
    assert "| \u5929\u6c17" in result.log


def test_long_reports_are_cut(act: Callable[..., Outcome], tmp_path: Path) -> None:
    # GitHub drops a summary of more than 1 MiB.
    shared = "word " * 200
    before = _write(tmp_path / "before.json", tool("a", description=f"{shared}before"), tool())
    names = [f"{number}{'|' * 5000}" for number in range(150)]
    schema = obj(**dict.fromkeys(names, STRING))
    edited = tool("a", description=f"{shared}after")
    after = _write(tmp_path / "after.json", edited, tool(inputSchema=schema))
    result = act(target=f'"{MCP_UNDERSTUDY}" mock "{after}"', contract=str(before))
    assert result.exit_code == 0, result.log
    assert len(result.summary.encode()) < 1024 * 1024
    assert "Not shown: 51 warning, 1 info. The JSON report lists all changes." in result.summary
    # The edit is at the far end of a long text and still has to be visible.
    assert "word before" in result.summary
    assert "word after" in result.summary


def _summarise(act: Callable[..., Outcome], folder: Path, *tools: list[dict[str, Any]]) -> str:
    """The summary, as text, for a server whose tools changed from one list to another."""
    before, after = (_write(folder / f"{i}.json", *tools[i]) for i in range(2))
    result = act(target=f'"{MCP_UNDERSTUDY}" mock "{after}"', contract=str(before))
    return re.sub(r"</?code>", "", unescape(result.summary))


def test_the_same_change_of_several_tools_is_one_row(
    act: Callable[..., Outcome], tmp_path: Path
) -> None:
    def tools(names: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
        return [tool(name, inputSchema=schema) for name in names]

    before = [*tools("abcdefg", obj()), *tools("xyz", obj(p=STRING))]
    after = [*tools("abcdefg", obj("new", new=STRING)), *tools("xyz", obj("p", p=STRING))]
    summary = _summarise(act, tmp_path, before, after)
    rows = [line for line in summary.splitlines() if line.startswith("| BREAKING")]
    assert len(rows) == 2
    assert rows[0].startswith("| BREAKING | 7 tools: a, b, c, d, e, … | inputSchema.new |")
    assert rows[1].startswith("| BREAKING | 3 tools: x, y, z | inputSchema.p |")
    assert "**FAILED**: 10 breaking, 0 warning, 1 info" in summary
    assert "Equal changes share a row. The JSON report lists all changes." in summary


def test_summary_says_which_breaking_changes_it_leaves_out(
    act: Callable[..., Outcome], tmp_path: Path
) -> None:
    names = [f"p{number}" for number in range(130)]
    before = [tool(name, description="One.", inputSchema=obj()) for name in "ab"]
    schema = obj(*names, **dict.fromkeys(names, STRING))
    after = [tool(name, description="Two.", inputSchema=schema) for name in "ab"]
    summary = _summarise(act, tmp_path, before, after)
    rows = [line for line in summary.splitlines() if line.startswith("|")][2:]
    assert len(rows) == 100
    assert all(row.startswith("| BREAKING | 2 tools: a, b |") for row in rows)
    assert "Not shown: 60 breaking, 2 warning, 1 info. The JSON report lists" in summary


def _assert_no_workflow_commands(log: str) -> None:
    lines = re.split(r"[\r\n]+", log)
    assert not any(line.lstrip().startswith("::") or "##[" in line for line in lines), log
