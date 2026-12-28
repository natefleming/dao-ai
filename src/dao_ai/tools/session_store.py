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

import threading
from collections.abc import Callable, Sequence
from typing import Any, Optional

from langchain.tools import ToolRuntime, tool
from langchain_core.tools import BaseTool, BaseToolkit
from loguru import logger
from pydantic import ConfigDict, Field

from dao_ai.config import AnyVariable, value_of
from dao_ai.state import Context


class AgentbricksMemoryToolkit(BaseToolkit):
    """Toolkit bundling the agentbricks long-term memory tools."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    tools: list[BaseTool] = Field(default_factory=list)

    def get_tools(self) -> list[BaseTool]:
        return self.tools


def _resolve_actor(actor: AnyVariable | None) -> str:
    """Resolve the memory ``actor`` — the partition these tools read and write.

    When ``actor`` is configured it is used verbatim. Otherwise the ambient
    identity (deploy service principal / OBO user) is resolved. This is a single
    partition captured for the life of the built tools — it is NOT per request, so
    in a multi-user deployment configure a per-deployment ``actor`` to avoid
    co-mingling different callers' memories.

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


class _PerRequestMemory:
    """Library memory tools, built lazily per actor and shared across requests.

    Building tools for an actor performs no network call; each actor's tools are
    cached so repeated turns reuse them.
    """

    def __init__(self, store: str | None, fallback_actor: Callable[[], str]) -> None:
        self._store = store
        self._fallback_actor = fallback_actor
        self._fallback: str | None = None
        self._by_actor: dict[str, dict[str, BaseTool]] = {}
        self._lock = threading.Lock()

    def _actor(self, runtime: Optional[ToolRuntime[Context]]) -> str:
        context = runtime.context if runtime is not None else None
        user_id = context.user_id if isinstance(context, Context) else None
        if user_id:
            return user_id
        # No caller identity on this request: use the deployment's own identity.
        with self._lock:
            if self._fallback is None:
                self._fallback = self._fallback_actor()
            return self._fallback

    def call(
        self, name: str, runtime: Optional[ToolRuntime[Context]], **kwargs: Any
    ) -> str:
        from databricks_agentkit.langgraph import memory_tools

        actor = self._actor(runtime)
        with self._lock:
            tools = self._by_actor.get(actor)
            if tools is None:
                tools = {
                    t.name: t for t in memory_tools(actor=actor, store=self._store)
                }
                self._by_actor[actor] = tools
        logger.trace("Agentbricks memory tool call", tool=name, per_request=True)
        args = {k: v for k, v in kwargs.items() if v is not None}
        target = tools[name]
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
    tools: Sequence[str] | None = None,
) -> AgentbricksMemoryToolkit:
    """Create the agentbricks long-term memory toolkit.

    Args:
        store: Databricks Agents memory-store name. When ``None``, the library
            resolves it from the ``AGENT_MEMORY_STORE`` environment variable.
        actor: Identity owning the memories. When set, every caller shares this
            one partition. When ``None``, each request uses the caller's identity
            (``user_id`` / ``actor_id``, or the OBO user), falling back to the
            deployment's ambient identity for requests that carry none.
        tools: Names of the memory tools to bind (``remember``, ``recall``,
            ``forget``, ``list_memories``). When ``None``, every tool the library
            provides is bound.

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
        memory = _PerRequestMemory(store_value, lambda: _resolve_actor(None))
        provided = []
        for wrapper in _per_request_tools(memory):
            template = library.get(wrapper.name)
            if template is None:
                continue
            wrapper.description = template.description
            provided.append(wrapper)
    selected: list[BaseTool] = provided
    # An unbound store yields no tools; there is nothing to select from then.
    if tools is not None and provided:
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
