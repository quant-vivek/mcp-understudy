"""The part of the GitHub Action in ``action.yml`` that runs ``mcp-understudy verify``.

It passes the action's inputs on, then turns the JSON report into a job summary and outputs. It
exits with the exit code of ``verify``. Only the standard library is used, and nothing of the
package but its command, because a workflow can choose another version of the package.

The inputs and everything that comes from the server are untrusted. No value of a header is
printed, and no text of the server reaches the log or the summary without being escaped.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from io import TextIOWrapper
from pathlib import Path
from typing import Any

EXIT_ERROR = 2

# GitHub drops a job summary of more than 1 MiB. These limits keep it well below that.
MAX_ROWS = 100
MAX_NAMES = 5
MAX_CELL = 240
CONTEXT = 30

COLOUR = re.compile(r"\x1b\[[\d;]*m")


def main() -> int:
    # GitHub reads the log as UTF-8. Windows would use another encoding, which lacks most letters.
    utf8 = {**os.environ, "PYTHONIOENCODING": "utf-8:backslashreplace"}
    if isinstance(sys.stdout, TextIOWrapper):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    folder = Path(tempfile.mkdtemp(prefix="mcp-understudy-", dir=os.environ["RUNNER_TEMP"]))
    report_path, log_path = folder / "report.json", folder / "log.txt"
    try:
        command = _command()
    except ValueError as error:
        print(f"error: {error}")
        exit_code = EXIT_ERROR
    else:
        # Not straight to the log, where a line of a server's output could be a workflow command.
        with report_path.open("wb") as report_file, log_path.open("wb") as log_file:
            exit_code = subprocess.run(  # noqa: S603 - running the given server is the purpose
                command,
                env=utf8,
                stdin=subprocess.DEVNULL,
                stdout=report_file,
                stderr=log_file,
                check=False,
            ).returncode
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            # Colours only get in the way here, and Typer always uses them in GitHub Actions.
            print(f"| {_visible(COLOUR.sub('', line)).replace('##', '# #')}")

    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = None  # There is none if the comparison failed.
    if report is None:
        verdict = (
            "The server could not be compared with the contract. The log of the step says why."
        )
        _append("GITHUB_STEP_SUMMARY", f"### MCP contract\n\n{verdict}\n")
        return exit_code or EXIT_ERROR

    counts = ", ".join(f"{count} {severity}" for severity, count in report["counts"].items())
    print(f"{'FAILED' if exit_code else 'PASSED'}  {counts}")
    _append("GITHUB_STEP_SUMMARY", _summary(report, counts))
    _append("GITHUB_OUTPUT", f"drifted={'true' if exit_code else 'false'}\nreport={report_path}\n")
    return exit_code


def _command() -> list[str]:
    """The command line for the inputs. Values are joined to their options with ``=``, and the
    target follows ``--``, so that none of them can be taken for an option."""
    target = _input("target")
    if not target:
        raise ValueError("the input 'target' is empty")
    command = [str(Path(sys.executable).with_name("mcp-understudy")), "verify", "--json"]
    if contract := _input("contract"):
        command.append(f"--contract={contract}")
    strict, replay = _input("strict").lower(), _input("replay").lower()
    if strict not in ("true", "false", ""):
        raise ValueError("the input 'strict' must be true or false")
    if strict == "true":
        command.append("--strict")
    if replay not in ("true", "false", "all", ""):
        raise ValueError("the input 'replay' must be true, false or all")
    if replay in ("true", "all"):
        command.append("--replay" if replay == "true" else "--replay-all")
    if threshold := _input("description_threshold"):
        command.append(f"--description-threshold={threshold}")
    command += [f"--header={line}" for line in _input("headers").splitlines() if line.strip()]
    names = _input("env_names").split()
    if any("=" in name for name in names):
        # The text itself is not repeated, because it may be a credential.
        raise ValueError("the input 'env' takes names of environment variables, without values")
    command += [f"--env={name}" for name in names]
    return [*command, "--", target]


def _input(name: str) -> str:
    return os.environ.get(f"INPUT_{name.upper()}", "").strip()


def _append(variable: str, text: str) -> None:
    with Path(os.environ[variable]).open("a", encoding="utf-8", newline="\n") as file:
        file.write(text)


def _summary(report: dict[str, Any], counts: str) -> str:
    changes = report["changes"]
    lines = [f"### MCP contract {_code(_input('contract'))}", ""]
    skipped = _describe_skipped(report)
    if not changes:
        return "\n".join([*lines, "No drift: the server matches the contract.", *skipped, ""])
    lines += [
        f"**{'FAILED' if report['failed'] else 'PASSED'}**: {counts}",
        "",
        "| Severity | Item | Location | Change | Before | After |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    rows = _join_equal(changes)
    for row in rows[:MAX_ROWS]:
        change = row[0]
        before, after = _crop_to_difference(_text(change["before"]), _text(change["after"]))
        cells = [
            _escape(change["severity"].upper()),
            _code(_name_items(row)),
            _code(change["path"]),
            _code(change["message"]),
            _code(before),
            _code(after),
        ]
        lines.append(f"| {' | '.join(cells)} |")
    notes = ["Equal changes share a row."] if len(rows) < len(changes) else []
    if hidden := Counter(change["severity"] for row in rows[MAX_ROWS:] for change in row):
        left_out = ", ".join(f"{count} {severity}" for severity, count in hidden.items())
        notes.append(f"Not shown: {left_out}.")
    if notes:
        lines += ["", " ".join([*notes, "The JSON report lists all changes."])]
    return "\n".join([*lines, *skipped, ""])


def _describe_skipped(report: dict[str, Any]) -> list[str]:
    """Say which sample calls were not repeated, so that a pass is not taken for more than it is."""
    replay = report.get("replay")  # Versions before 0.3.0 do not report it.
    if not replay or not replay["skipped"]:
        return []
    names = list(dict.fromkeys(call["tool"] for call in replay["skipped"]))
    shown = ", ".join([*names[:MAX_NAMES], *(["…"] if len(names) > MAX_NAMES else [])])
    return [
        "",
        f"Replayed {replay['replayed']} of {replay['samples']} sample calls. These tools are not "
        f"marked as read-only, so their calls were skipped: {_code(shown)}",
    ]


def _join_equal(changes: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Group changes that only differ in the name of the tool.

    Each group stands where its first change was, so the most severe ones stay first.
    """
    rows: dict[str, list[dict[str, Any]]] = {}
    for change in changes:
        shown = ("severity", "subject", "path", "message", "before", "after")
        rows.setdefault(json.dumps([change[key] for key in shown]), []).append(change)
    return list(rows.values())


def _name_items(row: list[dict[str, Any]]) -> str:
    subject, names = row[0]["subject"], list(dict.fromkeys(change["name"] for change in row))
    if len(names) == 1:
        return f"{subject} {names[0]}"
    shown = ", ".join([*names[:MAX_NAMES], *(["…"] if len(names) > MAX_NAMES else [])])
    return f"{len(names)} {subject}s: {shown}"


def _text(value: Any) -> str:  # noqa: ANN401 - any JSON value
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _crop_to_difference(before: str, after: str) -> tuple[str, str]:
    """Cut away the start that two long texts share, so that an edit near the end is visible."""
    if max(len(before), len(after)) <= MAX_CELL:
        return before, after
    pairs = enumerate(zip(before, after, strict=False))
    shared = next((i for i, (a, b) in pairs if a != b), min(len(before), len(after)))
    start = shared - CONTEXT
    if start <= 0:
        return before, after
    return f"…{before[start:]}", f"…{after[start:]}"


def _code(text: str) -> str:
    """Text of any origin as inline code, on one line and of limited length."""
    text = _visible(" ".join(text.split("\n")))
    if len(text) > MAX_CELL:
        text = f"{text[:MAX_CELL]}…"
    return f"<code>{_escape(text)}</code>" if text else ""


def _escape(text: str) -> str:
    """Write everything that could be Markdown or HTML as character references.

    Those never have a structural meaning in Markdown, unlike a character after a backslash.
    """
    return "".join(
        char if char.isalnum() or char == " " or not char.isascii() else f"&#{ord(char)};"
        for char in text
    )


def _visible(text: str) -> str:
    """Write characters that do not show up when printed as escapes."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


if __name__ == "__main__":
    sys.exit(main())
