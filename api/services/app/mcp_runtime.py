"""App MCP execution using scoped identities. Transport owns JSON-RPC and protocol negotiation."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NotRequired, Protocol, TypedDict

from pydantic import ValidationError

from enums.app import AppMode
from graphon.variables.input_entities import VariableEntity, VariableEntityType


class MCPRuntimeError(Exception):
    """Base error for app MCP execution."""


class ServerUnavailableError(MCPRuntimeError):
    """Missing, disabled and reassigned identities are indistinguishable."""


class AppUnavailableError(MCPRuntimeError):
    """The bound app lacks its selected workflow or configuration."""


class InvalidFormError(MCPRuntimeError):
    """An app has no usable input form."""


class InvalidToolCallError(MCPRuntimeError):
    """An admitted tool call lacks a user or has invalid arguments."""


class ToolExecutionError(MCPRuntimeError):
    """The application failed while generating a response for an admitted call."""


class ForwardedIdentityError(MCPRuntimeError):
    """The identity verifier rejected a forwarded credential."""


@dataclass(frozen=True, slots=True)
class MCPIdentity:
    server_code: str
    server_id: str
    tenant_id: str
    app_id: str


@dataclass(frozen=True, slots=True)
class MCPApp:
    name: str
    mode: AppMode
    description: str
    parameters: str
    # None means that the configured workflow or model configuration is missing.
    form: list[dict[str, Any]] | None


@dataclass(frozen=True, slots=True)
class Initialize:
    client_name: str


@dataclass(frozen=True, slots=True)
class Call:
    arguments: dict[str, Any]
    # An absent or empty header uses the shared user created by initialize.
    token: str | None


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    app: MCPApp
    inputs: list[VariableEntity]


@dataclass(frozen=True, slots=True)
class ToolAnswer:
    text: str
    # A workflow can return a non-object. Only mappings can be structured content.
    structured: dict[str, Any] | None


class ToolArgumentsDict(TypedDict):
    query: NotRequired[str]
    inputs: dict[str, Any]


class PublishedServers(Protocol):
    def identify(self, server_code: str) -> MCPIdentity:
        """Resolve only active servers with an app in the same tenant, closing the read before returning."""
        ...

    def load(self, identity: MCPIdentity) -> MCPApp:
        """Recheck every component after body parsing and materialize the current input configuration."""
        ...


class MCPUsers(Protocol):
    def resolve_mcp_user(self, identity: MCPIdentity, session_id: str, *, create_as: str | None) -> str | None:
        """Read the scoped user or create under the active server lock only when a name is supplied."""
        ...


def _variable(item: dict[str, Any]) -> VariableEntity:
    """Convert a legacy form entry, rejecting invalid variable types and missing definitions before provisioning."""
    raw = item.get("type", "") or next(iter(item), "")
    try:
        variable_type = VariableEntityType(raw)
    except ValueError as error:
        raise InvalidFormError(f"Invalid user_input_form variable type: {raw}") from error
    variable = item.get(raw)
    if not isinstance(variable, dict):
        raise InvalidFormError("Invalid user_input_form entry")
    return VariableEntity.model_validate(
        {
            "type": variable_type,
            "variable": variable.get("variable"),
            "description": variable.get("description") or "",
            "label": variable.get("label"),
            "required": variable.get("required", False),
            "max_length": variable.get("max_length"),
            "options": variable.get("options") or [],
            "json_schema": variable.get("json_schema"),
        }
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class AppMCPRuntime:
    servers: PublishedServers
    users: MCPUsers
    forwarding_enabled: Callable[[], bool]
    verify: Callable[[str, str], str]
    generate: Callable[[MCPIdentity, str, AppMode, ToolArgumentsDict], ToolAnswer]

    def execute(self, identity: MCPIdentity, operation: Initialize | Call | None) -> ToolDefinition | ToolAnswer:
        """Recheck a preflight identity before any effect. None denotes a read-only protocol exchange."""
        app = self.servers.load(identity)
        if app.form is None:
            raise AppUnavailableError("App is unavailable")
        try:
            inputs = [_variable(entry) for entry in app.form]
        except ValidationError as error:
            raise InvalidFormError(f"Invalid user_input_form: {error}") from error

        if isinstance(operation, Initialize):
            self.users.resolve_mcp_user(identity, identity.server_id, create_as=operation.client_name)
        if isinstance(operation, Call):
            if operation.token and self.forwarding_enabled():
                email = self.verify(operation.token, identity.app_id)
                user_id = self.users.resolve_mcp_user(identity, email, create_as=email)
            else:
                user_id = self.users.resolve_mcp_user(identity, identity.server_id, create_as=None)
            if user_id is None:
                raise InvalidToolCallError("End user not found")
            return self.generate(identity, user_id, app.mode, prepare_tool_arguments(app.mode, operation.arguments))
        return ToolDefinition(app, inputs)


def prepare_tool_arguments(mode: AppMode, arguments: dict[str, Any]) -> ToolArgumentsDict:
    """Prepare arguments based on app mode"""
    match mode:
        case AppMode.WORKFLOW:
            return {"inputs": arguments}
        case AppMode.COMPLETION:
            return {"query": "", "inputs": arguments}
        case _:
            # Chat modes - create a copy to avoid modifying original dict
            args_copy = arguments.copy()
            query = args_copy.pop("query", "")
            return {"query": query, "inputs": args_copy}
