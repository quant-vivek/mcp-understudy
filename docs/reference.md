# Reference

The details behind the [README](../README.md).

- [Record](#record), [seed files](#seed-files), [saving the calls of your agent](#saving-the-calls-of-your-agent), [recording again](#recording-again) and [masking secrets](#masking-secrets)
- [Mock](#mock), [samples written by hand](#samples-written-by-hand) and [the pytest fixture](#the-pytest-fixture)
- [Verify](#verify), its [exit codes](#exit-codes), [the report](#reading-the-report) and [`--replay`](#replaying-sample-calls)
- [What counts as drift](#what-counts-as-drift) and [changed descriptions](#changed-descriptions)
- [SDK versions](#sdk-versions)
- [Credentials and transports](#credentials-and-transports)
- [GitHub Action](#github-action)
- [JSON output](#json-output)
- [Use as a library](#use-as-a-library)
- [Limits](#limits)
- [The old name](#the-old-name)
- [Development](#development)

`mcp-understudy record --help`, `mock --help` and `verify --help` list every option.

## Record

Name the server by the command that starts it, or by its URL:

```bash
mcp-understudy record python server.py
```

```bash
mcp-understudy record --output search.drift.json https://example.com/mcp
```

Without `--output`, the contract is written to `mcp-understudy.json`. Commit it.

**Options go before the server.** Everything after the first word of a server command is passed on
to that server.

### Seed files

A seed file lists the tool calls whose responses `record` should save. It can be YAML or JSON.

```yaml
calls:
  - tool: get_forecast
    arguments:
      city: London
      days: 2
  - tool: get_forecast
    arguments: {city: Paris}
```

- **The calls really run**, in this order. Leave out anything with side effects you do not want.
  `verify --replay` runs those to read-only tools again, and `verify --replay-all` all of them.
- Choose calls that always give the same answer, or the contract changes with every recording.
- Responses are saved including their `_meta`, with [common secrets masked](#masking-secrets). Check
  them for private data before you commit the file.
- A call that the tool reports as failed is saved too, so you can test how your agent copes.
- A call that gets no usable answer, such as a protocol error or a timeout, cannot be saved. `record`
  leaves it out, says so, saves everything else and exits with 1. You can
  [write such a sample by hand](#samples-written-by-hand).
- Recording again without `--seed` drops the saved responses, unless you add
  [`--keep-samples`](#recording-again).

### Saving the calls of your agent

Instead of writing a seed file, let your agent make the calls. Record the server once, so that there
is a contract. Then put `mcp-understudy capture` in front of the server in the configuration of your
agent:

```bash
mcp-understudy record --output /path/to/search.drift.json npx -y some-mcp-server
```

```json
{
  "mcpServers": {
    "search": {
      "command": "mcp-understudy",
      "args": [
        "capture", "--output", "/path/to/search.drift.json", "--env", "API_KEY",
        "npx", "-y", "some-mcp-server"
      ],
      "env": {"API_KEY": "..."}
    }
  }
}
```

Use your agent as usual. It still talks to the real server, since every message is passed on as it
is. Each tool call is added to the contract as soon as it has been answered.

- **A call that the contract has already is not changed.** The first answer stays, and so do samples
  that you wrote by hand. To save a newer answer, delete the sample first.
- [Common secrets are masked](#masking-secrets) in the file, and not in what the agent gets. A call
  with a secret in its arguments is not saved. The masking options are those of `record`.
- Calls that change something are saved as well. `verify --replay` skips them if their tools are not
  marked as read-only, but [`--replay-all`](#replaying-sample-calls) repeats them.
- `capture` makes no calls of its own. It does not save calls that get no usable answer, or calls to
  tools that the contract does not have.
- The agent has to start `capture` by command. The server can be a command or a URL, with `--header`
  and `--transport` as usual.
- Use full paths, because agents often start servers in another folder. `capture` passes on only the
  environment variables that you name with `--env`.
- What it saves and leaves out goes to stderr, which most agents show in the log of the server.

### Recording again

`record` writes a new file. Add `--keep-samples` to keep the sample calls of the old one, whether they
were captured, recorded or written by hand:

```bash
mcp-understudy record --keep-samples --output search.drift.json npx -y some-mcp-server
```

They are not run again, but masked like new ones, so repeat the masking options you used before.
Calls in a `--seed` file replace the same ones in the contract. Samples of tools that the server no
longer has are dropped, and `record` says so.

### Masking secrets

`record` and `capture` mask common secrets in the responses before they write the file. `record` says
how many it found:

```text
Masked 3 value(s): password (2), GitHub token (1). Masking can miss secrets, so check the file before you share it.
```

**Masking can miss things, so you still have to check the file.** It knows only these:

- **Fields by name:** `password`, `passwd`, `secret`, `client_secret`, `api_key`, `access_token`,
  `refresh_token`, `id_token`, `private_key`, `authorization`, `cookie` and `set_cookie`. Case, `_` and
  `-` do not matter, so `apiKey` counts too. The rest of the name does: `db_password` is not masked.
- **Tokens by format, in any text:** GitHub tokens, keys that start with `sk-` (OpenAI, Anthropic and
  others), AWS access key IDs, Google API keys, Stripe keys, Slack tokens, JWTs, `Bearer` followed by a
  token, and private keys in PEM format.

Other text is not understood. In a sentence like "the password is hunter2", only the formats above
and your own patterns are found. Add what your server returns:

```bash
mcp-understudy record --seed seed.yaml --redact db_password --redact-pattern "CUST-[0-9]+" python server.py
```

- `--redact` adds the name of a field, and `--redact-pattern` a
  [Python regular expression](https://docs.python.org/3/library/re.html#regular-expression-syntax).
  Both can be repeated. A pattern is applied to each text and number by itself, and everything it
  matches is masked. Some patterns take forever on some texts. If `record` hangs, stop it with Ctrl-C:
  nothing is saved then. With `capture`, your agent waits as long as the pattern takes, so try it with
  `record` first.
- `--no-redact` turns off the built-in names and formats. Your own still apply.
- Masked text becomes `[redacted]`, numbers become 0 and booleans `false`. In a field that is masked by
  name, this goes for everything inside it. Types and fields stay the same, so
  [`verify --replay`](#replaying-sample-calls) sees no drift.
- Structured content, text, `_meta` and the text of embedded resources are masked. If a text is JSON,
  or has one JSON value on each line, the fields in it are masked too. Images, audio and other binary
  data are saved as they are, and so is what the server declares, such as the descriptions of tools.
- `token`, `next_token`, `cursor` and `session_id` are not masked, because agents pass them on to the
  next call, which would not match in the mock. Mask them with `--redact` if they are secret.
- A call with a secret in its arguments still runs, but is left out of the file, because the mock could
  not recognise it. So is a call whose result has a secret as the name of a field. `record` names the
  tool and the kind of secret, and exits with 1.
- A masked value can break a rule in the tool's output schema, such as a `pattern`. `record` tells you,
  because some clients refuse such a result. Put a harmless value that fits into the file by hand.

## Mock

```bash
mcp-understudy mock mcp-understudy.json
```

This serves the contract over stdio and waits for a client, so your agent or test normally starts
it. For HTTP, at `http://127.0.0.1:8000/mcp`:

```bash
mcp-understudy mock mcp-understudy.json --transport http --port 8000
```

- A call that was recorded gets the recorded response. The order of arguments does not matter.
- Any other valid call gets a made-up response that fits the tool's output schema. It has
  `"mcp-understudy/synthetic": true` in its `_meta`, and the mock logs it to stderr.
- A call with invalid arguments gets an error, as it would from a real server. Leaving out a
  required parameter that has a default is accepted, and logged to stderr, because many servers
  accept it too.

A made-up response can let a test pass that should not. With `--strict`, the mock makes nothing up:

```bash
mcp-understudy mock --strict mcp-understudy.json
```

A valid call that was not recorded then gets a tool error, which names the tool and asks you to add
the call to a [seed file](#seed-files) and record again. The mock logs it to stderr too.

### Samples written by hand

Some answers are hard to get from a real server when you need them, such as a failure halfway through
a list. Add those to `samples` in the contract yourself. Here the first page works, and the second
one fails after a minute:

```json
"samples": [
  {
    "tool": "list_orders",
    "arguments": {},
    "response": {
      "content": [{"type": "text", "text": "{\"orders\": [\"A1\"], \"nextCursor\": \"page-2\"}"}],
      "structuredContent": {"orders": ["A1"], "nextCursor": "page-2"}
    }
  },
  {
    "tool": "list_orders",
    "arguments": {"cursor": "page-2"},
    "response": {
      "content": [{"type": "text", "text": "Request timed out"}],
      "isError": true
    },
    "delaySeconds": 60
  }
]
```

- The arguments have to be the ones your agent sends. `{}` and `{"cursor": null}` are different calls.
- The same call always gets the same answer.
- `delaySeconds` is optional. The mock waits that long before it answers this call, and answers other
  calls meanwhile. To test that your client gives up at its own deadline, make the delay longer than
  the deadline. Leave it out to test only how your agent copes with the error.
- `record` replaces all samples, so keep the ones you wrote in a copy of the contract.
- `verify --replay` sends these calls to the live server too, if the tool is marked as read-only. It
  ignores the delay.
- Versions up to 0.2.4 refuse a contract with `delaySeconds`.

The mock logs delayed calls to stderr. Here a client gave up on page two without cancelling it, and
the late reply was sent while the call for page three was waiting:

```text
mcp-understudy: tool list_orders, request 1: waiting 3s before answering {"cursor": "page-2"}
mcp-understudy: tool list_orders, request 2: waiting 4s before answering {"cursor": "page-3"}
mcp-understudy: tool list_orders, request 1: answering {"cursor": "page-2"} after 3s
mcp-understudy: tool list_orders, request 2: answering {"cursor": "page-3"} after 4s
```

Many clients cancel a call when they give up on it, as version 2 of the Python SDK does. The mock then
never sends the late reply, and logs this in place of the third line:

```text
mcp-understudy: tool list_orders, request 1: not answering {"cursor": "page-2"}, cancelled or disconnected
```

After `request` comes the JSON-RPC id that the client gave to the call, so you can tell calls
with the same arguments apart. Each connection counts for itself, so two clients can use the same id.
The first call is not always request 1, so take the id from the line that says the call is waiting.

### The pytest fixture

Installing `mcp-understudy` gives pytest the fixture `mcp_mock`. It serves a contract over HTTP for as
long as the test runs:

```python
def test_second_page_fails(mcp_mock):
    orders = mcp_mock("mcp-understudy.json")
    orders.override("list_orders", {"cursor": "page-2"}, error="timeout")
    run_agent(orders.url)
    assert orders.calls[0].tool == "list_orders"
```

`mcp_mock(path, strict=True)` looks for a relative path next to the test file first, and then in the
root folder of pytest. It is strict by default, unlike the `mock` command. A test can start several
mocks. It can be async, and the agent can run in another process.

- **`url`** is the address of the mock.
- **`calls`** lists the tool calls received so far, in order. Each has a `tool` and `arguments`. Calls
  of unknown tools and calls with invalid arguments are in the list too.
- **`override(tool, arguments, ...)`** changes the answer to one call, recorded or not. The file stays
  as it is.
- **`command`** is a list with the command and arguments that serve the same contract over stdio, for
  an agent that starts its server itself. Overrides and `calls` do not work there, because that is
  another server.

An override takes `result` or `error`, and optionally `delay_seconds`:

```python
orders.override("list_orders", {}, result={"orders": [], "nextCursor": None})
orders.override("list_orders", {"cursor": "page-2"}, error="timeout", delay_seconds=3)
orders.override("list_orders", {"cursor": "page-3"}, delay_seconds=60)
```

- `result` is the structured content, which the mock also sends as text. For anything else, give a full
  tool result. A dict with a `content` list or with `structuredContent` is taken as one.
- `error` is the text of a tool error, a result with `isError: true`.
- `delay_seconds` alone delays the answer that the call would get anyway. Without it, an overridden call
  is answered at once, even if the sample has `delaySeconds`.
- The arguments have to be the ones your agent sends, as in samples. A second override of the same call
  replaces the first.
- A tool that is not in the contract is an error.

For type checkers, the fixture is a `MockFactory` and returns a `MockHandle`. Import both from
`mcp_understudy.pytest_plugin`. To turn the plugin off, run `pytest -p no:mcp-understudy`.

## Verify

```bash
mcp-understudy verify python server.py
```

This compares the server with `mcp-understudy.json`. If your contract has another name, pass it with
`--contract`:

```bash
mcp-understudy verify --contract search.drift.json https://example.com/mcp
```

### Exit codes

| Exit code | Meaning |
| --- | --- |
| 0 | Nothing breaking has changed. With `--strict`: no warnings either. |
| 1 | The server has drifted. |
| 2 | The comparison could not be made: the server is down, the contract is missing, an option is wrong, the contract needs [another SDK version](#sdk-versions), or something unexpected went wrong. |

### Reading the report

The most severe changes come first. Changes that only differ in the name of the tool share a row, such
as `24 tools: create_issue, get_commit, …`. The counts in the last line are those of all changes, and
`--json` lists each of them.

### Replaying sample calls

By default `verify` compares only what the server declares, and calls no tools. A tool can also
start to return something else behind the same declaration. To catch that, add `--replay`:

```bash
mcp-understudy verify --replay python server.py
```

**The calls really run**, so this repeats only those to tools that are marked as read-only, with
`readOnlyHint: true`, both in the contract and by the server now. `verify` names the tools whose
calls it skipped. The mark is a claim of the server, and not a guarantee.

Many servers do not mark their tools at all. If each call in the contract is safe to repeat, run them
all, side effects included:

```bash
mcp-understudy verify --replay-all python server.py
```

Without sample calls in the contract nothing is replayed, and `verify` says so.

The results are compared by shape and not by value. Another number, a new timestamp or a longer list
is not drift.

| Severity | Changes in a result |
| --- | --- |
| **BREAKING** | A call that worked now fails, or gets no usable answer, such as a protocol error or a timeout.<br>The structured content or a field is gone.<br>A value has another JSON type. Whole numbers and decimals are the same type. |
| **WARNING** | A new field, or structured content where there was none.<br>A call that used to fail now works.<br>Other kinds of content blocks, such as an image in place of text.<br>A type (often `null`) or a missing field that the recorded output schema explicitly allows, since one sample proves little. |

- `samples[1].structuredContent.high` is the field `high` in the result of the second sample call in
  the contract: the numbers start at 0.
- The items of a list are compared as a group. A field counts as gone if all items used to have it
  and now some do not.
- Text is compared if the recorded result has no structured content, and the text is a JSON object or
  list both times.
- The report shows types and field names but no values. It does show the error message of a call that
  fails, with the longer arguments of that call cut out.

## What counts as drift

The effect of a schema change depends on its direction. Your agent *writes* the input, so it breaks
when a tool accepts less than before. It *reads* the output, so it breaks when a tool may return
more than before.

| Severity | Changes |
| --- | --- |
| **BREAKING** | **Removed:** a tool, resource, resource template, prompt, parameter, prompt argument, output field or whole output schema.<br>**Input accepts less:** a new required parameter, a parameter that became required, a required parameter that lost its default, a removed type or allowed value, a tighter limit.<br>**Output may return more:** a new type such as `null`, a new allowed value, a field that is no longer always there.<br>**Safety:** a tool that is no longer read-only, non-destructive, idempotent or closed-world.<br>**Undecidable:** a change that cannot be shown to be safe, such as an edited `pattern`. |
| **WARNING** | **Added:** a tool, resource, resource template, prompt, optional parameter, optional prompt argument, output field or output schema.<br>**Compatible schema changes:** input that accepts more, output that returns less, a changed parameter default.<br>**Required, but with a default:** a parameter that is new or became required, and has a default. Many servers accept calls without it, but some do not.<br>**Wording:** any description of a tool, parameter, resource or prompt, and the server's instructions.<br>**Other:** a changed MIME type, a tool that now *claims* to be safer, and invisible characters added to a title or other metadata. |
| **INFO** | Titles, versions, icons and other metadata, and descriptions that changed only in case, spacing or punctuation. |

Safety hints that a server leaves out get the defaults of the MCP specification, which assume the
worst. Dropping `destructiveHint: false` is therefore a breaking change.

### When to record again

Record again when `verify` reports a change that is fine with you, and commit the new contract. The
diff shows reviewers what they are agreeing to. Add [`--keep-samples`](#recording-again) or pass the
same `--seed` file, since the saved responses are dropped otherwise.

A new tool is only a warning, so `verify` passes unless you use `--strict`. Until you record again,
the mock does not have that tool. A new version number alone is info and no reason to record again.

### Changed descriptions

Each changed description has a drift score from 0 (same words) to 1 (nothing in common), based on
the words, the word pairs and their order. By default every change of wording is a warning, because
a small one can matter: swapping "always" for "never" in a long description scores very low. If that
is too noisy, `--description-threshold 0.1` reports changes that score 0.1 or less as info.

Newly added invisible characters, which can hide instructions from a reviewer, are always a warning.
They are written as `\u` escapes in contract files and in the output of `verify`.

## SDK versions

`mcp-understudy` works with versions 1 (from 1.24) and 2 of the official `mcp` SDK, so it can be
installed next to `langchain-mcp-adapters`, which needs version 1. `mcp-understudy --version` shows
which one it uses.

### Servers that use FastMCP

Version 2 of the SDK renamed `FastMCP` to `MCPServer`, and there `from mcp.server.fastmcp import
FastMCP` fails. A fresh install of `mcp-understudy` brings version 2. If the command of your server
then runs in the same environment, the server cannot start. There are three ways out:

- Install both with version 1: `pip install mcp-understudy "mcp<2"`.
- Install `mcp-understudy` in an environment of its own, with `pipx install mcp-understudy` or
  `uv tool install mcp-understudy`. Then `python` is still the one of your server.
- With `uvx`, `python` is the one that runs `mcp-understudy`. Name the other one in full, as in
  `uvx mcp-understudy record .venv/bin/python server.py`, or use version 1 for both:
  `uvx --with "mcp<2" mcp-understudy record python server.py`.

### Contracts and protocol versions

A server can offer other tools to clients that use another version of the MCP protocol, and the
installed `mcp` SDK decides which versions `mcp-understudy` can use. `verify` therefore uses the kind
of protocol that the contract was recorded over:

- A contract recorded with version 1 of the SDK can be checked with version 1 or 2.
- A contract recorded with version 2 may use the protocol of 2026-07-28, which version 1 does not
  speak. If version 1 finds nothing that would fail the check, `verify` passes. Otherwise it cannot
  tell whether the server has changed, and exits with 2.

If your team or CI uses both, record with version 1. Record with the version your agent uses if you
want the mock to offer exactly the tools that your agent would see.

## Credentials and transports

A server that you start by command does *not* see your environment variables, apart from basics such
as `PATH` and `HOME`. Pass on what it needs by name, which keeps the value out of the command line:

```bash
mcp-understudy verify --env API_KEY npx -y some-mcp-server
```

For a remote server, use a header:

```bash
mcp-understudy verify --header "Authorization: Bearer $TOKEN" https://example.com/mcp
```

There is no built-in OAuth login. If the server needs one, get a token in another way first, and pass
it as a header.

The contract contains neither the command or URL of the server nor these values. Error messages leave
out the credentials in a URL or header, and most of the path of the URL.

`--timeout` is the number of seconds to wait for each answer. The default is 60, and 120 for the first
answer of a server started by command, which may have to be downloaded first.

What a server writes to stderr is shown only if it fails, or if it does not answer for three seconds,
since it may be asking you to log in. In errors, `***` replaces what may be a credential.

A URL whose path ends in `/sse` is reached over the older SSE transport, and any other URL over
Streamable HTTP. Use `--transport` to choose one yourself.

## GitHub Action

The [README](../README.md#github-actions) has a complete workflow, and says what to do about pull
requests from forks. The step fails exactly when `verify` would, and the job summary shows the
changes as a table. If that leaves out rows, it says how many changes are missing.

| Input | Meaning |
| --- | --- |
| `target` | The server: a URL, or the command that starts it. Required. |
| `contract` | The contract file. Default: `mcp-understudy.json`. |
| `strict` | `true` to fail on warnings too. Default: `false`. |
| `replay` | `true` to also [repeat the recorded sample calls](#replaying-sample-calls) to read-only tools, or `all` to repeat every call, side effects included. The job summary names the tools that were skipped. Default: `false`. |
| `description-threshold` | See [Changed descriptions](#changed-descriptions). Default: `0`. |
| `headers` | HTTP headers for a URL, one `Name: value` per line. Take credentials from secrets: GitHub shows inputs in the log and masks only secrets. |
| `env` | Names of environment variables to pass on to a server started by command. Set their values with `env:` on the step. |
| `version` | Install this version from PyPI instead of the one that belongs to the action. It needs 0.2.0 or later. |

| Output | Meaning |
| --- | --- |
| `drifted` | `true` or `false`. Empty if the comparison could not be made. |
| `report` | Path of the [JSON report](#json-output). Empty if the comparison could not be made. |

A server started by command runs with the Python, Node.js and packages that earlier steps have set
up:

```yaml
      - uses: quant-vivek/mcp-understudy@v0.2.6
        env:
          API_KEY: ${{ secrets.API_KEY }}
        with:
          target: npx -y some-mcp-server
          env: API_KEY
```

Leave out `strict` to fail only on breaking changes. See also
[when to record again](#when-to-record-again).

## JSON output

For other CI systems and scripts, `mcp-understudy verify --json` prints one JSON object in place of
the table. The exit codes stay the same, and errors still go to stderr.

```json
{
  "formatVersion": 1,
  "failed": true,
  "exitCode": 1,
  "counts": {
    "breaking": 1,
    "warning": 0,
    "info": 0
  },
  "replay": null,
  "changes": [
    {
      "severity": "breaking",
      "kind": "schema",
      "subject": "tool",
      "name": "get_forecast",
      "path": "outputSchema.high",
      "message": "may now also return null",
      "before": "number",
      "after": "number | null",
      "drift": null
    }
  ]
}
```

`replay` is `null` without `--replay`. With it, it says how many sample calls there are, how many were
replayed, and which were skipped because their tool is not marked as read-only:

```json
{
  "samples": 4,
  "replayed": 3,
  "skipped": [{"path": "samples[3]", "tool": "save_favourite"}]
}
```

`drift` is the score of a changed description. Later releases may add fields and kinds of change
without raising `formatVersion`. Everything outside visible ASCII is written as `\u` escapes, so
that text from the server cannot control a terminal or a CI log. Once parsed, it is the original
text again, so escape it before you print it.

## Use as a library

```python
import asyncio
from pathlib import Path

from mcp_understudy import diff_contracts, load_contract
from mcp_understudy.recorder import StdioTarget, record_contract


async def main() -> None:
    baseline = load_contract(Path("mcp-understudy.json"))
    current = await record_contract(
        StdioTarget("python", ["server.py"]),
        protocol_version=baseline.server.protocol_version,  # See "SDK versions".
    )
    report = diff_contracts(baseline, current)
    for change in report.changes:
        print(change.severity, change.name, change.path, change.message)
    raise SystemExit(report.exit_code(strict=True))


asyncio.run(main())
```

`record_contract` also takes `calls`, and returns the responses as the server sent them. Mask them
before you save the contract:

```python
from mcp_understudy.redact import Masked, Redactor

redactor = Redactor(names=["db_password"], patterns=[r"CUST-[0-9]+"])
samples = []
for sample in contract.samples:
    result = redactor.redact(sample, sample.response)
    if isinstance(result, Masked):  # Otherwise the call has to be left out.
        samples.append(sample.model_copy(update={"response": result.response}))
contract = contract.model_copy(update={"samples": samples})
```

`result.found` says how many values each rule masked. For a call that has to be left out, the result
is a `Withheld`, and `result.where` says where the secret is.

To repeat the sample calls as well, use `replay_contract` from `mcp_understudy.recorder` and
`diff_replay` from `mcp_understudy.replay`. It runs only the calls to read-only tools, unless you
pass `replay_all=True`.

`mcp_understudy.mocker` has `serve_stdio`, `serve_http` and `create_http_app`, which returns an ASGI
app. Each accepts `strict=True`.

## Limits

- Without `--replay`, `verify` compares only what the server *declares*. It does not notice a tool
  that behaves differently behind the same declaration.
- `--replay` sees only the calls you recorded, and only the shape of their results. It does not
  notice wrong values, reworded text, or a changed item in a list that is empty in either result.
- `--replay` sends the recorded arguments as they are. If one of them has expired since, such as the
  cursor of a second page, the call fails and is reported as breaking.
- With `--replay`, a tool that returns an object keyed by changing values, such as ids, is reported
  as breaking unless its output schema describes the values with a schema in `additionalProperties`
  (`true` is not enough). The keys appear in the report either way.
- Contracts do not hold the contents of resources or the messages of prompts. The mock returns
  marked placeholders for those, or an error with `--strict`.
- The mock cannot make up text that matches a `pattern`. It leaves such a field out if it is optional.
  Otherwise it returns an error that asks you to record a sample call.
- When a schema is too unusual or complex to compare in detail, a change to it is reported as
  breaking. False alarms are possible there; the aim is not to miss a break. One example is a `oneOf`
  whose options can overlap: it is reported as breaking if an option may have gained a value that
  another one accepts too, even if no such value is ever used.
- MCP safety hints are claims made by the server. `mcp-understudy` tells you when they change, not
  whether they are true.

## The old name

Version 0.1.0 was called `mcp-drift-check`, with the command `mcp-drift`. Contracts recorded with it
still work: rename `mcp-drift.json` to `mcp-understudy.json`, or name the file in each command.

## Development

[CONTRIBUTING.md](https://github.com/quant-vivek/mcp-understudy/blob/main/CONTRIBUTING.md) explains how to set up an environment for each version of the
SDK, which checks to run, and how to report a false alarm or a missed break.

### Releasing

1. In `CHANGELOG.md`, move the entries under "Unreleased" to a heading for the new version with its
   date, and update the links at the end of the file.
2. Set `__version__` in `src/mcp_understudy/__init__.py`, and merge both changes to `main`.
3. Publish a GitHub release with a new tag for that version, such as `v0.1.0`.

The [release workflow](https://github.com/quant-vivek/mcp-understudy/blob/main/.github/workflows/release.yml)
then runs CI, checks that the tag matches the version, and uploads the package to PyPI.
