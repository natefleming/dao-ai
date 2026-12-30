"""Unit tests for the Databricks Session Store checkpointer + agentbricks memory tools.

The ``databricks-agentbricks`` package may be absent from the local mirror, and
the live round-trip is covered by fevm e2e; here we stub
``databricks_agentkit.langgraph`` in ``sys.modules`` and verify the config
selection / validation / dispatch logic.
"""

from __future__ import annotations

import sys
import types

import pytest

from dao_ai.config import (
    AgentbricksMemoryToolModel,
    CheckpointerModel,
    FunctionType,
    SessionStoreModel,
    StorageType,
    ToolModel,
)


@pytest.fixture
def stub_agentkit(monkeypatch: pytest.MonkeyPatch):
    """Inject a fake ``databricks_agentkit.langgraph`` with the two symbols used."""

    class FakeSaver:
        serde = None

        def __init__(self, session_store_name: str) -> None:
            self.session_store_name = session_store_name

    captured: dict = {}

    def fake_memory_tools(actor: str, store: str | None = None):
        from langchain_core.tools import tool

        captured["actor"] = actor
        captured["store"] = store
        captured.setdefault("actors", []).append(actor)

        @tool
        def remember(fact: str, topic: str) -> str:
            """Persist a fact."""
            return f"remember:{actor}"

        @tool
        def recall(query: str) -> str:
            """Recall facts."""
            return f"recall:{actor}"

        @tool
        def forget(fact: str, topic: str) -> str:
            """Forget a fact."""
            return "ok"

        @tool
        def list_memories() -> str:
            """List memories."""
            return "ok"

        # Mirrors databricks-agentbricks 0.14's memory_tools() return order.
        return [remember, recall, forget, list_memories]

    pkg = types.ModuleType("databricks_agentkit")
    lg = types.ModuleType("databricks_agentkit.langgraph")
    ss = types.ModuleType("databricks_agentkit.langgraph.session_store")
    ss.DatabricksSessionStoreSaver = FakeSaver
    lg.memory_tools = fake_memory_tools
    pkg.langgraph = lg

    monkeypatch.setitem(sys.modules, "databricks_agentkit", pkg)
    monkeypatch.setitem(sys.modules, "databricks_agentkit.langgraph", lg)
    monkeypatch.setitem(sys.modules, "databricks_agentkit.langgraph.session_store", ss)
    return captured


# ---------------------------------------------------------------------------
# Checkpointer config
# ---------------------------------------------------------------------------


class TestSessionStoreCheckpointer:
    def test_storage_type_is_session_store(self) -> None:
        c = CheckpointerModel(
            name="c", session_store=SessionStoreModel(name="sess-store")
        )
        assert c.storage_type == StorageType.SESSION_STORE

    def test_database_without_session_store_is_postgres(self) -> None:
        c = CheckpointerModel(name="c", database={"name": "db", "project": "proj"})
        assert c.storage_type == StorageType.POSTGRES

    def test_no_backend_is_memory(self) -> None:
        assert CheckpointerModel(name="c").storage_type == StorageType.MEMORY

    def test_database_and_session_store_are_mutually_exclusive(self) -> None:
        with pytest.raises(ValueError, match="cannot set both"):
            CheckpointerModel(
                name="c",
                database={"name": "db", "project": "proj"},
                session_store=SessionStoreModel(name="sess-store"),
            )

    def test_manager_dispatch_and_cache(self, stub_agentkit) -> None:
        from dao_ai.memory import CheckpointManager
        from dao_ai.memory.session_store import SessionStoreCheckpointerManager

        c = CheckpointerModel(
            name="c", session_store=SessionStoreModel(name="my-store")
        )
        mgr = CheckpointManager.instance(c)
        assert isinstance(mgr, SessionStoreCheckpointerManager)
        # cached by session-store name
        assert CheckpointManager.instance(c) is mgr

        ckpt = mgr.checkpointer()
        assert ckpt.session_store_name == "my-store"
        # saver instance is cached on the manager
        assert mgr.checkpointer() is ckpt


# ---------------------------------------------------------------------------
# Agentbricks memory tools
# ---------------------------------------------------------------------------


class TestAgentbricksMemoryTools:
    def test_type_dispatches_to_model(self) -> None:
        m = ToolModel.model_validate(
            {
                "name": "agent_memory",
                "function": {
                    "type": "agentbricks_memory",
                    "store": "mem-store",
                    "actor": "alice",
                },
            }
        )
        assert isinstance(m.function, AgentbricksMemoryToolModel)
        assert m.function.type == FunctionType.AGENTBRICKS_MEMORY.value

    def test_as_tools_returns_every_library_tool_by_default(
        self, stub_agentkit
    ) -> None:
        model = AgentbricksMemoryToolModel(store="my-store", actor="alice")
        tools = model.as_tools()
        assert [t.name for t in tools] == [
            "remember",
            "recall",
            "forget",
            "list_memories",
        ]
        assert (stub_agentkit["actor"], stub_agentkit["store"]) == ("alice", "my-store")

    def test_defaults_to_all_four_tools_and_can_be_overridden(
        self, stub_agentkit
    ) -> None:
        from dao_ai.config import DEFAULT_MEMORY_TOOLS
        from dao_ai.tools import create_agentbricks_memory_tools

        assert AgentbricksMemoryToolModel(store="s-store", actor="alice").tools == (
            list(DEFAULT_MEMORY_TOOLS)
        )
        default = create_agentbricks_memory_tools(store="s-store", actor="alice")
        assert [t.name for t in default.get_tools()] == list(DEFAULT_MEMORY_TOOLS)
        narrowed = create_agentbricks_memory_tools(
            store="s-store", actor="alice", tools=["recall"]
        )
        assert [t.name for t in narrowed.get_tools()] == ["recall"]

    def test_tools_subset_keeps_library_order(self, stub_agentkit) -> None:
        model = AgentbricksMemoryToolModel(
            store="my-store", actor="alice", tools=["list_memories", "recall"]
        )
        assert [t.name for t in model.as_tools()] == ["recall", "list_memories"]

    def test_unknown_tool_name_rejected_by_config(self) -> None:
        with pytest.raises(ValueError, match="list_memories"):
            AgentbricksMemoryToolModel(
                store="mem-store", actor="alice", tools=["erase"]
            )

    def test_empty_tools_list_rejected(self) -> None:
        with pytest.raises(ValueError):
            AgentbricksMemoryToolModel(store="mem-store", actor="alice", tools=[])

    def test_tool_missing_from_installed_library_fails_loudly(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An older agentbricks without forget/list_memories must not silently
        drop a tool the config asked for."""
        lg = sys.modules["databricks_agentkit.langgraph"]
        full = lg.memory_tools
        monkeypatch.setattr(
            lg, "memory_tools", lambda actor, store=None: full(actor, store)[:2]
        )
        model = AgentbricksMemoryToolModel(
            store="mem-store", actor="alice", tools=["forget"]
        )
        with pytest.raises(ValueError, match="not provided"):
            model.as_tools()

    @staticmethod
    def _sdk(monkeypatch: pytest.MonkeyPatch, *, user: str | None) -> None:
        class _Me:
            user_name = user

        class _CurrentUser:
            def me(self):
                if user is None:
                    raise RuntimeError("token lacks scope")
                return _Me()

        class _WorkspaceClient:
            def __init__(self, *a, **k):
                pass

            current_user = _CurrentUser()

        sdk = types.ModuleType("databricks.sdk")
        sdk.WorkspaceClient = _WorkspaceClient
        monkeypatch.setitem(sys.modules, "databricks.sdk", sdk)

    @staticmethod
    def _runtime(user_id: str | None):
        from dao_ai.state import Context

        return types.SimpleNamespace(context=Context(user_id=user_id))

    def test_omitted_actor_resolves_per_request_user(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod

        self._sdk(monkeypatch, user="deploy-sp")
        tools = {
            t.name: t
            for t in mod.create_agentbricks_memory_tools(store="mem-store").get_tools()
        }
        recall = tools["recall"].func
        assert recall(query="q", runtime=self._runtime("alice")) == "recall:alice"
        assert recall(query="q", runtime=self._runtime("bob")) == "recall:bob"
        assert recall(query="q", runtime=self._runtime("alice")) == "recall:alice"
        # Built once per actor (plus the build-time placeholder), then cached.
        assert stub_agentkit["actors"].count("alice") == 1
        assert stub_agentkit["actors"].count("bob") == 1

    def test_per_request_tools_mirror_library_descriptions(self, stub_agentkit) -> None:
        import dao_ai.tools.session_store as mod

        tools = mod.create_agentbricks_memory_tools(store="mem-store").get_tools()
        assert [t.name for t in tools] == [
            "remember",
            "recall",
            "forget",
            "list_memories",
        ]
        assert tools[0].description == "Persist a fact."
        assert (
            "runtime" not in tools[1].tool_call_schema.model_json_schema()["properties"]
        )

    def test_request_without_user_falls_back_to_ambient_identity(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod

        self._sdk(monkeypatch, user="resolved-user")
        tools = {
            t.name: t
            for t in mod.create_agentbricks_memory_tools(store="mem-store").get_tools()
        }
        assert tools["recall"].func(query="q", runtime=self._runtime(None)) == (
            "recall:resolved-user"
        )

    def test_unresolvable_fallback_fails_closed(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No caller identity and no ambient identity -> raise rather than
        # read or write an empty, unpartitioned actor bucket.
        import dao_ai.tools.session_store as mod

        self._sdk(monkeypatch, user=None)
        tools = {
            t.name: t
            for t in mod.create_agentbricks_memory_tools(store="mem-store").get_tools()
        }
        with pytest.raises(ValueError, match="actor"):
            tools["recall"].func(query="q", runtime=self._runtime(None))

    def test_configured_actor_is_one_shared_partition(self, stub_agentkit) -> None:
        import dao_ai.tools.session_store as mod

        tools = mod.create_agentbricks_memory_tools(
            store="mem-store", actor="team-memory"
        ).get_tools()
        assert tools[1].invoke({"query": "q"}) == "recall:team-memory"


# ---------------------------------------------------------------------------
# user_id / actor_id aliasing — lets the Session Store checkpointer (which
# requires actor_id) be swapped in without changing client payloads.
# ---------------------------------------------------------------------------


class TestUserActorAliasing:
    def _context(self, configurable: dict):
        from dao_ai.models import LanggraphChatModel

        # _convert_to_context does not touch instance state.
        model = object.__new__(LanggraphChatModel)
        return model._convert_to_context(
            {"custom_inputs": {"configurable": configurable}}
        )

    def test_client_actor_id_resolves_identity(self) -> None:
        # A client may send actor_id instead of user_id; both mean the identity.
        ctx = self._context({"actor_id": "alice@x.com", "thread_id": "t1"})
        assert ctx.user_id == "alice@x_com"

    def test_client_user_id_resolves_identity(self) -> None:
        ctx = self._context({"user_id": "bob@x.com", "thread_id": "t2"})
        assert ctx.user_id == "bob@x_com"

    def test_user_id_wins_when_both_sent(self) -> None:
        ctx = self._context(
            {"user_id": "bob@x.com", "actor_id": "alice@x.com", "thread_id": "t3"}
        )
        assert ctx.user_id == "bob@x_com"

    def test_identity_flows_as_actor_id(self) -> None:
        # The resolved identity is carried as actor_id so the Session Store
        # checkpointer owns each session by the signed-in user. actor_id keeps the
        # real principal (un-normalized), while user_id is namespace-normalized.
        ctx = self._context({"user_id": "carol@x.com", "thread_id": "t4"})
        assert ctx.actor_id == "carol@x.com"
        assert ctx.user_id == "carol@x_com"

    def test_apps_session_owner_is_ingress_caller_not_body(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression (found live): on Apps the session owner came from the
        request body, so a caller could open sessions owned by another user
        and have a memory pipeline distill them into that user's memory."""
        monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
        ctx = self._context(
            {
                "user_id": "victim@x.com",
                "thread_id": "t6",
                "headers": {
                    "x-forwarded-preferred-username": "Mallory Example",
                    "x-forwarded-email": "mallory@x.com",
                },
            }
        )
        assert ctx.actor_id == "mallory@x.com"

    def test_apps_without_ingress_identity_leaves_owner_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
        ctx = self._context({"user_id": "victim@x.com", "thread_id": "t7"})
        assert getattr(ctx, "actor_id", None) is None

    def test_model_serving_ignores_body_identity_for_owner(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        monkeypatch.setenv("IS_IN_DB_MODEL_SERVING_ENV", "true")
        ctx = self._context({"actor_id": "victim@x.com", "thread_id": "t8"})
        assert getattr(ctx, "actor_id", None) is None

    def test_responses_path_uses_the_same_owner_rules(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import MagicMock

        from mlflow.types.responses import ResponsesAgentRequest

        from dao_ai.models import LanggraphResponsesAgent

        monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
        request = ResponsesAgentRequest(
            input=[{"role": "user", "content": "hi"}],
            custom_inputs={
                "configurable": {
                    "user_id": "victim@x.com",
                    "thread_id": "t9",
                    "headers": {"x-forwarded-email": "mallory@x.com"},
                }
            },
        )
        ctx = LanggraphResponsesAgent(MagicMock())._convert_request_to_context(request)
        assert ctx.actor_id == "mallory@x.com"

    def test_no_actor_id_when_no_identity(self) -> None:
        # No identity -> no actor_id carried; the saver wrapper defaults it to
        # the thread_id for the Session Store backend.
        ctx = self._context({"thread_id": "t5"})
        assert ctx.user_id is None
        assert getattr(ctx, "actor_id", None) is None


# ---------------------------------------------------------------------------
# _SessionScopedSaver — defaults actor_id to thread_id when none is supplied, so
# dao-ai's thread_id-only read paths meet the saver's non-empty-actor_id rule.
# ---------------------------------------------------------------------------


class TestSessionScopedSaver:
    def _wrapper(self):
        from dao_ai.memory.session_store import _SessionScopedSaver

        class _Inner:
            serde = object()

            def __init__(self):
                self.seen: list = []

            def get_tuple(self, config):
                self.seen.append(config)
                return None

        inner = _Inner()
        return _SessionScopedSaver(inner), inner

    def test_actor_id_defaults_to_thread_id_when_absent(self) -> None:
        from dao_ai.memory.session_store import _scope_config

        scoped = _scope_config({"configurable": {"thread_id": "t1"}})
        assert scoped["configurable"]["actor_id"] == "t1"

    def test_supplied_actor_id_is_respected(self) -> None:
        from dao_ai.memory.session_store import _scope_config

        scoped = _scope_config(
            {"configurable": {"thread_id": "t1", "actor_id": "alice@x_com"}}
        )
        # per-user session ownership: a supplied actor is NOT overridden
        assert scoped["configurable"]["actor_id"] == "alice@x_com"

    def test_delegates_with_scoped_config(self) -> None:
        wrapper, inner = self._wrapper()
        wrapper.get_tuple({"configurable": {"thread_id": "abc"}})
        assert inner.seen[0]["configurable"]["actor_id"] == "abc"


# ---------------------------------------------------------------------------
# Store-name validation
# ---------------------------------------------------------------------------


class TestStoreNameValidation:
    @pytest.mark.parametrize("name", ["abc", "dao-ai-session-store", "a1-b2", "x" * 55])
    def test_valid_names_accepted(self, name: str) -> None:
        assert SessionStoreModel(name=name).name == name
        assert AgentbricksMemoryToolModel(store=name, actor="a").store == name

    @pytest.mark.parametrize(
        "name", ["ab", "my_store", "Upper-case", "-lead", "trail-", "x" * 56]
    )
    def test_invalid_names_rejected(self, name: str) -> None:
        with pytest.raises(ValueError, match="Invalid Agent Bricks store name"):
            SessionStoreModel(name=name)
        with pytest.raises(ValueError, match="Invalid Agent Bricks store name"):
            AgentbricksMemoryToolModel(store=name, actor="a")

    def test_variable_reference_is_not_checked_until_resolved(self) -> None:
        model = SessionStoreModel(name={"env": "SESSION_STORE", "default_value": "x_y"})
        assert model.name is not None

    def test_memory_store_may_be_omitted(self) -> None:
        assert AgentbricksMemoryToolModel(actor="a").store is None


# ---------------------------------------------------------------------------
# Store provisioning + grants
# ---------------------------------------------------------------------------


class _FakeError(Exception):
    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


class _FakeStore:
    def __init__(self, name: str, grants: list, fail_grant: bool = False) -> None:
        self.name = name
        self._grants = grants
        self._fail_grant = fail_grant

    def grant_permission(self, principal_id: str, *, permission: str) -> None:
        if self._fail_grant:
            raise _FakeError("PERMISSION_DENIED")
        self._grants.append((self.name, principal_id, permission))


class _FakeStores:
    def __init__(
        self, existing: set[str], grants: list, *, get_error: str | None = None
    ):
        self.existing = set(existing)
        self.created: list[str] = []
        self._grants = grants
        self._get_error = get_error
        self.fail_grant = False

    def get(self, name: str) -> _FakeStore:
        if self._get_error:
            raise _FakeError(self._get_error)
        if name not in self.existing:
            raise _FakeError("RESOURCE_DOES_NOT_EXIST")
        return _FakeStore(name, self._grants, self.fail_grant)

    def create(
        self, name: str | None = None, display_name: str | None = None
    ) -> _FakeStore:
        created = name or display_name
        assert created is not None
        self.created.append(created)
        self.existing.add(created)
        return _FakeStore(created, self._grants, self.fail_grant)


class TestProvisionAgentbricksStores:
    @pytest.fixture
    def fake_client(self, monkeypatch: pytest.MonkeyPatch):
        grants: list = []
        sessions = _FakeStores({"existing-session"}, grants)
        memories = _FakeStores(set(), grants)

        class FakeClient:
            def __init__(self, w) -> None:
                self.session_stores = sessions
                self.memory_stores = memories

        pkg = types.ModuleType("databricks_agentkit")
        pkg.AgentKitClient = FakeClient
        monkeypatch.setitem(sys.modules, "databricks_agentkit", pkg)
        return sessions, memories, grants

    def _refs(self, session=None, memory=None):
        from dao_ai.config import AgentbricksMemoryToolModel, SessionStoreModel
        from dao_ai.providers import agentbricks

        holder = []
        if session is not None:
            holder.append(SessionStoreModel(**session))
        if memory is not None:
            holder.append(AgentbricksMemoryToolModel(**memory))
        return agentbricks, holder

    def test_collects_and_dedupes_with_strictest_create_flag(self) -> None:
        from dao_ai.providers.agentbricks import (
            AgentbricksStoreRef,
            collect_agentbricks_stores,
        )

        a = SessionStoreModel(name="shared-store")
        b = SessionStoreModel(name="shared-store", create_if_missing=False)
        m = AgentbricksMemoryToolModel(store="mem-store", actor="x")
        no_store = AgentbricksMemoryToolModel(actor="x")
        refs = collect_agentbricks_stores([a, {"k": b}, (m, no_store)])  # type: ignore[arg-type]
        assert refs == [
            AgentbricksStoreRef("session", "shared-store", False),
            AgentbricksStoreRef("memory", "mem-store", True),
        ]

    def test_creates_missing_and_grants_all(self, fake_client) -> None:
        sessions, memories, grants = fake_client
        agentbricks, holder = self._refs(
            session={"name": "new-session"},
            memory={"store": "new-memory", "actor": "x"},
        )
        holder.append(SessionStoreModel(name="existing-session"))
        agentbricks.provision_agentbricks_stores(object(), "sp-123", holder)  # type: ignore[arg-type]
        assert sessions.created == ["new-session"]
        assert memories.created == ["new-memory"]
        assert sorted(grants) == [
            ("existing-session", "sp-123", "WRITE"),
            ("new-memory", "sp-123", "WRITE"),
            ("new-session", "sp-123", "WRITE"),
        ]

    def test_create_if_missing_false_skips_create_and_grant(self, fake_client) -> None:
        sessions, _, grants = fake_client
        agentbricks, holder = self._refs(
            session={"name": "absent-store", "create_if_missing": False}
        )
        agentbricks.provision_agentbricks_stores(object(), "sp", holder)  # type: ignore[arg-type]
        assert sessions.created == []
        assert grants == []

    def test_lookup_error_other_than_not_found_does_not_create(
        self, fake_client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions, _, grants = fake_client
        monkeypatch.setattr(sessions, "_get_error", "PERMISSION_DENIED")
        agentbricks, holder = self._refs(session={"name": "any-store"})
        agentbricks.provision_agentbricks_stores(object(), "sp", holder)  # type: ignore[arg-type]
        assert sessions.created == []
        assert grants == []

    def test_create_race_already_exists_still_grants(
        self, fake_client, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sessions, _, grants = fake_client
        real_create = sessions.create

        def racing_create(name=None, display_name=None):
            real_create(name=name, display_name=display_name)  # the other deploy wins
            raise _FakeError("ALREADY_EXISTS")

        monkeypatch.setattr(sessions, "create", racing_create)
        agentbricks, holder = self._refs(session={"name": "raced-store"})
        agentbricks.provision_agentbricks_stores(object(), "sp", holder)  # type: ignore[arg-type]
        assert grants == [("raced-store", "sp", "WRITE")]

    def test_grant_failure_is_non_fatal(self, fake_client) -> None:
        sessions, _, grants = fake_client
        sessions.fail_grant = True
        agentbricks, holder = self._refs(session={"name": "existing-session"})
        agentbricks.provision_agentbricks_stores(object(), "sp", holder)  # type: ignore[arg-type]
        assert grants == []

    def test_no_stores_is_a_no_op(self) -> None:
        from dao_ai.providers.agentbricks import provision_agentbricks_stores

        provision_agentbricks_stores(object(), "sp", [])  # type: ignore[arg-type]


class TestBundlePathStoreProvisioning:
    """``agent up`` bundle path: stores are provisioned for the deployed App SP."""

    @pytest.fixture
    def calls(self, monkeypatch: pytest.MonkeyPatch):
        from dao_ai.providers import agentbricks

        recorded: list = []
        monkeypatch.setattr(
            agentbricks,
            "collect_agentbricks_stores",
            lambda config: [
                agentbricks.AgentbricksStoreRef("session", "s-store", True)
            ],
        )
        monkeypatch.setattr(
            agentbricks,
            "provision_agentbricks_stores",
            lambda w, sp, config: recorded.append(sp),
        )

        class FakeApps:
            def get(self, name: str):
                return types.SimpleNamespace(service_principal_client_id="app-sp")

        import databricks.sdk

        monkeypatch.setattr(
            databricks.sdk,
            "WorkspaceClient",
            lambda: types.SimpleNamespace(apps=FakeApps()),
        )
        return recorded

    @staticmethod
    def _config(manage_permissions: bool = True):
        app = types.SimpleNamespace(
            name="my_app", manage_permissions=manage_permissions, app_space=None
        )
        return types.SimpleNamespace(app=app)

    def test_grants_the_deployed_app_sp(self, calls) -> None:
        from dao_ai.cli import _provision_agentbricks_stores_for_app

        _provision_agentbricks_stores_for_app(self._config(), dry_run=False)  # type: ignore[arg-type]
        assert calls == ["app-sp"]

    def test_dry_run_does_nothing(self, calls) -> None:
        from dao_ai.cli import _provision_agentbricks_stores_for_app

        _provision_agentbricks_stores_for_app(self._config(), dry_run=True)  # type: ignore[arg-type]
        assert calls == []

    def test_manage_permissions_false_does_nothing(self, calls) -> None:
        from dao_ai.cli import _provision_agentbricks_stores_for_app

        _provision_agentbricks_stores_for_app(
            self._config(manage_permissions=False),
            dry_run=False,  # type: ignore[arg-type]
        )
        assert calls == []

    def test_provisioning_failure_never_fails_the_deploy(
        self, calls, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dao_ai.cli import _provision_agentbricks_stores_for_app
        from dao_ai.providers import agentbricks

        def boom(w, sp, config):
            raise RuntimeError("store API down")

        monkeypatch.setattr(agentbricks, "provision_agentbricks_stores", boom)
        _provision_agentbricks_stores_for_app(self._config(), dry_run=False)  # type: ignore[arg-type]

    def test_app_space_lookup_failure_never_fails_the_deploy(self, calls) -> None:
        from dao_ai.cli import _provision_agentbricks_stores_for_app

        class BadSpace:
            def resolve(self, w):
                raise RuntimeError("space lookup failed")

        config = self._config()
        config.app.app_space = BadSpace()
        _provision_agentbricks_stores_for_app(config, dry_run=False)  # type: ignore[arg-type]
        assert calls == []


# ---------------------------------------------------------------------------
# Memory (Dreamer) pipelines
# ---------------------------------------------------------------------------


class _FakeApiClient:
    def __init__(self, pages: list[dict], fail: bool = False) -> None:
        self.pages = pages
        self.calls: list[tuple] = []
        self.fail = fail

    def do(self, method: str, path: str, query=None, body=None):
        self.calls.append((method, path, query, body))
        if self.fail:
            raise RuntimeError("boom")
        if method == "GET":
            token = (query or {}).get("page_token")
            index = int(token) if token else 0
            return self.pages[index] if index < len(self.pages) else {}
        return {"name": "memory-pipelines/new-id"}


def _spec(**overrides):
    from dao_ai.providers.agentbricks import MemoryPipelineSpec

    values = dict(
        session_store="sess-store",
        memory_store="mem-store",
        trigger="always-on",
        model=None,
        instructions=None,
        display_name=None,
    )
    values.update(overrides)
    return MemoryPipelineSpec(**values)


class TestMemoryPipelines:
    def test_pipeline_config_collected_and_store_added(self) -> None:
        from dao_ai.providers.agentbricks import (
            AgentbricksStoreRef,
            collect_agentbricks_stores,
            collect_memory_pipelines,
        )

        store = SessionStoreModel(
            name="sess-store",
            memory_pipeline={"memory_store": "mem-store", "instructions": "prefs"},
        )
        assert collect_memory_pipelines([store]) == [  # type: ignore[arg-type]
            _spec(instructions="prefs")
        ]
        assert AgentbricksStoreRef("memory", "mem-store", True) in (
            collect_agentbricks_stores([store])  # type: ignore[arg-type]
        )

    def test_invalid_pipeline_memory_store_rejected(self) -> None:
        with pytest.raises(ValueError, match="Invalid Agent Bricks store name"):
            SessionStoreModel(
                name="sess-store", memory_pipeline={"memory_store": "m_s"}
            )

    def test_unknown_trigger_rejected(self) -> None:
        with pytest.raises(ValueError):
            SessionStoreModel(
                name="sess-store",
                memory_pipeline={"memory_store": "mem-store", "trigger": "hourly"},
            )

    def test_creates_when_absent(self) -> None:
        from dao_ai.providers.agentbricks import ensure_memory_pipeline

        api = _FakeApiClient([{"memory_pipelines": []}])
        w = types.SimpleNamespace(api_client=api)
        ensure_memory_pipeline(w, _spec(model="m1", display_name="dn"))  # type: ignore[arg-type]
        method, path, _, body = api.calls[-1]
        assert (method, path) == ("POST", "/api/2.0/agents/memory-pipelines")
        assert body == {
            "session_store": "session-stores/sess-store",
            "memory_store": "memory-stores/mem-store",
            "dreamer_policy": {"trigger": "ALWAYS_ON", "model": "m1"},
            "display_name": "dn",
        }

    def test_finds_existing_across_pages_and_patches_only_drift(self) -> None:
        from dao_ai.providers.agentbricks import ensure_memory_pipeline

        existing = {
            "name": "memory-pipelines/p1",
            "session_store": "session-stores/sess-store",
            "memory_store": "memory-stores/mem-store",
            "dreamer_policy": {"trigger": "MANUAL_ONLY", "model": "server-default"},
        }
        api = _FakeApiClient(
            [
                {
                    "memory_pipelines": [{"name": "memory-pipelines/other"}],
                    "next_page_token": "1",
                },
                {"memory_pipelines": [existing]},
            ]
        )
        w = types.SimpleNamespace(api_client=api)
        ensure_memory_pipeline(w, _spec(trigger="scheduled"))  # type: ignore[arg-type]
        method, path, query, body = api.calls[-1]
        assert (method, path) == ("PATCH", "/api/2.0/agents/memory-pipelines/p1")
        # model unset in config → server value left alone
        assert query == {"update_mask": "dreamer_policy.trigger"}
        assert body == {
            "name": "memory-pipelines/p1",
            "dreamer_policy": {"trigger": "SCHEDULED"},
        }

    def test_up_to_date_pipeline_is_not_patched(self) -> None:
        from dao_ai.providers.agentbricks import ensure_memory_pipeline

        existing = {
            "name": "memory-pipelines/p1",
            "session_store": "session-stores/sess-store",
            "memory_store": "memory-stores/mem-store",
            "dreamer_policy": {"trigger": "ALWAYS_ON"},
        }
        api = _FakeApiClient([{"memory_pipelines": [existing]}])
        ensure_memory_pipeline(types.SimpleNamespace(api_client=api), _spec())  # type: ignore[arg-type]
        assert [c[0] for c in api.calls] == ["GET"]

    def test_api_failure_is_non_fatal(self) -> None:
        from dao_ai.providers.agentbricks import ensure_memory_pipeline

        api = _FakeApiClient([], fail=True)
        ensure_memory_pipeline(types.SimpleNamespace(api_client=api), _spec())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Transcript mirroring (readable items so memory pipelines can distill)
# ---------------------------------------------------------------------------


class _FakeSession:
    def __init__(self, existing: list | None = None, fail: bool = False) -> None:
        self.items: list = list(existing or [])
        self.fail = fail

    def list_items(self):
        return [types.SimpleNamespace(data=d) for d in self.items]

    def append_items(self, items):
        if self.fail:
            raise RuntimeError("store down")
        self.items.extend(items)


@pytest.fixture
def mirror_store(monkeypatch: pytest.MonkeyPatch):
    sessions: dict[str, _FakeSession] = {}

    class FakeStore:
        def get(self, session_id: str) -> _FakeSession:
            return sessions.setdefault(session_id, _FakeSession())

    class FakeClient:
        def __init__(self, *a, **k) -> None:
            self.session_stores = types.SimpleNamespace(get=lambda name: FakeStore())

    pkg = types.ModuleType("databricks_agentkit")
    pkg.AgentKitClient = FakeClient
    monkeypatch.setitem(sys.modules, "databricks_agentkit", pkg)
    return sessions


def _ckpt(*messages):
    return {"channel_values": {"messages": list(messages)}}


class TestTranscriptMirror:
    def test_mirrors_user_and_assistant_text_once(self, mirror_store) -> None:
        from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

        from dao_ai.memory.session_store import TranscriptMirror

        m = TranscriptMirror("sess-store")
        cfg = {"configurable": {"thread_id": "t1", "checkpoint_ns": ""}}
        human = HumanMessage(content="I manage paint", id="h1")
        tool_call = AIMessage(
            content="",
            id="a0",
            tool_calls=[{"name": "remember", "args": {}, "id": "c1"}],
        )
        tool = ToolMessage(content="Remembered", tool_call_id="c1", id="tm1")
        answer = AIMessage(content=[{"type": "text", "text": "Noted!"}], id="a1")
        m.mirror(cfg, _ckpt(human))
        m.mirror(cfg, _ckpt(human, tool_call, tool, answer))  # re-sent human deduped
        assert mirror_store["t1"].items == [
            {
                "type": "message",
                "role": "user",
                "content": "I manage paint",
                "message_id": "h1",
            },
            {
                "type": "message",
                "role": "assistant",
                "content": "Noted!",
                "message_id": "a1",
            },
        ]

    def test_seeds_dedupe_from_existing_items(self, mirror_store) -> None:
        from langchain_core.messages import HumanMessage

        from dao_ai.memory.session_store import TranscriptMirror

        mirror_store["t2"] = _FakeSession(
            [
                {"type": "message", "role": "user", "content": "x", "message_id": "h1"},
                {"event_type": "checkpoint"},
            ]
        )
        m = TranscriptMirror("sess-store")
        m.mirror(
            {"configurable": {"thread_id": "t2"}},
            _ckpt(HumanMessage(content="x", id="h1")),
        )
        assert len(mirror_store["t2"].items) == 2  # nothing re-appended

    def test_namespaced_checkpoints_are_skipped(self, mirror_store) -> None:
        from langchain_core.messages import HumanMessage

        from dao_ai.memory.session_store import TranscriptMirror

        TranscriptMirror("sess-store").mirror(
            {"configurable": {"thread_id": "t3", "checkpoint_ns": "agent:1"}},
            _ckpt(HumanMessage(content="hi", id="h1")),
        )
        assert "t3" not in mirror_store

    def test_failure_is_non_fatal(self, mirror_store) -> None:
        from langchain_core.messages import HumanMessage

        from dao_ai.memory.session_store import TranscriptMirror

        mirror_store["t4"] = _FakeSession(fail=True)
        TranscriptMirror("sess-store").mirror(
            {"configurable": {"thread_id": "t4"}},
            _ckpt(HumanMessage(content="hi", id="h1")),
        )

    def test_saver_mirrors_after_async_put(self, mirror_store) -> None:
        import asyncio

        from langchain_core.messages import HumanMessage

        from dao_ai.memory.session_store import TranscriptMirror, _SessionScopedSaver

        class Inner:
            serde = None

            async def aput(self, config, checkpoint, metadata, new_versions):
                return config

        saver = _SessionScopedSaver(Inner(), mirror=TranscriptMirror("sess-store"))
        asyncio.run(
            saver.aput(
                {"configurable": {"thread_id": "t5"}},
                _ckpt(HumanMessage(content="hello", id="h1")),
                {},
                {},
            )
        )
        assert mirror_store["t5"].items[0]["content"] == "hello"

    def test_manager_mirrors_only_with_a_pipeline(self, stub_agentkit) -> None:
        from dao_ai.memory.session_store import SessionStoreCheckpointerManager

        plain = SessionStoreCheckpointerManager(
            CheckpointerModel(
                name="c", session_store=SessionStoreModel(name="plain-store")
            )
        ).checkpointer()
        piped = SessionStoreCheckpointerManager(
            CheckpointerModel(
                name="c",
                session_store=SessionStoreModel(
                    name="piped-store", memory_pipeline={"memory_store": "mem-store"}
                ),
            )
        ).checkpointer()
        assert plain._mirror is None
        assert piped._mirror is not None


@pytest.mark.unit
def test_per_request_call_does_not_nest_a_second_tool_span(
    stub_agentkit, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wrapper calls the library function directly; invoking the library
    tool would record a duplicate nested tool span in the trace."""
    from langchain_core.tools import StructuredTool

    import dao_ai.tools.session_store as mod
    from dao_ai.state import Context

    def _no_invoke(self, *a, **k):
        raise AssertionError("library tool must not be invoked as a tool")

    monkeypatch.setattr(StructuredTool, "invoke", _no_invoke)
    recall = {
        t.name: t
        for t in mod.create_agentbricks_memory_tools(store="mem-store").get_tools()
    }["recall"]
    runtime = types.SimpleNamespace(context=Context(user_id="alice"))
    assert recall.func(query="q", runtime=runtime) == "recall:alice"


# ---------------------------------------------------------------------------
# Memory identity is verified, never taken from the request body (security)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestTranscriptMirrorConcurrency:
    def test_session_cache_is_bounded_and_dedup_survives_eviction(
        self, mirror_store
    ) -> None:
        from langchain_core.messages import HumanMessage

        from dao_ai.memory.session_store import TranscriptMirror

        m = TranscriptMirror("sess-store", max_sessions=2)
        human = HumanMessage(content="hello", id="h1")
        for tid in ("t1", "t2", "t3"):
            m.mirror({"configurable": {"thread_id": tid}}, _ckpt(human))
        assert list(m._sessions) == ["t2", "t3"]

        # t1 was evicted: re-mirroring reloads it and dedups from stored items.
        m.mirror({"configurable": {"thread_id": "t1"}}, _ckpt(human))
        assert len(mirror_store["t1"].items) == 1
        assert len(m._sessions) == 2

    def test_slow_session_does_not_block_other_sessions(self, mirror_store) -> None:
        import threading

        from langchain_core.messages import HumanMessage

        from dao_ai.memory.session_store import TranscriptMirror

        release = threading.Event()
        entered = threading.Event()

        class SlowSession(_FakeSession):
            def append_items(self, items):
                entered.set()
                release.wait(timeout=10)
                super().append_items(items)

        mirror_store["slow"] = SlowSession()
        m = TranscriptMirror("sess-store")
        human = HumanMessage(content="hi", id="h1")
        slow = threading.Thread(
            target=m.mirror,
            args=({"configurable": {"thread_id": "slow"}}, _ckpt(human)),
        )
        slow.start()
        assert entered.wait(timeout=5)

        fast = threading.Thread(
            target=m.mirror,
            args=({"configurable": {"thread_id": "fast"}}, _ckpt(human)),
        )
        fast.start()
        fast.join(timeout=2)
        try:
            assert not fast.is_alive(), "fast session blocked behind slow one"
            assert len(mirror_store["fast"].items) == 1
        finally:
            release.set()
            slow.join(timeout=5)
            fast.join(timeout=5)
        assert len(mirror_store["slow"].items) == 1


class TestMemoryCallerIdentity:
    """Regression: per-user memory keyed on ``custom_inputs.configurable.user_id``,
    so any caller could read, write or delete another user's memories."""

    @staticmethod
    def _recall(monkeypatch, *, user_id=None, headers=None, allow=False):
        import dao_ai.tools.session_store as mod
        from dao_ai.state import Context

        tools = {
            t.name: t
            for t in mod.create_agentbricks_memory_tools(
                store="mem-store", allow_client_identity=allow
            ).get_tools()
        }
        runtime = types.SimpleNamespace(
            context=Context(user_id=user_id, headers=headers)
        )
        return tools["recall"].func(query="q", runtime=runtime)

    def test_app_uses_ingress_identity_not_spoofed_user_id(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
        result = self._recall(
            monkeypatch,
            user_id="victim@corp_com",
            headers={"x-forwarded-email": "attacker@corp.com"},
        )
        assert result == "recall:attacker@corp_com"
        assert "victim@corp_com" not in stub_agentkit["actors"]

    def test_app_keys_on_email_not_display_name(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression (found live): Apps sets x-forwarded-preferred-username to
        the display name, which two users can share."""
        monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
        result = self._recall(
            monkeypatch,
            user_id=None,
            headers={
                "x-forwarded-preferred-username": "Pat Smith",
                "x-forwarded-email": "pat.smith@corp.com",
            },
        )
        assert result == "recall:pat_smith@corp_com"

    def test_app_without_identity_headers_is_refused(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod

        monkeypatch.setenv("DATABRICKS_APP_NAME", "app")
        result = self._recall(monkeypatch, user_id="victim@corp_com", headers={})
        assert result == mod.NO_TRUSTED_IDENTITY_MESSAGE
        assert "victim@corp_com" not in stub_agentkit["actors"]

    def test_model_serving_uses_obo_caller(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod

        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        monkeypatch.setattr(mod, "is_in_model_serving", lambda: True)
        monkeypatch.setattr(mod, "_model_serving_caller", lambda: "obo.user@corp.com")
        assert self._recall(monkeypatch, user_id="victim@corp_com") == (
            "recall:obo_user@corp_com"
        )

    def test_model_serving_without_obo_is_refused(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod

        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        monkeypatch.setattr(mod, "is_in_model_serving", lambda: True)
        monkeypatch.setattr(mod, "_model_serving_caller", lambda: None)
        assert (
            self._recall(monkeypatch, user_id="victim@corp_com")
            == mod.NO_TRUSTED_IDENTITY_MESSAGE
        )

    def test_allow_client_identity_opts_in_to_request_user(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod

        monkeypatch.delenv("DATABRICKS_APP_NAME", raising=False)
        monkeypatch.setattr(mod, "is_in_model_serving", lambda: True)
        monkeypatch.setattr(mod, "_model_serving_caller", lambda: None)
        assert (
            self._recall(monkeypatch, user_id="backend-user", allow=True)
            == "recall:backend-user"
        )

    def test_actor_cache_is_bounded(
        self, stub_agentkit, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import dao_ai.tools.session_store as mod
        from dao_ai.state import Context

        monkeypatch.setattr(mod, "_MAX_CACHED_ACTORS", 2)
        memory = mod._PerRequestMemory("mem-store", lambda: "fallback")
        for user in ("u1", "u2", "u3"):
            runtime = types.SimpleNamespace(context=Context(user_id=user))
            memory.call("recall", runtime, query="q")
        assert list(memory._by_actor) == ["u2", "u3"]
