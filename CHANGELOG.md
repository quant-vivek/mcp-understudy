# Changelog

The notable changes in each release. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Dates are in UTC.

## [Unreleased]

## [0.3.0] - 2027-01-02

Record what your agent really does, and replay it safely. Contracts recorded with earlier versions
still work. **`verify --replay` now skips calls to tools that are not marked as read-only.** Use
`--replay-all` to run them too.

### Added

- `capture` stands between your agent and the real server, and adds each tool call of the agent to the
  contract. So you need no seed file. Calls that the contract has already are not changed. See
  [saving the calls of your agent](docs/reference.md#saving-the-calls-of-your-agent).
- `record --keep-samples` records what the server declares now, and keeps the sample calls that the
  file has already.
- `verify --json` says how many sample calls were replayed, and which were skipped.
- The reference says when to record again, that there is no built-in OAuth login, and that a recorded
  call with an expired argument, such as a cursor, fails when it is replayed.
- `record --seed` masks passwords, API keys and other common secrets in the responses before it saves
  them, and says how many. `--redact` and `--redact-pattern` add fields and patterns of your own, and
  `--no-redact` turns off the built-in rules. Masking can miss things, so still check the file. See
  [masking secrets](docs/reference.md#masking-secrets).
- `mcp_understudy.redact` does the same for use as a library.
- A pytest plugin. The fixture `mcp_mock` serves a contract to your agent for one test, lists the calls
  it received, and can override the answer to a single call, as a user asked.
- `python -m mcp_understudy` does the same as the `mcp-understudy` command.

### Changed

- `verify --replay` repeats only the calls to tools that are marked as read-only, both in the
  contract and by the server now, and names the tools it skipped. Before, it repeated every call,
  side effects included. The new `--replay-all` still does that. In the GitHub Action, that is
  `replay: all`. In the library, it is `replay_contract(..., replay_all=True)`.
- `record --seed` leaves out a call that has a secret in its arguments, since the mock could not
  recognise it with a masked one. It says so and exits with 1. Use `--no-redact` to save such a call
  as it is.

## [0.2.6] - 2027-01-01

The log of the mock shows what happened to delayed calls, as a user asked. Contracts recorded with
earlier versions still work.

### Added

- The mock logs to stderr when a call with `delaySeconds` starts to wait, and when it is answered or
  cancelled. So a test can show that a late reply was really sent. Each line has the id of the
  request, which tells calls with the same arguments apart.

## [0.2.5] - 2027-01-01

The mock can now keep a client waiting, as a user asked. Contracts recorded with earlier versions
still work.

### Added

- A sample in a contract can have `delaySeconds`. The mock waits that long before it answers that
  call, so you can test that your client gives up at its own deadline. Earlier versions refuse a
  contract that uses it.
- The reference explains how to write samples by hand, for example for a second page that fails.

## [0.2.4] - 2027-01-01

A fix for Windows, where the full tests now run as well. Contracts recorded with earlier versions
still work.

### Fixed

- On Windows, a server command given as one text, as in the GitHub Action, can contain quoted paths.
  Before, the quotes were taken as part of the path, so the server was not found.

## [0.2.3] - 2027-01-01

Fixes for what a test against 122 public servers found. Contracts recorded with earlier versions
still work.

### Fixed

- With version 1 of the SDK, a finished recording is no longer lost when the server writes something
  while it shuts down. Such a server also no longer keeps running behind `npx`.
- `mcp-understudy` works with versions 2.0 to 2.3 of the SDK. Before, it needed 2.4.
- With version 2 of the SDK, servers built on `mcp` before 1.9.4 can be recorded. A server started by
  command that stops before it has answered anything is started a second time for this.
- False alarms from schemas that zod 4 writes: the limits of ±(2^53 - 1) on every integer, and
  `propertyNames` that only asks for strings.
- The mock makes up responses for more output schemas, such as those that want exactly one of several
  properties. Tools that got a made-up response before get the same one.
- With version 2 of the SDK, the mock no longer drops fields that the SDK does not know, such as
  custom `annotations`.
- Text that a server prints to stdout no longer shows up as a Python traceback. If the connection
  fails, the error shows that text, with what may be a credential replaced by `***`.
- `record` and `verify` fail at once, and not after the timeout, if an SSE server refuses the
  messages, for example with 401.
- When "any value" becomes a union, the message names all of its types.

### Changed

- What a server writes to stderr is shown only if it fails or does not answer for three seconds.
  Programs that use `record_contract` or `replay_contract` no longer get it directly either.
- A timeout says what was waited for, that a first download can be the reason, and names `--timeout`.
  Without `--timeout`, a server started by command has 120 seconds for its first answer, not 60.
- The table of `verify` and the summary of the GitHub Action show equal changes of several tools as
  one row. `--json`, the counts and the exit codes are as before.
- The warning about options after the server command appears only for those that few servers have
  themselves, such as `--strict`.

## [0.2.2] - 2027-01-01

Fixes from two reviews, and documentation that works for a first-time reader. `verify` can now fail
where it passed before, if a server really made one of the changes that were missed. Contracts
recorded with earlier versions still work.

### Security

- Error messages no longer contain credentials from the URL or from `--header`, even if the server
  repeats them. Of the path of a URL they show only `mcp` and `sse`, because some servers take a
  token there.

### Fixed

- Breaking changes that `verify` missed: behind references by name or address and in draft-07
  tuples, next to other keywords of a `$ref`, in schemas without a `type`, and where keywords act on
  each other, such as `oneOf` with options that can overlap.
- False alarms for equal schemas in another spelling, such as a union of constants and an `enum`.
  The bounds that some libraries add to every integer are no longer separate changes.
- `verify` no longer exits with 1, which means drift, when something unexpected goes wrong, such as
  an invalid URL or a contract file that is nested too deeply. It exits with 2.
- Ctrl-C stops `mock` over stdio at once. Before, it waited for Enter.
- A pattern that Python cannot read no longer switches off all argument checks of its tool in the
  mock.
- The HTTP status is shown with both versions of the SDK, with a hint to `--header` for 401 and 403.
- Output no longer crashes when the encoding of the console lacks a character, as on Windows.
- `mock --transport http` says when the port is in use, and exits with 2 instead of 3.
- With version 1 of the SDK, the mock no longer rewrites links in recorded results.

### Changed

- Recorded results keep their `_meta`, and the mock returns it. Version 0.2.1 and earlier cannot
  read a contract with such a result.
- `record` and `verify` warn when one of their own options comes after the server command.
- In a terminal, `mock` over stdio says what it serves and that it waits for a client.
- The README has a quickstart that needs no server and examples of tests. The details moved to
  [docs/reference.md](docs/reference.md).

## [0.2.1] - 2027-01-01

Fixes for four problems that came up when running 0.2.0 against nine public MCP servers. Contracts
recorded with earlier versions still work.

### Added

- `record_contract` has two new optional arguments, `protocol_version` and `on_failed_call`.

### Changed

- `record` leaves out a sample call that gets no usable answer, such as a protocol error or a
  timeout. It saves the rest, lists what is missing and exits with 1. Before, it saved nothing and
  exited with 2.
- A parameter that is new or became required, and has a default, is a warning and no longer
  breaking. The mock accepts calls without it. Some servers do reject such calls: use
  `verify --strict` to fail on these changes too.
- A required parameter that loses its default is breaking.

### Fixed

- `verify` no longer reports drift only because the contract was recorded with another version of
  the `mcp` SDK. It uses the kind of protocol that the contract was recorded over. If the installed
  SDK cannot speak that protocol and the check would fail, it exits with 2 and says what to do.
- Mocked resources have the MIME type that the server declares.

## [mcp-drift-check 0.1.1] - 2026-12-31

The last version under the old name. It works like 0.1.0.

### Deprecated

- The package `mcp-drift-check`, which is now `mcp-understudy`. The command prints a reminder of the
  new name to stderr.

## [0.2.0] - 2026-12-31

The first version called `mcp-understudy`.

### Added

- `mock --strict` answers calls that were not recorded with an error instead of a made-up response.
- `verify --replay` repeats the recorded calls and reports results whose shape has changed. It is
  off by default, because the calls really run.
- `verify --json` prints the result as JSON.
- A GitHub Action that runs `verify` and shows the changes as a table in the job summary.

### Changed

- New names. Contracts recorded with 0.1.0 still work: rename the file, or pass its name.

  | | Before | Now |
  | --- | --- | --- |
  | Package | `mcp-drift-check` | `mcp-understudy` |
  | Command | `mcp-drift` | `mcp-understudy` |
  | Import | `mcp_drift` | `mcp_understudy` |
  | Default contract file | `mcp-drift.json` | `mcp-understudy.json` |
  | Marker on made-up responses | `mcp-drift/synthetic` | `mcp-understudy/synthetic` |

## [0.1.0] - 2026-12-31

The first release, published as `mcp-drift-check` with the command `mcp-drift`.

### Added

- `record` saves what an MCP server declares in a JSON file: tools, schemas, safety hints,
  descriptions, resources and prompts. It can also save the responses to chosen tool calls.
- `verify` compares the live server with that file and fails when a change can break an agent.
- `mock` serves the file as a local MCP server, so agent tests run offline and without API keys.
- Support for stdio, Streamable HTTP and SSE, for versions 1 (from 1.24) and 2 of the `mcp` SDK, and
  for Python 3.11 and later.

[Unreleased]: https://github.com/quant-vivek/mcp-understudy/compare/v0.3.0...main
[0.3.0]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.3.0
[0.2.6]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.6
[0.2.5]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.5
[0.2.4]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.4
[0.2.3]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.3
[0.2.2]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.2
[0.2.1]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.1
[mcp-drift-check 0.1.1]: https://github.com/quant-vivek/mcp-understudy/releases/tag/mcp-drift-check-v0.1.1
[0.2.0]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.2.0
[0.1.0]: https://github.com/quant-vivek/mcp-understudy/releases/tag/v0.1.0
