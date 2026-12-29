"""Agentbricks long-term memory tools for DAO AI agents.

Wraps ``databricks_agentkit.langgraph.memory_tools`` (from the
``databricks-agentbricks`` package), which returns ``remember``, ``recall``,
``forget`` and ``list_memories`` — backed by the Databricks Agents Managed Memory
API. A config may narrow that set via ``tools``. The ``actor`` owning the
memories is never exposed to the model: a configured ``actor`` is one fixed
partition for the deployment, and an omitted one is resolved per request from
the caller's identity, so each user of a multi-user app gets their own memories.

This is distinct from the agent's auto-attached ``store`` tools: it is an
explicit, config-selected toolkit a given agent can call to persist and recall
facts.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any, Optional

from langchain.tools import ToolRuntime, tool
from langchain_core.tools import BaseTool, BaseToolkit
from loguru import logger
from pydantic import ConfigDict, Field

from dao_ai.config import DEFAULT_MEMORY_TOOLS, AnyVariable, value_of
from dao_ai.models import resolve_caller_identity_from_headers
from dao_ai.state import Context
from dao_ai.utils import is_in_model_serving


class AgentbricksMemoryToolkit(BaseToolkit):
    """Toolkit bundling the agentbricks long-term memory tools."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    tools: list[BaseTool] = Field(default_factory=list)

    def get_tools(self) -> list[BaseTool]:
        return self.tools


def _resolve_actor(actor: AnyVariable | None) -> str:
    """Resolve the memory ``actor`` — the partition these tools read and write.

    When ``actor`` is configured it is used verbatim. Otherwise the ambient
    identity of the current process (``current_user.me()``) is resolved.

    With ``actor`` omitted this is only the local / notebook fallback, used when
    a request carries no ``user_id``. On Databricks Apps and Model Serving the
    per-request tools use the verified caller instead and never fall back to the
    deployment's identity (see :class:`_PerRequestMemory`).

    Fails closed: if no ``actor`` is configured and the ambient identity cannot be
    resolved to a non-empty value, raise rather than silently reading/writing an
    unpartitioned (empty-actor) bucket — the Managed Memory API rejects an empty
    ``actor_id`` anyway.
    """
    actor_value: str | None = value_of(actor) if actor is not None else None
    if actor_value:
        return str(actor_value)

    from databricks.sdk import WorkspaceClient

    try:
        resolved: str = WorkspaceClient().current_user.me().user_name
    except Exception as exc:  # noqa: BLE001 - surfaced as a clear ValueError below
        raise ValueError(
            "Could not resolve an identity for the agentbricks memory 'actor'; "
            "set 'actor' explicitly on the agentbricks_memory tool."
        ) from exc
    if not resolved:
        raise ValueError(
            "Resolved an empty agentbricks memory 'actor'; set 'actor' explicitly "
            "on the agentbricks_memory tool."
        )
    logger.debug("Resolved agentbricks memory actor from runtime", actor=resolved)
    return resolved


_MAX_CACHED_ACTORS = 1024
NO_TRUSTED_IDENTITY_MESSAGE = (
    "Long-term memory is unavailable for this request: the caller's identity "
    "could not be verified."
)


def _model_serving_caller() -> str | None:
    """The calling user on Model Serving, from the OBO user credentials.

    Returns ``None`` when the endpoint has no user credentials for this request
    (the model was not logged with user auth), so the caller is unknown.
    """
    try:
        from databricks.sdk import WorkspaceClient
        from databricks_ai_bridge import ModelServingUserCredentials

        client = WorkspaceClient(credentials_strategy=ModelServingUserCredentials())
        return client.current_user.me().user_name or None
    except Exception as exc:  # noqa: BLE001 - absence of OBO is an expected state
        logger.debug("No Model Serving caller identity", error=type(exc).__name__)
        return None


class _PerRequestMemory:
    """Library memory tools for the verified caller of each request.

    The memory actor comes only from identity the client cannot set: the
    identity headers dao-ai injects from the Databricks Apps ingress, or the
    Model Serving OBO user. A ``user_id`` / ``actor_id`` in the request body is
    trusted only with ``allow_client_identity`` (for endpoints whose callers are
    trusted backends). Outside Apps and Model Serving (local runs, notebooks) the
    process has a single user, so the request's user or the ambient identity is
    used. Tools are built lazily per actor (no network call) and kept in a bounded
    LRU cache.
    """

    def __init__(
        self,
        store: str | None,
        fallback_actor: Callable[[], str],
        allow_client_identity: bool = False,
    ) -> None:
        self._store = store
        self._fallback_actor = fallback_actor
        self._allow_client_identity = allow_client_identity
        self._fallback: str | None = None
        self._by_actor: OrderedDict[str, dict[str, BaseTool]] = OrderedDict()
        self._lock = threading.Lock()

    def _actor(self, runtime: Optional[ToolRuntime[Context]]) -> str | None:
        context = runtime.context if runtime is not None else None
        context = context if isinstance(context, Context) else None
        client_user: str | None = context.user_id if context else None

        trusted: str | None
        if os.getenv("DATABRICKS_APP_NAME"):
            # Headers are overwritten from the Apps ingress on every request.
            trusted = resolve_caller_identity_from_headers(
                context.headers if context else None
            )
        elif is_in_model_serving():
            trusted = _model_serving_caller()
        else:
            # Local / notebook: a single-user process.
            if client_user:
                return client_user
            with self._lock:
                if self._fallback is None:
                    self._fallback = self._fallback_actor()
                return self._fallback

        if trusted:
            # Same normalization as dao-ai's memory namespaces.
            return trusted.replace(".", "_")
        if self._allow_client_identity and client_user:
            return client_user
        return None

    def _tools_for(self, actor: str) -> dict[str, BaseTool]:
        from databricks_agentkit.langgraph import memory_tools

        with self._lock:
            tools = self._by_actor.get(actor)
            if tools is None:
                tools = {
                    t.name: t for t in memory_tools(actor=actor, store=self._store)
                }
                self._by_actor[actor] = tools
                if len(self._by_actor) > _MAX_CACHED_ACTORS:
                    self._by_actor.popitem(last=False)
            else:
                self._by_actor.move_to_end(actor)
            return tools

    def call(
        self, name: str, runtime: Optional[ToolRuntime[Context]], **kwargs: Any
    ) -> str:
        actor = self._actor(runtime)
        if actor is None:
            logger.warning(
                "Refusing agentbricks memory call without a verified caller identity",
                tool=name,
            )
            return NO_TRUSTED_IDENTITY_MESSAGE
        target = self._tools_for(actor)[name]
        logger.trace("Agentbricks memory tool call", tool=name, per_request=True)
        args = {k: v for k, v in kwargs.items() if v is not None}
        # Call the library function directly: invoking the tool would record a
        # second, nested tool span with the same name and arguments as this one.
        func = getattr(target, "func", None)
        return func(**args) if callable(func) else target.invoke(args)


def _per_request_tools(memory: _PerRequestMemory) -> list[BaseTool]:
    """The memory tools, resolving the actor from each request's identity."""

    @tool
    def remember(fact: str, topic: str, runtime: ToolRuntime[Context] = None) -> str:
        """Persist a durable fact about the user in long-term memory."""
        return memory.call("remember", runtime, fact=fact, topic=topic)

    @tool
    def recall(
        query: str,
        session_id: Optional[str] = None,
        runtime: ToolRuntime[Context] = None,
    ) -> str:
        """Search the user's long-term memory for facts relevant to the query."""
        return memory.call("recall", runtime, query=query, session_id=session_id)

    @tool
    def forget(
        fact: str,
        topic: str,
        session_id: Optional[str] = None,
        runtime: ToolRuntime[Context] = None,
    ) -> str:
        """Remove a fact from long-term memory."""
        return memory.call(
            "forget", runtime, fact=fact, topic=topic, session_id=session_id
        )

    @tool
    def list_memories(
        session_id: Optional[str] = None, runtime: ToolRuntime[Context] = None
    ) -> str:
        """List what is stored in long-term memory."""
        return memory.call("list_memories", runtime, session_id=session_id)

    return [remember, recall, forget, list_memories]


def create_agentbricks_memory_tools(
    store: AnyVariable | None = None,
    actor: AnyVariable | None = None,
    tools: Sequence[str] = DEFAULT_MEMORY_TOOLS,
    allow_client_identity: bool = False,
) -> AgentbricksMemoryToolkit:
    """Create the agentbricks long-term memory toolkit.

    Args:
        store: Databricks Agents memory-store name. When ``None``, the library
            resolves it from the ``AGENT_MEMORY_STORE`` environment variable.
        actor: Identity owning the memories. When set, every caller shares this
            one partition. When ``None``, each request uses the verified caller
            (Databricks Apps ingress identity, or the Model Serving OBO user);
            requests without one are refused. Local runs use the request's user
            or the ambient identity.
        allow_client_identity: Also accept the request's ``user_id`` /
            ``actor_id`` when no verified identity exists. Only for deployments
            whose callers are trusted backends.
        tools: Names of the memory tools to bind. Defaults to
            :data:`DEFAULT_MEMORY_TOOLS` (all four: ``remember``, ``recall``,
            ``forget``, ``list_memories``); pass a subset to narrow it.

    Returns:
        An :class:`AgentbricksMemoryToolkit` exposing the selected tools (empty
        when no store is configured).

    Raises:
        ValueError: If ``tools`` names a tool the installed library does not provide.
    """
    store_value: str | None = value_of(store) if store is not None else None
    actor_value: str | None = value_of(actor) if actor is not None else None

    # Imported lazily so the base install need not eagerly load the agentbricks
    # runtime; ``memory_tools`` is re-exported from the ``langgraph`` package.
    from databricks_agentkit.langgraph import memory_tools

    provided: list[BaseTool]
    if actor_value:
        provided = list(memory_tools(actor=str(actor_value), store=store_value))
    else:
        # The library builds tools without network access, so a placeholder
        # actor tells us which tools the store supports and their descriptions.
        library = {t.name: t for t in memory_tools(actor="dao-ai", store=store_value)}
        memory = _PerRequestMemory(
            store_value, lambda: _resolve_actor(None), allow_client_identity
        )
        provided = []
        for wrapper in _per_request_tools(memory):
            template = library.get(wrapper.name)
            if template is None:
                continue
            wrapper.description = template.description
            provided.append(wrapper)
    selected: list[BaseTool] = provided
    # An unbound store yields no tools; there is nothing to select from then.
    if provided:
        available: set[str] = {tool.name for tool in provided}
        missing: list[str] = [name for name in tools if name not in available]
        if missing:
            raise ValueError(
                f"agentbricks memory tools {missing} are not provided by the "
                f"installed databricks-agentbricks (available: {sorted(available)})."
            )
        wanted: set[str] = set(tools)
        selected = [tool for tool in provided if tool.name in wanted]
    logger.debug(
        "Created agentbricks memory toolkit",
        store=store_value,
        actor="per-request" if not actor_value else "configured",
        tool_count=len(selected),
        tools=[tool.name for tool in selected],
    )
    return AgentbricksMemoryToolkit(tools=selected)
