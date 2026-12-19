"""Exercise provider discovery, visibility, masking and cache isolation together."""

from contextvars import copy_context
from dataclasses import replace
from datetime import timedelta
from typing import override
from uuid import uuid4

import httpx

from adapters.trigger.client import PluginTriggerClient
from enums.credentials import PermissionEnum
from extensions.ext_application_services import application_services
from extensions.ext_redis import RedisClientWrapper
from machinery.context import RequestContext
from models.utils.trigger_endpoint import generate_plugin_trigger_endpoint_url
from repositories.credentials.query_repository import CredentialQueryRepository
from repositories.trigger.subscription_repository import TriggerSubscriptionRepository
from services.trigger.provider_gateway import PluginTriggerProviderQuery
from services.trigger.provider_loader import PluginTriggerProviderLoader
from services.trigger.subscription_codec import CachedTriggerSubscriptionCodec, ProviderTriggerSubscriptionCodec
from services.trigger.subscription_query_service import TriggerSubscriptionQueryService
from tests.unit_tests.controllers.console.workspace import test_trigger_oauth_client
from tests.unit_tests.controllers.console.workspace.test_trigger_oauth_client import _PROVIDER, _Harness
from tests.unit_tests.controllers.console.workspace.test_trigger_subscription_query import _add_subscription
from tests.unit_tests.services.trigger.provider_test_helpers import (
    make_constructor,
    make_provider_config,
    make_provider_entity,
)

application_redis = test_trigger_oauth_client.application_redis
harness = test_trigger_oauth_client.harness


class _Cache(RedisClientWrapper):
    def __init__(self) -> None:
        super().__init__()
        self.entries: dict[str | bytes, bytes] = {}

    @override
    def get(self, name: str | bytes) -> bytes | None:
        return self.entries.get(name)

    @override
    def setex(self, name: str | bytes, time: int | timedelta, value: object) -> bool:
        assert time == 86400
        assert isinstance(value, str)
        self.entries[name] = value.encode()
        return True

    @override
    def delete(self, *names: str | bytes) -> int:
        return sum(self.entries.pop(name, None) is not None for name in names)


def test_describe_keeps_credentials_masked_and_scoped_after_admission(harness: _Harness) -> None:
    field = make_provider_config(name="token")
    provider = make_provider_entity(
        name="github", constructor=make_constructor(credentials_schema=[field]), subscription_schema=[field]
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert all(not session.in_transaction() for session in harness.metadata.sessions)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "message": "",
                "data": {
                    "provider": "github",
                    "plugin_id": "langgenius/github",
                    "plugin_unique_identifier": "langgenius/github:1.0.0@test",
                    "declaration": provider.model_dump(mode="json"),
                },
            },
        )

    with harness.app.app_context(), httpx.Client(transport=httpx.MockTransport(respond)) as http:
        cipher = ProviderTriggerSubscriptionCodec().for_schema(
            tenant_id=harness.tenant_id, schema=[field.to_basic_provider_config()]
        )
        row = _add_subscription(
            harness,
            credentials=cipher.encrypt({"token": "abcd1234"}),
            properties=dict(cipher.encrypt({"token": "efgh5678"})),
        )
        _add_subscription(harness, name="private", visibility=PermissionEnum.ONLY_ME, user_id=str(uuid4()))
        _add_subscription(harness, name="foreign", tenant_id=str(uuid4()))
        redis = _Cache()
        cache = CachedTriggerSubscriptionCodec(redis=redis)
        catalog = PluginTriggerProviderQuery(
            providers=PluginTriggerProviderLoader(client=PluginTriggerClient(httpx_client=http))
        )
        subscriptions = TriggerSubscriptionQueryService(
            endpoint_url=generate_plugin_trigger_endpoint_url,
            codec=cache,
            credentials=CredentialQueryRepository(session_factory=harness.session_factory),
            subscriptions=TriggerSubscriptionRepository(session_factory=harness.session_factory),
            schemas=catalog,
        )
        operations = replace(
            application_services().triggers.provider_operations,
            providers=catalog,
            subscriptions=subscriptions,
        )
        ctx = RequestContext(
            request_id="request",
            trace_id=None,
            account_id=harness.account_id,
            active_workspace_id=harness.tenant_id,
            interface_language="zh-Hans",
        )
        with_context = copy_context()
        _, language, visible = with_context.run(
            operations.describe, ctx, _PROVIDER, can_read_subscriptions=lambda: True
        )
        assert language == "zh-Hans"
        assert visible is not None
        [masked] = visible
        assert masked.id == row.id
        assert masked.credentials == {"token": "ab****34"}
        assert masked.properties == {"token": "ef****78"}
        assert len(requests) == 1
        assert requests[0].url.path.endswith(f"/plugin/{harness.tenant_id}/management/trigger")
        runtime = with_context.run(subscriptions.get_for_execution, tenant_id=harness.tenant_id, subscription_id=row.id)
        assert runtime is not None
        assert runtime.credentials == {"token": "abcd1234"}
        assert runtime.subscription.properties == {"token": "efgh5678"}
        assert len(redis.entries) == 2
        cache.invalidate_properties(tenant_id=harness.tenant_id, provider_id=_PROVIDER, subscription_id=row.id)
        assert len(redis.entries) == 1
        cache.invalidate(tenant_id=harness.tenant_id, provider_id=_PROVIDER, subscription_id=row.id)
        assert not redis.entries
