"""A2A :class:`TaskStore` implementations for dao-ai.

Two stores:

* :class:`a2a.server.tasks.InMemoryTaskStore` (from a2a-sdk) — process-local,
  tasks lost on restart.
* :class:`LakebaseTaskStore` — persists tasks in Lakebase (or any Postgres),
  reusing the same :class:`AsyncPostgresPoolManager` pool the LangGraph
  checkpointer and :class:`dao_ai.background.BackgroundStore` use whenever
  those point at the same :class:`dao_ai.config.DatabaseModel`. This lets A2A
  tasks survive worker restarts and stay consistent across replicas.

Selection is driven by :func:`build_task_store`, which reads
``config.app.a2a.task_store`` (an :class:`A2ATaskStoreModel`): absent
``database`` → in-memory, present → Lakebase. The A2A task store is
configured independently of :class:`dao_ai.config.BackgroundModel`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional

import mlflow
from a2a.compat.v0_3 import conversions as conversions_v03
from a2a.compat.v0_3 import types as types_v03
from a2a.server.tasks import InMemoryTaskStore, TaskStore
from a2a.types import ListTasksRequest, ListTasksResponse, Task, TaskState
from a2a.utils.constants import DEFAULT_LIST_TASKS_PAGE_SIZE
from a2a.utils.errors import InvalidParamsError
from a2a.utils.task import (
    ListTasksCursor,
    decode_list_tasks_cursor,
    encode_list_tasks_cursor,
    validate_page_size,
)
from google.protobuf.json_format import MessageToDict, ParseDict
from loguru import logger
from psycopg.types.json import Json

from dao_ai.background.store import _valid_identifier  # reuse the validator

if TYPE_CHECKING:
    from a2a.server.context import ServerCallContext

    from dao_ai.config import AppConfig, DatabaseModel


def _list_sort_key(task: Task) -> tuple[bool, int, str]:
    """``ListTasks`` sort key: ``(has timestamp, timestamp, id)``, sorted descending.

    Mirrors the ordering of :class:`a2a.server.tasks.InMemoryTaskStore`.
    """
    has_timestamp = task.HasField("status") and task.status.HasField("timestamp")
    return (
        has_timestamp,
        task.status.timestamp.ToNanoseconds() if has_timestamp else 0,
        task.id,
    )


def _cursor_for(task: Task) -> ListTasksCursor:
    has_timestamp, timestamp_ns, task_id = _list_sort_key(task)
    return ListTasksCursor(
        timestamp_ns=timestamp_ns if has_timestamp else None, task_id=task_id
    )


def _task_from_json(payload: Any) -> Task:
    """Decode a stored ``task_json`` document into a protocol-1.0 :class:`Task`.

    Rows written before the a2a-sdk 1.x upgrade hold protocol-0.3 JSON
    (``kind: "task"``, lowercase state names). Those are converted through the
    SDK's v0.3 compatibility types so existing tasks stay readable.
    """
    if not isinstance(payload, dict):
        raise ValueError("A2A task row is not a JSON object")
    if payload.get("kind") == "task":
        return conversions_v03.to_core_task(types_v03.Task.model_validate(payload))
    return ParseDict(payload, Task(), ignore_unknown_fields=True)


class LakebaseTaskStore(TaskStore):
    """Persist A2A :class:`Task` objects in a Lakebase (Postgres) table.

    Shares the connection pool with :class:`dao_ai.background.BackgroundStore`
    and the LangGraph Postgres checkpointer via
    :class:`dao_ai.memory.postgres.AsyncPostgresPoolManager`, so there is no
    additional connection footprint when ``app.background`` is also
    configured.

    The table is created idempotently on first use via :meth:`ensure_schema`.
    """

    def __init__(
        self,
        database: "DatabaseModel",
        *,
        table_name: str = "dao_ai_a2a_tasks",
    ) -> None:
        self.database = database
        self.table_name = _valid_identifier(table_name)
        self._schema_ready = False

    @mlflow.trace(name="a2a.task_store.ensure_schema", span_type="INTERNAL")
    async def ensure_schema(self) -> None:
        """Create the tasks table + indexes if they don't exist.

        Skips DDL entirely when the table is already present so the
        connecting role only needs ``CREATE`` on schema public for the
        first-ever boot. In deployments where the platform or a
        provisioning notebook pre-creates the table (as
        ``03_provision_lakebase.py`` should for any persisted store),
        the agent SP can run with read/write-only privileges.
        """
        if self._schema_ready:
            logger.trace(
                "A2A task store schema cache hit; skipping probe",
                table=self.table_name,
                database=self.database.name,
            )
            return

        probe_rows = await self.database.aexecute_query(
            "SELECT to_regclass(%s) AS reg",
            (f"public.{self.table_name}",),
        )
        table_present = bool(probe_rows) and probe_rows[0].get("reg") is not None

        if not table_present:
            ddl_tasks = f"""
            CREATE TABLE IF NOT EXISTS {self.table_name} (
                task_id    TEXT PRIMARY KEY,
                context_id TEXT NOT NULL,
                state      TEXT NOT NULL,
                task_json  JSONB NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
            ddl_idx_ctx = (
                f"CREATE INDEX IF NOT EXISTS "
                f"idx_{self.table_name}_context_id "
                f"ON {self.table_name} (context_id)"
            )
            ddl_idx_upd = (
                f"CREATE INDEX IF NOT EXISTS "
                f"idx_{self.table_name}_updated_at "
                f"ON {self.table_name} (updated_at)"
            )
            await self.database.aexecute_update([ddl_tasks, ddl_idx_ctx, ddl_idx_upd])
            logger.info(
                "A2A task store DDL applied",
                table=self.table_name,
                database=self.database.name,
            )

        self._schema_ready = True
        logger.success(
            "A2A task store schema ready",
            table=self.table_name,
            database=self.database.name,
            pre_existing=table_present,
        )

    @mlflow.trace(name="a2a.task_store.save", span_type="INTERNAL")
    async def save(
        self,
        task: Task,
        context: "Optional[ServerCallContext]" = None,
    ) -> None:
        """Upsert a task by ``task_id``."""
        await self.ensure_schema()
        state = TaskState.Name(task.status.state)
        sql = f"""
        INSERT INTO {self.table_name} (task_id, context_id, state, task_json)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (task_id) DO UPDATE
            SET context_id = EXCLUDED.context_id,
                state      = EXCLUDED.state,
                task_json  = EXCLUDED.task_json,
                updated_at = NOW()
        """
        await self.database.aexecute_update(
            sql,
            (
                task.id,
                task.context_id,
                state,
                Json(MessageToDict(task)),
            ),
        )
        logger.debug(
            "A2A task persisted",
            table=self.table_name,
            task_id=task.id,
            context_id=task.context_id,
            state=state,
        )

    @mlflow.trace(name="a2a.task_store.get", span_type="INTERNAL")
    async def get(
        self,
        task_id: str,
        context: "Optional[ServerCallContext]" = None,
    ) -> Task | None:
        await self.ensure_schema()
        sql = f"SELECT task_json FROM {self.table_name} WHERE task_id = %s"
        rows = await self.database.aexecute_query(sql, (task_id,))
        if not rows:
            logger.trace(
                "A2A task store miss",
                table=self.table_name,
                task_id=task_id,
            )
            return None
        task = _task_from_json(rows[0]["task_json"])
        logger.trace(
            "A2A task store hit",
            table=self.table_name,
            task_id=task_id,
            state=TaskState.Name(task.status.state),
        )
        return task

    @mlflow.trace(name="a2a.task_store.list", span_type="INTERNAL")
    async def list(
        self,
        params: ListTasksRequest,
        context: "Optional[ServerCallContext]" = None,
    ) -> ListTasksResponse:
        """Page through stored tasks with the same semantics as the in-memory store.

        ``context_id`` is applied in SQL. ``status`` and
        ``status_timestamp_after`` are applied in Python because the stored
        state column can hold legacy values, and the timestamp lives inside
        the task JSON. Each call therefore reads every task for the context.
        """
        await self.ensure_schema()
        if params.context_id:
            rows = await self.database.aexecute_query(
                f"SELECT task_json FROM {self.table_name} WHERE context_id = %s",
                (params.context_id,),
            )
        else:
            rows = await self.database.aexecute_query(
                f"SELECT task_json FROM {self.table_name}"
            )
        tasks = [_task_from_json(row["task_json"]) for row in rows]

        if params.status != TaskState.TASK_STATE_UNSPECIFIED:
            tasks = [task for task in tasks if task.status.state == params.status]
        if params.HasField("status_timestamp_after"):
            cutoff_ns = params.status_timestamp_after.ToNanoseconds()
            tasks = [
                task
                for task in tasks
                if task.status.HasField("timestamp")
                and task.status.timestamp.ToNanoseconds() >= cutoff_ns
            ]
        tasks.sort(key=_list_sort_key, reverse=True)

        total_size = len(tasks)
        start_idx = 0
        if params.page_token:
            cursor = decode_list_tasks_cursor(params.page_token)
            if cursor is None:
                raise InvalidParamsError(message="Invalid page token")
            after = cursor.sort_key()
            start_idx = next(
                (i for i, task in enumerate(tasks) if _list_sort_key(task) < after),
                total_size,
            )

        page_size = params.page_size or DEFAULT_LIST_TASKS_PAGE_SIZE
        validate_page_size(page_size)
        end_idx = start_idx + page_size
        next_page_token = (
            encode_list_tasks_cursor(_cursor_for(tasks[end_idx - 1]))
            if end_idx < total_size
            else ""
        )
        return ListTasksResponse(
            next_page_token=next_page_token,
            tasks=tasks[start_idx:end_idx],
            total_size=total_size,
            page_size=page_size,
        )

    @mlflow.trace(name="a2a.task_store.delete", span_type="INTERNAL")
    async def delete(
        self,
        task_id: str,
        context: "Optional[ServerCallContext]" = None,
    ) -> None:
        await self.ensure_schema()
        sql = f"DELETE FROM {self.table_name} WHERE task_id = %s"
        await self.database.aexecute_update(sql, (task_id,))
        logger.debug(
            "A2A task deleted",
            table=self.table_name,
            task_id=task_id,
        )


def build_task_store(config: "AppConfig") -> TaskStore:
    """Pick a :class:`TaskStore` based on config.

    Resolution:

    * ``app.a2a.task_store.database`` is ``None`` (default) →
      :class:`InMemoryTaskStore`.
    * ``app.a2a.task_store.database`` is set →
      :class:`LakebaseTaskStore` against that :class:`DatabaseModel`,
      using ``app.a2a.task_store.table`` for the table name.

    Independent of ``app.background``: point this and the background
    store at the same :class:`DatabaseModel` to share a connection pool.
    """
    from dao_ai.apps.a2a.agent_card import effective_a2a

    a2a = effective_a2a(config)
    db = a2a.task_store.database

    if db is None:
        logger.info("A2A task store: in-memory")
        return InMemoryTaskStore()

    logger.info(
        "A2A task store: Lakebase",
        table=a2a.task_store.table,
        database=db.name,
    )
    return LakebaseTaskStore(database=db, table_name=a2a.task_store.table)
