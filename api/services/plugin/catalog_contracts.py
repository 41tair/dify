"""Catalog snapshots are independent of the daemon and contain no mutable runtime controllers."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class LatestPluginCache(BaseModel):
    plugin_id: str
    version: str
    unique_identifier: str
    status: Literal["active", "deleted"]
    deprecated_reason: str
    alternative_plugin_id: str


class MarketplaceVerification(BaseModel):
    model_config = ConfigDict(extra="ignore")

    authorized_category: str


class MarketplaceSearchItem(BaseModel):
    """The fields read from one marketplace search hit; the rest are ignored."""

    model_config = ConfigDict(extra="ignore")

    plugin_id: str
    latest_version: str
    latest_package_identifier: str
    category: str
    label: dict[str, str]
    brief: dict[str, str]
    verification: MarketplaceVerification | None = None
    install_count: int


class MarketplaceSearchPage(BaseModel):
    model_config = ConfigDict(extra="ignore")

    plugins: list[MarketplaceSearchItem]
    total: int


class MarketplaceSearchUnavailableError(Exception):
    """The marketplace could not be reached or did not return a search page."""


class CatalogUnavailableError(Exception):
    """The plugin daemon failed while listing installed plugins."""


class CatalogRequestError(Exception):
    """A daemon rejected the caller's request."""


@dataclass(frozen=True, slots=True)
class InstalledPlugin:
    plugin_id: str
    installation_id: str
    identifier: str
    category: str
    label: Mapping[str, str]
    version: str
    source: str
    # None indicates that this installation does not supply a provider of that type.
    model_provider: str | None
    tool_provider: str | None


@dataclass(frozen=True, slots=True)
class CategoryPage:
    plugins: Sequence[Mapping[str, Any]]
    has_more: bool
    builtin_tools: Sequence[Mapping[str, Any]]


@dataclass(frozen=True, slots=True)
class CatalogPage:
    plugins: Sequence[Mapping[str, Any]]
    total: int
