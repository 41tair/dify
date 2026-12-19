from collections.abc import Callable
from types import SimpleNamespace

from pydantic import JsonValue
from pytest_mock import MockerFixture

from adapters.model_catalog.agents import AgentProviderClient
from core.plugin.entities.plugin_daemon import PluginDaemonRawResponse

_Transformer = Callable[[PluginDaemonRawResponse], PluginDaemonRawResponse]


def _raw_response(data: JsonValue) -> PluginDaemonRawResponse:
    return PluginDaemonRawResponse(code=0, message="", data=data)


def _agent_provider(name: str = "agent") -> SimpleNamespace:
    return SimpleNamespace(
        plugin_id="org/plugin",
        declaration=SimpleNamespace(
            identity=SimpleNamespace(name=name),
            strategies=[SimpleNamespace(identity=SimpleNamespace(provider=""))],
        ),
    )


class TestAgentProviderClient:
    def test_fetch_agent_strategy_providers(self, mocker: MockerFixture) -> None:
        client = AgentProviderClient()
        provider = _agent_provider("remote")

        def fake_request(
            _method: str, _path: str, _type: object, *, transformer: _Transformer, **_kwargs: object
        ) -> list[SimpleNamespace]:
            payload = _raw_response(
                [
                    {
                        "declaration": {
                            "identity": {"name": "remote"},
                            "strategies": [{"identity": {"provider": "old"}}],
                        }
                    }
                ]
            )
            transformed = transformer(payload)
            assert transformed.data == [
                {
                    "declaration": {
                        "identity": {"name": "remote"},
                        "strategies": [{"identity": {"provider": "remote"}}],
                    }
                }
            ]
            return [provider]

        request_mock = mocker.patch.object(client, "_request_with_plugin_daemon_response", side_effect=fake_request)

        result = client.fetch_agent_strategy_providers("tenant-1")

        assert request_mock.call_count == 1
        assert result[0].declaration.identity.name == "org/plugin/remote"
        assert result[0].declaration.strategies[0].identity.provider == "org/plugin/remote"

    def test_fetch_agent_strategy_provider(self, mocker: MockerFixture) -> None:
        client = AgentProviderClient()
        provider = _agent_provider("provider")

        def fake_request(
            _method: str, _path: str, _type: object, *, transformer: _Transformer, **_kwargs: object
        ) -> SimpleNamespace:
            skipped = _raw_response(None)
            assert transformer(skipped) == skipped
            payload = _raw_response({"declaration": {"strategies": [{"identity": {"provider": "old"}}]}})
            assert transformer(payload).data == {
                "declaration": {"strategies": [{"identity": {"provider": "provider"}}]}
            }
            return provider

        request_mock = mocker.patch.object(client, "_request_with_plugin_daemon_response", side_effect=fake_request)

        result = client.fetch_agent_strategy_provider("tenant-1", "org/plugin/provider")

        assert request_mock.call_count == 1
        assert result.declaration.identity.name == "org/plugin/provider"
        assert result.declaration.strategies[0].identity.provider == "org/plugin/provider"
