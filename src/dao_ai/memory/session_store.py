"""Databricks Session Store checkpointer backend for dao-ai thread state.

Implements LangGraph's :class:`~langgraph.checkpoint.base.BaseCheckpointSaver`
by delegating to ``DatabricksSessionStoreSaver`` (from the
``databricks-agentbricks`` package), which persists conversation thread state —
channel blobs, versions, pending writes, parent chains — via the Databricks
**Session Store** REST API.

The saver resolves its workspace client from the ambient Databricks runtime, so
all four dao-ai auth modes work unchanged; only the configured store name is
required. Unlike the Lakebase/Postgres backends there is no connection pool to
open, so the saver is constructed eagerly and cached per manager instance.

Session scoping — the saver resolves a session by ``session_id`` (derived from
``thread_id`` + ``checkpoint_ns``) and uses ``actor_id`` only to label the actor
that *owns* a session at creation; it still **requires** a non-empty
``configurable.actor_id`` on every call. dao-ai reaches the checkpointer from
several places that only carry a ``thread_id`` (``get_state_snapshot_async``, the
Apps session helpers, LangGraph internals), so :class:`_SessionScopedSaver`
**defaults** ``actor_id`` to the ``thread_id`` when the caller didn't supply one —
mirroring the library's own ``thread_config`` (``actor or session_id``). A
supplied ``actor_id`` (the session owner set in ``models.py`` by
:func:`dao_ai.models.resolve_session_owner`: the verified caller on Apps, none on
Model Serving, the request's user locally) is respected; because lookup is by
``session_id``, the ``thread_id``-only read paths still resolve the same session
regardless.
"""

from __future__ import annotations

import asyncio
import threading
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any, Optional

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from loguru import logger

from dao_ai.config import CheckpointerModel, value_of
from dao_ai.memory.base import CheckpointManagerBase

TRANSCRIPT_ITEM_TYPE = "message"


def _message_text(message: BaseMessage) -> str:
    """Plain text of a message, ignoring non-text content blocks."""
    content: Any = message.content
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content or []:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
    return "".join(parts)


_MAX_MIRRORED_SESSIONS = 1024


class _MirroredSession:
    """A cached Session Store session plus the message ids already mirrored."""

    __slots__ = ("lock", "seen", "session")

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.session: Any = None
        self.seen: set[str] = set()


class TranscriptMirror:
    """Append a readable transcript to each Session Store session.

    The LangGraph saver stores opaque, msgpack-encoded checkpoint items, which
    Agent Bricks memory pipelines cannot read. When a pipeline distills a store,
    the mirror also writes each conversation turn as plain ``{"type": "message",
    "role", "content"}`` items into the same session. The saver ignores items it
    did not write, so checkpointing is unaffected.

    Only human and assistant text is mirrored (no tool calls or results), once
    per message id. Failures are logged and never interrupt checkpointing.
    """

    def __init__(
        self, store_name: str, max_sessions: int = _MAX_MIRRORED_SESSIONS
    ) -> None:
        self._store_name = store_name
        self._store: Any = None
        self._store_lock = threading.Lock()
        self._max_sessions = max_sessions
        # session_id -> _MirroredSession, least recently used first. ``_lock``
        # only guards this map; network I/O runs under the per-session lock.
        self._sessions: OrderedDict[str, _MirroredSession] = OrderedDict()
        self._lock = threading.Lock()

    def _session_store(self) -> Any:
        with self._store_lock:
            if self._store is None:
                from databricks_agentkit import AgentKitClient

                self._store = AgentKitClient().session_stores.get(self._store_name)
            return self._store

    def _entry(self, session_id: str) -> "_MirroredSession":
        with self._lock:
            entry = self._sessions.get(session_id)
            if entry is None:
                entry = _MirroredSession()
                self._sessions[session_id] = entry
                while len(self._sessions) > self._max_sessions:
                    self._sessions.popitem(last=False)
            else:
                self._sessions.move_to_end(session_id)
            return entry

    def _load(self, session_id: str, entry: "_MirroredSession") -> None:
        """Fetch the session and seed the ids already mirrored to it.

        Seeding from the stored items keeps dedup correct across processes and
        after this entry was evicted from the cache.
        """
        session = self._session_store().get(session_id)
        entry.seen = {
            str(item.data.get("message_id"))
            for item in session.list_items()
            if isinstance(item.data, dict)
            and item.data.get("type") == TRANSCRIPT_ITEM_TYPE
            and item.data.get("message_id")
        }
        entry.session = session

    def mirror(self, config: RunnableConfig, checkpoint: Checkpoint) -> None:
        configurable: dict[str, Any] = config.get("configurable") or {}
        # Subgraph checkpoints live in their own (namespaced) sessions; the
        # root namespace carries the whole conversation.
        if configurable.get("checkpoint_ns"):
            return
        thread_id: Any = configurable.get("thread_id")
        if not thread_id:
            return
        messages: Any = (checkpoint.get("channel_values") or {}).get("messages") or []
        try:
            entry = self._entry(str(thread_id))
            with entry.lock:
                if entry.session is None:
                    self._load(str(thread_id), entry)
                session = entry.session
                seen: set[str] = entry.seen
                items: list[dict[str, str]] = []
                for message in messages:
                    if not isinstance(message, (HumanMessage, AIMessage)):
                        continue
                    if not message.id or message.id in seen:
                        continue
                    text: str = _message_text(message).strip()
                    if not text:
                        continue  # tool-call-only assistant steps
                    role: str = (
                        "user" if isinstance(message, HumanMessage) else "assistant"
                    )
                    items.append(
                        {
                            "type": TRANSCRIPT_ITEM_TYPE,
                            "role": role,
                            "content": text,
                            "message_id": message.id,
                        }
                    )
                if not items:
                    return
                session.append_items(items=items)
                seen.update(item["message_id"] for item in items)
            logger.debug(
                "Mirrored transcript to Session Store",
                session_id=thread_id,
                items=len(items),
            )
        except Exception as exc:  # noqa: BLE001 - never break checkpointing
            logger.warning(
                "Could not mirror transcript to Session Store; memory pipelines "
                "will not see this turn",
                session_id=thread_id,
                error=f"{type(exc).__name__}: {exc}",
            )


def _scope_config(config: Optional[RunnableConfig]) -> Optional[RunnableConfig]:
    """Default ``configurable.actor_id`` to the ``thread_id`` when none was supplied.

    Mirrors the library's ``thread_config`` (``actor_id = actor or session_id``):
    a caller-supplied ``actor_id`` is respected (per-user session ownership), and
    the ``thread_id``-only paths get ``actor_id = thread_id`` so the saver's
    non-empty-``actor_id`` requirement is met. Left untouched when an ``actor_id``
    is already present or there is no ``thread_id`` to derive from (the saver
    raises its own clear error for the latter).
    """
    if not config:
        return config
    configurable: dict[str, Any] = config.get("configurable") or {}
    if configurable.get("actor_id"):
        return config
    thread_id: Any = configurable.get("thread_id")
    if thread_id is None:
        return config
    return {
        **config,
        "configurable": {**configurable, "actor_id": thread_id},
    }


class _SessionScopedSaver(BaseCheckpointSaver):
    """Wraps ``DatabricksSessionStoreSaver`` to default ``actor_id`` to ``thread_id``.

    Every config-bearing method normalizes the config (via :func:`_scope_config`)
    before delegating: a supplied ``actor_id`` is respected; otherwise it defaults
    to the ``thread_id`` so the saver's non-empty-``actor_id`` requirement is met on
    dao-ai's ``thread_id``-only paths. Any attribute not overridden here forwards to
    the wrapped saver.
    """

    def __init__(
        self, inner: BaseCheckpointSaver, mirror: TranscriptMirror | None = None
    ) -> None:
        super().__init__(serde=inner.serde)
        self._inner = inner
        self._mirror = mirror

    def __getattr__(self, name: str) -> Any:
        # Only reached for attributes not found on the wrapper itself. Guard the
        # pre-``_inner`` window (e.g. copy/pickle attribute probes) so a miss
        # raises AttributeError, not KeyError — preserving getattr()/hasattr().
        try:
            inner = self.__dict__["_inner"]
        except KeyError:
            raise AttributeError(name) from None
        return getattr(inner, name)

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        return self._inner.get_tuple(_scope_config(config))

    async def aget_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        return await self._inner.aget_tuple(_scope_config(config))

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        return self._inner.list(
            _scope_config(config),
            filter=filter,
            before=_scope_config(before),
            limit=limit,
        )

    async def alist(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[CheckpointTuple]:
        async for item in self._inner.alist(
            _scope_config(config),
            filter=filter,
            before=_scope_config(before),
            limit=limit,
        ):
            yield item

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        result = self._inner.put(
            _scope_config(config), checkpoint, metadata, new_versions
        )
        if self._mirror is not None:
            self._mirror.mirror(config, checkpoint)
        return result

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        result = await self._inner.aput(
            _scope_config(config), checkpoint, metadata, new_versions
        )
        if self._mirror is not None:
            # The Session Store client is synchronous; keep it off the loop.
            await asyncio.to_thread(self._mirror.mirror, config, checkpoint)
        return result

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        return self._inner.put_writes(_scope_config(config), writes, task_id, task_path)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        return await self._inner.aput_writes(
            _scope_config(config), writes, task_id, task_path
        )

    def delete_thread(self, thread_id: str, actor_id: str = "") -> None:
        return self._inner.delete_thread(thread_id, actor_id or thread_id)

    async def adelete_thread(self, thread_id: str, actor_id: str = "") -> None:
        return await self._inner.adelete_thread(thread_id, actor_id or thread_id)

    def get_next_version(
        self, current: Optional[Any], channel: Optional[str] = None
    ) -> str:
        return self._inner.get_next_version(current, channel)


class SessionStoreCheckpointerManager(CheckpointManagerBase):
    """Checkpointer backed by ``DatabricksSessionStoreSaver``.

    Resolves the configured session-store name and constructs the saver (wrapped
    by :class:`_SessionScopedSaver`) on first :meth:`checkpointer` call, caching
    the instance for subsequent calls.
    """

    def __init__(self, checkpointer_model: CheckpointerModel) -> None:
        self.checkpointer_model = checkpointer_model
        self._checkpointer: BaseCheckpointSaver | None = None

    def checkpointer(self) -> BaseCheckpointSaver:
        if self._checkpointer is not None:
            return self._checkpointer

        session_store = self.checkpointer_model.session_store
        if session_store is None:
            raise ValueError(
                "Session store configuration is required for the Session Store "
                "checkpointer"
            )

        session_store_name: str = value_of(session_store.name)

        # Imported lazily: databricks_agentkit does not re-export the saver from
        # its ``langgraph`` package, so reach it by submodule path.
        from databricks_agentkit.langgraph.session_store import (
            DatabricksSessionStoreSaver,
        )

        # Memory pipelines can only distill readable transcripts, so mirror one
        # when this store feeds a pipeline.
        mirror: TranscriptMirror | None = (
            TranscriptMirror(session_store_name)
            if session_store.memory_pipeline is not None
            else None
        )
        self._checkpointer = _SessionScopedSaver(
            DatabricksSessionStoreSaver(session_store_name=session_store_name),
            mirror=mirror,
        )
        logger.debug(
            "Session Store checkpointer created",
            checkpointer=self.checkpointer_model.name,
            session_store=session_store_name,
        )
        return self._checkpointer
