"""Check the plugin runtime transaction around framing, before deferred message consumption."""

from typing import override

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool

from core.tools.__base.tool import Tool
from core.tools.__base.tool_runtime import ToolRuntime
from core.tools.entities.tool_entities import ToolEntity, ToolIdentity, ToolInvokeMessage
from core.tools.tool_manager import ToolManager
from enums.tool import ToolProviderType
from extensions.ext_application_services import ApplicationServices
from models.model import EndUser
from runtime_contracts.i18n import I18nObject
from runtime_contracts.tools.parameters import ToolParameter
from tests.helpers.unit.model_factories import make_end_user


class _WritingTool(Tool):
    @override
    def tool_provider_type(self) -> ToolProviderType:
        return ToolProviderType.BUILT_IN

    @override
    def _invoke(
        self,
        session: Session,
        user_id: str,
        tool_parameters: dict[str, object],
        conversation_id: str | None = None,
        app_id: str | None = None,
        message_id: str | None = None,
    ) -> ToolInvokeMessage:
        session.add(make_end_user(end_user_id=user_id))
        session.flush()
        return self.create_text_message("ok")


@pytest.mark.parametrize("fail_framing", [True, False])
def test_tool_transaction_ends_before_stream(
    application_service_graph: ApplicationServices,
    sqlite_engine: Engine,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    fail_framing: bool,
) -> None:
    pool = sqlite_engine.pool
    assert isinstance(pool, QueuePool)
    identity = ToolIdentity(author="author", name="write", label=I18nObject(en_US="write"), provider="local")
    parameters = [
        ToolParameter.get_simple_instance(
            name=name, llm_description=name, typ=ToolParameter.ToolParameterType.STRING, required=False
        )
        for name in ("form", "llm")
    ]
    parameters[0].form = ToolParameter.ToolParameterForm.FORM
    parameters[1].form = ToolParameter.ToolParameterForm.LLM
    tool = _WritingTool(
        entity=ToolEntity(identity=identity, parameters=parameters), runtime=ToolRuntime(tenant_id="tenant-1")
    )

    def runtime(*_args: object, **kwargs: object) -> Tool:
        assert pool.checkedout() == 0
        assert kwargs["user_id"] == "end-user"
        assert kwargs["tenant_id"] == "tenant-1"
        assert kwargs["provider_type"] is ToolProviderType.BUILT_IN
        return tool

    monkeypatch.setattr(ToolManager, "get_tool_runtime", runtime)
    invocation = application_service_graph.plugin_bridge.tools.invoke_tool(
        tenant_id="tenant-1",
        user_id="end-user",
        tool_type="builtin",
        provider="local",
        tool_name="write",
        tool_parameters={"form": "saved", "llm": "ignored"},
    )
    if fail_framing:
        with pytest.raises(RuntimeError, match="framing"), invocation:
            raise RuntimeError("framing")
        assert pool.checkedout() == 0
        assert sqlite_session.scalar(select(EndUser)) is None
    else:
        with invocation as messages:
            assert pool.checkedout() == 1
        assert pool.checkedout() == 0
        assert tool.runtime.runtime_parameters == {"form": "saved"}
        assert list(messages) == [tool.create_text_message("ok")]
        assert sqlite_session.scalar(select(EndUser.id)) == "end-user"
