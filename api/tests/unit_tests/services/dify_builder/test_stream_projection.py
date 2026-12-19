import json

from domain.dify_builder.contract import Phase, RunStatus, SessionView
from domain.dify_builder.state import PcState
from services.dify_builder import stream
from services.dify_builder.service import _run_status


def test_session_view_to_dict_projects_only_browser_fields() -> None:
    view = SessionView(
        session_id="s1",
        app_id="a1",
        version=3,
        state="fix.await_verify",
        canvas_read_only=False,
        run_status=RunStatus.WAITING_INPUT,
        interrupted=False,
        conversation_last_seq=7,
    )
    d = stream.session_view_to_dict(view)
    assert d == {
        "session_id": "s1",
        "version": 3,
        "reply_language": "",
        "canvas_read_only": False,
        "run_status": "waiting_input",
        "command_pending": False,
        "interrupted": False,
        "conversation_last_seq": 7,
        "last_command_id": "",
        "task_id": "",
        "task_status": "active",
        "task_summaries": [],
        "conversation_cleared": False,
        "lifecycle_settlement": None,
        "pending_fix_context": None,
        "phase": "understand",
        "actions": [],
    }


def test_public_session_projection_exposes_decision_and_strips_internal_revision_fields() -> None:
    decision = {
        "title": "What should Builder do next?",
        "description": "Choose one option to continue.",
        "options": [
            {
                "id": "approve_plan",
                "label": "Approve plan",
                "kind": "primary",
                "is_default": True,
            }
        ],
        "submit": {"id": "confirm", "label": "Submit", "kind": "primary"},
        "default_option_id": "approve_plan",
    }
    projected = stream._public_session_view(
        {
            "session_id": "s1",
            "app_id": "a1",
            "version": 4,
            "reply_language": "ja",
            "state": "build.goal_analysis",
            "entry_mode": "build",
            "canvas_read_only": False,
            "run_status": "waiting_input",
            "interrupted": False,
            "conversation_last_seq": 8,
            "phase": "clarify",
            "actions": [
                {
                    "id": "submit_requirements",
                    "label": "Submit",
                    "kind": "primary",
                    "next_state": "build.resources",
                    "canvas_event": "graph_changed",
                }
            ],
            "active_interaction": {
                "action_id": "submit_requirements",
                "card": {"seq": 8, "kind": "form", "payload": {}},
                "valid_at_version": 4,
            },
            "app_revision": {"observed": "old", "current": "new", "conflicted": True},
            "decision": decision,
            "checkpoint": {"id": "checkpoint-1"},
        },
        include_last_command_id=False,
    )

    assert projected == {
        "session_id": "s1",
        "version": 4,
        "reply_language": "ja",
        "canvas_read_only": False,
        "run_status": "waiting_input",
        "command_pending": False,
        "interrupted": False,
        "conversation_last_seq": 8,
        "phase": "clarify",
        "actions": [{"id": "submit_requirements", "label": "Submit", "kind": "primary"}],
        "active_interaction": {
            "action_id": "submit_requirements",
            "card_seq": 8,
            "valid_at_version": 4,
        },
        "app_revision": {"current": "new", "conflicted": True},
        "decision": decision,
    }


def test_settled_command_finished_sse_exposes_reply_language() -> None:
    view: dict[str, object] = {
        "session_id": "s1",
        "version": 3,
        "reply_language": "zh-Hans",
        "run_status": "waiting_input",
        "phase": "clarify",
        "actions": [],
    }

    frames = list(
        stream.stream_advance_frames(
            view,
            None,
            False,
            emit_command_started=False,
            emit_command_finished_when_settled=True,
            command_id="command-1",
        )
    )

    event = json.loads(frames[0].split("data: ", 1)[1])
    assert event["event"] == "command_finished"
    assert event["data"]["reply_language"] == "zh-Hans"
    assert event["data"]["command_id"] == "command-1"


def test_session_view_public_projection_excludes_engine_state() -> None:
    fix_session_view = SessionView(
        session_id="s1",
        app_id="a1",
        version=1,
        state="fix.diagnose",
        canvas_read_only=True,
        run_status=RunStatus.PROCESSING,
        interrupted=False,
        conversation_last_seq=-1,
    )
    d = stream.session_view_to_dict(fix_session_view)
    assert d["phase"] in {p.value for p in Phase}
    assert isinstance(d["actions"], list)
    assert {"app_id", "state", "entry_mode", "decision", "checkpoint"}.isdisjoint(d)


def test_run_status_terminal_states() -> None:
    """Regression for the reviewer-found defect: PcState.BUILD_COMPLETE and
    PcState.EDIT_COMPLETE are terminal (spec §7.1/§7.2, run_status: complete)
    but are absent from both _WORKING and _WAITING and aren't SUCCESS/FAILED
    -- _run_status must special-case is_terminal() before the waiting/working
    checks, or these fall through to PROCESSING."""
    assert _run_status(PcState.SUCCESS) == RunStatus.COMPLETE
    assert _run_status(PcState.FAILED) == RunStatus.FAILED
    assert _run_status(PcState.BUILD_COMPLETE) == RunStatus.COMPLETE
    assert _run_status(PcState.EDIT_PUBLISH) == RunStatus.PROCESSING
    assert _run_status(PcState.EDIT_COMPLETE) == RunStatus.COMPLETE
    assert _run_status(PcState.FIX_DIAGNOSE) == RunStatus.PROCESSING  # working
    assert _run_status(PcState.FIX_AWAIT_DECISION) == RunStatus.WAITING_CONFIRMATION
