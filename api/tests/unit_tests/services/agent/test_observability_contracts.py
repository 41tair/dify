"""Structured and legacy Agent log source selectors."""

import pytest

from runtime_contracts.generation import InvokeFrom
from services.agent.observability_contracts import resolve_source, resolve_source_filter, resolve_source_filters


def test_resolve_source_accepts_frontend_aliases() -> None:
    assert resolve_source(None) is None
    assert resolve_source("all") is None
    assert resolve_source("console") == InvokeFrom.EXPLORE
    assert resolve_source("api") == InvokeFrom.SERVICE_API
    assert resolve_source("web_app") == InvokeFrom.WEB_APP

    with pytest.raises(ValueError, match="Unsupported source"):
        resolve_source("unknown")


def test_resolve_source_filter_accepts_structured_sources() -> None:
    assert resolve_source_filter(None).kind == "all"
    assert resolve_source_filter("webapp").kind == "webapp"
    assert resolve_source_filter("webapp:app-1").app_id == "app-1"

    workflow_app_filter = resolve_source_filter("workflow:app-2")
    assert workflow_app_filter.kind == "workflow"
    assert workflow_app_filter.app_id == "app-2"
    assert workflow_app_filter.workflow_id is None

    workflow_filter = resolve_source_filter("workflow:app-2:workflow-1:v1:node-1")
    assert workflow_filter.kind == "workflow"
    assert workflow_filter.app_id == "app-2"
    assert workflow_filter.workflow_id == "workflow-1"
    assert workflow_filter.workflow_version == "v1"
    assert workflow_filter.node_id == "node-1"

    timestamp_version_filter = resolve_source_filter("workflow:app-2:workflow-1:2026-07-06 02:17:12.910515:node-1")
    assert timestamp_version_filter.workflow_version == "2026-07-06 02:17:12.910515"
    assert timestamp_version_filter.node_id == "node-1"

    legacy_filter = resolve_source_filter("console")
    assert legacy_filter.kind == "webapp"
    assert legacy_filter.invoke_from == InvokeFrom.EXPLORE

    with pytest.raises(ValueError, match="Unsupported source"):
        resolve_source_filter("workflow:")
    with pytest.raises(ValueError, match="Unsupported source"):
        resolve_source_filter("workflow:app-2:incomplete")


def test_resolve_source_filters_accepts_multiple_structured_sources() -> None:
    filters = resolve_source_filters(("webapp:app-1", "workflow:app-2:workflow-1:v1:node-1"))

    assert [source_filter.kind for source_filter in filters] == ["webapp", "workflow"]
    assert filters[0].app_id == "app-1"
    assert filters[1].node_id == "node-1"
    assert resolve_source_filters(())[0].kind == "all"
    assert resolve_source_filters(("all", "webapp:app-1"))[0].kind == "all"


@pytest.mark.parametrize("invalid", ["webapp:", "webapp:app:other", "workflow:app:workflow::node"])
def test_malformed_source_fails_unless_selection_is_already_unrestricted(invalid: str) -> None:
    with pytest.raises(ValueError, match="Unsupported source"):
        resolve_source_filters(("webapp", invalid))
    assert resolve_source_filters(("webapp", "all", invalid)) == resolve_source_filters(())
