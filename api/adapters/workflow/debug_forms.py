"""Render and submit editor-only HITL forms against a detached draft."""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from adapters.human_input_runtime import (
    apply_dify_debug_email_recipient,
    resolve_form_input_options,
)
from core.workflow.human_input_adapter import (
    DeliveryChannelConfig,
    adapt_human_input_node_data_for_graph,
    parse_human_input_delivery_methods,
)
from core.workflow.nodes.human_input.callback import (
    DifyHITLCallback,
    render_form_content_before_submission,
    resolve_default_values,
)
from core.workflow.nodes.human_input.entities import HumanInputNodeData
from core.workflow.nodes.human_input.pause_reason import HumanInputRequired
from core.workflow.system_variables import (
    build_bootstrap_variables,
    default_system_variables,
)
from core.workflow.variable_pool_initializer import add_variables_to_pool
from core.workflow.workflow_entry import WorkflowEntry
from domain.human_input.enums import HumanInputFormKind
from graphon.entities.graph_config import NodeConfigDict
from graphon.nodes import BuiltinNodeTypes
from graphon.runtime import VariablePool
from graphon.variable_loader import load_into_variable_pool
from models import Account
from models.model import App
from models.workflow import (
    Workflow,
)
from repositories.workflow.human_input.runtime_forms import FormCreateParams, HumanInputFormRepositoryImpl
from services.file_adapters import build_file_service
from services.human_input_delivery_test_service import (
    DeliveryTestContext,
    DeliveryTestEmailRecipient,
    DeliveryTestError,
    DeliveryTestUnsupportedError,
    HumanInputDeliveryTestService,
)
from services.human_input_service import HumanInputService
from services.workflow.debug import DeliveryTest, FormSubmission
from services.workflow_draft_variable_service import DraftVariableSaver, DraftVarLoader, WorkflowDraftVariableService
from services.workflow_node_variables import get_human_input_form_variable_mapping


@dataclass(frozen=True, slots=True)
class DebugForms:
    sessions: sessionmaker[Session]
    delivery: HumanInputDeliveryTestService

    def run(
        self,
        app_model: App,
        account: Account,
        draft_workflow: Workflow,
        node_id: str,
        inputs: Mapping[str, Any],
        action: FormSubmission | DeliveryTest | None,
    ) -> Mapping[str, Any]:
        """Resolve draft options before preview, test delivery or validation. Reject invalid choices before saving."""
        node_config = draft_workflow.get_node_config_by_id(node_id)
        if node_config["data"].type != BuiltinNodeTypes.HUMAN_INPUT:
            raise ValueError("Node type must be human-input.")
        node_data = HumanInputNodeData.model_validate(
            adapt_human_input_node_data_for_graph(node_config["data"]), from_attributes=True
        )
        method = None
        if isinstance(action, DeliveryTest):
            method = next(
                (item for item in parse_human_input_delivery_methods(node_data) if str(item.id) == action.method_id),
                None,
            )
            if method is None:
                raise ValueError("Delivery method not found.")
            method = apply_dify_debug_email_recipient(method, enabled=True, actor_id=account.id)
        variable_pool = self._build_human_input_variable_pool(
            node_data=node_data,
            app_model=app_model,
            workflow=draft_workflow,
            node_config=node_config,
            manual_inputs=inputs,
            user_id=account.id,
        )
        try:
            resolved_inputs = resolve_form_input_options(node_data.inputs, variable_pool=variable_pool)
        except TypeError as error:
            raise ValueError("Select options must be a list of strings.") from error
        node_data = node_data.model_copy(update={"inputs": resolved_inputs})
        normalized_form_inputs: Mapping[str, Any] = {}
        if isinstance(action, FormSubmission):
            normalized_form_inputs = HumanInputService.validate_and_normalize_submission(
                tenant_id=app_model.tenant_id,
                form_definition=node_data,
                selected_action_id=action.action,
                form_data=action.form_inputs,
            )
        rendered_content = render_form_content_before_submission(node_data, variable_pool=variable_pool)
        if method is not None:
            self._deliver(app_model, node_id, node_data, method, rendered_content, variable_pool)
            return {}
        if not isinstance(action, FormSubmission):
            return HumanInputRequired(
                form_id=node_id,
                form_content=rendered_content,
                inputs=node_data.inputs,
                actions=node_data.user_actions,
                node_id=node_id,
                node_title=node_data.title,
                resolved_default_values=resolve_default_values(node_data, variable_pool=variable_pool),
            ).model_dump(mode="json")
        selected_action = next(
            (user_action for user_action in node_data.user_actions if user_action.id == action.action),
            None,
        )
        outputs: dict[str, Any] = dict(normalized_form_inputs)
        outputs["__action_id"] = action.action
        outputs["__action_value"] = selected_action.title if selected_action else ""
        outputs["__rendered_content"] = DifyHITLCallback.render_form_content_with_outputs(
            form_content=rendered_content,
            outputs=outputs,
            field_names=node_data.outputs_field_names(),
            form_inputs=node_data.inputs,
        )

        enclosing_node_type_and_id = draft_workflow.get_enclosing_node_type_and_id(node_config)
        enclosing_node_id = enclosing_node_type_and_id[1] if enclosing_node_type_and_id else None
        draft_variable_sessions = self.sessions
        file_creator = build_file_service(session_factory=draft_variable_sessions)
        with draft_variable_sessions.begin() as session:
            draft_var_saver = DraftVariableSaver(
                session=session,
                tenant_id=app_model.tenant_id,
                app_id=app_model.id,
                node_id=node_id,
                node_type=BuiltinNodeTypes.HUMAN_INPUT,
                node_execution_id=str(uuid.uuid4()),
                user=account,
                files=file_creator,
                enclosing_node_id=enclosing_node_id,
            )
            draft_var_saver.save(outputs=outputs, process_data={})

        return outputs

    def _deliver(
        self,
        app: App,
        node_id: str,
        node_data: HumanInputNodeData,
        method: DeliveryChannelConfig,
        rendered_content: str,
        variable_pool: VariablePool,
    ) -> None:
        """Send a test only after saving its form, retaining the existing unsupported-method diagnostic."""
        repo = HumanInputFormRepositoryImpl(tenant_id=app.tenant_id, app_id=app.id, sessions=self.sessions)
        form = repo.create_form(
            FormCreateParams(
                workflow_execution_id=None,
                node_id=node_id,
                form_config=node_data,
                rendered_content=rendered_content,
                delivery_methods=[method],
                display_in_ui=False,
                resolved_default_values=resolve_default_values(node_data, variable_pool=variable_pool),
                form_kind=HumanInputFormKind.DELIVERY_TEST,
            )
        )
        context = DeliveryTestContext(
            tenant_id=app.tenant_id,
            app_id=app.id,
            node_id=node_id,
            node_title=node_data.title,
            rendered_content=rendered_content,
            template_vars={"form_id": form.id},
            recipients=[
                DeliveryTestEmailRecipient(email=email, form_token=token) for email, token in form.email_targets()
            ],
            variable_pool=variable_pool,
        )
        try:
            self.delivery.send_test(context=context, method=method)
        except DeliveryTestUnsupportedError as exc:
            raise ValueError("Delivery method does not support test send.") from exc
        except DeliveryTestError as exc:
            raise ValueError(str(exc)) from exc

    def _build_human_input_variable_pool(
        self,
        node_data: HumanInputNodeData,
        *,
        app_model: App,
        workflow: Workflow,
        node_config: NodeConfigDict,
        manual_inputs: Mapping[str, Any],
        user_id: str,
    ) -> VariablePool:
        """Pre-fill defaults in a short write, then resolve only variables used by the captured form."""
        with self.sessions(expire_on_commit=False) as session, session.begin():
            engine = session.get_bind().engine
            draft_var_srv = WorkflowDraftVariableService(session)
            draft_var_srv.prefill_conversation_variable_default_values(workflow, user_id=user_id)

        variable_pool = VariablePool()
        add_variables_to_pool(
            variable_pool,
            build_bootstrap_variables(
                system_variables=default_system_variables(),
                environment_variables=workflow.environment_variables,
            ),
        )

        variable_loader = DraftVarLoader(
            engine=engine,
            app_id=app_model.id,
            tenant_id=app_model.tenant_id,
            user_id=user_id,
        )
        variable_mapping = get_human_input_form_variable_mapping(node_config["id"], node_data)
        normalized_user_inputs: dict[str, Any] = dict(manual_inputs)

        load_into_variable_pool(
            variable_loader=variable_loader,
            variable_pool=variable_pool,
            variable_mapping=variable_mapping,
            user_inputs=normalized_user_inputs,
        )
        WorkflowEntry.mapping_user_inputs_to_variable_pool(
            variable_mapping=variable_mapping,
            user_inputs=normalized_user_inputs,
            variable_pool=variable_pool,
            tenant_id=app_model.tenant_id,
        )

        return variable_pool
