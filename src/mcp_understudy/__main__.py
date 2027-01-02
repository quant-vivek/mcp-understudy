"""Lets ``python -m mcp_understudy`` do the same as the ``mcp-understudy`` command."""

from mcp_understudy.cli import app

if __name__ == "__main__":
    app(prog_name="mcp-understudy")
