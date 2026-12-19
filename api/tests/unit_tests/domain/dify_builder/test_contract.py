"""Builder domain contracts for post-canvas actions and verification cards."""

import pytest

from domain.dify_builder.contract import TestResultCard, post_canvas_action_id


@pytest.mark.parametrize(
    ("state", "action_kind", "completed_state", "available_action_ids", "expected"),
    [
        ("build.await_repair", "approve_plan", "build.execution", ["run_test", "revert"], "run_test"),
        ("edit.await_repair", "approve_plan", "edit.apply_changes", ["run_affected_tests"], "run_affected_tests"),
        ("build.await_repair", "approve_repair", "build.execution", ["run_test"], "run_test"),
        ("edit.await_repair", "approve_repair", "edit.apply_changes", ["run_affected_tests"], "run_affected_tests"),
        ("fix.await_approval", "approve_repair", "fix.await_verify", ["run_validation"], None),
        ("build.await_repair", "cancel", "build.execution", ["run_test"], None),
        ("build.await_repair", "approve_repair", "build.await_repair", ["keep_draft", "revert"], None),
        ("edit.await_repair", "approve_repair", "edit.await_repair", ["keep_draft", "revert"], None),
        ("build.await_repair", "approve_repair", "build.await_repair", ["run_test"], None),
        ("edit.await_repair", "approve_repair", "edit.await_repair", ["run_affected_tests"], None),
        ("build.await_repair", "approve_repair", "build.execution", [], None),
        ("edit.await_repair", "approve_repair", "edit.apply_changes", ["recovery_continue", "restart"], None),
        ("build.await_repair", "approve_repair", "build.execution", ["check_recovery"], None),
        ("build.plan_approval", "approve_repair", "build.execution", ["run_test"], None),
    ],
)
def test_post_canvas_action_requires_an_applied_transition_and_available_follow_up(
    state: str,
    action_kind: str,
    completed_state: str,
    available_action_ids: list[str],
    expected: str | None,
) -> None:
    assert (
        post_canvas_action_id(
            state, action_kind, completed_state=completed_state, available_action_ids=available_action_ids
        )
        == expected
    )


def test_verification_card_schema_preserves_terminal_null_and_absence() -> None:
    from pydantic import TypeAdapter

    adapter = TypeAdapter(TestResultCard)
    absent = adapter.validate_python({"status": "succeeded"})
    present = adapter.validate_python(
        {
            "status": "succeeded",
            "outcome": "execution_succeeded_needs_review",
            "terminal_outputs": {"result": None, "zero": 0, "false": False, "array": [], "object": {}},
            "executed_node_ids": ["end"],
            "review_note": "Other paths and goal acceptance were not verified.",
        }
    )
    assert adapter.dump_python(absent)["terminal_outputs"] is None
    assert adapter.dump_python(present)["terminal_outputs"] == {
        "result": None,
        "zero": 0,
        "false": False,
        "array": [],
        "object": {},
    }
    assert "outcome" in adapter.json_schema()["properties"]
