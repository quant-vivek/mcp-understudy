# mcp-understudy

[![CI](https://github.com/quant-vivek/mcp-understudy/actions/workflows/ci.yml/badge.svg)](https://github.com/quant-vivek/mcp-understudy/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mcp-understudy)](https://pypi.org/project/mcp-understudy/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://pypi.org/project/mcp-understudy/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/quant-vivek/mcp-understudy/blob/main/LICENSE)

Record an MCP server once. Test your agent against the stand-in, and find out when the real one
changes.

An understudy learns the part and steps in when the actor is away. `mcp-understudy` does that for
the MCP servers your agent depends on. It records what a server declares in a JSON file that you
commit, and then:

- **`mock`** serves that file as a local MCP server, so agent tests run offline and without API keys.
- **`verify`** compares the live server with the file, and fails your build when it has changed in a
  way that can break you.

To fill the file with real answers, **`capture`** saves the tool calls that your agent makes while it
works with the real server.

![Terminal output of mcp-understudy verify. A table lists three breaking changes to the tool get_forecast (a lower maximum for days, a result that may now be null, and a tool that is no longer read-only), a warning with the old and new description, and two changes that are only info. The last line says FAILED, and the exit code is 1.](https://raw.githubusercontent.com/quant-vivek/mcp-understudy/main/docs/verify.png)

An agent relies on more of a server than its URL: the parameters of each tool, the shape of the
results, the safety hints, and the wording that makes the model pick one tool over another. A server
can change any of these without telling you. Nothing crashes, but the agent starts sending arguments
that are rejected, misreading results, or following instructions that somebody added to a
description.

It is a Python command and library. There is no broker or service to run.

**What about values that change every time, such as timestamps and ids?** They are not drift.
`verify` calls no tools unless you ask for it. With
[`--replay`](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#replaying-sample-calls)
it repeats recorded calls, and compares which fields there are and the type of each, but never the
values. The mock always gives the recorded answer, so a test sees the same values on every run.

**Tested with real servers:** version 0.2.3 recorded, checked and mocked 115 popular public servers,
among them those for Playwright, Chrome DevTools, MongoDB, Notion, GitLab, Sentry, AWS and Azure.
Most were tested on what they declare, and only a few harmless tools were called. Seven more could
not be tested, for example because they need a real key.

```text
                      record                                  verify
  ┌────────────┐  ──────────────►  ┌─────────────────────┐  ◄──────────  ┌─────────────┐
  │ MCP server │   declarations,   │ mcp-understudy.json │    compare    │ MCP server  │
  │  (today)   │   sample calls    │     (committed)     │               │ (next week) │
  └────────────┘                   └──────────┬──────────┘               └─────────────┘
                                              │ mock                  exit code 0, 1 or 2
                                              ▼
                                   ┌─────────────────────┐  stdio/HTTP   ┌─────────────┐
                                   │     local server    │ ◄───────────► │ your agent  │
                                   └─────────────────────┘               └─────────────┘
```

## Install

```bash
pip install mcp-understudy
```

It needs Python 3.11 or later. On Debian, Ubuntu and other systems where that command fails with
`externally-managed-environment`, use a virtual environment or [pipx](https://pipx.pypa.io):

```bash
pipx install mcp-understudy
```

With [uv](https://docs.astral.sh/uv/) you can run it without installing it:

```bash
uvx mcp-understudy --help
```

**Does your server use `FastMCP` from the `mcp` SDK?** A fresh install brings version 2 of the SDK,
where `from mcp.server.fastmcp import FastMCP` fails. Keep version 1 if the server shares the
environment:

```bash
pip install mcp-understudy "mcp<2"
```

With `pipx`, `mcp-understudy` has an environment of its own, so your server keeps the SDK it has.
`uvx` puts its own `python` first, so name the one of your server in full, such as
`.venv/bin/python server.py`.

## Quickstart

You need no server to try it. Download two example contracts, of a weather server and of a later
version of it:

```bash
curl -O https://raw.githubusercontent.com/quant-vivek/mcp-understudy/main/examples/weather.drift.json
```

```bash
curl -O https://raw.githubusercontent.com/quant-vivek/mcp-understudy/main/examples/weather-changed.drift.json
```

`mock` turns a contract into a server, so compare the first one with its own mock:

```bash
mcp-understudy verify --contract weather.drift.json mcp-understudy mock weather.drift.json
```

```text
╭──────────┬────────────────┬─────────────────┬───────────────────────┬────────┬────────────╮
│ Severity │ Item           │ Location        │ Change                │ Before │ After      │
├──────────┼────────────────┼─────────────────┼───────────────────────┼────────┼────────────┤
│ INFO     │ server weather │ protocolVersion │ protocolVersion added │        │ 2026-07-28 │
╰──────────┴────────────────┴─────────────────┴───────────────────────┴────────┴────────────╯
PASSED  0 breaking, 0 warning, 1 info
```

It passes, because info never fails the check. This line is there only because the example does not
say which version of the protocol it was recorded over.

Now let the changed server take its place. This prints the table in the picture above and exits
with 1:

```bash
mcp-understudy verify --contract weather.drift.json mcp-understudy mock weather-changed.drift.json
```

### A real server

Name a server by the command that starts it, or by its URL. This public one needs Node.js:

```bash
mcp-understudy record npx -y @modelcontextprotocol/server-everything
```

```text
Recorded mcp-servers/everything (13 tools, 7 resources, 2 resource templates, 4 prompts) to mcp-understudy.json
```

Your numbers can differ, because they depend on the versions of the server and of the `mcp` SDK. The
first run can take longer, because `npx` or `uvx` downloads the server. Use `--timeout` if 120 seconds
are not enough.

```bash
mcp-understudy verify npx -y @modelcontextprotocol/server-everything
```

Commit the contract, and run `verify` again whenever you want to know whether the server has changed.

For a server of your own, the command is for example `python server.py`. **Options go before the
server**, because everything after the first word of its command is passed on to it. `record` and
`verify` warn if one of their own options may have ended up there.

If you choose another file name with `--output`, give it to `verify` as `--contract`:

```bash
mcp-understudy record --output search.drift.json https://example.com/mcp
```

```bash
mcp-understudy verify --contract search.drift.json https://example.com/mcp
```

`verify` exits with 0 if nothing breaking has changed, 1 if the server has drifted, and 2 if they
could not be compared, for example because the server is down. `--strict` fails on warnings too.

### Credentials

A server that you start by command does *not* see your environment variables, apart from basics such
as `PATH` and `HOME`. Pass on what it needs by name. For a URL, use a header:

```bash
mcp-understudy verify --env API_KEY npx -y some-mcp-server
```

```bash
mcp-understudy verify --header "Authorization: Bearer $TOKEN" https://example.com/mcp
```

There is no built-in OAuth login, so get a token in another way first if the server needs one.

The contract contains neither these values nor the command or URL of the server. The
[security policy](https://github.com/quant-vivek/mcp-understudy/blob/main/SECURITY.md) says what else to know, and how to report a vulnerability.

## Testing an agent

Point your agent at `mcp-understudy mock` in place of the real server. Save this as
`test_over_stdio.py` next to `weather.drift.json`, and put your agent where `packing_advice` is:

```python
import asyncio
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CONTRACT = Path(__file__).with_name("weather.drift.json")
MOCK = StdioServerParameters(command="mcp-understudy", args=["mock", "--strict", str(CONTRACT)])


async def packing_advice(weather: ClientSession, trip: dict[str, object]) -> str:
    """Stands in for your agent."""
    result = await weather.call_tool("get_forecast", trip)
    answer = result.model_dump(by_alias=True)  # Gives the same names in both versions of the SDK.
    if answer["isError"]:
        return f"No advice. {answer['content'][0]['text']}"
    coldest = min(day["low"] for day in answer["structuredContent"]["days"])
    return "Take a coat." if coldest < 5 else "No coat needed."


def advice_for(**trip: object) -> str:
    async def run() -> str:
        async with stdio_client(MOCK) as (read, write), ClientSession(read, write) as weather:
            await weather.initialize()
            return await packing_advice(weather, trip)

    return asyncio.run(run())


def test_cold_city() -> None:
    assert advice_for(city="London", days=2) == "Take a coat."


def test_unknown_city() -> None:
    assert advice_for(city="Atlantis") == "No advice. Unknown city: Atlantis"
```

```bash
pip install pytest mcp-understudy
```

```bash
pytest test_over_stdio.py
```

The test starts the mock, needs no network, and works with versions 1 and 2 of the `mcp` SDK.

If your agent takes a URL, use the `mcp_mock` fixture. pytest finds it once `mcp-understudy` is
installed:

```python
def test_no_alerts(mcp_mock):
    weather = mcp_mock("weather.drift.json")
    assert asyncio.run(alert_summary(weather.url, "GB")) == "0 alerts."


def test_alerts_time_out(mcp_mock):
    weather = mcp_mock("weather.drift.json")
    weather.override("get_alerts", {"country": "GB"}, error="timeout")
    assert asyncio.run(alert_summary(weather.url, "GB")) == "Alerts are not available."
    assert weather.calls[0].tool == "get_alerts"
```

Each test gets a mock of its own, which stops when the test ends. `override` changes the answer to one
call for that test only, and `calls` lists what your agent called. See
[the pytest fixture](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#the-pytest-fixture).

Both files are complete in
[`examples/`](https://github.com/quant-vivek/mcp-understudy/tree/main/examples).

### What the mock answers

A call that was recorded gets the recorded response, including errors such as `Unknown city` above.
What happens to any other valid call is up to you:

- By default it gets a made-up response that fits the tool's output schema and is marked as made up.
- With `--strict` it gets an error. Use this in tests, since a made-up response can let a test pass
  that should not.

To record responses of your own server, list the calls in a file such as `seed.yaml`:

```yaml
calls:
  - tool: get_forecast
    arguments:
      city: London
      days: 2
```

```bash
mcp-understudy record --seed seed.yaml python server.py
```

Or let your agent make the calls: with
[`mcp-understudy capture`](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#saving-the-calls-of-your-agent)
in front of the real server, each call of the agent is added to the contract.

**The calls in a seed file really run**, and the responses are saved. Passwords, API keys and other common secrets
are masked first. Masking can miss things, so check the file for private data before you commit it.
See [seed files](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#seed-files) and
[masking secrets](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#masking-secrets).

To test a failure that is hard to cause, such as a second page that times out, use `override` in the
test, or add the response to the contract yourself. Both can also make the mock wait before it answers,
so you can test that your client gives up in time. See
[the pytest fixture](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#the-pytest-fixture)
and
[samples written by hand](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#samples-written-by-hand).

### LangGraph

`langchain-mcp-adapters` needs version 1 of the `mcp` SDK, which this installs:

```bash
pip install mcp-understudy langchain-mcp-adapters
```

With `weather.drift.json` from the [quickstart](#quickstart) in the same folder:

```python
import asyncio

from langchain_mcp_adapters.client import MultiServerMCPClient


async def main() -> None:
    client = MultiServerMCPClient(
        {
            "weather": {
                "transport": "stdio",
                "command": "mcp-understudy",
                "args": ["mock", "--strict", "weather.drift.json"],
            }
        }
    )
    tools = await client.get_tools()
    print([tool.name for tool in tools])
    alerts = next(tool for tool in tools if tool.name == "get_alerts")
    print(await alerts.ainvoke({"country": "GB"}))


asyncio.run(main())
```

```text
['get_alerts', 'get_forecast', 'save_favourite']
[{'type': 'text', 'text': '{"alerts": []}', 'id': 'lc_b16d885e-2673-4aaa-ac3d-3b27d7fdc46d'}]
```

The tools work in a LangGraph graph as usual, for example in a `ToolNode`.

## GitHub Actions

Run `verify` on a schedule, since the server can change when your code does not:

```yaml
name: MCP contract

on:
  schedule:
    - cron: "0 6 * * *"
  push:
    branches: [main]

permissions:
  contents: read

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: quant-vivek/mcp-understudy@v0.3.0
        with:
          target: https://example.com/mcp
          strict: true
          headers: |
            Authorization: Bearer ${{ secrets.MCP_TOKEN }}
```

The step fails exactly when `verify` would, and the job summary shows the changes as a table. When a
change is fine with you, record the server again and commit the new contract. The diff shows
reviewers what they are agreeing to. See
[when to record again](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#when-to-record-again).

**Pull requests:** GitHub does not pass these secrets to pull requests from forks or from Dependabot,
so the token would be empty there and the check would fail. Add `pull_request:` if the server needs
no credentials, or if you get no such pull requests. Tests that only use the mock need no secrets,
so they work on every pull request.

The reference has [all inputs and outputs](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#github-action), and
[`verify --json`](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#json-output) for other CI systems.

## What counts as drift

The effect of a schema change depends on its direction. Your agent *writes* the input, so it breaks
when a tool accepts less than before. It *reads* the output, so it breaks when a tool may return
more than before.

- **Breaking:** something was removed, an input accepts less, an output may return more, a tool is no
  longer declared safe, or a change cannot be shown to be safe.
- **Warning:** something was added, a schema changed in a compatible way, or the wording of a
  description or of the server's instructions changed.
- **Info:** titles, versions and other metadata.

The reference has the [full list](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#what-counts-as-drift), and explains
[how changed descriptions are scored](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#changed-descriptions).

## SDK versions

`mcp-understudy` works with versions 1 (from 1.24) and 2 of the official `mcp` SDK. A server can
offer other tools to clients that use another version of the MCP protocol, and version 1 does not
speak the newest one. If your team or CI uses both, record with version 1: both can check that
contract. See [SDK versions](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#sdk-versions) in the reference.

## Limits

- `verify` compares what the server *declares*. It does not notice a tool that behaves differently
  behind the same declaration. [`--replay`](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#replaying-sample-calls) repeats the recorded calls
  to read-only tools and compares the shape of the results, but not their values. Those calls really
  run.
- Contracts do not hold the contents of resources or the messages of prompts. The mock returns marked
  placeholders for those, or an error with `--strict`.
- A schema that is too unusual to compare in detail is reported as breaking when it changes. False
  alarms are possible there; the aim is not to miss a break.
- MCP safety hints are claims made by the server. `mcp-understudy` tells you when they change, not
  whether they are true.

The reference has [all limits](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#limits).

## More

- [Reference](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md): every rule and option, and [use as a library](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#use-as-a-library)
- [Changelog](https://github.com/quant-vivek/mcp-understudy/blob/main/CHANGELOG.md)
- Contracts from version 0.1.0, which was called `mcp-drift-check`,
  [still work](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#the-old-name)

## Development

Bug reports, false alarms and pull requests are welcome. See
[CONTRIBUTING.md](https://github.com/quant-vivek/mcp-understudy/blob/main/CONTRIBUTING.md) for the setup and the checks, and the reference for
[how to release](https://github.com/quant-vivek/mcp-understudy/blob/main/docs/reference.md#releasing).

## License

[MIT](https://github.com/quant-vivek/mcp-understudy/blob/main/LICENSE)
