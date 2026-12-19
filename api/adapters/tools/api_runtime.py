"""Runtime, schema discovery and credential operations for detached API providers."""

import json
import logging
from collections.abc import Callable
from contextlib import closing
from typing import Any, cast

from pydantic import TypeAdapter
from sqlalchemy.orm import Session, sessionmaker

from adapters.tools.api_parser import ApiBasedToolSchemaParser
from adapters.tools.api_provider import ApiToolProviderController
from core.helper import ssrf_proxy
from core.helper.provider_cache import NoOpProviderCredentialCache, SingletonProviderCredentialsCache
from core.helper.provider_encryption import ProviderConfigEncrypter
from core.tools.__base.tool_runtime import ToolRuntime
from core.tools.utils.encryption import create_tool_provider_encrypter
from enums.tool import ApiProviderAuthType, ApiProviderSchemaType, ToolProviderType
from runtime_contracts.i18n import I18nObject
from runtime_contracts.provider_entities import ProviderConfig, ProviderConfigType
from runtime_contracts.tools.api import ToolApiEntity
from runtime_contracts.tools.labels import EmojiIconDict, emoji_icon_adapter
from runtime_contracts.tools.providers import ToolProviderApiEntity
from services.tools.api_bundle import ApiToolBundle
from services.tools.api_contracts import (
    ApiProviderRecord,
    ApiSchemaParseResult,
    ApiToolPreviewResult,
    ApiToolProviderDetail,
    RemoteSchemaResult,
)
from services.tools.tools_transform_service import ToolTransformService

logger = logging.getLogger(__name__)
_credentials_adapter = TypeAdapter(dict[str, Any])


def _dump_api_tool_bundles(tool_bundles: list[ApiToolBundle]) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], TypeAdapter(list[ApiToolBundle]).dump_python(tool_bundles, mode="json"))


def _dump_provider_configs(configs: list[ProviderConfig]) -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], TypeAdapter(list[ProviderConfig]).dump_python(configs, mode="json"))


def _credentials(provider: ApiProviderRecord) -> dict[str, Any]:
    """Recover stored credentials, accepting the legacy empty or malformed credential representation."""
    try:
        return _credentials_adapter.validate_json(provider.credentials_str)
    except ValueError:
        return {}


def _auth_type(credentials: dict[str, Any]) -> ApiProviderAuthType:
    """Resolve the historical API key alias or default an unknown stored scheme to no auth."""
    if credentials.get("auth_type") in ("api_key_header", "api_key"):
        return ApiProviderAuthType.API_KEY_HEADER
    if credentials.get("auth_type") == "api_key_query":
        return ApiProviderAuthType.API_KEY_QUERY
    return ApiProviderAuthType.NONE


class ApiToolRuntime:
    def __init__(self, sessions: sessionmaker[Session], request_env: str | None) -> None:
        """Bind an explicit schema environment and the factory used by lazy execution callers."""
        self._sessions = sessions
        self._request_env = request_env

    def _controller(self, provider: ApiProviderRecord, auth_type: ApiProviderAuthType) -> ApiToolProviderController:
        """Build the runtime from a detached provider without reopening a request transaction."""
        return ApiToolProviderController.from_settings(
            provider, auth_type, author=provider.author or "", session_maker=self._sessions
        )

    def parser_api_schema(self, schema: str) -> ApiSchemaParseResult:
        """
        parse api schema to tool bundle
        """
        try:
            warnings: dict[str, str] = {}
            try:
                tool_bundles, schema_type = ApiBasedToolSchemaParser.auto_parse_to_tool_bundle(
                    schema, warning=warnings, request_env=self._request_env
                )
            except Exception as e:
                raise ValueError(f"invalid schema: {str(e)}") from e

            credentials_schema = [
                ProviderConfig(
                    name="auth_type",
                    type=ProviderConfigType.SELECT,
                    required=True,
                    default="none",
                    options=[
                        ProviderConfig.Option(value="none", label=I18nObject(en_US="None", zh_Hans="无")),
                        ProviderConfig.Option(value="api_key", label=I18nObject(en_US="Api Key", zh_Hans="Api Key")),
                    ],
                    placeholder=I18nObject(en_US="Select auth type", zh_Hans="选择认证方式"),
                ),
                ProviderConfig(
                    name="api_key_header",
                    type=ProviderConfigType.TEXT_INPUT,
                    required=False,
                    placeholder=I18nObject(en_US="Enter api key header", zh_Hans="输入 api key header，如：X-API-KEY"),
                    default="api_key",
                    help=I18nObject(en_US="HTTP header name for api key", zh_Hans="HTTP 头部字段名，用于传递 api key"),
                ),
                ProviderConfig(
                    name="api_key_value",
                    type=ProviderConfigType.TEXT_INPUT,
                    required=False,
                    placeholder=I18nObject(en_US="Enter api key", zh_Hans="输入 api key"),
                    default="",
                ),
            ]

            return cast(
                ApiSchemaParseResult,
                {
                    "schema_type": schema_type.value,
                    "parameters_schema": _dump_api_tool_bundles(tool_bundles),
                    "credentials_schema": _dump_provider_configs(credentials_schema),
                    "warning": warnings,
                },
            )
        except Exception as e:
            raise ValueError(f"invalid schema: {str(e)}") from e

    def convert_schema_to_tool_bundles(
        self, schema: str, extra_info: dict[str, Any] | None = None
    ) -> tuple[list[ApiToolBundle], ApiProviderSchemaType]:
        """
        convert schema to tool bundles

        :return: the list of tool bundles, description
        """
        try:
            return ApiBasedToolSchemaParser.auto_parse_to_tool_bundle(
                schema, extra_info=extra_info, request_env=self._request_env
            )
        except Exception as e:
            raise ValueError(f"invalid schema: {str(e)}") from e

    def remote_schema(self, url: str) -> RemoteSchemaResult:
        """
        get api tool provider remote schema
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"
            " Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
            "Accept": "*/*",
        }

        try:
            with closing(ssrf_proxy.get(url, headers=headers, timeout=10)) as response:
                if response.status_code != 200:
                    raise ValueError(f"Got status code {response.status_code}")
                schema = response.text

            # try to parse schema, avoid SSRF attack
            self.parser_api_schema(schema)
        except Exception as e:
            logger.exception("parse api schema error")
            raise ValueError("invalid schema, please check the url you provided") from e

        return {"schema": schema}

    @staticmethod
    def evict(tenant_id: str, name: str) -> None:
        """Drop a removed name after commit so a replacement cannot inherit the previous provider's credentials."""
        SingletonProviderCredentialsCache(
            tenant_id=tenant_id, provider_type=ToolProviderType.API.value, provider_identity=name
        ).delete()

    @staticmethod
    def _restore_key(
        provider: ApiProviderRecord, controller: ApiToolProviderController, values: dict[str, Any]
    ) -> bool:
        """Restore only an echoed API key from this row, without reading or writing the name-based execution cache."""
        submitted = values.get("api_key_value")
        if not isinstance(submitted, str) or "*" not in submitted:
            return False
        encrypter = ProviderConfigEncrypter(
            tenant_id=provider.tenant_id,
            config=[field.to_basic_provider_config() for field in controller.get_credentials_schema()],
            provider_config_cache=NoOpProviderCredentialCache(),
        )
        original = encrypter.decrypt(_credentials(provider))
        if submitted != encrypter.mask_plugin_credentials(original).get("api_key_value"):
            return False
        values["api_key_value"] = original["api_key_value"]
        return True

    def encrypt(
        self, provider: ApiProviderRecord, credentials: dict[str, Any], *, updating: bool
    ) -> tuple[str, Callable[[], None] | None]:
        """Restore echoed masked fields before encryption and defer update cache eviction to the caller."""
        if "auth_type" not in credentials:
            raise ValueError("auth_type is required")
        controller = self._controller(provider, ApiProviderAuthType.value_of(credentials["auth_type"]))
        controller.load_bundled_tools(provider.tools)
        encrypter, cache = create_tool_provider_encrypter(tenant_id=provider.tenant_id, controller=controller)
        values = dict(credentials)
        if updating:
            self._restore_key(provider, controller, values)
        return json.dumps(dict(encrypter.encrypt(values))), cache.delete if updating else None

    def detail(self, provider: ApiProviderRecord, *, mask: bool) -> ApiToolProviderDetail:
        """Render a masked detail for HTTP or unmasked credentials for an authorized migration."""
        credentials = _credentials(provider)
        controller = self._controller(provider, _auth_type(credentials))
        encrypter, _ = create_tool_provider_encrypter(tenant_id=provider.tenant_id, controller=controller)
        decrypted = encrypter.decrypt(credentials)
        try:
            icon: EmojiIconDict = emoji_icon_adapter.validate_json(provider.icon)
        except ValueError:
            icon = {"background": "#252525", "content": "😁"}
        return ApiToolProviderDetail(
            schema_type=provider.schema_type.value,
            schema=provider.schema,
            tools=provider.tools,
            icon=icon,
            description=provider.description,
            credentials=encrypter.mask_plugin_credentials(decrypted) if mask else decrypted,
            privacy_policy=provider.privacy_policy,
            custom_disclaimer=provider.custom_disclaimer,
            labels=list(provider.labels),
        )

    def tools(self, provider: ApiProviderRecord) -> list[ToolApiEntity]:
        """Convert the stored bundles to the tools visible on this provider."""
        return [
            ToolTransformService.convert_tool_entity_to_api_entity(
                tool, tenant_id=provider.tenant_id, labels=list(provider.labels)
            )
            for tool in provider.tools
        ]

    def stored_controller(self, provider: ApiProviderRecord) -> ApiToolProviderController:
        """Resolve the stored authentication scheme, accepting legacy API key names."""
        return self._controller(provider, _auth_type(json.loads(provider.credentials_str)))

    def catalog_entry(self, provider: ApiProviderRecord) -> ToolProviderApiEntity | None:
        """Keep malformed controllers out of the mixed catalogue without decrypting any credentials."""
        try:
            controller = self.stored_controller(provider)
        except Exception:
            logger.warning("Failed to create controller for API provider %s", provider.id)
            return None
        if provider.author is None:
            raise ValueError(f"user is None for api provider {provider.id}")
        return ToolTransformService.api_provider_summary(
            controller,
            provider=provider,
            author=provider.author,
            credentials={},
            decrypt_credentials=False,
            labels=list(provider.labels),
        )

    def summary(self, provider: ApiProviderRecord) -> ToolProviderApiEntity:
        """Build the authorized provider catalogue from the same snapshot as its tools and author."""
        if provider.author is None:
            raise ValueError(f"user is None for api provider {provider.id}")
        credentials = json.loads(provider.credentials_str)
        controller = self._controller(provider, _auth_type(credentials))
        labels = list(provider.labels)
        result = ToolTransformService.api_provider_summary(
            controller,
            provider=provider,
            author=provider.author,
            credentials=credentials,
            decrypt_credentials=True,
            labels=labels,
        )
        ToolTransformService.repack_provider(tenant_id=provider.tenant_id, provider=result)
        result.tools = [
            ToolTransformService.convert_tool_entity_to_api_entity(tool, tenant_id=provider.tenant_id, labels=labels)
            for tool in controller.load_bundled_tools(provider.tools)
        ]
        return result

    def preview(
        self,
        tenant_id: str,
        provider: ApiProviderRecord,
        tool_bundles: list[ApiToolBundle],
        tool_name: str,
        credentials: dict[str, Any],
        parameters: dict[str, Any],
    ) -> ApiToolPreviewResult:
        """Preview after releasing the query. A stored key may only be reused for the same saved operation."""
        if "auth_type" not in credentials:
            raise ValueError("auth_type is required")

        # get auth type, none or api key
        auth_type = ApiProviderAuthType.value_of(credentials["auth_type"])

        # create provider entity
        provider_controller = self._controller(provider, auth_type)
        # load tools into provider entity
        provider_controller.load_bundled_tools(tool_bundles)

        if provider.id and self._restore_key(provider, provider_controller, credentials):
            operation = next(bundle for bundle in tool_bundles if bundle.operation_id == tool_name)
            if not any(
                stored.operation_id == tool_name
                and stored.method == operation.method
                and stored.server_url == operation.server_url
                for stored in provider.tools
            ):
                return {"error": "Provide a new API key to preview a changed operation."}

        try:
            provider_controller.validate_credentials_format(credentials)
            # get tool
            tool = provider_controller.get_tool(tool_name)
            tool = tool.fork_tool_runtime(
                runtime=ToolRuntime(
                    credentials=credentials,
                    tenant_id=tenant_id,
                )
            )
            result = tool.validate_credentials(credentials, parameters)
        except Exception as e:
            return {"error": str(e)}

        return {"result": result or "empty response"}


def read_api_tool_provider(
    provider: str, tenant_id: str, mask: bool = True, *, session: Session
) -> ApiToolProviderDetail:
    """Use the caller's migration snapshot without taking ownership of its transaction."""
    from libs.session_factory import sessionmaker_for
    from repositories.tools.api_tool_providers import read_provider

    record = read_provider(session, tenant_id, provider)
    if record is None:
        raise ValueError(f"you have not added provider {provider}")
    return ApiToolRuntime(sessionmaker_for(session), None).detail(record, mask=mask)
