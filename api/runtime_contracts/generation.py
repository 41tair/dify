"""Generation channels and caller namespaces shared by admission and execution.

The channel records where a run started. Only the resolved caller determines its identity.
"""

from collections.abc import Iterator, Mapping
from enum import StrEnum
from typing import Protocol


class UserFrom(StrEnum):
    ACCOUNT = "account"
    END_USER = "end-user"


class InvokeFrom(StrEnum):
    SERVICE_API = "service-api"
    OPENAPI = "openapi"
    WEB_APP = "web-app"
    TRIGGER = "trigger"
    EXPLORE = "explore"
    DEBUGGER = "debugger"
    PUBLISHED_PIPELINE = "published"
    VALIDATION = "validation"

    @classmethod
    def value_of(cls, value: str) -> "InvokeFrom":
        """Return the matching invocation channel or raise ValueError for an unknown wire value."""
        return cls(value)

    def to_source(self) -> str:
        """Map a known channel to its reporting source, defaulting to dev for internal runs."""
        source_mapping = {
            InvokeFrom.WEB_APP: "web_app",
            InvokeFrom.DEBUGGER: "dev",
            InvokeFrom.EXPLORE: "explore_app",
            InvokeFrom.TRIGGER: "trigger",
            InvokeFrom.SERVICE_API: "api",
            InvokeFrom.OPENAPI: "openapi",
        }
        return source_mapping.get(self, "dev")

    def runs_as_account(self) -> bool:
        """Whether a run from this entry point is attributed to a workspace
        Account rather than an end user. Console contexts (debugger/explore)
        run as the signed-in Account; webapp/service-api/trigger run as an
        EndUser by default. Explicit caller identity takes precedence: scheduled
        workflows can use SERVICE_API with an Account. This inference is shared
        by app runners without caller metadata and MCP identity forwarding."""
        return self in (InvokeFrom.DEBUGGER, InvokeFrom.EXPLORE)


def task_owner_key(task_id: str) -> str:
    """Key shared by queue registration and owner-checked cancellation."""
    return f"generate_task_belong:{task_id}"


def task_owner_value(invoke_from: InvokeFrom, user_id: str) -> str:
    """Encode a queue owner with the namespace used at registration."""
    namespace = UserFrom.ACCOUNT if invoke_from.runs_as_account() else UserFrom.END_USER
    return f"{namespace}-{user_id}"


class GenerationStream(Protocol):
    def __iter__(self) -> Iterator[str]: ...

    def __next__(self) -> str: ...

    def close(self) -> None: ...


type GenerationResponse = Mapping[str, object] | GenerationStream
