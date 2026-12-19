"""Plugin callback admission and payload validation in wire order."""

from collections.abc import Callable
from functools import wraps

from flask import request
from pydantic import BaseModel

from extensions.ext_application_services import application_services
from extensions.ext_login import bind_inner_end_user


class TenantUserPayload(BaseModel):
    tenant_id: str
    user_id: str


def get_user_tenant[**P, R](view_func: Callable[P, R]) -> Callable[P, R]:
    """Resolve the callback identity before setup, bridge credentials and command validation."""

    @wraps(view_func)
    def decorated_view(*args: P.args, **kwargs: P.kwargs) -> R:
        """Publish login only after successful resolution and pass the persisted IDs to the handler."""
        payload = TenantUserPayload.model_validate(request.get_json(silent=True) or {})
        identity = application_services().inner_admission.plugin_user(payload.tenant_id, payload.user_id)
        bind_inner_end_user(identity)
        kwargs["tenant_id"] = identity.tenant_id
        kwargs["user_id"] = identity.id
        return view_func(*args, **kwargs)

    return decorated_view


def plugin_data[**P, R](
    *,
    payload_type: type[BaseModel],
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    def decorator(view_func: Callable[P, R]) -> Callable[P, R]:
        @wraps(view_func)
        def decorated_view(*args: P.args, **kwargs: P.kwargs) -> R:
            try:
                data = request.get_json()
            except Exception as e:
                raise ValueError("invalid json") from e

            try:
                payload = payload_type.model_validate(data)
            except Exception as e:
                raise ValueError(f"invalid payload: {str(e)}") from e

            kwargs["payload"] = payload
            return view_func(*args, **kwargs)

        return decorated_view

    return decorator
