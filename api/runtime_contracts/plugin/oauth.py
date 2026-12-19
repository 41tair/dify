"""Plugin OAuth authorization responses shared by daemon clients and API handlers."""

from pydantic import BaseModel, Field


class PluginOAuthAuthorizationUrlResponse(BaseModel):
    authorization_url: str = Field(description="The URL of the authorization.")
