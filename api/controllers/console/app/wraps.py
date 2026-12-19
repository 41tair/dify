"""Controller decorators for console app resources.

`get_app_model` still supports legacy handlers backed by Flask-SQLAlchemy's
scoped session. Public catalog previews use `app.preview_admission` and
detached application queries.
"""

from collections.abc import Callable
from functools import wraps
from typing import cast, overload

from sqlalchemy.orm import Session, scoped_session

from controllers.common.session import with_session
from controllers.console.app.error import AppNotFoundError
from extensions.application_services.app import load_console_app
from extensions.ext_database import db
from libs.external_api import document_errors
from libs.login import current_account_with_tenant
from models import App, AppMode
from services.app.console_admission import require_app_mode
from services.errors.app import ConsoleAppNotFoundError

__all__ = [
    "get_app_model",
    "with_session",
]


def _load_app_model(session: Session | scoped_session, app_id: str) -> App | None:
    """Load the tenant-scoped Console app row through the given session."""
    _, current_tenant_id = current_account_with_tenant()
    return load_console_app(app_id, current_tenant_id, session)


def _load_app_model_from_scoped_session(app_id: str) -> App | None:
    """Load the app row for legacy handlers that have not adopted request session injection yet."""
    return _load_app_model(db.session, app_id)


def _get_injected_session(args: tuple[object, ...]) -> Session | None:
    """Return the request session inserted by `with_session`, if this handler has been migrated."""
    if len(args) < 2:
        return None

    candidate = args[1]
    if isinstance(candidate, Session):
        return candidate

    if hasattr(candidate, "scalar") and hasattr(candidate, "commit") and hasattr(candidate, "rollback"):
        return cast(Session, candidate)

    return None


@overload
def get_app_model[**P, R](
    view: Callable[P, R],
    *,
    mode: AppMode | list[AppMode] | None = None,
) -> Callable[P, R]: ...


@overload
def get_app_model[**P, R](
    view: None = None,
    *,
    mode: AppMode | list[AppMode] | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]: ...


def get_app_model[**P, R](
    view: Callable[P, R] | None = None,
    *,
    mode: AppMode | list[AppMode] | None = None,
) -> Callable[P, R] | Callable[[Callable[P, R]], Callable[P, R]]:
    """Inject the App model for handlers that receive an `app_id` path parameter.

    New handlers use `console_app_admission`. Attached Apps stay in the injected
    session for handlers that still depend on a shared transaction.
    Existing handlers continue to work through `db.session` until migrated.
    """

    def decorator(view_func: Callable[P, R]) -> Callable[P, R]:
        @wraps(view_func)
        def decorated_view(*args: P.args, **kwargs: P.kwargs) -> R:
            if not kwargs.get("app_id"):
                raise ValueError("missing app_id in path parameters")

            app_id = kwargs.get("app_id")
            app_id = str(app_id)

            del kwargs["app_id"]

            session = _get_injected_session(args)
            if session is None:
                app_model = _load_app_model_from_scoped_session(app_id)
            else:
                app_model = _load_app_model(session, app_id)

            if not app_model:
                raise AppNotFoundError()

            modes = mode if mode is None or isinstance(mode, list) else [mode]
            try:
                require_app_mode(AppMode.value_of(app_model.mode), modes)
            except ConsoleAppNotFoundError as error:
                raise AppNotFoundError(str(error)) from error

            kwargs["app_model"] = app_model

            return view_func(*args, **kwargs)

        return document_errors(decorated_view, AppNotFoundError)

    if view is None:
        return decorator
    else:
        return decorator(view)
