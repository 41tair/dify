import pytest

from runtime_contracts.generation import InvokeFrom


@pytest.mark.parametrize(
    ("channel", "source"),
    [
        ("service-api", "api"),
        ("openapi", "openapi"),
        ("web-app", "web_app"),
        ("trigger", "trigger"),
        ("explore", "explore_app"),
        ("debugger", "dev"),
        ("published", "dev"),
        ("validation", "dev"),
    ],
)
def test_generation_source(channel: str, source: str) -> None:
    """Every persisted channel must retain its reporting source."""
    assert InvokeFrom.value_of(channel).to_source() == source


def test_runs_as_account_only_for_console_contexts() -> None:
    # Console contexts (studio debugger / explore) run as the signed-in Account.
    assert InvokeFrom.DEBUGGER.runs_as_account() is True
    assert InvokeFrom.EXPLORE.runs_as_account() is True
    # Everything else is attributed to an end user.
    for invoke_from in (
        InvokeFrom.WEB_APP,
        InvokeFrom.SERVICE_API,
        InvokeFrom.OPENAPI,
        InvokeFrom.TRIGGER,
        InvokeFrom.PUBLISHED_PIPELINE,
        InvokeFrom.VALIDATION,
    ):
        assert invoke_from.runs_as_account() is False
