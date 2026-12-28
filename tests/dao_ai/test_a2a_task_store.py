"""Unit tests for :mod:`dao_ai.apps.a2a.task_store`.

The Lakebase round-trip is exercised via integration tests; here we just
verify the :func:`build_task_store` selection logic against the new
:class:`A2ATaskStoreModel` config and that the
:class:`LakebaseTaskStore` constructor validates its inputs.
"""

import asyncio
import re
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from a2a.auth.user import User
from a2a.helpers import new_task
from a2a.server.context import ServerCallContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import ListTasksRequest, Task, TaskState
from a2a.utils.errors import InvalidParamsError
from google.protobuf.json_format import MessageToDict

from dao_ai.apps.a2a.routes import IngressContextBuilder
from dao_ai.apps.a2a.task_store import (
    LakebaseTaskStore,
    _state_values,
    _task_from_json,
    build_task_store,
)
from dao_ai.config import (
    A2AModel,
    A2ATaskStoreModel,
    AgentModel,
    AppConfig,
    AppModel,
    BackgroundModel,
    DatabaseModel,
    InferenceEndpointModel,
)


def _agent() -> AgentModel:
    return AgentModel(
        name="greeter",
        description="says hi",
        model=InferenceEndpointModel(name="databricks-gpt-5-4-mini"),
    )


def _database() -> DatabaseModel:
    return DatabaseModel(
        name="testdb",
        instance_name="test-instance",
        host="localhost",
        port=5432,
    )


def _config(
    *,
    a2a: A2AModel | None = None,
    background: BackgroundModel | None = None,
) -> AppConfig:
    extra: dict = {}
    if a2a is not None:
        extra["a2a"] = a2a
    return AppConfig(
        app=AppModel(
            name="dao-ai-test",
            description="test",
            background=background,
            agents=[_agent()],
            **extra,
        ),
    )


@pytest.mark.unit
def test_build_task_store_defaults_to_in_memory():
    """No `a2a` block at all → in-memory."""
    cfg = _config(a2a=None)
    store = build_task_store(cfg)
    assert isinstance(store, InMemoryTaskStore)


@pytest.mark.unit
def test_build_task_store_explicit_empty_task_store_is_in_memory():
    """`a2a.task_store` present but with no database → in-memory."""
    cfg = _config(a2a=A2AModel(task_store=A2ATaskStoreModel()))
    store = build_task_store(cfg)
    assert isinstance(store, InMemoryTaskStore)


@pytest.mark.unit
def test_build_task_store_with_database_uses_lakebase_default_table():
    """`task_store.database` set → Lakebase with default table name."""
    cfg = _config(a2a=A2AModel(task_store=A2ATaskStoreModel(database=_database())))
    store = build_task_store(cfg)
    assert isinstance(store, LakebaseTaskStore)
    assert store.database.name == "testdb"
    assert store.table_name == "dao_ai_a2a_tasks"


@pytest.mark.unit
def test_build_task_store_honors_custom_table():
    """`task_store.table` overrides the default table name."""
    cfg = _config(
        a2a=A2AModel(
            task_store=A2ATaskStoreModel(
                database=_database(),
                table="my_custom_a2a_tasks",
            ),
        )
    )
    store = build_task_store(cfg)
    assert isinstance(store, LakebaseTaskStore)
    assert store.table_name == "my_custom_a2a_tasks"


@pytest.mark.unit
def test_build_task_store_is_independent_of_background():
    """A2A task store does NOT inherit a database from app.background.

    background has a database; task_store does not. Result: in-memory.
    """
    cfg = _config(
        a2a=A2AModel(),
        background=BackgroundModel(database=_database()),
    )
    store = build_task_store(cfg)
    assert isinstance(store, InMemoryTaskStore)


@pytest.mark.unit
def test_a2a_task_store_model_storage_type():
    """Sanity-check the `storage_type` property mirrors Checkpointer/Store."""
    from dao_ai.config import StorageType

    empty = A2ATaskStoreModel()
    assert empty.storage_type == StorageType.MEMORY

    persistent = A2ATaskStoreModel(database=_database())
    assert persistent.storage_type == StorageType.POSTGRES


@pytest.mark.unit
def test_lakebase_task_store_rejects_invalid_identifier():
    """SQL identifier validation guards against table-name injection."""
    with pytest.raises(ValueError, match="Invalid SQL identifier"):
        LakebaseTaskStore(database=_database(), table_name="bad name; drop table users")


# ---------------------------------------------------------------------------
# Lakebase store serialization and list semantics (no database needed)
# ---------------------------------------------------------------------------


def _task(
    task_id: str, state: TaskState, seconds: int, context_id: str = "ctx"
) -> Task:
    task = new_task(task_id=task_id, context_id=context_id, state=state)
    task.status.timestamp.FromSeconds(seconds)
    return task


def _fake_store(rows: list[dict] | None = None) -> tuple[LakebaseTaskStore, MagicMock]:
    """A LakebaseTaskStore over a mocked database with schema checks skipped."""
    database = MagicMock()
    database.name = "testdb"
    database.aexecute_query = AsyncMock(return_value=rows or [])
    database.aexecute_update = AsyncMock(return_value=None)
    store = LakebaseTaskStore(database=database)
    store._schema_ready = True
    return store, database


@pytest.mark.unit
def test_task_json_round_trips_through_proto_json():
    task = _task("t1", TaskState.TASK_STATE_WORKING, seconds=1_700_000_000)
    assert _task_from_json(MessageToDict(task)) == task


@pytest.mark.unit
def test_legacy_v03_task_json_is_converted_on_read():
    """Rows written before the 1.x upgrade (protocol-0.3 JSON) stay readable."""
    legacy = {
        "kind": "task",
        "id": "t-legacy",
        "contextId": "ctx-legacy",
        "status": {"state": "completed"},
    }
    task = _task_from_json(legacy)
    assert task.id == "t-legacy"
    assert task.context_id == "ctx-legacy"
    assert task.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.unit
def test_save_writes_state_name_and_proto_json():
    store, database = _fake_store()
    task = _task("t1", TaskState.TASK_STATE_COMPLETED, seconds=10)

    asyncio.run(store.save(task, None))

    args = database.aexecute_update.call_args.args
    _sql, params = args[0], args[1]
    assert params[0] == "t1"
    assert params[1] == ""  # unauthenticated owner scope
    assert params[2] == "ctx"
    assert params[3] == "TASK_STATE_COMPLETED"
    assert params[4].obj == MessageToDict(task)


@pytest.mark.unit
def test_get_returns_none_for_missing_task():
    store, _ = _fake_store(rows=[])
    assert asyncio.run(store.get("missing", None)) is None


@pytest.mark.unit
def test_list_pages_newest_first_with_cursor():
    rows = [
        {"task_json": MessageToDict(_task("old", TaskState.TASK_STATE_COMPLETED, 1))},
        {"task_json": MessageToDict(_task("new", TaskState.TASK_STATE_COMPLETED, 3))},
        {"task_json": MessageToDict(_task("mid", TaskState.TASK_STATE_COMPLETED, 2))},
    ]
    store, _ = _fake_store(rows=rows)

    first = asyncio.run(store.list(ListTasksRequest(page_size=2), None))
    assert [t.id for t in first.tasks] == ["new", "mid"]
    assert first.total_size == 3
    assert first.next_page_token

    second = asyncio.run(
        store.list(
            ListTasksRequest(page_size=2, page_token=first.next_page_token), None
        )
    )
    assert [t.id for t in second.tasks] == ["old"]
    assert second.next_page_token == ""


@pytest.mark.unit
def test_list_filters_by_status_in_sql_including_legacy_names():
    store, database = _fake_store(rows=[])

    asyncio.run(
        store.list(ListTasksRequest(status=TaskState.TASK_STATE_INPUT_REQUIRED), None)
    )

    sql, params = database.aexecute_query.call_args.args
    assert "state = ANY(%s)" in sql
    assert ["TASK_STATE_INPUT_REQUIRED", "input-required"] in list(params)


@pytest.mark.unit
def test_state_values_maps_legacy_v03_names():
    assert _state_values(TaskState.TASK_STATE_COMPLETED) == [
        "TASK_STATE_COMPLETED",
        "completed",
    ]


@pytest.mark.unit
def test_list_skips_undecodable_rows():
    rows = [
        {"task_id": "bad", "task_json": ["not", "an", "object"]},
        {
            "task_id": "ok",
            "task_json": MessageToDict(_task("ok", TaskState.TASK_STATE_WORKING, 2)),
        },
    ]
    store, _ = _fake_store(rows=rows)

    response = asyncio.run(store.list(ListTasksRequest(), None))

    assert [t.id for t in response.tasks] == ["ok"]


class _User(User):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name


def _ctx(name: str) -> ServerCallContext:
    return ServerCallContext(user=_User(name))


class _FakeTasksTable:
    """Evaluates the store's own SQL statements against an in-memory table."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def aexecute_update(self, sql: str, params: tuple = ()) -> None:
        sql = " ".join(sql.split())
        if sql.startswith("INSERT"):
            task_id, owner, context_id, state, task_json = params
            existing = self.rows.get(task_id)
            if existing is not None and existing["owner"] != owner:
                assert "WHERE dao_ai_a2a_tasks.owner = EXCLUDED.owner" in sql
                return
            self.rows[task_id] = {
                "task_id": task_id,
                "owner": owner,
                "context_id": context_id,
                "state": state,
                "task_json": task_json.obj,
            }
        elif sql.startswith("DELETE"):
            task_id, owner = params
            if self.rows.get(task_id, {}).get("owner") == owner:
                del self.rows[task_id]
        else:
            raise AssertionError(f"unexpected update: {sql}")

    async def aexecute_query(self, sql: str, params: tuple = ()) -> list[dict]:
        sql = " ".join(sql.split())
        columns = re.findall(r"(\w+) (?:= %s|= ANY\(%s\))", sql)
        result = []
        for row in self.rows.values():
            if all(
                row[col] in value if isinstance(value, list) else row[col] == value
                for col, value in zip(columns, params)
            ):
                result.append(row)
        return result


def _semantic_store() -> LakebaseTaskStore:
    database = _FakeTasksTable()
    database.name = "testdb"
    store = LakebaseTaskStore(database=database)  # type: ignore[arg-type]
    store._schema_ready = True
    return store


@pytest.mark.unit
def test_tasks_are_invisible_to_other_owners():
    store = _semantic_store()
    task = _task("t-alice", TaskState.TASK_STATE_COMPLETED, seconds=5)
    asyncio.run(store.save(task, _ctx("alice@example.com")))

    assert asyncio.run(store.get("t-alice", _ctx("alice@example.com"))) == task
    assert asyncio.run(store.get("t-alice", _ctx("bob@example.com"))) is None
    assert asyncio.run(store.get("t-alice", None)) is None

    bob_list = asyncio.run(store.list(ListTasksRequest(), _ctx("bob@example.com")))
    assert list(bob_list.tasks) == []
    alice_list = asyncio.run(store.list(ListTasksRequest(), _ctx("alice@example.com")))
    assert [t.id for t in alice_list.tasks] == ["t-alice"]


@pytest.mark.unit
def test_other_owner_cannot_delete_or_overwrite_task():
    store = _semantic_store()
    original = _task("t1", TaskState.TASK_STATE_COMPLETED, seconds=5)
    asyncio.run(store.save(original, _ctx("alice@example.com")))

    asyncio.run(store.delete("t1", _ctx("bob@example.com")))
    hijack = _task("t1", TaskState.TASK_STATE_FAILED, seconds=9)
    asyncio.run(store.save(hijack, _ctx("bob@example.com")))

    assert asyncio.run(store.get("t1", _ctx("alice@example.com"))) == original
    asyncio.run(store.delete("t1", _ctx("alice@example.com")))
    assert asyncio.run(store.get("t1", _ctx("alice@example.com"))) is None


@pytest.mark.unit
def test_legacy_table_gets_owner_column_migration():
    database = MagicMock()
    database.name = "testdb"
    database.aexecute_query = AsyncMock(side_effect=[[{"reg": "x"}], []])
    database.aexecute_update = AsyncMock(return_value=None)
    store = LakebaseTaskStore(database=database)

    asyncio.run(store.ensure_schema())

    statements = database.aexecute_update.call_args.args[0]
    assert any("ADD COLUMN IF NOT EXISTS owner" in stmt for stmt in statements)


@pytest.mark.unit
def test_migration_skipped_when_owner_column_exists():
    database = MagicMock()
    database.name = "testdb"
    database.aexecute_query = AsyncMock(side_effect=[[{"reg": "x"}], [{"?": 1}]])
    database.aexecute_update = AsyncMock(return_value=None)
    store = LakebaseTaskStore(database=database)

    asyncio.run(store.ensure_schema())

    database.aexecute_update.assert_not_called()


def _request(headers: dict[str, str]) -> Any:
    from starlette.requests import Request

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/a2a",
            "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        }
    )


@pytest.mark.unit
def test_ingress_context_builder_trusts_headers_only_in_apps(monkeypatch):
    headers = {
        "x-forwarded-preferred-username": "Alice Example",  # display name: not unique
        "x-forwarded-email": "alice@example.com",
    }

    monkeypatch.setenv("DATABRICKS_APP_NAME", "my-app")
    user = IngressContextBuilder().build(_request(headers)).user
    assert user.is_authenticated
    assert user.user_name == "alice@example.com"

    monkeypatch.delenv("DATABRICKS_APP_NAME")
    user = IngressContextBuilder().build(_request(headers)).user
    assert not user.is_authenticated
    assert user.user_name == ""


@pytest.mark.unit
def test_list_rejects_malformed_page_token():
    store, _ = _fake_store(rows=[])
    with pytest.raises(InvalidParamsError):
        asyncio.run(store.list(ListTasksRequest(page_token="not-a-cursor"), None))
