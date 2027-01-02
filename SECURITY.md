# Security policy

## Supported versions

Only the [latest release](https://github.com/quant-vivek/mcp-understudy/releases/latest) gets
security fixes.

## Reporting a vulnerability

Report it privately: open the
[Security tab](https://github.com/quant-vivek/mcp-understudy/security) of this repository and choose
**Report a vulnerability**. Please do not open a public issue or pull request for it.

Say which version you use, what an attacker can do, and how to reproduce it. Leave out real
credentials and private data.

## What to know when you use this tool

- **It runs the server commands you give it.** `record` and `verify` start the command with your
  permissions, and there is no sandbox. Use only servers that you trust. Take care in CI, where a
  pull request may be able to change the command or the server's code.
- **`record --seed` and `verify --replay-all` really call tools**, side effects included. `--replay`
  calls only tools that both the contract and the server mark as read-only, which the server may get
  wrong. Both repeat the calls that are stored in the contract, so check a contract from somebody
  else before you replay it.
- **Contracts can hold recorded responses**, along with the arguments of the calls. `record` and
  `capture` mask [common secrets](docs/reference.md#masking-secrets) before they save them, but that
  can miss things, and they do not look for other private data such as names and addresses. Check
  contracts for private data and credentials before you commit or share them. Versions up to 0.2.6
  save everything exactly as the server sent it.
