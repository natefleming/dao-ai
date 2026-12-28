"""End-to-end A2A integration tests over a FastAPI ``TestClient``.

These tests mount the *full* A2A stack (``mount_a2a_routes`` → executor,
request handler, task store, agent card, JSON-RPC route) on an in-process
FastAPI app and exercise it over HTTP. Only the LangGraph is stubbed, so the
tests run hermetically without a live workspace.

Coverage:

* Protocol 1.0 wire format (``SendMessage``, ``GetTask``,
  ``SendStreamingMessage``) and protocol 0.3 wire format (``message/send``,
  ``tasks/get``, ``message/stream``) on the same endpoint.
* The Agent Card advertises both protocol versions, and its legacy top-level
  fields still let 0.3-only clients find the endpoint.
* Client interop, in-process over ``httpx.ASGITransport``: the a2a-sdk client
  factory talks to this server over 1.0, and to a 0.3-only card over 0.3.
* ``create_a2a_agent_tool`` (the dao-ai client) against this server, for both
  card shapes.
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from a2a.client import A2ACardResolver, ClientConfig, ClientFactory
from a2a.helpers import new_text_message
from a2a.server.routes import create_agent_card_routes
from a2a.types import Role, SendMessageRequest, StreamResponse, TaskState
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.types import Command

from dao_ai.apps.a2a import mount_a2a_routes
from dao_ai.apps.a2a.agent_card import (
    DEFAULT_A2A_RPC_PATH,
    DEFAULT_AGENT_CARD_PATH,
    build_agent_card,
)
from dao_ai.apps.a2a.executor import A2AAgentExecutor
from dao_ai.config import (
    A2AModel,
    AgentModel,
    AppConfig,
    AppModel,
    InferenceEndpointModel,
)
from dao_ai.tools.a2a_agent import create_a2a_agent_tool

LEGACY_CARD_PATH = "/legacy/agent-card.json"
BASE_URL = "http://testserver"
# Protocol 1.0 requests must declare their version; a missing header means 0.3.
V1_HEADERS = {"A2A-Version": "1.0"}


def _config() -> AppConfig:
    return AppConfig(
        app=AppModel(
            name="dao-ai-int-test",
            description="integration test agent",
            # The dao-ai tool's httpx client has no base URL, so the advertised
            # RPC URL must be absolute.
            a2a=A2AModel(server_url=f"{BASE_URL}{DEFAULT_A2A_RPC_PATH}"),
            agents=[
                AgentModel(
                    name="greeter",
                    description="says hi back",
                    model=InferenceEndpointModel(name="databricks-gpt-5-4-mini"),
                ),
            ],
        )
    )


def _build_app_with_stub_graph(graph_response: dict) -> tuple[FastAPI, MagicMock]:
    """Mount the real A2A routes with a stub graph.

    Returns the app and the stub graph so tests can inspect what was invoked.
    """
    cfg = _config()

    graph = MagicMock()
    graph.checkpointer = None
    graph.ainvoke = AsyncMock(return_value=graph_response)
    graph.aget_state = AsyncMock(return_value=None)

    app = FastAPI()
    with patch(
        "dao_ai.apps.a2a.routes.A2AAgentExecutor",
        lambda config: A2AAgentExecutor(config, graph=graph),
    ):
        assert mount_a2a_routes(app, cfg) is True
    return app, graph


def _add_legacy_only_card(app: FastAPI) -> None:
    """Serve a card that advertises only the protocol-0.3 interface."""
    card = build_agent_card(_config())
    del card.supported_interfaces[0]
    app.routes.extend(create_agent_card_routes(card, card_url=LEGACY_CARD_PATH))


def _jsonrpc(method: str, params: dict, request_id: str | None = None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id or uuid.uuid4().hex[:8],
        "method": method,
        "params": params,
    }


def _v1_message(text: str, *, context_id: str | None = None) -> dict:
    """Protocol 1.0 ``SendMessageRequest`` params (proto-JSON field names)."""
    message: dict = {
        "messageId": uuid.uuid4().hex,
        "role": "ROLE_USER",
        "parts": [{"text": text}],
    }
    if context_id is not None:
        message["contextId"] = context_id
    return {"message": message}


def _v03_message(text: str, *, context_id: str | None = None) -> dict:
    """Protocol 0.3 ``message/send`` params."""
    message: dict = {
        "messageId": uuid.uuid4().hex,
        "role": "user",
        "parts": [{"kind": "text", "text": text}],
    }
    if context_id is not None:
        message["contextId"] = context_id
    return {"message": message}


def _sse_results(
    client: TestClient, payload: dict, *, headers: dict[str, str] | None = None
) -> list[dict]:
    """POST a streaming JSON-RPC request and return each SSE ``result`` object."""
    results: list[dict] = []
    with client.stream(
        "POST",
        DEFAULT_A2A_RPC_PATH,
        json=payload,
        headers={"Accept": "text/event-stream", **(headers or {})},
    ) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers.get("content-type", "")
        for raw in resp.iter_lines():
            if not raw.startswith("data:"):
                continue
            chunk = raw[len("data:") :].strip()
            if chunk:
                body = json.loads(chunk)
                assert "error" not in body, body
                results.append(body["result"])
    return results


def _text_artifacts_v1(task: dict) -> list[str]:
    return [
        part["text"]
        for artifact in task.get("artifacts", [])
        for part in artifact.get("parts", [])
        if "text" in part
    ]


# ---------------------------------------------------------------------------
# Agent Card
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_get_agent_card_well_known_returns_card():
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="hello")]})
    client = TestClient(app)

    resp = client.get(DEFAULT_AGENT_CARD_PATH)
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "dao-ai-int-test"
    assert isinstance(body["skills"], list) and body["skills"]
    assert body["capabilities"]["streaming"] is True

    versions = [
        (i["protocolBinding"], i["protocolVersion"])
        for i in body["supportedInterfaces"]
    ]
    assert versions == [("JSONRPC", "1.0"), ("JSONRPC", "0.3")]
    # Legacy top-level fields, so 0.3-only clients can still find the endpoint.
    assert body["url"].endswith(DEFAULT_A2A_RPC_PATH)
    assert body["protocolVersion"] == "0.3"


# ---------------------------------------------------------------------------
# Protocol 1.0 wire format
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_v1_send_message_returns_completed_task():
    app, _ = _build_app_with_stub_graph(
        {"messages": [AIMessage(content="hello back from a2a")]}
    )
    client = TestClient(app)

    context_id = uuid.uuid4().hex
    resp = client.post(
        DEFAULT_A2A_RPC_PATH,
        json=_jsonrpc("SendMessage", _v1_message("hi there", context_id=context_id)),
        headers=V1_HEADERS,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "error" not in body, body

    task = body["result"]["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert task["contextId"] == context_id
    assert task["id"]  # server generated
    assert "hello back from a2a" in _text_artifacts_v1(task)


@pytest.mark.integration
def test_v1_get_task_roundtrips_saved_task():
    app, _ = _build_app_with_stub_graph(
        {"messages": [AIMessage(content="persisted output")]}
    )
    client = TestClient(app)

    send_body = client.post(
        DEFAULT_A2A_RPC_PATH,
        json=_jsonrpc(
            "SendMessage",
            _v1_message("hello", context_id=uuid.uuid4().hex),
        ),
        headers=V1_HEADERS,
    ).json()
    assert "error" not in send_body, send_body
    server_task_id = send_body["result"]["task"]["id"]

    body = client.post(
        DEFAULT_A2A_RPC_PATH,
        json=_jsonrpc("GetTask", {"id": server_task_id}),
        headers=V1_HEADERS,
    ).json()
    assert "error" not in body, body
    assert body["result"]["id"] == server_task_id
    assert body["result"]["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.integration
def test_v1_streaming_emits_completed_status_update():
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="streamed")]})
    client = TestClient(app)

    results = _sse_results(
        client,
        _jsonrpc(
            "SendStreamingMessage",
            _v1_message("hi", context_id=uuid.uuid4().hex),
        ),
        headers=V1_HEADERS,
    )
    states = [
        r["statusUpdate"]["status"]["state"] for r in results if "statusUpdate" in r
    ]
    assert states
    assert states[-1] == "TASK_STATE_COMPLETED"


@pytest.mark.integration
def test_v1_data_part_resume_reaches_graph_as_command():
    """A data part {'decisions': [...]} resumes the graph via Command(resume=...)."""
    app, graph = _build_app_with_stub_graph(
        {"messages": [AIMessage(content="resumed and done")]}
    )
    client = TestClient(app)

    decisions = [{"type": "approve"}]
    payload = _jsonrpc(
        "SendMessage",
        {
            "message": {
                "messageId": uuid.uuid4().hex,
                "role": "ROLE_USER",
                "parts": [{"data": {"decisions": decisions}}],
                "contextId": uuid.uuid4().hex,
            }
        },
    )
    body = client.post(DEFAULT_A2A_RPC_PATH, json=payload, headers=V1_HEADERS).json()
    assert "error" not in body, body
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"

    first_arg = graph.ainvoke.call_args.args[0]
    assert isinstance(first_arg, Command)
    assert first_arg.resume == {"decisions": decisions}


# ---------------------------------------------------------------------------
# Protocol 0.3 wire format (server accepts 0.3 clients)
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_v03_message_send_returns_completed_task():
    app, _ = _build_app_with_stub_graph(
        {"messages": [AIMessage(content="hello back from a2a")]}
    )
    client = TestClient(app)

    context_id = uuid.uuid4().hex
    body = client.post(
        DEFAULT_A2A_RPC_PATH,
        json=_jsonrpc("message/send", _v03_message("hi there", context_id=context_id)),
    ).json()
    assert body.get("jsonrpc") == "2.0"
    assert "error" not in body, body

    result = body["result"]
    assert result["kind"] == "task"
    assert result["status"]["state"] == "completed"
    assert result["contextId"] == context_id
    artifacts = result.get("artifacts") or []
    assert artifacts, "expected at least one artifact"
    text_parts = [p for p in artifacts[0]["parts"] if p.get("kind") == "text"]
    assert any(p["text"] == "hello back from a2a" for p in text_parts)


@pytest.mark.integration
def test_v03_tasks_get_roundtrips_saved_task():
    app, _ = _build_app_with_stub_graph(
        {"messages": [AIMessage(content="persisted output")]}
    )
    client = TestClient(app)

    send_body = client.post(
        DEFAULT_A2A_RPC_PATH,
        json=_jsonrpc(
            "message/send", _v03_message("hello", context_id=uuid.uuid4().hex)
        ),
    ).json()
    assert "error" not in send_body, send_body
    server_task_id = send_body["result"]["id"]

    body = client.post(
        DEFAULT_A2A_RPC_PATH,
        json=_jsonrpc("tasks/get", {"id": server_task_id}),
    ).json()
    assert "error" not in body, body
    assert body["result"]["id"] == server_task_id
    assert body["result"]["status"]["state"] == "completed"


@pytest.mark.integration
def test_v03_message_stream_emits_completed_status_update():
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="streamed")]})
    client = TestClient(app)

    results = _sse_results(
        client,
        _jsonrpc("message/stream", _v03_message("hi", context_id=uuid.uuid4().hex)),
    )
    status_updates = [r for r in results if r.get("kind") == "status-update"]
    assert status_updates
    assert status_updates[-1]["status"]["state"] == "completed"


# ---------------------------------------------------------------------------
# Client interop (dao-ai side talking to this server, in process)
# ---------------------------------------------------------------------------


async def _send_via_sdk_client(
    app: FastAPI, *, card_path: str | None, text: str
) -> list[StreamResponse]:
    """Resolve the card and send one message with the a2a-sdk client factory."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as http:
        resolver = A2ACardResolver(
            httpx_client=http,
            base_url=BASE_URL,
            agent_card_path=card_path or DEFAULT_AGENT_CARD_PATH,
        )
        card = await resolver.get_agent_card()
        client = ClientFactory(ClientConfig(streaming=True, httpx_client=http)).create(
            card
        )
        message = new_text_message(text, role=Role.ROLE_USER)
        return [
            event
            async for event in client.send_message(SendMessageRequest(message=message))
        ]


def _completed_reply(events: list[StreamResponse]) -> str:
    texts: list[str] = []
    for event in events:
        if event.WhichOneof("payload") == "artifact_update":
            texts.extend(
                p.text
                for p in event.artifact_update.artifact.parts
                if p.HasField("text")
            )
    return "".join(texts)


@pytest.mark.integration
def test_sdk_client_talks_protocol_1_0_to_server():
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="v1 reply")]})

    events = asyncio.run(_send_via_sdk_client(app, card_path=None, text="hi"))

    assert _completed_reply(events) == "v1 reply"
    final = [
        e.status_update.status.state
        for e in events
        if e.WhichOneof("payload") == "status_update"
    ]
    assert final[-1] == TaskState.TASK_STATE_COMPLETED


@pytest.mark.integration
def test_sdk_client_talks_protocol_0_3_to_server():
    """A card with only the 0.3 interface makes the SDK pick its 0.3 transport."""
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="v03 reply")]})
    _add_legacy_only_card(app)

    events = asyncio.run(
        _send_via_sdk_client(app, card_path=LEGACY_CARD_PATH, text="hi")
    )

    assert _completed_reply(events) == "v03 reply"


@pytest.mark.integration
def test_dao_ai_tool_calls_server_over_protocol_1_0():
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="tool v1")]})
    tool = create_a2a_agent_tool(endpoint=BASE_URL, auth_type="none")

    with _asgi_http_client(app):
        reply = tool.func(prompt="hi")

    assert reply == "tool v1"


@pytest.mark.integration
def test_dao_ai_tool_calls_server_over_protocol_0_3():
    """The dao-ai tool, pointed at a 0.3-only agent card, uses the 0.3 transport."""
    app, _ = _build_app_with_stub_graph({"messages": [AIMessage(content="tool v03")]})
    _add_legacy_only_card(app)
    tool = create_a2a_agent_tool(
        endpoint=BASE_URL,
        auth_type="none",
        card_path=LEGACY_CARD_PATH,
        card_fallback_path=None,
    )

    with _asgi_http_client(app):
        reply = tool.func(prompt="hi")

    assert reply == "tool v03"


def _asgi_http_client(app: FastAPI):
    """Route the tool's own ``httpx.AsyncClient`` into the in-process ASGI app."""
    real_async_client = httpx.AsyncClient

    def _factory(**kwargs):
        return real_async_client(transport=httpx.ASGITransport(app=app), **kwargs)

    return patch("dao_ai.tools.a2a_agent.httpx.AsyncClient", side_effect=_factory)
