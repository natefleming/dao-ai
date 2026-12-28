"""Unit tests for :mod:`dao_ai.apps.a2a.task_store`.

The Lakebase round-trip is exercised via integration tests; here we just
verify the :func:`build_task_store` selection logic against the new
:class:`A2ATaskStoreModel` config and that the
:class:`LakebaseTaskStore` constructor validates its inputs.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from a2a.helpers import new_task
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import ListTasksRequest, Task, TaskState
from a2a.utils.errors import InvalidParamsError
from google.protobuf.json_format import MessageToDict

from dao_ai.apps.a2a.task_store import (
    LakebaseTaskStore,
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
    assert params[1] == "ctx"
    assert params[2] == "TASK_STATE_COMPLETED"
    assert params[3].obj == MessageToDict(task)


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
def test_list_filters_by_status():
    rows = [
        {"task_json": MessageToDict(_task("done", TaskState.TASK_STATE_COMPLETED, 1))},
        {"task_json": MessageToDict(_task("busy", TaskState.TASK_STATE_WORKING, 2))},
    ]
    store, _ = _fake_store(rows=rows)

    response = asyncio.run(
        store.list(ListTasksRequest(status=TaskState.TASK_STATE_WORKING), None)
    )
    assert [t.id for t in response.tasks] == ["busy"]


@pytest.mark.unit
def test_list_rejects_malformed_page_token():
    store, _ = _fake_store(rows=[])
    with pytest.raises(InvalidParamsError):
        asyncio.run(store.list(ListTasksRequest(page_token="not-a-cursor"), None))
