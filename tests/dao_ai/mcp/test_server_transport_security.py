"""The MCP server must accept the Databricks Apps hostname.

Regression: FastMCP's default DNS-rebinding protection admits only localhost
Host headers, so every request through the Apps ingress (Host = the App's
domain) was rejected with 421 Misdirected Request and ``--as-mcp`` deployments
exposed no tools.
"""

from __future__ import annotations

import pytest
from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient

from dao_ai.mcp.server import _transport_security

APP_HOST = "mcp-demo-7474649850651417.aws.databricksapps.com"


def _tools_list_status(host: str) -> int:
    mcp = FastMCP(
        "probe",
        stateless_http=True,
        json_response=True,
        transport_security=_transport_security(),
    )

    @mcp.tool()
    def ping() -> str:
        return "pong"

    with TestClient(mcp.streamable_http_app()) as client:
        response = client.post(
            "/mcp",
            headers={
                "Host": host,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
    return response.status_code


@pytest.mark.unit
def test_databricks_app_hostname_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABRICKS_APP_NAME", "mcp-demo")
    assert _tools_list_status(APP_HOST) == 200


@pytest.mark.unit
def test_local_runs_keep_default_host_protection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
    assert _transport_security() is None
    assert _tools_list_status(APP_HOST) == 421
    assert _tools_list_status("localhost:8000") == 200
