"""Test an agent that reaches its MCP server by URL, with the `mcp_mock` fixture.

Needs pytest and mcp-understudy. Works with versions 1 and 2 of the `mcp` SDK.
"""

import asyncio

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def alert_summary(url: str, country: str) -> str:
    """Stands in for your agent."""
    async with (
        streamable_http_client(url) as (read, write, *_),
        ClientSession(read, write) as weather,
    ):
        await weather.initialize()
        result = await weather.call_tool("get_alerts", {"country": country})
        answer = result.model_dump(by_alias=True)  # Same names in both versions of the SDK.
        if answer["isError"]:
            return "Alerts are not available."
        return f"{len(answer['structuredContent']['alerts'])} alerts."


def test_no_alerts(mcp_mock):
    weather = mcp_mock("weather.drift.json")
    assert asyncio.run(alert_summary(weather.url, "GB")) == "0 alerts."


def test_alerts_time_out(mcp_mock):
    weather = mcp_mock("weather.drift.json")
    weather.override("get_alerts", {"country": "GB"}, error="timeout")
    assert asyncio.run(alert_summary(weather.url, "GB")) == "Alerts are not available."
    assert weather.calls[0].tool == "get_alerts"
