"""Serve a dao-ai agent through the Agent Bricks ``DurableAgentServer``.

Enabled by ``app.durable_runtime``. The returned ASGI app is a
``DurableAgentServer`` that serves the durable invocation API
(``/api/invocations``) and mounts the standard MLflow ``AgentServer`` app at
``/`` so ``/invocations``, the chat UI and dao-ai's auxiliary routes keep working.

Wire contract (``POST /api/invocations``)::

    {"id": "<uuid>", "session_id": "<thread id>",
     "input": {"input": [{"role": "user", "content": "..."}],
               "custom_inputs": {...}},
     "stream": false, "background": false}

``input`` is a ``ResponsesAgentRequest`` body (a bare list of messages is
accepted as shorthand). ``session_id`` becomes the dao-ai ``thread_id``. The
result is ``{"output": [...], "custom_outputs": {...}}``; with ``stream: true``
each ``ResponsesAgentStreamEvent`` is delivered (and persisted) as an event.

Credentials: the runtime persists the request body, events and results, so
nothing token-bearing may reach them. A middleware replaces any client-sent
``custom_inputs.configurable.headers`` with the trusted, token-free identity
headers from the Apps ingress. The caller's OBO token is read at execution time
from the runtime's in-memory request auth and injected only into the in-process
request.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, MutableMapping
from typing import TYPE_CHECKING, Any

import mlflow
from loguru import logger
from mlflow.types.responses import ResponsesAgentRequest

if TYPE_CHECKING:
    from databricks_agentkit import DurableAgentServer, InvocationContext
    from fastapi import FastAPI

    from dao_ai.config import AppConfig, DurableRuntimeModel
    from dao_ai.models import LanggraphResponsesAgent

_INVOCATIONS_PATH = "/api/invocations"

# Identity headers forwarded by the Databricks Apps ingress. Token-free: safe to
# persist in the Runtime Store. ``x-forwarded-access-token`` is deliberately absent.
TRUSTED_IDENTITY_HEADERS: tuple[str, ...] = (
    "x-forwarded-preferred-username",
    "x-forwarded-email",
    "x-forwarded-user",
)

_ACCESS_TOKEN_HEADER = "x-forwarded-access-token"
_REDACTED = "[REDACTED]"

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]


class IdentityHeadersMiddleware:
    """Pin ``custom_inputs.configurable.headers`` to trusted, token-free identity.

    Runs only on ``POST /api/invocations``. Whatever the client put in
    ``configurable.headers`` is discarded (it could spoof another user or smuggle
    a bearer into the persisted body) and replaced with the ingress identity
    headers. Bodies that are not JSON objects are passed through untouched so the
    runtime's own validation reports the error.
    """

    def __init__(self, app: Callable[[Scope, Receive, Send], Awaitable[None]]) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == _INVOCATIONS_PATH
        ):
            await self.app(scope, receive, send)
            return

        chunks: list[bytes] = []
        more = True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                await self.app(scope, _replay([message], receive), send)
                return
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        body = pin_identity_headers(body, headers)
        scope_headers = [
            (k, v)
            for k, v in scope.get("headers", [])
            if k.lower() != b"content-length"
        ]
        scope_headers.append((b"content-length", str(len(body)).encode()))
        scope = {**scope, "headers": scope_headers}
        await self.app(
            scope,
            _replay(
                [{"type": "http.request", "body": body, "more_body": False}], receive
            ),
            send,
        )


def _replay(messages: list[Message], receive: Receive) -> Receive:
    """Serve ``messages`` first, then defer to the real ``receive``.

    Deferring matters: streaming responses wait on ``receive()`` to detect a
    client disconnect, so answering with a synthetic ``http.disconnect`` would
    cancel every SSE stream as soon as it starts.
    """
    queue = list(messages)

    async def replay() -> Message:
        if queue:
            return queue.pop(0)
        return await receive()

    return replay


def pin_identity_headers(body: bytes, request_headers: dict[str, str]) -> bytes:
    """Return ``body`` with ``input.custom_inputs.configurable.headers`` pinned."""
    try:
        payload = json.loads(body or b"{}")
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    value = payload.get("input")
    if isinstance(value, list):
        value = {"input": value}
    if not isinstance(value, dict):
        return body
    custom_inputs = value.get("custom_inputs")
    if not isinstance(custom_inputs, dict):
        custom_inputs = {}
    configurable = custom_inputs.get("configurable")
    if not isinstance(configurable, dict):
        configurable = {}
    configurable["headers"] = {
        name: request_headers[name]
        for name in TRUSTED_IDENTITY_HEADERS
        if request_headers.get(name)
    }
    custom_inputs["configurable"] = configurable
    value["custom_inputs"] = custom_inputs
    payload["input"] = value
    return json.dumps(payload).encode()


def to_responses_request(
    value: Any, invocation_id: str, session_id: str | None
) -> ResponsesAgentRequest:
    """Build the in-process ``ResponsesAgentRequest`` for one invocation attempt."""
    if isinstance(value, list):
        value = {"input": value}
    if not isinstance(value, dict) or not isinstance(value.get("input"), list):
        raise ValueError(
            "input must be a ResponsesAgentRequest object with an 'input' message "
            "list, or a message list"
        )
    payload: dict[str, Any] = json.loads(json.dumps(value))  # private, mutable copy
    if session_id:
        custom_inputs = payload.setdefault("custom_inputs", {})
        configurable = custom_inputs.setdefault("configurable", {})
        supplied = configurable.get("thread_id")
        if supplied and supplied != session_id:
            logger.warning(
                "Durable invocation session_id overrides configurable.thread_id",
                invocation_id=invocation_id,
            )
        configurable["thread_id"] = session_id
    payload.pop("stream", None)
    payload.pop("background", None)
    return ResponsesAgentRequest(**payload)


class AgentTurnError(RuntimeError):
    """The dao-ai agent failed the turn (it streamed an error message instead)."""


def _redact(data: Any, token: str | None) -> Any:
    """Defense in depth: never let the caller's bearer reach the Runtime Store."""
    if not token:
        return data
    text = json.dumps(data)
    if token not in text:
        return data
    logger.warning("Redacted a request-user token from durable runtime output")
    return json.loads(text.replace(token, _REDACTED))


def _make_handler(
    agent: LanggraphResponsesAgent, *, recovering: bool
) -> Callable[[Any, InvocationContext], Awaitable[dict[str, Any]]]:
    async def handle(value: Any, context: InvocationContext) -> dict[str, Any]:
        request = to_responses_request(value, context.invocation_id, context.session_id)
        token: str | None = None
        if context.request_auth is not None:
            # Read the caller's token from the runtime's in-memory auth only now,
            # into the in-process request; it is never part of persisted state.
            # Building the SDK client does blocking I/O, so keep it off the loop.
            user_client = await asyncio.to_thread(
                context.request_auth.client_for, "user"
            )
            token = user_client.config.token
            if token:
                custom_inputs = request.custom_inputs or {}
                configurable = custom_inputs.setdefault("configurable", {})
                configurable.setdefault("headers", {})[_ACCESS_TOKEN_HEADER] = token
                request.custom_inputs = custom_inputs

        output: list[Any] = []
        custom_outputs: dict[str, Any] | None = None
        with mlflow.start_span(name="durable_invocation") as span:
            span.set_attributes(
                {
                    "agentbricks.invocation_id": context.invocation_id,
                    "agentbricks.session_id": context.session_id or "",
                    "agentbricks.attempt": context.attempt,
                    "agentbricks.recovery": recovering,
                }
            )
            mlflow.update_current_trace(
                tags={
                    "agentbricks.invocation_id": context.invocation_id,
                    "agentbricks.attempt": str(context.attempt),
                }
            )
            if recovering:
                # At-least-once: the interrupted attempt may already have run
                # tools or checkpointed the user turn, which a replay repeats.
                logger.warning(
                    "Replaying interrupted durable invocation",
                    invocation_id=context.invocation_id,
                    attempt=context.attempt,
                )
            async for event in agent.apredict_stream(request):
                data: dict[str, Any] = _redact(
                    event.model_dump(exclude_none=True), token
                )
                await context.emit(data)
                if data.get("type") == "response.output_item.done" and "item" in data:
                    output.append(data["item"])
                if data.get("custom_outputs"):
                    custom_outputs = data["custom_outputs"]
            error = (custom_outputs or {}).get("error")
            if isinstance(error, dict):
                # The agent turned an exception into an error message; record the
                # invocation as failed so clients retry with a new id.
                span.set_attributes({"agentbricks.agent_error": str(error.get("type"))})
                raise AgentTurnError(str(error.get("type") or "agent error"))
            result: dict[str, Any] = {"output": output}
            if custom_outputs is not None:
                result["custom_outputs"] = custom_outputs
            span.set_outputs({"output_items": len(output)})
        return result

    return handle


def build_runtime_store(durable: DurableRuntimeModel, app_name: str) -> Any:
    """The Runtime Store for ``durable``: Lakebase when configured, else in-memory."""
    from databricks_agentkit.runtime.store import InMemoryRuntimeStore

    database = durable.runtime_store
    if database is None:
        logger.warning(
            "app.durable_runtime has no runtime_store: invocation state is kept in "
            "process memory and lost on restart (development only)"
        )
        return InMemoryRuntimeStore()

    from databricks.sdk.service.postgres import EndpointType
    from databricks_agentkit.runtime.durability.lakebase_runtime_store import (
        LakebaseDurableRuntimeStore,
    )

    from dao_ai.config import value_of

    w = database.workspace_client
    branch_path = (
        f"projects/{database.project}/branches/{database.resolve_default_branch()}"
    )
    endpoint = next(
        (
            e
            for e in w.postgres.list_endpoints(branch_path)
            if e.status is not None
            and e.status.endpoint_type == EndpointType.ENDPOINT_TYPE_READ_WRITE
        ),
        None,
    )
    if endpoint is None or endpoint.status is None or endpoint.status.hosts is None:
        raise RuntimeError(f"No read-write Lakebase endpoint found on {branch_path}")
    host = endpoint.status.hosts.host
    schema = durable.resolved_schema_name(app_name)
    # Lakebase credentials are minted by ``w``, so connect as that same identity
    # (a service principal's SCIM user_name is its application id).
    username = w.current_user.me().user_name
    logger.info(
        "Durable runtime store: Lakebase",
        endpoint=endpoint.name,
        schema=schema,
    )
    return LakebaseDurableRuntimeStore.from_app_resource(
        endpoint=str(endpoint.name),
        host=host,
        port=5432,
        database=str(value_of(database.database)),
        username=username,
        workspace_client=w,
        schema=schema,
    )


def build_durable_app(
    config: AppConfig, agent: LanggraphResponsesAgent, agent_server_app: FastAPI
) -> DurableAgentServer:
    """Build the ``DurableAgentServer`` fronting ``agent_server_app``."""
    from databricks_agentkit import DurableAgentServer
    from databricks_agentkit.runtime.auth import InvocationAuthPolicy

    from dao_ai.apps.a2a.agent_card import _any_resource_obo

    durable = config.app.durable_runtime
    assert durable is not None
    requires_user: bool = _any_resource_obo(config)
    server = DurableAgentServer(
        runtime_store=build_runtime_store(durable, config.app.name),
        auth_policy=InvocationAuthPolicy(user_required=requires_user),
        allowed_origins=list(durable.allowed_origins),
    )
    server.invoke(_make_handler(agent, recovering=False))
    if durable.recovery:
        server.recover(_make_handler(agent, recovering=True))
    server.add_middleware(IdentityHeadersMiddleware)
    # Everything the durable API does not route falls through to the standard
    # MLflow AgentServer app: /invocations, /health, the chat UI, dao-ai routes.
    server.mount("/", agent_server_app)
    logger.info(
        "Serving through the Agent Bricks DurableAgentServer",
        persistent=durable.runtime_store is not None,
        recovery=durable.recovery,
        request_user_auth=requires_user,
        cors_origins=len(durable.allowed_origins),
    )
    return server
