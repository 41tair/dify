"""Select the owning form version before checking status or resolving inputs.

An existing v1 token is authoritative even when its owner or surface does not match.
Only an absent token may enter v2 authorization. Explicit v2 routes never probe v1.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel

from domain.human_input.recipients import HumanInputSurface, allows_public_link, is_recipient_type_allowed_for_surface
from domain.human_input_v2.values import AccountId, TenantId
from machinery.context import AppRequestContext
from services.human_input_v2.form_contracts import (
    ForeignConsoleFormError,
    FormDefinitionV1,
    FormOwner,
    FormSurfaceMismatchError,
    FormV1,
    FrozenDefinition,
    FrozenForm,
    ServiceAPIFormActor,
    WebAppFormActor,
)
from services.human_input_v2.form_errors import FormStateError, HumanInputFormError, HumanInputFormErrorCode


class FormReaderV1[L: FormV1](Protocol):
    def get_form_by_token(self, form_token: str) -> L | None: ...
    def ensure_form_active(self, form: L) -> None: ...
    def resolve_form_inputs(self, form: L) -> Sequence[BaseModel]: ...


class FrozenReader[F](Protocol):
    """Each authorized read returns its frozen snapshot and records the view once."""

    def get_openapi_form(
        self, *, actor: AccountId | WebAppFormActor, form_token: str, ip_address: str | None
    ) -> FrozenForm[F]: ...
    def get_service_api_form(
        self, *, actor: ServiceAPIFormActor, form_token: str, ip_address: str | None
    ) -> FrozenForm[F]: ...
    def get_public_form(self, *, form_token: str, ip_address: str | None) -> FrozenForm[F]: ...
    def get_web_app_form(self, *, actor: WebAppFormActor, form_token: str, ip_address: str | None) -> FrozenForm[F]: ...
    def get_console_form(self, *, account_id: AccountId, form_token: str, ip_address: str | None) -> FrozenForm[F]: ...


def belongs_to_app(form: FormOwner, context: AppRequestContext) -> bool:
    """Require both app and tenant even for globally unique form tokens."""
    return form.app_id == context.app_id and form.tenant_id == context.tenant_id


def require_service_form(form: FormV1, context: AppRequestContext) -> None:
    """Hide foreign forms and internal recipients from app tokens on both reads and submits."""
    if not belongs_to_app(form, context) or not is_recipient_type_allowed_for_surface(
        form.recipient_type, HumanInputSurface.SERVICE_API
    ):
        raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)


@dataclass(frozen=True, slots=True)
class FormQueries[L: FormV1, F, S, B]:
    legacy: FormReaderV1[L]
    frozen: FrozenReader[F]
    site: Callable[[AppRequestContext], S]
    bootstrap: Callable[[S], B]

    def _resolved(self, form: L, *, console: bool = False) -> FormDefinitionV1:
        """After owner checks, resolve select options without altering the stored definition."""
        inputs = self.legacy.resolve_form_inputs(form)
        definition = form.get_definition()
        payload = definition.model_dump() if console else definition.model_dump(mode="json")
        payload["inputs"] = [item.model_dump(mode="json") for item in inputs]
        return FormDefinitionV1(payload, form.expiration_time)

    def console(self, tenant_id: str, token: str) -> FormDefinitionV1:
        """Retain Console's recipient, submitted and tenant checks in order, including expired previews."""
        form = self.legacy.get_form_by_token(token)
        if form is None or not is_recipient_type_allowed_for_surface(form.recipient_type, HumanInputSurface.CONSOLE):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if form.submitted:
            raise FormStateError(HumanInputFormErrorCode.ALREADY_SUBMITTED, form_id=form.id)
        if form.tenant_id != tenant_id:
            raise ForeignConsoleFormError()
        return self._resolved(form, console=True)

    def public_link(self, token: str) -> tuple[FormDefinitionV1, B]:
        """Require an active public link and an available app site before reading runtime state."""
        form = self.legacy.get_form_by_token(token)
        if form is None or not allows_public_link(form.recipient_type):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        self.legacy.ensure_form_active(form)
        site = self.site(AppRequestContext(tenant_id=form.tenant_id, app_id=form.app_id))
        return self._resolved(form), self.bootstrap(site)

    def check_openapi_surface(self, context: AppRequestContext, token: str) -> None:
        """Reject known in-app private tokens during admission, deferring unknown and foreign forms to the route."""
        form = self.legacy.get_form_by_token(token)
        if form is not None and belongs_to_app(form, context):
            if not is_recipient_type_allowed_for_surface(form.recipient_type, HumanInputSurface.OPENAPI):
                raise FormSurfaceMismatchError()

    def openapi(
        self, context: AppRequestContext, token: str, actor: AccountId | WebAppFormActor, ip: str | None
    ) -> FormDefinitionV1 | FrozenDefinition[F]:
        """Return stored v1 inputs or an authorized v2 initiator snapshot within the admitted app."""
        legacy = self.legacy.get_form_by_token(token)
        if legacy is None:
            frozen = self.frozen.get_openapi_form(actor=actor, form_token=token, ip_address=ip)
            if not belongs_to_app(frozen, context):
                raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
            return FrozenDefinition.from_form(frozen)
        if not belongs_to_app(legacy, context):
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)
        if not is_recipient_type_allowed_for_surface(legacy.recipient_type, HumanInputSurface.OPENAPI):
            raise FormSurfaceMismatchError()
        self.legacy.ensure_form_active(legacy)
        return FormDefinitionV1(legacy.get_definition().model_dump(), legacy.expiration_time)

    def service_api(
        self, context: AppRequestContext, token: str, ip: str | None
    ) -> FormDefinitionV1 | FrozenDefinition[F]:
        """App-token reads require Web App delivery without requiring the original EndUser session."""
        legacy = self.legacy.get_form_by_token(token)
        if legacy is None:
            form = self.frozen.get_service_api_form(
                actor=ServiceAPIFormActor(tenant_id=TenantId(context.tenant_id), app_id=context.app_id),
                form_token=token,
                ip_address=ip,
            )
            return FrozenDefinition.from_form(form)
        require_service_form(legacy, context)
        self.legacy.ensure_form_active(legacy)
        return self._resolved(legacy)

    def console_v2(self, account_id: AccountId, token: str, ip: str | None) -> FrozenDefinition[F]:
        """Resolve the account's contact in the delivery workspace, independently of its active workspace."""
        form = self.frozen.get_console_form(account_id=account_id, form_token=token, ip_address=ip)
        return FrozenDefinition.from_form(form)

    def web_app(self, actor: WebAppFormActor, token: str, ip: str | None) -> FrozenDefinition[F]:
        """Require the original EndUser and retain its frozen presentation after recording a view."""
        form = self.frozen.get_web_app_form(actor=actor, form_token=token, ip_address=ip)
        return FrozenDefinition.from_form(form)

    def public_v2(self, token: str, ip: str | None) -> FrozenDefinition[F]:
        """Read an email delivery without issuing, verifying or consuming a challenge."""
        form = self.frozen.get_public_form(form_token=token, ip_address=ip)
        return FrozenDefinition.from_form(form)
