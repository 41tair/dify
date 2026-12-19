"""Construction of complete IM provider adapters from canonical credentials.

Provider adapters are imported inside each branch because their vendor SDKs
(notably ``lark_oapi``) take seconds to import, and this module is reachable
from ``create_app()``.
"""

from domain.human_input_v2.credential_test import CredentialTestFailure, CredentialTestSuccess
from domain.human_input_v2.entities import IMProvider
from domain.human_input_v2.im_credentials import (
    DingTalkCredentials,
    FeishuCredentials,
    IMProviderCredentials,
    LarkCredentials,
    MSTeamsCredentials,
    SlackCredentials,
    WeComCredentials,
)
from domain.human_input_v2.im_protocols import IMCardEventDecoder, IMProviderAdapter


def build_im_provider_adapter(credentials: IMProviderCredentials) -> IMProviderAdapter:
    """Construct one provider for validated credentials, loading only its vendor SDK."""
    match credentials:
        case SlackCredentials():
            from .slack import SlackIMProviderAdapter

            return SlackIMProviderAdapter(credentials)
        case FeishuCredentials():
            from .feishu_lark import FeishuIMProviderAdapter

            return FeishuIMProviderAdapter(credentials)
        case LarkCredentials():
            from .feishu_lark import LarkIMProviderAdapter

            return LarkIMProviderAdapter(credentials)
        case DingTalkCredentials():
            from .dingtalk import DingTalkIMProviderAdapter

            return DingTalkIMProviderAdapter(credentials)
        case MSTeamsCredentials():
            from .ms_teams import MSTeamsIMProviderAdapter

            return MSTeamsIMProviderAdapter(credentials)
        case WeComCredentials():
            from .wecom import WeComIMProviderAdapter

            return WeComIMProviderAdapter(credentials)
        case _:
            raise TypeError("unsupported IM provider credentials")


def check_credentials(credentials: IMProviderCredentials) -> CredentialTestSuccess | CredentialTestFailure:
    """Check one resolved credential document, closing the adapter on success and failure."""
    adapter = build_im_provider_adapter(credentials)
    try:
        return adapter.test_credentials()
    finally:
        adapter.close()


__all__ = ["build_im_provider_adapter", "check_credentials"]


def card_decoder(provider: IMProvider) -> IMCardEventDecoder | None:
    from adapters.human_input_v2.im_provider.dingtalk import DingTalkIMProviderAdapter
    from adapters.human_input_v2.im_provider.feishu_lark import FeishuIMProviderAdapter, LarkIMProviderAdapter
    from adapters.human_input_v2.im_provider.ms_teams import MSTeamsIMProviderAdapter
    from adapters.human_input_v2.im_provider.slack import SlackIMProviderAdapter
    from adapters.human_input_v2.im_provider.wecom import WeComIMProviderAdapter

    match provider:
        case IMProvider.SLACK:
            return SlackIMProviderAdapter.card_event_decoder()
        case IMProvider.FEISHU:
            return FeishuIMProviderAdapter.card_event_decoder()
        case IMProvider.LARK:
            return LarkIMProviderAdapter.card_event_decoder()
        case IMProvider.MS_TEAMS:
            return MSTeamsIMProviderAdapter.card_event_decoder()
        case IMProvider.DING_TALK:
            return DingTalkIMProviderAdapter.card_event_decoder()
        case IMProvider.WE_COM:
            return WeComIMProviderAdapter.card_event_decoder()
