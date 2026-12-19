from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from inspect import unwrap
from tempfile import TemporaryDirectory
from unittest.mock import Mock, create_autospec, patch

import pytest
from flask import Flask, g
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import Forbidden

from adapters.model_catalog.models import ProviderConfigurations
from adapters.model_catalog.settings import ProviderCommands
from controllers.common.fields import SimpleResultResponse
from controllers.console.workspace.error import AccountNotInitializedError
from controllers.console.workspace.models import (
    DefaultModelApi,
    LoadBalancingPayload,
    ModelCredentialResponse,
    ModelProviderAvailableModelApi,
    ModelProviderModelApi,
    ModelProviderModelCredentialApi,
    ModelProviderModelCredentialSwitchApi,
    ModelProviderModelDisableApi,
    ModelProviderModelEnableApi,
    ModelProviderModelParameterRuleApi,
    ModelProviderModelValidateApi,
    ParserCreateCredential,
    ParserDeleteCredential,
    ParserDeleteModels,
    ParserGetCredentials,
    ParserGetDefault,
    ParserParameter,
    ParserPostDefault,
    ParserPostModels,
    ParserSwitch,
    ParserValidate,
)
from controllers.console.wraps import _is_setup_completed
from core.entities.provider_configuration import ProviderConfiguration
from core.provider_manager import ProviderManager
from domain.rbac.permissions import RBACPermission
from enums.account import AccountStatus
from extensions import ext_redis
from extensions.ext_application_services import ApplicationServices
from extensions.ext_key_provider import key_provider_manager
from extensions.ext_storage import storage
from graphon.model_runtime.entities.common_entities import I18nObject
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.entities.provider_entities import (
    ConfigurateMethod,
    CredentialFormSchema,
    FormType,
    ProviderCredentialSchema,
    ProviderEntity,
)
from graphon.model_runtime.errors.validate import CredentialsValidateFailedError
from graphon.model_runtime.protocols.runtime import ModelRuntime
from machinery.context import RequestContext
from models import Account
from models.account import Tenant, TenantAccountJoin, TenantAccountRole
from models.engine import db
from models.model import DifySetup
from models.provider import (
    LoadBalancingModelConfig,
    ProviderCredential,
    ProviderModelSetting,
    ProviderType,
    TenantDefaultModel,
)
from models.provider_ids import ModelProviderID
from repositories.model_provider.load_balancing import LoadBalancingCredentials, ModelLoadBalancingRepository
from runtime_contracts.provider_entities import (
    CustomConfiguration,
    CustomProviderConfiguration,
    DefaultModelSetting,
    SystemConfiguration,
)
from tests.helpers.unit.config_override import config_overrides_context
from tests.helpers.unit.model_catalog import build_ai_model, build_provider_configuration
from tests.helpers.unit.model_factories import make_account, make_tenant


def _ctx(workspace_id: str, account_id: str = "account-1") -> RequestContext:
    return RequestContext("request", None, account_id, workspace_id)


def _account() -> Account:
    return make_account(account_id="u1", name="Model User", email="model-user@example.com")


@dataclass(frozen=True)
class _ModelLoadBalancingFixture:
    app: Flask
    tenant: Tenant
    account: Account
    configuration: ProviderConfiguration
    session_factory: sessionmaker[Session]
    engine: Engine


def _no_cooldown_ttl(_key: str) -> int:
    return -2


@contextmanager
def _raise_on_lb_config_insert(engine: Engine) -> Generator[None]:
    def raise_error(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        if statement.lstrip().upper().startswith("INSERT") and "load_balancing_model_configs" in statement:
            raise RuntimeError("forced insert failure")

    event.listen(engine, "before_cursor_execute", raise_error)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", raise_error)


@pytest.fixture
def lb_fixture(
    application_service_graph: ApplicationServices,
    sqlite_engine: Engine,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_ModelLoadBalancingFixture]:
    previous_storage = storage.__dict__.copy()
    previous_key_provider = key_provider_manager._provider
    with (
        TemporaryDirectory(prefix="model-lb-keys-") as storage_path,
        config_overrides_context(
            RBAC_ENABLED=False,
            LOGIN_DISABLED=True,
            KEY_PROVIDER_TYPE="local",
            STORAGE_TYPE="opendal",
            OPENDAL_SCHEME="fs",
        ),
    ):
        monkeypatch.setenv("OPENDAL_FS_ROOT", storage_path)
        test_app = Flask(__name__)
        test_app.extensions["application_services"] = application_service_graph
        test_app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=str(sqlite_engine.url))
        db.init_app(test_app)
        storage.init_app(test_app)
        key_provider_manager.init_app(test_app)
        monkeypatch.setattr(ext_redis.redis_client, "ttl", _no_cooldown_ttl)

        with sqlite_session_factory.begin() as session:
            tenant = Tenant(name="Model LB Workspace")
            account = make_account(
                account_id="lb-owner",
                name="Model Owner",
                email="lb-owner@example.com",
                role=TenantAccountRole.OWNER,
            )
            session.add_all([DifySetup(version="test"), tenant, account])
            session.flush()
            tenant.encrypt_public_key = key_provider_manager.provider.generate_key_pair(tenant.id)
            session.add(
                TenantAccountJoin(
                    tenant_id=tenant.id,
                    account_id=account.id,
                    role=TenantAccountRole.OWNER,
                    current=True,
                )
            )
            account._current_tenant = tenant

        configuration = ProviderConfiguration(
            tenant_id=tenant.id,
            provider=ProviderEntity(
                provider="openai",
                label=I18nObject(en_US="OpenAI"),
                supported_model_types=[ModelType.LLM],
                configurate_methods=[ConfigurateMethod.PREDEFINED_MODEL],
                provider_credential_schema=ProviderCredentialSchema(
                    credential_form_schemas=[
                        CredentialFormSchema(
                            variable="api_key",
                            label=I18nObject(en_US="API Key"),
                            type=FormType.SECRET_INPUT,
                        )
                    ]
                ),
            ),
            preferred_provider_type=ProviderType.SYSTEM,
            using_provider_type=ProviderType.SYSTEM,
            system_configuration=SystemConfiguration(enabled=False),
            custom_configuration=CustomConfiguration(provider=None, models=[]),
            model_settings=[],
        )
        configurations = ProviderConfigurations(tenant_id=tenant.id)
        configurations[str(ModelProviderID("openai"))] = configuration
        manager = ProviderManager(
            model_runtime=create_autospec(ModelRuntime, instance=True),
            session_maker=sqlite_session_factory,
        )
        manager._configurations_cache[tenant.id] = configurations

        test_app.extensions["application_services"] = replace(
            application_service_graph,
            model_settings=replace(
                application_service_graph.model_settings,
                providers=ProviderCommands(sqlite_session_factory, manager),
                balancing=ModelLoadBalancingRepository(provider_manager=manager, sessions=sqlite_session_factory),
            ),
        )
        try:
            yield _ModelLoadBalancingFixture(
                app=test_app,
                tenant=tenant,
                account=account,
                configuration=configuration,
                session_factory=sqlite_session_factory,
                engine=sqlite_engine,
            )
        finally:
            _is_setup_completed.reset_success()
            with test_app.app_context():
                db.session.remove()
                db.engine.dispose()
            storage.__dict__.clear()
            storage.__dict__.update(previous_storage)
            key_provider_manager._provider = previous_key_provider


class TestDefaultModelApi:
    def test_get_success(self, app: Flask) -> None:
        api = DefaultModelApi()
        method = unwrap(api.get)

        with (
            app.test_request_context(
                "/",
                query_string={"model_type": ModelType.LLM},
            ),
            patch("controllers.console.workspace.models.application_services") as service_mock,
        ):
            service_mock.return_value.model_catalog.get_default_model_of_model_type.return_value = {
                "model": "gpt-4",
                "model_type": ModelType.LLM,
                "provider": {
                    "tenant_id": "tenant1",
                    "provider": "openai",
                    "label": {"en_US": "OpenAI", "zh_Hans": "OpenAI"},
                    "supported_model_types": [ModelType.LLM],
                },
            }

            result = method(api, ParserGetDefault(model_type=ModelType.LLM), _ctx("tenant1"))

        assert "data" in result

    def test_post_success(self, app: Flask) -> None:
        api = DefaultModelApi()
        method = unwrap(api.post)

        payload = {
            "model_settings": [
                {
                    "model_type": ModelType.LLM,
                    "provider": "openai",
                    "model": "gpt-4",
                }
            ]
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            result = method(api, ParserPostDefault.model_validate(payload), _ctx("tenant1"))

        assert result["result"] == "success"
        service.return_value.model_settings.providers.update_default_models.assert_called_once_with(
            tenant_id="tenant1",
            model_settings=[DefaultModelSetting(model_type=ModelType.LLM, provider="openai", model="gpt-4")],
        )

    @pytest.mark.parametrize(
        "cleared_setting",
        [
            None,
            {"model_type": ModelType.TEXT_EMBEDDING},
            {"model_type": ModelType.TEXT_EMBEDDING, "provider": None, "model": None},
            {"model_type": ModelType.TEXT_EMBEDDING, "model": "text-embedding-3-small"},
            {"model_type": ModelType.TEXT_EMBEDDING, "provider": "openai"},
        ],
    )
    def test_post_removes_unconfigured_defaults(
        self,
        app: Flask,
        sqlite_session: Session,
        sqlite_session_factory: sessionmaker[Session],
        cleared_setting: dict[str, str | None] | None,
    ) -> None:
        sqlite_session.add_all(
            [
                TenantDefaultModel(
                    tenant_id="tenant1",
                    model_type=ModelType.TEXT_EMBEDDING,
                    provider_name="openai",
                    model_name="text-embedding-3-small",
                ),
                TenantDefaultModel(
                    tenant_id="other-tenant",
                    model_type=ModelType.TEXT_EMBEDDING,
                    provider_name="openai",
                    model_name="text-embedding-3-small",
                ),
            ]
        )
        sqlite_session.commit()
        model_settings: list[dict[str, str | None]] = [
            {"model_type": ModelType.LLM, "provider": "openai", "model": "gpt-4"}
        ]
        if cleared_setting is not None:
            model_settings.append(cleared_setting)
        payload = ParserPostDefault.model_validate({"model_settings": model_settings})
        manager = ProviderManager(model_runtime=Mock(), session_maker=sqlite_session_factory)
        configurations = ProviderConfigurations(tenant_id="tenant1")
        configuration = build_provider_configuration(provider_name=str(ModelProviderID("openai")))
        configuration.tenant_id = "tenant1"
        configuration.provider.models = [build_ai_model("gpt-4")]
        configurations[configuration.provider.provider] = configuration
        manager._configurations_cache["tenant1"] = configurations
        api = DefaultModelApi()

        with (
            app.test_request_context("/"),
            patch("adapters.model_catalog.settings.create_plugin_provider_manager", return_value=manager),
        ):
            result = unwrap(api.post)(api, payload, _ctx("tenant1"))

        assert result["result"] == "success"
        sqlite_session.expire_all()
        assert {
            (record.tenant_id, record.model_type, record.model_name)
            for record in sqlite_session.scalars(select(TenantDefaultModel))
        } == {
            ("tenant1", ModelType.LLM, "gpt-4"),
            ("other-tenant", ModelType.TEXT_EMBEDDING, "text-embedding-3-small"),
        }

    def test_post_empty_settings_clears_defaults(
        self, app: Flask, sqlite_session: Session, sqlite_session_factory: sessionmaker[Session]
    ) -> None:
        sqlite_session.add(
            TenantDefaultModel(
                tenant_id="tenant1", model_type=ModelType.LLM, provider_name="openai", model_name="gpt-4"
            )
        )
        sqlite_session.commit()
        manager = ProviderManager(model_runtime=Mock(), session_maker=sqlite_session_factory)
        api = DefaultModelApi()

        with (
            app.test_request_context("/"),
            patch("adapters.model_catalog.settings.create_plugin_provider_manager", return_value=manager),
        ):
            result = unwrap(api.post)(api, ParserPostDefault(model_settings=[]), _ctx("tenant1"))

        assert result["result"] == "success"
        assert sqlite_session.scalar(select(TenantDefaultModel)) is None

    def test_get_returns_empty_when_no_default(self, app: Flask) -> None:
        api = DefaultModelApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/", query_string={"model_type": ModelType.LLM}),
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            service.return_value.model_catalog.get_default_model_of_model_type.return_value = None

            result = method(api, ParserGetDefault(model_type=ModelType.LLM), _ctx("t1"))

        assert "data" in result


class TestModelProviderModelApi:
    def test_get_models_success(self, app: Flask) -> None:
        api = ModelProviderModelApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch("controllers.console.workspace.models.application_services") as service_mock,
        ):
            service_mock.return_value.model_catalog.models.by_provider.return_value = list[object]()

            result = method(api, _ctx("tenant1"), "openai")

        assert "data" in result

    def test_post_models_success(self, sqlite_session: Session, lb_fixture: _ModelLoadBalancingFixture) -> None:
        credential = ProviderCredential(
            tenant_id=lb_fixture.tenant.id,
            provider_name="openai",
            credential_name="primary",
            encrypted_config=LoadBalancingCredentials({"api_key": "enc-primary"}).model_dump_json(),
        )
        sqlite_session.add(credential)
        sqlite_session.commit()

        api = ModelProviderModelApi()
        method = unwrap(api.post)
        req_data = ParserPostModels(
            model="gpt-4",
            model_type=ModelType.LLM,
            config_from="predefined-model",
            load_balancing=LoadBalancingPayload(
                configs=[{"credential_id": credential.id, "enabled": True}],
                enabled=False,
            ),
        )

        with lb_fixture.app.test_request_context("/"):
            result, status = method(api, req_data, _ctx(lb_fixture.tenant.id), "openai")

        assert status == 200
        assert SimpleResultResponse.model_validate(result).result == "success"
        persisted = sqlite_session.scalar(
            select(LoadBalancingModelConfig).where(
                LoadBalancingModelConfig.tenant_id == lb_fixture.tenant.id,
                LoadBalancingModelConfig.provider_name == "openai",
                LoadBalancingModelConfig.model_name == "gpt-4",
            )
        )
        assert persisted is not None
        assert persisted.name == "primary"
        assert persisted.credential_id == credential.id

    def test_delete_model_success(self, app: Flask) -> None:
        api = ModelProviderModelApi()
        method = unwrap(api.delete)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result, status = method(api, ParserDeleteModels.model_validate(payload), _ctx("tenant1"), "openai")

        assert status == 204

    def test_delete_model_via_query_params(self, app: Flask) -> None:
        api = ModelProviderModelApi()
        method = unwrap(api.delete)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
        }

        with (
            app.test_request_context("/", method="DELETE", query_string=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result, status = method(api, ParserDeleteModels.model_validate(payload), _ctx("tenant1"), "openai")

        assert status == 204

    def test_get_models_returns_empty(self, app: Flask) -> None:
        api = ModelProviderModelApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            service.return_value.model_catalog.models.by_provider.return_value = list[object]()

            result = method(api, _ctx("t1"), "openai")

        assert "data" in result


class TestModelProviderModelCredentialApi:
    def test_get_credentials_success(self, sqlite_session: Session, lb_fixture: _ModelLoadBalancingFixture) -> None:
        sqlite_session.add(
            LoadBalancingModelConfig(
                tenant_id=lb_fixture.tenant.id,
                provider_name="openai",
                model_name="gpt-4",
                model_type=ModelType.LLM,
                name="primary",
                encrypted_config=LoadBalancingCredentials({"api_key": "enc-primary"}).model_dump_json(),
            )
        )
        sqlite_session.commit()

        api = ModelProviderModelCredentialApi()
        method = unwrap(api.get)

        with lb_fixture.app.test_request_context("/"):
            result = method(
                api,
                ParserGetCredentials(model="gpt-4", model_type=ModelType.LLM),
                _ctx(lb_fixture.tenant.id, lb_fixture.account.id),
                "openai",
            )

        response = ModelCredentialResponse.model_validate(result)
        assert response.credentials == {}
        assert response.load_balancing.enabled is False
        assert [config.name for config in response.load_balancing.configs] == ["primary"]

    def test_create_credential_success(self, app: Flask) -> None:
        api = ModelProviderModelCredentialApi()
        method = unwrap(api.post)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
            "credentials": {"key": "val"},
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result, status = method(api, ParserCreateCredential.model_validate(payload), _ctx("tenant1"), "openai")

        assert status == 201

    def test_get_empty_credentials(self, lb_fixture: _ModelLoadBalancingFixture) -> None:
        api = ModelProviderModelCredentialApi()
        method = unwrap(api.get)

        with lb_fixture.app.test_request_context("/"):
            result = method(
                api,
                ParserGetCredentials(model="gpt", model_type=ModelType.LLM),
                _ctx(lb_fixture.tenant.id, lb_fixture.account.id),
                "openai",
            )

        response = ModelCredentialResponse.model_validate(result)
        assert response.credentials == {}
        assert response.load_balancing.enabled is False
        assert response.load_balancing.configs == []

    def test_delete_success(self, app: Flask) -> None:
        api = ModelProviderModelCredentialApi()
        method = unwrap(api.delete)

        payload = {
            "model": "gpt",
            "model_type": ModelType.LLM,
            "credential_id": "123e4567-e89b-12d3-a456-426614174000",
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result, status = method(api, ParserDeleteCredential.model_validate(payload), _ctx("t1"), "openai")

        assert status == 204

    def test_delete_credential_via_query_params(self, app: Flask) -> None:
        api = ModelProviderModelCredentialApi()
        method = unwrap(api.delete)

        payload = {
            "model": "gpt",
            "model_type": ModelType.LLM,
            "credential_id": "123e4567-e89b-12d3-a456-426614174000",
        }

        with (
            app.test_request_context("/", method="DELETE", query_string=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result, status = method(api, ParserDeleteCredential.model_validate(payload), _ctx("t1"), "openai")

        assert status == 204


class TestModelProviderModelCredentialSwitchApi:
    def test_switch_success(self, app: Flask) -> None:
        api = ModelProviderModelCredentialSwitchApi()
        method = unwrap(api.post)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
            "credential_id": "abc",
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result = method(api, ParserSwitch.model_validate(payload), _ctx("tenant1"), "openai")

        assert result["result"] == "success"


class TestModelConfigurationPermission:
    @pytest.mark.parametrize(
        ("method", "payload", "call"),
        [
            ("POST", {"model_settings": []}, lambda: DefaultModelApi().post()),
            (
                "POST",
                {"model": "custom-model", "model_type": "llm"},
                lambda: ModelProviderModelApi().post(provider="custom-provider"),
            ),
            (
                "DELETE",
                {"model": "custom-model", "model_type": "llm"},
                lambda: ModelProviderModelApi().delete(provider="custom-provider"),
            ),
        ],
    )
    def test_writes_check_configure_models_permission(
        self, app: Flask, method: str, payload: dict[str, object], call: Callable[[], object]
    ) -> None:
        account = make_account(role=TenantAccountRole.OWNER, tenant=make_tenant(tenant_id="workspace"))
        with (
            app.test_request_context("/", method=method, json=payload),
            config_overrides_context(LOGIN_DISABLED=True, RBAC_ENABLED=True),
            patch("controllers.console.wraps._is_setup_completed", return_value=True),
            patch("services.enterprise.rbac_service.RBACService.CheckAccess.check", return_value=False) as access,
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            g._login_user = account
            with pytest.raises(Forbidden):
                call()

        service.assert_not_called()
        access.assert_called_once_with(
            "workspace",
            account.id,
            scene=RBACPermission.PLUGIN_MODEL_CONFIG,
            resource_type=None,
            resource_id=None,
        )


@pytest.mark.parametrize(
    ("call", "rbac", "error", "expected_checks"),
    [
        (lambda: ModelProviderModelApi().post(provider="provider"), True, Forbidden, 1),
        (lambda: ModelProviderModelCredentialApi().get(provider="provider"), True, Forbidden, 1),
        (lambda: ModelProviderModelEnableApi().patch(provider="provider"), True, AccountNotInitializedError, 0),
        (lambda: ModelProviderModelDisableApi().patch(provider="provider"), True, AccountNotInitializedError, 0),
        (lambda: ModelProviderModelEnableApi().patch(provider="provider"), False, Forbidden, 0),
        (lambda: DefaultModelApi().post(), False, Forbidden, 0),
    ],
)
def test_model_admission_rejects_in_route_order_before_parsing(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    call: Callable[[], object],
    rbac: bool,
    error: type[Exception],
    expected_checks: int,
) -> None:
    """An uninitialized member with invalid input sees the first denied gate for that route."""
    account = make_account(role=TenantAccountRole.NORMAL, tenant=make_tenant(), status=AccountStatus.UNINITIALIZED)
    checks = 0

    def deny(*_args: object, **_kwargs: object) -> bool:
        nonlocal checks
        checks += 1
        return False

    monkeypatch.setattr("controllers.console.wraps._is_setup_completed", lambda: True)
    monkeypatch.setattr("services.enterprise.rbac_service.RBACService.CheckAccess.check", deny)
    with (
        app.test_request_context("/", method="POST", json={}),
        config_overrides_context(LOGIN_DISABLED=True, RBAC_ENABLED=rbac),
    ):
        g._login_user = account
        with pytest.raises(error):
            call()
    assert checks == expected_checks


class TestModelEnableDisableApis:
    @pytest.mark.parametrize(
        ("resource", "operation"),
        [
            (ModelProviderModelEnableApi, "enable_model"),
            (ModelProviderModelDisableApi, "disable_model"),
        ],
    )
    @pytest.mark.parametrize(
        ("rbac_enabled", "role", "allowed"),
        [
            (False, TenantAccountRole.NORMAL, False),
            (False, TenantAccountRole.EDITOR, False),
            (False, TenantAccountRole.DATASET_OPERATOR, False),
            (False, TenantAccountRole.ADMIN, True),
            (False, TenantAccountRole.OWNER, True),
            (True, TenantAccountRole.NORMAL, True),
            (True, TenantAccountRole.OWNER, False),
        ],
    )
    def test_model_availability_requires_permission(
        self,
        app: Flask,
        resource: type[ModelProviderModelEnableApi] | type[ModelProviderModelDisableApi],
        operation: str,
        rbac_enabled: bool,
        role: TenantAccountRole,
        allowed: bool,
    ) -> None:
        account = make_account(role=role, tenant=make_tenant(tenant_id="workspace"))
        with (
            app.test_request_context("/", method="PATCH", json={"model": "custom-model", "model_type": "llm"}),
            config_overrides_context(LOGIN_DISABLED=True, RBAC_ENABLED=rbac_enabled),
            patch("controllers.console.wraps._is_setup_completed", return_value=True),
            patch("services.enterprise.rbac_service.RBACService.CheckAccess.check", return_value=allowed) as access,
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            g._login_user = account
            if allowed:
                assert resource().patch(provider="custom-provider") == {"result": "success"}
                getattr(service.return_value.model_settings.providers, operation).assert_called_once_with(
                    tenant_id="workspace", provider="custom-provider", model="custom-model", model_type="llm"
                )
            else:
                with pytest.raises(Forbidden):
                    resource().patch(provider="custom-provider")
                service.assert_not_called()

        if rbac_enabled:
            access.assert_called_once_with(
                "workspace",
                account.id,
                scene=RBACPermission.PLUGIN_MODEL_CONFIG,
                resource_type=None,
                resource_id=None,
            )
        else:
            access.assert_not_called()

    def test_enable_model(self, app: Flask) -> None:
        api = ModelProviderModelEnableApi()
        method = unwrap(api.patch)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result = method(api, ParserDeleteModels.model_validate(payload), _ctx("tenant1"), "openai")

        assert result["result"] == "success"

    def test_disable_model(self, app: Flask) -> None:
        api = ModelProviderModelDisableApi()
        method = unwrap(api.patch)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result = method(api, ParserDeleteModels.model_validate(payload), _ctx("tenant1"), "openai")

        assert result["result"] == "success"


class TestModelProviderModelValidateApi:
    def test_validate_success(self, app: Flask) -> None:
        api = ModelProviderModelValidateApi()
        method = unwrap(api.post)

        payload = {
            "model": "gpt-4",
            "model_type": ModelType.LLM,
            "credentials": {"key": "val"},
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services"),
        ):
            result = method(api, ParserValidate.model_validate(payload), _ctx("tenant1"), "openai")

        assert result["result"] == "success"

    @pytest.mark.parametrize("model_name", ["gpt-4", "gpt"])
    def test_validate_failure(self, app: Flask, model_name: str) -> None:
        api = ModelProviderModelValidateApi()
        method = unwrap(api.post)

        payload = {
            "model": model_name,
            "model_type": ModelType.LLM,
            "credentials": dict[str, object](),
        }

        with (
            app.test_request_context("/", json=payload),
            patch("controllers.console.workspace.models.application_services") as service_mock,
        ):
            service_mock.return_value.model_settings.providers.validate_model_credentials.side_effect = (
                CredentialsValidateFailedError("invalid")
            )

            result = method(api, ParserValidate.model_validate(payload), _ctx("tenant1"), "openai")

        assert result["result"] == "error"


class TestParameterAndAvailableModels:
    def test_parameter_rules(self, app: Flask) -> None:
        api = ModelProviderModelParameterRuleApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/", query_string={"model": "gpt-4"}),
            patch("controllers.console.workspace.models.application_services") as service_mock,
        ):
            service_mock.return_value.model_catalog.providers.get_model_parameter_rules.return_value = list[object]()

            result = method(api, ParserParameter(model="gpt-4"), _ctx("tenant1"), "openai")

        assert "data" in result

    def test_available_models(self, app: Flask) -> None:
        api = ModelProviderAvailableModelApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch("controllers.console.workspace.models.application_services") as service_mock,
        ):
            service_mock.return_value.model_catalog.models.by_type.return_value = list[object]()

            result = method(api, _ctx("tenant1"), ModelType.LLM)

        assert "data" in result

    def test_empty_rules(self, app: Flask) -> None:
        api = ModelProviderModelParameterRuleApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/", query_string={"model": "gpt"}),
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            service.return_value.model_catalog.providers.get_model_parameter_rules.return_value = list[object]()

            result = method(api, ParserParameter(model="gpt"), _ctx("t1"), "openai")

        assert result["data"] == []

    def test_no_models(self, app: Flask) -> None:
        api = ModelProviderAvailableModelApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/"),
            patch("controllers.console.workspace.models.application_services") as service,
        ):
            service.return_value.model_catalog.models.by_type.return_value = list[object]()

            result = method(api, _ctx("t1"), ModelType.LLM)

        assert result["data"] == []


class TestModelLoadBalancingSessionBoundary:
    def test_post_commits_settings_on_success(self, lb_fixture: _ModelLoadBalancingFixture) -> None:
        with lb_fixture.session_factory.begin() as seed_session:
            credential = ProviderCredential(
                tenant_id=lb_fixture.tenant.id,
                provider_name="openai",
                credential_name="primary",
                encrypted_config=LoadBalancingCredentials({"api_key": "enc-primary"}).model_dump_json(),
            )
            seed_session.add(credential)
            seed_session.flush()
            credential_id = credential.id

        req_payload = ParserPostModels(
            model="gpt-4o",
            model_type=ModelType.LLM,
            config_from="predefined-model",
            load_balancing=LoadBalancingPayload(
                configs=[{"credential_id": credential_id, "enabled": True}],
                enabled=False,
            ),
        ).model_dump(mode="json")

        with lb_fixture.app.test_request_context("/", method="POST", json=req_payload):
            g._login_user = lb_fixture.account
            response = ModelProviderModelApi().post(provider="openai")

        assert isinstance(response, tuple)
        result, status = response
        assert status == 200
        assert SimpleResultResponse.model_validate(result).result == "success"
        with lb_fixture.session_factory() as verify_session:
            row = verify_session.scalar(
                select(LoadBalancingModelConfig).where(
                    LoadBalancingModelConfig.tenant_id == lb_fixture.tenant.id,
                    LoadBalancingModelConfig.provider_name == "openai",
                    LoadBalancingModelConfig.model_name == "gpt-4o",
                )
            )
            assert row is not None
            assert row.name == "primary"
            assert row.credential_id == credential_id
            setting = verify_session.scalar(
                select(ProviderModelSetting).where(
                    ProviderModelSetting.tenant_id == lb_fixture.tenant.id,
                    ProviderModelSetting.provider_name == "openai",
                    ProviderModelSetting.model_name == "gpt-4o",
                )
            )
            assert setting is not None
            assert setting.load_balancing_enabled is False

    def test_post_rolls_back_settings_on_error(self, lb_fixture: _ModelLoadBalancingFixture) -> None:
        with lb_fixture.session_factory.begin() as seed_session:
            credential = ProviderCredential(
                tenant_id=lb_fixture.tenant.id,
                provider_name="openai",
                credential_name="primary",
                encrypted_config=LoadBalancingCredentials({"api_key": "enc-primary"}).model_dump_json(),
            )
            seed_session.add(credential)
            seed_session.flush()
            credential_id = credential.id

        req_payload = ParserPostModels(
            model="gpt-4o",
            model_type=ModelType.LLM,
            config_from="predefined-model",
            load_balancing=LoadBalancingPayload(
                configs=[{"credential_id": credential_id, "enabled": True}],
                enabled=False,
            ),
        ).model_dump(mode="json")

        with (
            lb_fixture.app.test_request_context("/", method="POST", json=req_payload),
            _raise_on_lb_config_insert(lb_fixture.engine),
        ):
            g._login_user = lb_fixture.account
            with pytest.raises(RuntimeError, match="forced insert failure"):
                ModelProviderModelApi().post(provider="openai")

        with lb_fixture.session_factory() as verify_session:
            row = verify_session.scalar(
                select(LoadBalancingModelConfig).where(LoadBalancingModelConfig.tenant_id == lb_fixture.tenant.id)
            )
            assert row is None

    def test_get_credentials_commits_lazy_inherit_config(self, lb_fixture: _ModelLoadBalancingFixture) -> None:
        lb_fixture.configuration.custom_configuration.provider = CustomProviderConfiguration(credentials={})

        with lb_fixture.app.test_request_context("/", query_string={"model": "gpt-4o", "model_type": ModelType.LLM}):
            g._login_user = lb_fixture.account
            result = ModelProviderModelCredentialApi().get(provider="openai")

        response = ModelCredentialResponse.model_validate(result)
        assert response.credentials == {}
        assert response.load_balancing.enabled is False
        assert [config.name for config in response.load_balancing.configs] == ["__inherit__"]
        with lb_fixture.session_factory() as verify_session:
            row = verify_session.scalar(
                select(LoadBalancingModelConfig).where(
                    LoadBalancingModelConfig.tenant_id == lb_fixture.tenant.id,
                    LoadBalancingModelConfig.name == "__inherit__",
                )
            )
            assert row is not None

    def test_get_credentials_rolls_back_settings_on_error(self, lb_fixture: _ModelLoadBalancingFixture) -> None:
        lb_fixture.configuration.custom_configuration.provider = CustomProviderConfiguration(credentials={})

        with (
            lb_fixture.app.test_request_context("/", query_string={"model": "gpt-4o", "model_type": ModelType.LLM}),
            _raise_on_lb_config_insert(lb_fixture.engine),
        ):
            g._login_user = lb_fixture.account
            with pytest.raises(RuntimeError, match="forced insert failure"):
                ModelProviderModelCredentialApi().get(provider="openai")

        with lb_fixture.session_factory() as verify_session:
            row = verify_session.scalar(
                select(LoadBalancingModelConfig).where(LoadBalancingModelConfig.tenant_id == lb_fixture.tenant.id)
            )
            assert row is None


@pytest.fixture(autouse=True)
def bind_settings(app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
