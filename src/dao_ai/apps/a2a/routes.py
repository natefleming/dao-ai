"""Mount A2A protocol routes onto an existing FastAPI app.

This module exposes the single public entry point
:func:`mount_a2a_routes`, which is called from
:mod:`dao_ai.apps.server` after the background Responses routes have
been mounted. It is a no-op when ``config.app.a2a.enabled`` is False, so
opting out is one config line.

The routes added are:

* ``GET  /.well-known/agent-card.json`` — public Agent Card.
* ``POST /a2a``                          — A2A JSON-RPC 2.0 entrypoint.
  Accepts both protocol 1.0 methods (``SendMessage``, ...) and protocol
  0.3 methods (``message/send``, ...) on the same endpoint.

The a2a-sdk route factories (``create_agent_card_routes`` /
``create_jsonrpc_routes``) do the heavy lifting; we plug in our
:class:`A2AAgentExecutor`, :class:`TaskStore`, and the derived Agent Card.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from a2a.auth.user import UnauthenticatedUser, User
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import (
    DefaultServerCallContextBuilder,
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
)
from loguru import logger

from dao_ai.apps.a2a.agent_card import (
    DEFAULT_A2A_RPC_PATH,
    DEFAULT_AGENT_CARD_PATH,
    build_agent_card,
    effective_a2a,
)
from dao_ai.apps.a2a.executor import A2AAgentExecutor
from dao_ai.apps.a2a.task_store import build_task_store
from dao_ai.models import resolve_caller_identity_from_headers

if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.requests import Request

    from dao_ai.config import AppConfig


class _IngressUser(User):
    """A caller identified by the Databricks Apps ingress proxy."""

    def __init__(self, user_name: str) -> None:
        self._user_name = user_name

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._user_name


class IngressContextBuilder(DefaultServerCallContextBuilder):
    """Build the A2A caller from the Apps ingress identity headers.

    The Databricks Apps proxy authenticates every request and sets
    ``x-forwarded-preferred-username`` / ``x-forwarded-email`` itself, so the
    headers are trusted there. The task store scopes tasks by this user.
    Outside Apps the headers are client-supplied, so callers stay
    unauthenticated and share one scope.
    """

    def build_user(self, request: "Request") -> User:
        if os.getenv("DATABRICKS_APP_NAME"):
            user_name = resolve_caller_identity_from_headers(dict(request.headers))
            if user_name:
                return _IngressUser(user_name)
        return UnauthenticatedUser()


def mount_a2a_routes(app: "FastAPI", config: "AppConfig") -> bool:
    """Mount the A2A discovery + JSON-RPC routes onto ``app``.

    Honors the ``app.a2a.enabled`` opt-out: when False, this is a no-op
    and returns ``False``. Otherwise wires the executor, task store, and
    Agent Card, and returns ``True``.

    Idempotency: a2a-sdk's ``add_a2a_routes_to_fastapi`` registers concrete paths
    and will collide if called twice. Callers should call this once at
    app startup.
    """
    a2a = effective_a2a(config)
    if not a2a.enabled:
        logger.info("A2A routes disabled via app.a2a.enabled=false")
        return False

    agent_card = build_agent_card(config)
    executor = A2AAgentExecutor(config)
    task_store = build_task_store(config)
    handler = DefaultRequestHandler(
        agent_executor=executor,
        task_store=task_store,
        agent_card=agent_card,
    )

    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(
            agent_card, card_url=DEFAULT_AGENT_CARD_PATH
        ),
        jsonrpc_routes=create_jsonrpc_routes(
            handler,
            rpc_url=DEFAULT_A2A_RPC_PATH,
            context_builder=IngressContextBuilder(),
            enable_v0_3_compat=True,
        ),
    )

    logger.success(
        "A2A routes mounted",
        agent_card_url=DEFAULT_AGENT_CARD_PATH,
        rpc_url=DEFAULT_A2A_RPC_PATH,
        skills_count=len(agent_card.skills),
        task_store_type=type(task_store).__name__,
        security_schemes=list((agent_card.security_schemes or {}).keys()),
    )
    return True
