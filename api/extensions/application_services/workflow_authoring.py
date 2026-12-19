"""Wire the production node registry and draft operations without opening a session at startup."""

from collections.abc import Mapping

from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker

from adapters.workflow.authoring import WorkflowDraftOperations
from adapters.workflow.environment_variables import environment_variable_value_type
from adapters.workflow.node_registry import LATEST_VERSION, get_node_type_classes_mapping
from constants import HIDDEN_VALUE
from core.helper.encrypter import full_mask_token
from factories.variable_factory import build_environment_variable_from_mapping
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.workflow.authoring import WorkflowAuthoring
from services.workflow.node_defaults import complete_sub_models, node_data_type
from services.workflow_service import WorkflowService


def _versions() -> Mapping[str, str]:
    return {
        str(node_type): versions[LATEST_VERSION].version()
        for node_type, versions in get_node_type_classes_mapping().items()
    }


def _schema(node_type: str) -> tuple[str, type[BaseModel]] | None:
    node = get_node_type_classes_mapping().get(node_type, {}).get(LATEST_VERSION)
    if node is None:
        return None
    return node.version(), node_data_type(node_type, node)


def build_workflow_authoring(
    sessions: sessionmaker[Session], workflow: WorkflowService, retrieval: KnowledgeRetriever
) -> WorkflowAuthoring:
    """Use the runtime schema and configured defaults for exactly the latest node version."""

    drafts = WorkflowDraftOperations(sessions, workflow, retrieval)
    return WorkflowAuthoring(
        drafts=drafts,
        publish=drafts.publish,
        versions=_versions,
        schema_for=_schema,
        defaults_for=workflow.get_default_block_config,
        complete=complete_sub_models,
        secret_mask=full_mask_token(),
        hidden_value=HIDDEN_VALUE,
        value_type=environment_variable_value_type,
        build_variable=build_environment_variable_from_mapping,
    )
