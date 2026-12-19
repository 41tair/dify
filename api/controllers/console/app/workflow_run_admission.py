"""Console admission shared by workflow history and the two inspector surfaces."""

from collections.abc import Callable
from functools import wraps

from controllers.console.app.error import AppNotFoundError
from extensions.ext_application_services import application_services
from libs.external_api import document_errors
from machinery.context import RequestContext
from services.errors.app import ConsoleAppNotFoundError


def workflow_run_app(*, chat_only: bool = False) -> Callable:
    """After account and RBAC checks, hide foreign and workflow-only apps before parsing query filters."""
    modes = {"advanced-chat"} if chat_only else {"advanced-chat", "workflow"}

    def decorate(view: Callable) -> Callable:
        @wraps(view)
        def admitted(self, context: RequestContext, *args, **kwargs):
            app_id = str(kwargs.pop("app_id"))
            try:
                reference = application_services().apps.console.get_reference(context, app_id)
            except ConsoleAppNotFoundError as error:
                raise AppNotFoundError() from error
            if reference.mode not in modes:
                raise AppNotFoundError(f"App mode is not in the supported list: {modes}")
            return view(self, context, *args, app_id=reference.id, **kwargs)

        return document_errors(admitted, AppNotFoundError)

    return decorate
