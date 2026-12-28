"""Tests for serving dao-ai through the Agent Bricks DurableAgentServer.

Unit tests cover request translation and identity pinning; the integration tests
drive the real ``DurableAgentServer`` (in-memory Runtime Store) over HTTP with a
stub agent, so the invocation contract, idempotency, streaming, background
execution, replay and credential handling are exercised end to end in-process.
"""

from __future__ import annotations

import asyncio
import json
import time
import types
import uuid
from typing import Any, AsyncGenerator, Awaitable, Callable

import httpx
import mlflow
import pytest
from fastapi import FastAPI
from mlflow.types.responses import ResponsesAgentRequest, ResponsesAgentStreamEvent

from dao_ai.apps import durable
from dao_ai.config import DurableRuntimeModel

TOKEN = "dapi-secret-user-token"


# ---------------------------------------------------------------------------
# Unit: identity pinning + request translation
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPinIdentityHeaders:
    def test_replaces_client_headers_with_trusted_identity(self) -> None:
        body = json.dumps(
            {
                "id": "x",
                "input": {
                    "input": [{"role": "user", "content": "hi"}],
                    "custom_inputs": {
                        "configurable": {
                            "store_num": 7,
                            "headers": {
                                "x-forwarded-access-token": "smuggled",
                                "x-forwarded-email": "spoofed@example.com",
                            },
                        }
                    },
                },
            }
        ).encode()
        pinned = json.loads(
            durable.pin_identity_headers(
                body,
                {
                    "x-forwarded-email": "real@example.com",
                    "x-forwarded-access-token": TOKEN,
                },
            )
        )
        configurable = pinned["input"]["custom_inputs"]["configurable"]
        assert configurable["headers"] == {"x-forwarded-email": "real@example.com"}
        assert configurable["store_num"] == 7
        assert TOKEN not in json.dumps(pinned)
        assert "smuggled" not in json.dumps(pinned)

    def test_message_list_shorthand_is_wrapped(self) -> None:
        body = json.dumps({"id": "x", "input": [{"role": "user", "content": "hi"}]})
        pinned = json.loads(durable.pin_identity_headers(body.encode(), {}))
        assert pinned["input"]["input"] == [{"role": "user", "content": "hi"}]
        assert pinned["input"]["custom_inputs"]["configurable"]["headers"] == {}

    @pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'{"input": "text"}'])
    def test_unrecognized_bodies_pass_through(self, body: bytes) -> None:
        assert durable.pin_identity_headers(body, {}) == body


@pytest.mark.unit
class TestToResponsesRequest:
    def test_session_id_becomes_thread_id(self) -> None:
        request = durable.to_responses_request(
            {"input": [{"role": "user", "content": "hi"}]}, "inv-1", "sess-1"
        )
        assert request.custom_inputs["configurable"]["thread_id"] == "sess-1"

    def test_session_id_overrides_conflicting_thread_id(self) -> None:
        request = durable.to_responses_request(
            {
                "input": [{"role": "user", "content": "hi"}],
                "custom_inputs": {"configurable": {"thread_id": "other"}},
            },
            "inv-1",
            "sess-1",
        )
        assert request.custom_inputs["configurable"]["thread_id"] == "sess-1"

    def test_sessionless_leaves_thread_unset(self) -> None:
        request = durable.to_responses_request(
            [{"role": "user", "content": "hi"}], "inv-1", None
        )
        assert (
            not (request.custom_inputs or {}).get("configurable", {}).get("thread_id")
        )

    def test_input_is_not_mutated(self) -> None:
        value = {"input": [{"role": "user", "content": "hi"}]}
        durable.to_responses_request(value, "inv-1", "sess-1")
        assert value == {"input": [{"role": "user", "content": "hi"}]}

    @pytest.mark.parametrize("value", ["hello", {"messages": []}, 3])
    def test_invalid_input_rejected(self, value: Any) -> None:
        with pytest.raises(ValueError, match="input must be"):
            durable.to_responses_request(value, "inv-1", None)


@pytest.mark.unit
class TestDurableRuntimeModel:
    def test_defaults(self) -> None:
        model = DurableRuntimeModel()
        assert model.runtime_store is None
        assert model.recovery is True
        assert model.schema_name is None

    def test_schema_defaults_per_app(self) -> None:
        model = DurableRuntimeModel()
        assert (
            model.resolved_schema_name("My-App v2") == "agentbricks_runtime_my_app_v2"
        )
        assert len(model.resolved_schema_name("x" * 200)) == 63
        assert (
            DurableRuntimeModel(schema_name="custom").resolved_schema_name("a")
            == "custom"
        )

    def test_non_lakebase_store_rejected(self) -> None:
        with pytest.raises(ValueError, match="must be a Lakebase database"):
            DurableRuntimeModel(
                runtime_store={"name": "db", "host": "h", "user": "u", "password": "p"}
            )

    def test_obo_store_rejected(self) -> None:
        with pytest.raises(ValueError, match="on_behalf_of_user"):
            DurableRuntimeModel(
                runtime_store={"name": "db", "project": "p", "on_behalf_of_user": True}
            )

    @pytest.mark.parametrize("schema", ["Bad", "1abc", "has-dash", "x" * 64])
    def test_invalid_schema_rejected(self, schema: str) -> None:
        with pytest.raises(ValueError):
            DurableRuntimeModel(schema_name=schema)


# ---------------------------------------------------------------------------
# Integration: real DurableAgentServer, in-memory Runtime Store, stub agent
# ---------------------------------------------------------------------------


class StubAgent:
    """Streams two deltas and one completed message, echoing what it saw."""

    def __init__(self, delay_s: float = 0.0, fail: bool = False) -> None:
        self.requests: list[ResponsesAgentRequest] = []
        self.delay_s = delay_s
        self.fail = fail

    async def apredict_stream(
        self, request: ResponsesAgentRequest
    ) -> AsyncGenerator[ResponsesAgentStreamEvent, None]:
        self.requests.append(request)
        text = f"echo: {request.input[-1].content}"
        for part in ("echo: ", text[len("echo: ") :]):
            await asyncio.sleep(self.delay_s)
            yield ResponsesAgentStreamEvent(
                type="response.output_text.delta", item_id="m1", delta=part
            )
        yield ResponsesAgentStreamEvent(
            type="response.output_item.done",
            item={
                "type": "message",
                "id": "m1",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text}],
            },
            custom_outputs={"error": {"type": "RuntimeError"}}
            if self.fail
            else {"configurable": {"thread_id": "t"}},
        )


def _build(
    monkeypatch: pytest.MonkeyPatch,
    *,
    obo: bool = False,
    delay_s: float = 0.0,
    fail: bool = False,
):
    import dao_ai.apps.a2a.agent_card as agent_card

    monkeypatch.setattr(agent_card, "_any_resource_obo", lambda config: obo)
    if obo:
        from databricks_agentkit.runtime.auth import RequestAuthContext

        # Request-user auth only reads ingress headers inside a deployed App.
        monkeypatch.setenv("DATABRICKS_APP_NAME", "dao-durable-test")
        monkeypatch.setenv("DATABRICKS_HOST", "https://example.cloud.databricks.com")
        # A real user client resolves host metadata over the network; return the
        # forwarded token without it.
        monkeypatch.setattr(
            RequestAuthContext,
            "client_for",
            lambda self, mode: types.SimpleNamespace(
                config=types.SimpleNamespace(token=self._token)
            ),
        )
    else:
        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)

    fallback = FastAPI()

    @fallback.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    config = types.SimpleNamespace(
        app=types.SimpleNamespace(
            name="durable_test", durable_runtime=DurableRuntimeModel()
        )
    )
    agent = StubAgent(delay_s=delay_s, fail=fail)
    app = durable.build_durable_app(config, agent, fallback)  # type: ignore[arg-type]
    return app, agent


def _serve(app: Any, scenario: Callable[[httpx.AsyncClient], Awaitable[Any]]) -> Any:
    """Run ``scenario`` against ``app`` with its lifespan (runtime) started."""

    async def main() -> Any:
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://app"
            ) as client:
                return await asyncio.wait_for(scenario(client), timeout=20)

    return asyncio.run(main())


async def _sse(client: httpx.AsyncClient, method: str, url: str, **kwargs: Any) -> str:
    async with client.stream(method, url, **kwargs) as response:
        assert response.status_code == 200, await response.aread()
        return "".join([chunk async for chunk in response.aiter_text()])


@pytest.fixture(autouse=True)
def _no_trace_export():
    """The handler opens MLflow spans; keep tests off any tracking server."""
    mlflow.tracing.disable()
    yield
    mlflow.tracing.enable()


def _body(text: str = "hello", **extra: Any) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "session_id": "sess-1",
        "input": {"input": [{"role": "user", "content": text}]},
        **extra,
    }


@pytest.mark.integration
class TestDurableServer:
    def test_sync_invocation_returns_output_and_threads_session(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, agent = _build(monkeypatch)
        response = _serve(app, lambda c: c.post("/api/invocations", json=_body("hi")))
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["status"] == "completed"
        assert data["output"]["output"][0]["content"][0]["text"] == "echo: hi"
        assert data["output"]["custom_outputs"] == {"configurable": {"thread_id": "t"}}
        assert agent.requests[0].custom_inputs["configurable"]["thread_id"] == "sess-1"

    def test_same_id_is_idempotent_and_different_body_conflicts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, agent = _build(monkeypatch)
        body = _body("once")

        async def scenario(c: httpx.AsyncClient):
            first = await c.post("/api/invocations", json=body)
            again = await c.post("/api/invocations", json=body)
            changed = await c.post(
                "/api/invocations",
                json={**body, "input": [{"role": "user", "content": "x"}]},
            )
            return first, again, changed

        first, again, changed = _serve(app, scenario)
        assert first.status_code == again.status_code == 200
        assert first.json()["output"] == again.json()["output"]
        assert len(agent.requests) == 1  # the agent ran once
        assert changed.status_code == 409

    def test_streaming_delivers_ordered_events(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _ = _build(monkeypatch)
        text = _serve(
            app,
            lambda c: _sse(c, "POST", "/api/invocations", json=_body("s", stream=True)),
        )
        order = [
            text.index("event: run.started"),
            text.index("event: response.output_text.delta"),
            text.index("event: response.output_item.done"),
            text.index("event: run.completed"),
        ]
        assert order == sorted(order)

    def test_background_then_poll_and_replay(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _ = _build(monkeypatch)

        async def scenario(c: httpx.AsyncClient):
            accepted = await c.post(
                "/api/invocations", json=_body("bg", background=True)
            )
            assert accepted.status_code == 202, accepted.text
            status_url = accepted.json()["status_url"]
            state: dict = {}
            for _ in range(200):
                state = (await c.get(status_url)).json()
                if state["status"] in ("completed", "failed"):
                    break
                await asyncio.sleep(0.05)
            replay = await _sse(c, "GET", f"{status_url}/events?after=1")
            return state, replay

        state, replay = _serve(app, scenario)
        assert state["status"] == "completed"
        assert state["output"]["output"][0]["content"][0]["text"] == "echo: bg"
        assert "event: run.started" not in replay  # cursor honored
        assert "response.output_item.done" in replay

    def test_agent_error_marks_invocation_failed_but_keeps_events(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _ = _build(monkeypatch, fail=True)
        body = _body("boom")

        async def scenario(c: httpx.AsyncClient):
            response = await c.post("/api/invocations", json=body)
            state = (await c.get(f"/api/invocations/{body['id']}")).json()
            events = await _sse(c, "GET", f"/api/invocations/{body['id']}/events")
            return response, state, events

        response, state, events = _serve(app, scenario)
        assert response.status_code == 500
        assert state["status"] == "failed"
        assert state["error"]["code"] == "AGENT_ERROR"
        assert "response.output_item.done" in events  # partial output replayable

    def test_unrouted_paths_fall_through_to_agent_server_app(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, _ = _build(monkeypatch)
        response = _serve(app, lambda c: c.get("/health"))
        assert response.json() == {"status": "ok"}

    def test_obo_token_reaches_agent_but_never_the_store(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, agent = _build(monkeypatch, obo=True)
        headers = {
            "x-forwarded-access-token": TOKEN,
            "x-forwarded-user": "123@ws",
            "x-forwarded-email": "user@example.com",
        }
        body = _body("obo")
        body["input"]["custom_inputs"] = {
            "configurable": {"headers": {"x-forwarded-email": "spoofed@example.com"}}
        }

        async def scenario(c: httpx.AsyncClient):
            response = await c.post("/api/invocations", json=body, headers=headers)
            # Replay is owner-scoped: the runtime namespaces ids by forwarded principal.
            events = await _sse(
                c, "GET", f"/api/invocations/{body['id']}/events", headers=headers
            )
            store = app._runtime.runtime_store  # in-memory: inspect persisted state
            persisted = json.dumps([repr(v) for v in vars(store).values()])
            return response, events, persisted

        response, events, persisted = _serve(app, scenario)
        assert response.status_code == 200, response.text
        seen = agent.requests[0].custom_inputs["configurable"]["headers"]
        assert seen["x-forwarded-access-token"] == TOKEN
        assert seen["x-forwarded-email"] == "user@example.com"  # spoof discarded
        for text in (response.text, events, persisted):
            assert TOKEN not in text

    def test_obo_request_without_token_is_rejected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        app, agent = _build(monkeypatch, obo=True)
        response = _serve(
            app,
            lambda c: c.post(
                "/api/invocations", json=_body(), headers={"x-forwarded-user": "1@ws"}
            ),
        )
        assert response.status_code == 401
        assert agent.requests == []


@pytest.mark.unit
def test_recovery_handler_registered_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dao_ai.apps.a2a.agent_card as agent_card

    monkeypatch.setattr(agent_card, "_any_resource_obo", lambda config: False)
    for recovery in (True, False):
        config = types.SimpleNamespace(
            app=types.SimpleNamespace(
                name="durable_test",
                durable_runtime=DurableRuntimeModel(recovery=recovery),
            )
        )
        app = durable.build_durable_app(config, StubAgent(), FastAPI())  # type: ignore[arg-type]
        assert (app._recovery_hook is not None) is recovery


@pytest.mark.integration
def test_streaming_survives_a_real_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSE over a real uvicorn server (as in a Databricks App), not ASGITransport.

    Regression: the identity middleware once answered ``receive()`` with a
    synthetic ``http.disconnect`` after replaying the body, so the streaming
    response believed the client had left and ended the stream early.
    """
    import socket
    import threading

    import uvicorn

    # The agent must outlive the first receive(): a real turn takes seconds.
    app, _ = _build(monkeypatch, delay_s=0.5)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=20) as client:
            with client.stream(
                "POST", "/api/invocations", json=_body("real", stream=True)
            ) as response:
                assert response.status_code == 200
                text = "".join(response.iter_text())
    finally:
        server.should_exit = True
        thread.join(timeout=10)
    assert "event: response.output_item.done" in text
    assert "event: run.completed" in text
