"""Model Serving needs a three-level registered model name, checked up front.

Regression: an example with ``registered_model: {name: deep_agent_subagents}``
(no schema) failed only inside the deploy-agent job, with MLflow's opaque
"Bad model name: please specify all three levels".
"""

from __future__ import annotations

from typing import Any

import pytest

from dao_ai.config import AgentModel, AppConfig, AppModel, InferenceEndpointModel


def _config(registered_model: dict[str, Any] | None) -> AppConfig:
    app: dict[str, Any] = {
        "name": "guard-test",
        "agents": [
            AgentModel(
                name="a",
                description="a",
                model=InferenceEndpointModel(name="databricks-gpt-5-4-mini"),
            )
        ],
    }
    if registered_model is not None:
        app["registered_model"] = registered_model
    return AppConfig(app=AppModel(**app))


@pytest.mark.unit
class TestModelServingGuard:
    def test_schema_qualified_name_passes(self) -> None:
        _config(
            {"name": "m", "schema": {"catalog_name": "c", "schema_name": "s"}}
        ).assert_model_serving_deployable()

    def test_missing_schema_fails_with_fix(self) -> None:
        with pytest.raises(ValueError, match="app.registered_model.schema"):
            _config({"name": "m"}).assert_model_serving_deployable()

    def test_create_agent_checks_before_registering(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from dao_ai.providers import databricks

        called: list[bool] = []
        monkeypatch.setattr(
            databricks.DatabricksProvider,
            "create_agent",
            lambda self, config, development=None: called.append(True),
        )
        monkeypatch.setattr(
            databricks.DatabricksProvider, "__init__", lambda self, **kw: None
        )
        with pytest.raises(ValueError, match="catalog.schema.model"):
            _config({"name": "m"}).create_agent()
        assert called == []
