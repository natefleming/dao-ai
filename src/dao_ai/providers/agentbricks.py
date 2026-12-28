"""Provision Agent Bricks Session/Memory Stores and grant a runtime identity access.

dao-ai configs reference Databricks Agent Bricks stores by name: a Session Store
backs a ``CheckpointerModel.session_store`` checkpointer, and a Memory Store backs
an ``agentbricks_memory`` tool. Neither is an Apps resource type, so the deployed
runtime identity (an App's service principal or a Model Serving endpoint's service
principal) is granted access after deploy, like UC secrets and trace tables.

Mirrors ``agentbricks deploy``: create a referenced store when it does not exist
(opt out per store with ``create_if_missing: false``), then grant the runtime
principal WRITE (which includes READ). A Session Store with a ``memory_pipeline``
also gets a server-side "Dreamer" pipeline distilling its sessions into a Memory
Store. Every step is best-effort: failures are logged with a remediation hint and
never fail the deploy.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from loguru import logger

if TYPE_CHECKING:
    from databricks.sdk import WorkspaceClient

    from dao_ai.config import AppConfig

_NOT_FOUND_CODES: frozenset[str] = frozenset({"RESOURCE_DOES_NOT_EXIST", "NOT_FOUND"})


@dataclass(frozen=True)
class AgentbricksStoreRef:
    """A store a config references, and whether dao-ai may create it."""

    kind: str  # "session" | "memory"
    name: str
    create_if_missing: bool


@dataclass(frozen=True)
class MemoryPipelineSpec:
    """The desired Dreamer pipeline linking a Session Store to a Memory Store."""

    session_store: str
    memory_store: str
    trigger: str
    model: str | None
    instructions: str | None
    display_name: str | None


def collect_memory_pipelines(config: AppConfig) -> list[MemoryPipelineSpec]:
    """Return the memory pipelines ``config`` declares, one per store pair."""
    from pydantic import BaseModel

    from dao_ai.config import SessionStoreModel, value_of

    found: dict[tuple[str, str], MemoryPipelineSpec] = {}
    seen: set[int] = set()

    def _walk(obj: Any) -> None:
        if isinstance(obj, SessionStoreModel):
            pipeline = obj.memory_pipeline
            if pipeline is not None:
                spec = MemoryPipelineSpec(
                    session_store=str(value_of(obj.name)),
                    memory_store=str(value_of(pipeline.memory_store)),
                    trigger=pipeline.trigger,
                    model=pipeline.model,
                    instructions=pipeline.instructions,
                    display_name=pipeline.display_name,
                )
                found.setdefault((spec.session_store, spec.memory_store), spec)
            return
        if isinstance(obj, BaseModel):
            if id(obj) in seen:
                return
            seen.add(id(obj))
            for field_name in getattr(type(obj), "model_fields", {}):
                _walk(getattr(obj, field_name, None))
        elif isinstance(obj, dict):
            for value in obj.values():
                _walk(value)
        elif isinstance(obj, (list, tuple, set)):
            for value in obj:
                _walk(value)

    _walk(config)
    return list(found.values())


def collect_agentbricks_stores(config: AppConfig) -> list[AgentbricksStoreRef]:
    """Return every Session/Memory Store ``config`` references, de-duplicated.

    Walks the parsed config tree (YAML anchors make the same model reachable from
    several places). A memory tool without ``store`` resolves its store from the
    ``AGENT_MEMORY_STORE`` environment variable at runtime, so it is skipped here.
    When the same store is referenced more than once, it is created only if every
    reference allows it.
    """
    from pydantic import BaseModel

    from dao_ai.config import AgentbricksMemoryToolModel, SessionStoreModel, value_of

    found: dict[tuple[str, str], bool] = {}
    seen: set[int] = set()

    def _add(kind: str, name: Any, create_if_missing: bool) -> None:
        resolved: str | None = value_of(name) if name is not None else None
        if not resolved:
            return
        key = (kind, str(resolved))
        found[key] = found.get(key, True) and create_if_missing

    def _walk(obj: Any) -> None:
        if isinstance(obj, SessionStoreModel):
            _add("session", obj.name, obj.create_if_missing)
            if obj.memory_pipeline is not None:
                # The pipeline's destination store follows the session store's
                # create_if_missing; the runtime only needs it if a tool recalls.
                _add("memory", obj.memory_pipeline.memory_store, obj.create_if_missing)
            return
        if isinstance(obj, AgentbricksMemoryToolModel):
            if obj.store is None:
                logger.debug(
                    "agentbricks_memory tool has no store; it resolves "
                    "AGENT_MEMORY_STORE at runtime, so it is not provisioned"
                )
            _add("memory", obj.store, obj.create_if_missing)
            return
        if isinstance(obj, BaseModel):
            if id(obj) in seen:
                return
            seen.add(id(obj))
            for field_name in getattr(type(obj), "model_fields", {}):
                _walk(getattr(obj, field_name, None))
        elif isinstance(obj, dict):
            for value in obj.values():
                _walk(value)
        elif isinstance(obj, (list, tuple, set)):
            for value in obj:
                _walk(value)

    _walk(config)
    return [
        AgentbricksStoreRef(kind=kind, name=name, create_if_missing=create)
        for (kind, name), create in found.items()
    ]


def _is_not_found(exc: Exception) -> bool:
    """Whether a store lookup failed because the store does not exist."""
    return getattr(exc, "error_code", None) in _NOT_FOUND_CODES


def _ensure_store(stores: Any, ref: AgentbricksStoreRef) -> Any | None:
    """Get the store, creating it when absent and allowed. ``None`` = unavailable."""
    try:
        return stores.get(ref.name)
    except Exception as exc:  # noqa: BLE001 - classified below
        if not _is_not_found(exc):
            logger.warning(
                "Could not look up Agent Bricks store; skipping its grant",
                kind=ref.kind,
                store=ref.name,
                error=str(exc),
            )
            return None
    if not ref.create_if_missing:
        logger.warning(
            "Agent Bricks store does not exist and create_if_missing is false; "
            "create it before the agent first uses it",
            kind=ref.kind,
            store=ref.name,
        )
        return None
    try:
        if ref.kind == "session":
            store = stores.create(name=ref.name)
        else:
            store = stores.create(display_name=ref.name)
    except Exception as exc:  # noqa: BLE001 - best-effort provisioning
        if getattr(exc, "error_code", None) == "ALREADY_EXISTS":
            # A concurrent deploy created it between our lookup and create.
            try:
                return stores.get(ref.name)
            except Exception:  # noqa: BLE001 - fall through to the warning
                pass
        logger.warning(
            "Failed to create Agent Bricks store; create it manually",
            kind=ref.kind,
            store=ref.name,
            error=str(exc),
        )
        return None
    logger.info("Created Agent Bricks store", kind=ref.kind, store=ref.name)
    return store


_PIPELINES_PATH = "/api/2.0/agents/memory-pipelines"
_TRIGGERS: dict[str, str] = {
    "manual": "MANUAL_ONLY",
    "scheduled": "SCHEDULED",
    "always-on": "ALWAYS_ON",
}


def _leaf(resource_name: str | None) -> str:
    """``session-stores/foo`` / ``memory-stores/foo`` → ``foo``."""
    return (resource_name or "").rsplit("/", 1)[-1]


def _find_pipeline(w: WorkspaceClient, spec: MemoryPipelineSpec) -> dict | None:
    """Return the existing pipeline linking ``spec``'s two stores, if any."""
    page_token: str | None = None
    while True:
        query: dict[str, Any] = {"page_size": 100}
        if page_token:
            query["page_token"] = page_token
        response: dict = w.api_client.do("GET", _PIPELINES_PATH, query=query) or {}
        for pipeline in response.get("memory_pipelines") or []:
            if (
                _leaf(pipeline.get("session_store")) == spec.session_store
                and _leaf(pipeline.get("memory_store")) == spec.memory_store
            ):
                return pipeline
        page_token = response.get("next_page_token")
        if not page_token:
            return None


def _desired_policy(spec: MemoryPipelineSpec) -> dict[str, str]:
    policy: dict[str, str] = {"trigger": _TRIGGERS[spec.trigger]}
    if spec.model is not None:
        policy["model"] = spec.model
    if spec.instructions is not None:
        policy["instructions"] = spec.instructions
    return policy


def ensure_memory_pipeline(w: WorkspaceClient, spec: MemoryPipelineSpec) -> None:
    """Create the pipeline, or reconcile its policy when it already exists.

    Only the fields the config sets are reconciled; an unset ``model`` or
    ``instructions`` leaves the server's value alone. Best-effort.
    """
    try:
        existing: dict | None = _find_pipeline(w, spec)
        desired: dict[str, str] = _desired_policy(spec)
        if existing is None:
            body: dict[str, Any] = {
                "session_store": f"session-stores/{spec.session_store}",
                "memory_store": f"memory-stores/{spec.memory_store}",
                "dreamer_policy": desired,
            }
            if spec.display_name is not None:
                body["display_name"] = spec.display_name
            created: dict = w.api_client.do("POST", _PIPELINES_PATH, body=body) or {}
            logger.info(
                "Created Agent Bricks memory pipeline",
                pipeline=created.get("name"),
                session_store=spec.session_store,
                memory_store=spec.memory_store,
                trigger=spec.trigger,
            )
            return

        current: dict = existing.get("dreamer_policy") or {}
        changed: dict[str, str] = {
            key: value for key, value in desired.items() if current.get(key) != value
        }
        update: dict[str, Any] = {}
        mask: list[str] = []
        if changed:
            update["dreamer_policy"] = changed
            mask.extend(f"dreamer_policy.{key}" for key in changed)
        if (
            spec.display_name is not None
            and existing.get("display_name") != spec.display_name
        ):
            update["display_name"] = spec.display_name
            mask.append("display_name")
        name: str = existing["name"]
        if not mask:
            logger.debug("Agent Bricks memory pipeline up to date", pipeline=name)
            return
        w.api_client.do(
            "PATCH",
            f"/api/2.0/agents/{name}",
            query={"update_mask": ",".join(mask)},
            body={"name": name, **update},
        )
        logger.info(
            "Updated Agent Bricks memory pipeline",
            pipeline=name,
            fields=mask,
        )
    except Exception as exc:  # noqa: BLE001 - best-effort provisioning
        logger.warning(
            "Failed to provision Agent Bricks memory pipeline — create it with "
            "`agentbricks memory pipeline create` or retry the deploy",
            session_store=spec.session_store,
            memory_store=spec.memory_store,
            error=str(exc),
        )


def provision_agentbricks_stores(
    w: WorkspaceClient, principal: str, config: AppConfig
) -> None:
    """Create referenced Agent Bricks stores and grant ``principal`` WRITE on each.

    ``principal`` is the runtime service principal's application (client) ID.
    The deploying identity must be the store's creator or a workspace admin to
    grant; otherwise the grant is logged and skipped. Declared memory pipelines
    are provisioned after their stores exist.
    """
    refs: list[AgentbricksStoreRef] = collect_agentbricks_stores(config)
    if not refs:
        return

    from databricks_agentkit import AgentKitClient

    client = AgentKitClient(w)
    for ref in refs:
        stores = (
            client.session_stores if ref.kind == "session" else client.memory_stores
        )
        store = _ensure_store(stores, ref)
        if store is None:
            continue
        try:
            store.grant_permission(principal, permission="WRITE")
        except Exception as exc:  # noqa: BLE001 - best-effort grant
            logger.warning(
                "Failed to grant WRITE on Agent Bricks store — the deploying "
                "identity must be the store's creator or a workspace admin; "
                "grant the runtime service principal WRITE manually",
                kind=ref.kind,
                store=ref.name,
                principal=principal,
                error=str(exc),
            )
            continue
        logger.info(
            "Granted WRITE on Agent Bricks store",
            kind=ref.kind,
            store=ref.name,
            principal=principal,
        )

    for spec in collect_memory_pipelines(config):
        ensure_memory_pipeline(w, spec)
