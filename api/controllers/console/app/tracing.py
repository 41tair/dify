"""Shared HTTP contracts for Agent and App tracing configuration."""

from collections.abc import Generator
from contextlib import contextmanager

from pydantic import BaseModel, Field, model_validator

from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.error import (
    AppNotFoundError,
    InvalidTracingConfigError,
    TracingConfigAlreadyExistsError,
    TracingConfigConflictError,
    TracingConfigNotFoundError,
    TracingConfigProcessingError,
    TracingConfigVerificationFailedError,
    TracingProviderUnavailableError,
    UnsupportedTracingProviderError,
)
from enums.account import TenantAccountRole
from fields.app_fields import AppTraceResponse
from fields.base import ResponseModel
from libs.helper import dump_response
from services.app_tracing_config_service import (
    AppTracingConfigAlreadyExistsError,
    AppTracingConfigAppNotFoundError,
    AppTracingConfigConflictError,
    AppTracingConfigInvalidConfigurationError,
    AppTracingConfigInvalidProviderError,
    AppTracingConfigNotFoundError,
    AppTracingConfigProcessingError,
    AppTracingConfigProviderUnavailableError,
    AppTracingConfigRecord,
    AppTracingConfigVerificationFailedError,
)

APP_TRACING_EDIT_ROLES = frozenset(filter(TenantAccountRole.is_editing_role, TenantAccountRole))


class AppTracePayload(BaseModel):
    enabled: bool = Field(..., description="Enable or disable tracing")
    tracing_provider: str | None = Field(default=None, description="Tracing provider")
    capture_content: bool = Field(default=False, description="Include prompt, output and tool content in new traces")
    capture_agent: bool = Field(default=True, description="Capture Agent internals when deployment support is enabled")

    @model_validator(mode="after")
    def validate_tracing_provider(self) -> "AppTracePayload":
        if self.enabled and not self.tracing_provider:
            raise ValueError("tracing_provider is required when enabled is True")
        return self


class TraceProviderQuery(BaseModel):
    tracing_provider: str = Field(..., description="Tracing provider name")


class TraceConfigPayload(BaseModel):
    activate: bool = Field(
        default=False,
        description="Save, select this provider, and enable tracing atomically; preserve capture settings",
    )
    tracing_provider: str = Field(..., description="Tracing provider name")
    tracing_config: dict[str, str | None] = Field(
        ...,
        description="Tracing configuration data",
    )


class TraceAppConfigResponse(ResponseModel):
    result: str | None = None
    error: str | None = None
    has_not_configured: bool | None = None
    id: str | None = None
    app_id: str | None = None
    tracing_provider: str | None = None
    tracing_config: dict[str, str | None] | None = Field(
        default=None, description="Non-secret fields; secrets are write-only and never returned"
    )
    configured_secrets: list[str] | None = Field(
        default=None, description="Secret fields that hold a value; submit them empty to keep that value"
    )
    is_active: bool | None = None
    created_at: str | None = None
    updated_at: str | None = None

    @classmethod
    def from_record(cls, record: AppTracingConfigRecord) -> "TraceAppConfigResponse":
        return cls(
            id=record.id,
            app_id=record.app_id,
            tracing_provider=record.tracing_provider,
            tracing_config=record.tracing_config,
            configured_secrets=list(record.configured_secrets),
            is_active=record.is_active,
            created_at=str(record.created_at),
            updated_at=str(record.updated_at),
        )


register_schema_models(console_ns, AppTracePayload, TraceProviderQuery, TraceConfigPayload)
register_response_schema_models(console_ns, AppTraceResponse, TraceAppConfigResponse)


def dump_trace_config(record: AppTracingConfigRecord | None) -> dict[str, object]:
    """Expose only the masked configuration or the existing unconfigured response."""
    if record is None:
        return dump_response(TraceAppConfigResponse, {"has_not_configured": True}, exclude_none=True)
    return dump_response(TraceAppConfigResponse, TraceAppConfigResponse.from_record(record), exclude_none=True)


@contextmanager
def tracing_config_errors() -> Generator[None]:
    """Map service failures to the public errors without disclosing provider details."""
    try:
        yield
    except AppTracingConfigAppNotFoundError as error:
        raise AppNotFoundError() from error
    except AppTracingConfigAlreadyExistsError as error:
        raise TracingConfigAlreadyExistsError() from error
    except AppTracingConfigConflictError as error:
        raise TracingConfigConflictError() from error
    except AppTracingConfigNotFoundError as error:
        raise TracingConfigNotFoundError() from error
    except AppTracingConfigInvalidProviderError as error:
        raise UnsupportedTracingProviderError() from error
    except AppTracingConfigProviderUnavailableError as error:
        raise TracingProviderUnavailableError() from error
    except AppTracingConfigInvalidConfigurationError as error:
        raise InvalidTracingConfigError() from error
    except AppTracingConfigVerificationFailedError as error:
        raise TracingConfigVerificationFailedError() from error
    except AppTracingConfigProcessingError as error:
        raise TracingConfigProcessingError() from error
