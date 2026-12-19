import uuid

import pytest
from pytest_mock import MockerFixture
from sqlalchemy.orm import Session

from adapters.app.model_config import validate_agent_mode_and_set_defaults
from enums.agent import PlanningStrategy


class TestValidateAgentModeAndSetDefaults:
    def test_defaults_when_missing(self, unbound_session: Session) -> None:
        config: dict[str, object] = {}
        updated, keys = validate_agent_mode_and_set_defaults("tenant", config, unbound_session)
        assert "agent_mode" in updated
        assert updated["agent_mode"]["enabled"] is False
        assert updated["agent_mode"]["tools"] == []
        assert keys == ["agent_mode"]

    @pytest.mark.parametrize(
        "agent_mode",
        ["invalid", 123],
    )
    def test_agent_mode_type_validation(self, unbound_session: Session, agent_mode: str | int) -> None:
        with pytest.raises(ValueError, match="agent_mode must be of object type"):
            validate_agent_mode_and_set_defaults("tenant", {"agent_mode": agent_mode}, unbound_session)

    def test_agent_mode_empty_list_defaults(self, unbound_session: Session) -> None:
        config: dict[str, object] = {"agent_mode": []}
        updated, _ = validate_agent_mode_and_set_defaults("tenant", config, unbound_session)
        assert updated["agent_mode"]["enabled"] is False
        assert updated["agent_mode"]["tools"] == []

    def test_enabled_must_be_bool(self, unbound_session: Session) -> None:
        with pytest.raises(ValueError, match="enabled in agent_mode must be of boolean type"):
            validate_agent_mode_and_set_defaults("tenant", {"agent_mode": {"enabled": "yes"}}, unbound_session)

    def test_strategy_must_be_valid(self, unbound_session: Session) -> None:
        with pytest.raises(ValueError, match="strategy in agent_mode must be in the specified strategy list"):
            validate_agent_mode_and_set_defaults(
                "tenant", {"agent_mode": {"enabled": True, "strategy": "invalid"}}, unbound_session
            )

    def test_tools_must_be_list(self, unbound_session: Session) -> None:
        with pytest.raises(ValueError, match="tools in agent_mode must be a list of objects"):
            validate_agent_mode_and_set_defaults(
                "tenant", {"agent_mode": {"enabled": True, "tools": "not-list"}}, unbound_session
            )

    def test_old_tool_dataset_requires_id(self, unbound_session: Session) -> None:
        with pytest.raises(ValueError, match="id is required in dataset"):
            validate_agent_mode_and_set_defaults(
                "tenant", {"agent_mode": {"enabled": True, "tools": [{"dataset": {"enabled": True}}]}}, unbound_session
            )

    def test_old_tool_dataset_id_must_be_uuid(self, unbound_session: Session) -> None:
        with pytest.raises(ValueError, match="id in dataset must be of UUID type"):
            validate_agent_mode_and_set_defaults(
                "tenant",
                {"agent_mode": {"enabled": True, "tools": [{"dataset": {"enabled": True, "id": "bad"}}]}},
                unbound_session,
            )

    def test_old_tool_dataset_id_not_exists(self, unbound_session: Session, mocker: MockerFixture) -> None:
        mocker.patch(
            "adapters.app.model_config.DatasetConfigManager.is_dataset_exists",
            return_value=False,
        )
        dataset_id = str(uuid.uuid4())
        with pytest.raises(ValueError, match="Dataset ID does not exist, please check your permission\\."):
            validate_agent_mode_and_set_defaults(
                "tenant",
                {"agent_mode": {"enabled": True, "tools": [{"dataset": {"enabled": True, "id": dataset_id}}]}},
                unbound_session,
            )

    def test_old_tool_enabled_must_be_bool(self, unbound_session: Session) -> None:
        with pytest.raises(ValueError, match="enabled in agent_mode\\.tools must be of boolean type"):
            validate_agent_mode_and_set_defaults(
                "tenant",
                {"agent_mode": {"enabled": True, "tools": [{"dataset": {"enabled": "yes", "id": str(uuid.uuid4())}}]}},
                unbound_session,
            )

    @pytest.mark.parametrize("missing_key", ["provider_type", "provider_id", "tool_name", "tool_parameters"])
    def test_new_style_tool_requires_fields(self, unbound_session: Session, missing_key: str) -> None:
        tool = {"enabled": True, "provider_type": "type", "provider_id": "id", "tool_name": "tool"}
        tool.pop(missing_key, None)
        with pytest.raises(
            ValueError,
            match=(
                "(?:provider_id is required in agent_mode\\.tools|provider_type is "
                "required in agent_mode\\.tools|tool_name is required in "
                "agent_mode\\.tools|tool_parameters is required in agent_mode\\.tools)"
            ),
        ):
            validate_agent_mode_and_set_defaults(
                "tenant", {"agent_mode": {"enabled": True, "tools": [tool]}}, unbound_session
            )

    def test_valid_old_and_new_style_tools(self, unbound_session: Session, mocker: MockerFixture) -> None:
        mocker.patch(
            "adapters.app.model_config.DatasetConfigManager.is_dataset_exists",
            return_value=True,
        )
        dataset_id = str(uuid.uuid4())
        config: dict[str, object] = {
            "agent_mode": {
                "enabled": True,
                "strategy": PlanningStrategy.ROUTER.value,
                "tools": [
                    {"dataset": {"id": dataset_id}},
                    {
                        "provider_type": "builtin",
                        "provider_id": "p1",
                        "tool_name": "tool",
                        "tool_parameters": {},
                    },
                ],
            }
        }

        updated, _ = validate_agent_mode_and_set_defaults("tenant", config, unbound_session)
        assert updated["agent_mode"]["tools"][0]["dataset"]["enabled"] is False
        assert updated["agent_mode"]["tools"][1]["enabled"] is False

    @pytest.mark.parametrize(
        "tool",
        [
            pytest.param({}, id="empty-object"),
            pytest.param(None, id="null"),
            pytest.param(False, id="boolean"),
            pytest.param(0, id="number"),
            pytest.param("", id="empty-string"),
            pytest.param("tool", id="string"),
            pytest.param([], id="empty-list"),
            pytest.param(["tool"], id="list"),
        ],
    )
    def test_tool_entries_must_be_non_empty_objects(self, unbound_session: Session, tool: object) -> None:
        config = {
            "agent_mode": {
                "enabled": True,
                "strategy": PlanningStrategy.ROUTER.value,
                "tools": [tool],
            }
        }
        with pytest.raises(ValueError, match=r"Each item in agent_mode\.tools must be a non-empty object"):
            validate_agent_mode_and_set_defaults("tenant", config, unbound_session)
