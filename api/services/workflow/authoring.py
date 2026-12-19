"""Workflow editor operations over admitted app identities and detached node data."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from pydantic import BaseModel

from graphon.variables import SecretVariable, VariableBase
from graphon.variables.exc import VariableError
from machinery.context import AppRequestContext
from services.workflow.environment_variable_patch import merge_environment_variable_patch
from services.workflow.graph_contracts import CONTAINER_NODE_TYPES
from services.workflow.run_queries import WorkflowNodeExecutionTrace


class SecretMaskTypeError(Exception):
    """The reserved mask cannot be saved as a plain value."""


class UnknownMaskedSecretError(Exception):
    """The requested ID does not identify a stored secret."""


class MissingEnvironmentVariableError(Exception):
    """A delete must identify an existing variable."""


class MissingDraftNodeError(Exception):
    """The node does not belong to the current draft."""


@dataclass(frozen=True, slots=True)
class NodeDefinition:
    type: str
    version: str
    schema: dict[str, Any]
    default_config: dict[str, Any]


@dataclass(frozen=True, slots=True)
class EnvironmentValue:
    id: str
    name: str
    description: str
    value_type: str
    value: Any


@dataclass(frozen=True, slots=True)
class PublishedDraft:
    version_id: str
    created_at: datetime
    warning: str | None


@dataclass(frozen=True, slots=True)
class PreparedNode:
    """Run exactly the draft inspected before local files are uploaded."""

    node_type: str
    execute: Callable[[Mapping[str, Any], str], WorkflowNodeExecutionTrace]


type EnvironmentEdit = Callable[[Sequence[VariableBase]], list[VariableBase]]


class DraftOperations(Protocol):
    def environment(self, app: AppRequestContext) -> Sequence[VariableBase]:
        """Read the scoped draft or raise DraftMissingError."""
        ...

    def edit_environment(
        self, app: AppRequestContext, actor_id: str, edit: EnvironmentEdit, *, new_secret: bool = False
    ) -> None:
        """Lock the draft before evaluating edit, then save and commit atomically."""
        ...

    def prepare(self, app: AppRequestContext, actor_id: str, node_id: str) -> PreparedNode:
        """Resolve a node and release the database connection before returning."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class WorkflowAuthoring:
    drafts: DraftOperations
    versions: Callable[[], Mapping[str, str]]
    schema_for: Callable[[str], tuple[str, type[BaseModel]] | None]
    defaults_for: Callable[[str], Mapping[str, object]]
    complete: Callable[[type[BaseModel], Mapping[str, Any]], dict[str, Any]]
    publish: Callable[[AppRequestContext, str, str, str], PublishedDraft]
    secret_mask: str
    hidden_value: str
    value_type: Callable[[VariableBase], str]
    build_variable: Callable[[Mapping[str, Any]], VariableBase]

    def node_types(self) -> list[tuple[str, str]]:
        """Expose the latest runtime version of each type in stable lexical order."""
        return sorted(self.versions().items())

    def describe(self, node_type: str) -> NodeDefinition | None:
        """Complete nested fields only inside config, preserving explicit values and sibling keys."""
        schema = self.schema_for(node_type)
        if schema is None:
            return None
        version, model = schema
        defaults = dict(self.defaults_for(node_type))
        config = defaults.get("config")
        if isinstance(config, Mapping):
            defaults["config"] = self.complete(model, config)
        return NodeDefinition(node_type, version, model.model_json_schema(), defaults)

    def environment(self, app: AppRequestContext) -> list[EnvironmentValue]:
        """Mask only nonempty secrets. Empty values must remain distinguishable."""
        return [
            EnvironmentValue(
                variable.id,
                variable.name,
                variable.description,
                self.value_type(variable),
                self.secret_mask if isinstance(variable, SecretVariable) and variable.value else variable.value,
            )
            for variable in self.drafts.environment(app)
        ]

    def set_variable(self, app: AppRequestContext, actor_id: str, env_id: str, values: Mapping[str, Any]) -> None:
        """Resolve mask placeholders against the same locked state used for the merge."""

        def edit(current: Sequence[VariableBase]) -> list[VariableBase]:
            mapping = {**values, "id": env_id}
            if mapping["value"] == self.secret_mask:
                if mapping["value_type"] != "secret":
                    raise SecretMaskTypeError()
                mapping["value"] = self.hidden_value
            if mapping["value"] == self.hidden_value and not any(
                variable.id == env_id and isinstance(variable, SecretVariable) for variable in current
            ):
                raise UnknownMaskedSecretError()
            try:
                variable = self.build_variable(mapping)
            except VariableError as exc:
                raise ValueError(str(exc)) from exc
            return merge_environment_variable_patch(current, [variable], [])

        self.drafts.edit_environment(
            app,
            actor_id,
            edit,
            new_secret=values["value_type"] == "secret"
            and values["value"] not in (self.secret_mask, self.hidden_value),
        )

    def delete_variable(self, app: AppRequestContext, actor_id: str, env_id: str) -> None:
        """Reject absent IDs without touching the draft timestamp."""

        def edit(current: Sequence[VariableBase]) -> list[VariableBase]:
            if all(variable.id != env_id for variable in current):
                raise MissingEnvironmentVariableError()
            return merge_environment_variable_patch(current, [], [env_id])

        self.drafts.edit_environment(app, actor_id, edit)

    def run_node(
        self,
        app: AppRequestContext,
        actor_id: str,
        node_id: str,
        *,
        inputs: Callable[[], Mapping[str, Any]],
        query: str,
    ) -> WorkflowNodeExecutionTrace:
        """Check the target before invoking potentially side-effecting file uploads."""
        node = self.drafts.prepare(app, actor_id, node_id)
        if node.node_type in CONTAINER_NODE_TYPES:
            raise ValueError("Loop and iteration nodes can't run alone; test them with a full draft run")
        return node.execute(inputs(), query)
