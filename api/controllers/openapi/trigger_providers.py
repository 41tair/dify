"""Trigger providers and their subscriptions (manual properties and API-key). OAuth2 subscriptions need the console."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final

from flask_restx import Resource
from werkzeug.exceptions import BadRequest, Forbidden

from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import RBACCheck, RBACPermission, Workspace, enforce_rbac_checks
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Effect, Example, Kind, endpoint, op_of
from controllers.openapi._errors import (
    CredentialOAuthOnly,
    TriggerProviderNotFound,
    TriggerSubscriptionConflict,
    TriggerSubscriptionLimitExceeded,
    TriggerSubscriptionNotFound,
    TriggerSubscriptionProviderFailed,
)
from controllers.openapi._i18n import localized
from controllers.openapi._models import (
    CredentialFormField,
    Hint,
    PageQuery,
    TriggerApiKeySubscriptionCreatePayload,
    TriggerEventRow,
    TriggerProviderDetailResponse,
    TriggerProviderListResponse,
    TriggerProviderRow,
    TriggerSubscriptionCreatePayload,
    TriggerSubscriptionListResponse,
    TriggerSubscriptionRow,
    TriggerSubscriptionUpdatePayload,
)
from controllers.openapi.auth.requirements import (
    ADMIN_ROLES,
    EDITOR_ROLES,
    WORKSPACE_READ_GUARDS,
    CheckRBACPermission,
    CheckWorkspaceRole,
    workspace_write_guards,
)
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from runtime_contracts.provider_entities import ProviderConfig
from runtime_contracts.trigger.entities import EventParameter
from services.trigger.api_entities import TriggerProviderApiEntity, TriggerProviderSubscriptionApiEntity
from services.trigger.builder_entities import SubscriptionBuilderUpdater, TriggerCreationMethod
from services.trigger.provider_operations import TriggerOAuthCredentialsError, TriggerProviderLookupError
from services.trigger.subscription_service import (
    TriggerSubscriptionChangedError,
    TriggerSubscriptionInvalidError,
    TriggerSubscriptionLimitError,
    TriggerSubscriptionNameConflictError,
    TriggerSubscriptionNotFoundError,
    TriggerSubscriptionProviderError,
)

_PROVIDER_EXAMPLE: Final = "langgenius/lark_trigger/lark_trigger"
_PROVIDERS_PATH: Final = "/workspaces/<string:workspace_id>/trigger-providers"
_PROVIDER_PATH: Final = f"{_PROVIDERS_PATH}/<path:provider>"

_SUBSCRIPTION_READ_GUARDS: Final = (
    *WORKSPACE_READ_GUARDS,
    CheckRBACPermission(RBACCheck(RBACPermission.PLUGIN_PREFERENCES, Workspace())),
    CheckWorkspaceRole(EDITOR_ROLES),
)

_SUBSCRIPTION_WRITE_GUARDS: Final = workspace_write_guards(RBACPermission.PLUGIN_PREFERENCES, roles=EDITOR_ROLES)

# Verifying API-key credentials also needs CREDENTIAL_MANAGE, as the console's builder verify endpoint does.
_API_KEY_SUBSCRIPTION_CREATE_GUARDS: Final = workspace_write_guards(
    RBACPermission.PLUGIN_PREFERENCES,
    roles=EDITOR_ROLES,
    extra=(CheckRBACPermission(RBACCheck(RBACPermission.CREDENTIAL_MANAGE, Workspace())),),
)


def _form(schemas: Sequence[ProviderConfig] | None, language: str | None) -> list[CredentialFormField]:
    if not schemas:
        return []
    return [
        CredentialFormField.of(
            name=field.name,
            type=field.type,
            required=field.required,
            label=field.label,
            placeholder=field.placeholder,
            options=field.options,
            language=language,
        )
        for field in schemas
    ]


def _parameter_form(parameters: Sequence[EventParameter] | None, language: str | None) -> list[CredentialFormField]:
    if not parameters:
        return []
    return [
        CredentialFormField.of(
            name=field.name,
            type=field.type,
            required=field.required,
            label=field.label,
            placeholder=field.description,
            options=field.options,
            language=language,
        )
        for field in parameters
    ]


def _subscription_row(sub: TriggerProviderSubscriptionApiEntity) -> TriggerSubscriptionRow:
    return TriggerSubscriptionRow(
        id=sub.id,
        name=sub.name,
        provider=sub.provider,
        endpoint=sub.endpoint,
        credential_type=str(sub.credential_type),
        credentials=dict(sub.credentials),
        parameters=dict(sub.parameters),
        properties=dict(sub.properties),
        workflows_in_use=sub.workflows_in_use,
    )


def _provider_row(provider: TriggerProviderApiEntity, language: str | None) -> TriggerProviderRow:
    return TriggerProviderRow(
        provider=provider.name,
        label=localized(provider.label, language) or provider.name,
        description=localized(provider.description, language) or "",
        plugin_id=provider.plugin_id,
        plugin_unique_identifier=provider.plugin_unique_identifier,
        supported_creation_methods=[str(m) for m in provider.supported_creation_methods],
        event_count=len(provider.events),
    )


@contextmanager
def _subscription_errors() -> Generator[None]:
    try:
        yield
    except TriggerProviderLookupError as error:
        raise TriggerProviderNotFound(str(error)) from error
    except TriggerOAuthCredentialsError as error:
        raise CredentialOAuthOnly() from error
    except TriggerSubscriptionNotFoundError as error:
        raise TriggerSubscriptionNotFound(str(error) or None) from error
    except (TriggerSubscriptionNameConflictError, TriggerSubscriptionChangedError) as error:
        raise TriggerSubscriptionConflict(str(error)) from error
    except TriggerSubscriptionLimitError as error:
        raise TriggerSubscriptionLimitExceeded(str(error)) from error
    except TriggerSubscriptionInvalidError as error:
        raise BadRequest(str(error)) from error
    except TriggerSubscriptionProviderError as error:
        raise TriggerSubscriptionProviderFailed(str(error) or None) from error


def _can_read_subscriptions(ctx: RequestContext) -> bool:
    """Evaluate optional access only after the provider has been resolved."""
    members = application_services().workspaces.members
    if members.rbac_enabled:
        try:
            enforce_rbac_checks(
                tenant_id=ctx.active_workspace_id,
                account_id=ctx.account_id,
                checks=(RBACCheck(RBACPermission.PLUGIN_PREFERENCES, Workspace()),),
            )
        except Forbidden:
            return False
        return True
    return members.get_role(ctx.active_workspace_id, ctx.account_id) in EDITOR_ROLES


def _create_hints(
    ctx: RequestContext,
    provider: str,
    entity: TriggerProviderApiEntity,
    *,
    sub_form: list[CredentialFormField],
    cred_form: list[CredentialFormField],
    param_form: list[CredentialFormField],
) -> list[Hint]:
    """One hint per creation method this API supports, each with the input keys and form that method takes."""
    hints: list[Hint] = []
    base_input = {"workspace_id": ctx.active_workspace_id, "provider": provider, "name": None}
    if TriggerCreationMethod.MANUAL in entity.supported_creation_methods:
        hints.append(
            Hint(
                summary="Create a manual subscription: fill properties from form",
                op=op_of(TriggerProviderSubscriptionsApi.post),
                input={**base_input, "properties": None},
                form=[f.model_dump() for f in sub_form],
            )
        )
    if TriggerCreationMethod.APIKEY in entity.supported_creation_methods:
        hints.append(
            Hint(
                summary=(
                    "Create an API-key subscription: fill credentials from form"
                    + (" and parameters from parameter_form" if param_form else "")
                ),
                op=op_of(TriggerProviderApiKeySubscriptionsApi.post),
                input={**base_input, "credentials": None, **({"parameters": None} if param_form else {})},
                form=[f.model_dump() for f in cred_form],
            )
        )
    return hints


@openapi_ns.route(_PROVIDERS_PATH)
class TriggerProvidersApi(Resource):
    @endpoint(
        op="get.trigger_provider",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.LIST,
        summary="List installed trigger providers in this workspace",
        examples=(Example(title="List trigger providers", input={}),),
        requirements=WORKSPACE_READ_GUARDS,
        query=PageQuery,
        returns=(HTTPStatus.OK, TriggerProviderListResponse, "Trigger providers"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, *, query: PageQuery) -> TriggerProviderListResponse:
        providers, language = application_services().triggers.provider_operations.list_providers(ctx)
        rows = [_provider_row(p, language) for p in providers]
        return TriggerProviderListResponse.page_of(rows, query=query)


@openapi_ns.route(_PROVIDER_PATH)
class TriggerProviderApi(Resource):
    @endpoint(
        op="describe.trigger_provider",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Describe one trigger provider with its subscription/credential forms, events, and saved subscriptions",
        examples=(Example(title="Lark Trigger", input={"provider": _PROVIDER_EXAMPLE}),),
        requirements=WORKSPACE_READ_GUARDS,
        returns=(HTTPStatus.OK, TriggerProviderDetailResponse, "Trigger provider"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, provider: str) -> TriggerProviderDetailResponse:
        with _subscription_errors():
            entity, language, subs = application_services().triggers.provider_operations.describe(
                ctx, provider, can_read_subscriptions=lambda: _can_read_subscriptions(ctx)
            )
        sub_form = _form(entity.subscription_schema, language)
        cred_form = (
            _form(entity.subscription_constructor.credentials_schema, language)
            if entity.subscription_constructor
            else []
        )
        param_form = (
            _parameter_form(entity.subscription_constructor.parameters, language)
            if entity.subscription_constructor
            else []
        )
        events = [
            TriggerEventRow(
                name=ev.name,
                label=localized(ev.identity.label, language) or ev.name,
                description=localized(ev.description, language) or "",
            )
            for ev in entity.events
        ]
        hints = (
            _create_hints(ctx, provider, entity, sub_form=sub_form, cred_form=cred_form, param_form=param_form)
            if subs is not None
            else []
        )
        return TriggerProviderDetailResponse(
            provider=entity.name,
            label=localized(entity.label, language) or entity.name,
            description=localized(entity.description, language) or "",
            plugin_id=entity.plugin_id,
            plugin_unique_identifier=entity.plugin_unique_identifier,
            supported_creation_methods=[str(m) for m in entity.supported_creation_methods],
            subscription_form=sub_form,
            credential_form=cred_form,
            parameter_form=param_form,
            events=events,
            subscriptions=[_subscription_row(s) for s in subs or ()],
            hints=hints,
        )


@openapi_ns.route(f"{_PROVIDER_PATH}/subscriptions")
class TriggerProviderSubscriptionsApi(Resource):
    @endpoint(
        op="get.trigger_provider.subscription",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.LIST,
        summary="List saved subscriptions for a trigger provider (secrets masked)",
        examples=(Example(title="List Lark subscriptions", input={"provider": _PROVIDER_EXAMPLE}),),
        requirements=_SUBSCRIPTION_READ_GUARDS,
        query=PageQuery,
        returns=(HTTPStatus.OK, TriggerSubscriptionListResponse, "Trigger subscriptions"),
    )
    def get(
        self, ctx: RequestContext, workspace_id: str, provider: str, *, query: PageQuery
    ) -> TriggerSubscriptionListResponse:
        with _subscription_errors():
            subscriptions = application_services().triggers.provider_operations.list_subscriptions(ctx, provider)
        rows = [_subscription_row(s) for s in subscriptions]
        return TriggerSubscriptionListResponse.page_of(rows, query=query)

    @endpoint(
        op="create.trigger_provider.subscription",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Create a manual trigger subscription from properties and return its endpoint URL",
        examples=(
            Example(
                title="Create a manual Lark Trigger subscription",
                input={
                    "provider": _PROVIDER_EXAMPLE,
                    "name": "CE Release Bot",
                    "properties": {
                        "lark_app_id": "<from the user>",
                        "lark_app_secret": "<from the user>",
                        "lark_verification_token": "<from the user>",
                    },
                },
            ),
        ),
        requirements=_SUBSCRIPTION_WRITE_GUARDS,
        body=TriggerSubscriptionCreatePayload,
        returns=(HTTPStatus.CREATED, TriggerSubscriptionRow, "Trigger subscription created"),
    )
    def post(
        self, ctx: RequestContext, workspace_id: str, provider: str, *, body: TriggerSubscriptionCreatePayload
    ) -> tuple[TriggerSubscriptionRow, HTTPStatus]:
        with _subscription_errors():
            subscription = application_services().triggers.provider_operations.create(
                ctx, provider, updater=SubscriptionBuilderUpdater(name=body.name, properties=body.properties or None)
            )
        return _subscription_row(subscription), HTTPStatus.CREATED


@openapi_ns.route(f"{_PROVIDER_PATH}/api-key-subscriptions")
class TriggerProviderApiKeySubscriptionsApi(Resource):
    @endpoint(
        op="create.trigger_provider.api_key_subscription",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary=(
            "Create an API-key trigger subscription; Dify registers the webhook with the provider "
            "and returns the subscription"
        ),
        examples=(
            Example(
                title="Create an API-key subscription",
                input={
                    "provider": "<provider supporting apikey>",
                    "name": "Repo events",
                    "credentials": {"<credential_form field>": "<from the user>"},
                    "parameters": {"<parameter_form field>": "<value>"},
                },
            ),
        ),
        requirements=_API_KEY_SUBSCRIPTION_CREATE_GUARDS,
        body=TriggerApiKeySubscriptionCreatePayload,
        returns=(HTTPStatus.CREATED, TriggerSubscriptionRow, "Trigger subscription created"),
    )
    def post(
        self, ctx: RequestContext, workspace_id: str, provider: str, *, body: TriggerApiKeySubscriptionCreatePayload
    ) -> tuple[TriggerSubscriptionRow, HTTPStatus]:
        with _subscription_errors():
            subscription = application_services().triggers.provider_operations.create(
                ctx,
                provider,
                updater=SubscriptionBuilderUpdater(
                    name=body.name, parameters=body.parameters or None, credentials=body.credentials
                ),
                verify_credentials=body.verify,
            )
        return _subscription_row(subscription), HTTPStatus.CREATED


@openapi_ns.route(f"{_PROVIDER_PATH}/subscriptions/<string:subscription_id>")
class TriggerProviderSubscriptionApi(Resource):
    @endpoint(
        op="describe.trigger_provider.subscription",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Describe a single trigger subscription by id (secrets masked)",
        examples=(
            Example(
                title="Fetch one subscription",
                input={"provider": _PROVIDER_EXAMPLE, "subscription_id": "<subscription_id>"},
            ),
        ),
        requirements=_SUBSCRIPTION_READ_GUARDS,
        returns=(HTTPStatus.OK, TriggerSubscriptionRow, "Trigger subscription"),
    )
    def get(
        self, ctx: RequestContext, workspace_id: str, provider: str, subscription_id: str
    ) -> TriggerSubscriptionRow:
        with _subscription_errors():
            subscription = application_services().triggers.provider_operations.get(ctx, provider, subscription_id)
        return _subscription_row(subscription)

    @endpoint(
        op="set.trigger_provider.subscription",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        # API-key updates unsubscribe and re-register the remote webhook; a failed re-register leaves none.
        effect=Effect.DESTRUCTIVE,
        summary=(
            "Rename a trigger subscription, change some of a manual subscription's properties, "
            "or replace an API-key subscription's parameters or credentials"
        ),
        examples=(
            Example(
                title="Rotate Lark verification token (other properties are kept)",
                input={
                    "provider": _PROVIDER_EXAMPLE,
                    "subscription_id": "<subscription_id>",
                    "properties": {"lark_verification_token": "<new token>"},
                },
            ),
        ),
        requirements=_SUBSCRIPTION_WRITE_GUARDS,
        body=TriggerSubscriptionUpdatePayload,
        returns=(HTTPStatus.OK, TriggerSubscriptionRow, "Trigger subscription updated"),
    )
    def patch(
        self,
        ctx: RequestContext,
        workspace_id: str,
        provider: str,
        subscription_id: str,
        *,
        body: TriggerSubscriptionUpdatePayload,
    ) -> TriggerSubscriptionRow:
        with _subscription_errors():
            subscription = application_services().triggers.provider_operations.update(
                ctx,
                provider,
                subscription_id,
                name=body.name,
                properties=body.properties,
                parameters=body.parameters,
                credentials=body.credentials,
            )
        return _subscription_row(subscription)

    @endpoint(
        op="delete.trigger_provider.subscription",
        context="workspace",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Delete a trigger subscription and detach its workflow bindings",
        examples=(
            Example(
                title="Remove a subscription",
                input={"provider": _PROVIDER_EXAMPLE, "subscription_id": "<subscription_id>"},
            ),
        ),
        requirements=workspace_write_guards(RBACPermission.PLUGIN_PREFERENCES, roles=ADMIN_ROLES),
        returns=(HTTPStatus.OK, SimpleResultResponse, "Trigger subscription deleted"),
    )
    def delete(
        self, ctx: RequestContext, workspace_id: str, provider: str, subscription_id: str
    ) -> SimpleResultResponse:
        with _subscription_errors():
            application_services().triggers.provider_operations.delete(ctx, provider, subscription_id)
        return SimpleResultResponse(result="success")
