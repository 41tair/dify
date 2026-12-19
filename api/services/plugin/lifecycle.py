"""Orchestrate workspace plugin changes without crossing a SQL transaction during daemon calls."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from machinery.context import RequestContext
from runtime_contracts.plugin.bundle import PluginBundleDependency
from runtime_contracts.plugin.installation import (
    PluginDecodeResponse,
    PluginInstallTask,
    PluginInstallTaskStartResponse,
    PluginInstallTaskStatus,
    PluginVerification,
)
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin.catalog_contracts import InstalledPlugin


class PluginNotInstalledError(Exception):
    """The requested plugin is absent from the workspace catalog."""


class PluginUninstallError(Exception):
    """The daemon did not remove the installation."""


class _Installation(Protocol):
    @property
    def plugin_id(self) -> str: ...

    @property
    def installation_id(self) -> str: ...

    @property
    def plugin_unique_identifier(self) -> str: ...


class PluginCommands(Protocol):
    def list_plugins(self, tenant_id: str) -> Sequence[_Installation]: ...

    def fetch_plugin_manifest(self, tenant_id: str, plugin_unique_identifier: str) -> object: ...

    def decode_plugin_from_identifier(self, tenant_id: str, plugin_unique_identifier: str) -> PluginDecodeResponse: ...

    def upload_pkg(self, tenant_id: str, pkg: bytes, verify_signature: bool = False) -> PluginDecodeResponse: ...

    def upload_bundle(
        self, tenant_id: str, bundle: bytes, verify_signature: bool = False
    ) -> Sequence[PluginBundleDependency]: ...

    def install_from_identifiers(
        self, tenant_id: str, identifiers: Sequence[str], source: str, metas: list[dict[str, str]]
    ) -> PluginInstallTaskStartResponse: ...

    def fetch_plugin_installation_tasks(
        self, tenant_id: str, page: int, page_size: int
    ) -> Sequence[PluginInstallTask]: ...

    def fetch_plugin_installation_task(self, tenant_id: str, task_id: str) -> PluginInstallTask: ...

    def delete_plugin_installation_task(self, tenant_id: str, task_id: str) -> bool: ...

    def delete_all_plugin_installation_task_items(self, tenant_id: str) -> bool: ...

    def delete_plugin_installation_task_item(self, tenant_id: str, task_id: str, identifier: str) -> bool: ...

    def uninstall(self, tenant_id: str, plugin_installation_id: str) -> bool: ...

    def upgrade_plugin(
        self,
        tenant_id: str,
        original_plugin_unique_identifier: str,
        new_plugin_unique_identifier: str,
        source: str,
        meta: dict[str, str],
    ) -> PluginInstallTaskStartResponse: ...


@dataclass(frozen=True, slots=True)
class PluginTaskProgress:
    task: PluginInstallTask
    # Pending tasks invite another poll. Failed tasks offer no credential setup.
    poll: bool
    providers: tuple[InstalledPlugin, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class PluginLifecycleService:
    daemon: PluginCommands
    installed_by_id: Callable[[RequestContext], dict[str, InstalledPlugin]]
    require_signature: Callable[[], bool]
    check_scope: Callable[[PluginVerification | None], None]
    marketplace_enabled: bool
    download: Callable[[str], bytes]
    download_github: Callable[[str, str, str], bytes]
    record_install: Callable[[str], None]
    retain_version: Callable[[str, str], None]
    invalidate: Callable[[str], None]
    remove_credentials: Callable[[str, str], Sequence[str]]
    invalidate_credentials: Callable[[str, Sequence[str]], None]
    get_debugging_key: Callable[[str], str]
    debugging_host: str
    debugging_port: int
    package_limit: int
    bundle_limit: int

    def debugging(self, tenant_id: str) -> dict[str, str | int]:
        """Return a tenant key and the configured public connection details after admission."""
        return {"key": self.get_debugging_key(tenant_id), "host": self.debugging_host, "port": self.debugging_port}

    def _require_external_source(self) -> None:
        """Reject uploads and non-marketplace sources before a download or daemon call."""
        if self.require_signature():
            raise PluginInstallationForbiddenError("Plugin installation is restricted to marketplace only")

    def _upload(self, tenant_id: str, pkg: bytes, verify: bool) -> PluginDecodeResponse:
        """Stage the bytes with the requested signature check and validate the returned verification."""
        decoded = self.daemon.upload_pkg(tenant_id, pkg, verify_signature=verify)
        self.check_scope(decoded.verification)
        return decoded

    def upload_pkg(self, tenant_id: str, pkg: bytes) -> PluginDecodeResponse:
        """Check local policy before staging the package and verifying its category."""
        self._require_external_source()
        return self._upload(tenant_id, pkg, self.require_signature())

    def upload_pkg_from_github(self, tenant_id: str, repo: str, version: str, package: str) -> PluginDecodeResponse:
        """Recheck policy after the release download and before sending the package to the daemon."""
        self._require_external_source()
        pkg = self.download_github(repo, version, package)
        return self._upload(tenant_id, pkg, self.require_signature())

    def upload_bundle(self, tenant_id: str, bundle: bytes) -> Sequence[PluginBundleDependency]:
        """After source approval, decode bundle dependencies without installing them."""
        self._require_external_source()
        return self.daemon.upload_bundle(tenant_id, bundle, False)

    def _check_cached(self, tenant_id: str, identifier: str) -> None:
        """Cached packages must satisfy the current scope just like freshly uploaded ones."""
        decoded = self.daemon.decode_plugin_from_identifier(tenant_id, identifier)
        self.check_scope(decoded.verification)

    def _stage_marketplace(self, tenant_id: str, identifier: str, verify: bool, *, upgrade: bool) -> str:
        """Treat any manifest lookup failure as a cache miss. Only cached upgrades record an install event."""
        try:
            self.daemon.fetch_plugin_manifest(tenant_id, identifier)
        except Exception:
            decoded = self._upload(tenant_id, self.download(identifier), verify)
            return decoded.unique_identifier
        self._check_cached(tenant_id, identifier)
        if upgrade:
            self.record_install(identifier)
        return identifier

    def _install(
        self, tenant_id: str, identifiers: Sequence[str], source: str, metas: list[dict[str, str]]
    ) -> PluginInstallTaskStartResponse:
        """Send one verified batch and invalidate model metadata only after acceptance."""
        result = self.daemon.install_from_identifiers(tenant_id, identifiers, source, metas)
        self.invalidate(tenant_id)
        return result

    def install_from_local_pkg(
        self, tenant_id: str, plugin_unique_identifiers: Sequence[str]
    ) -> PluginInstallTaskStartResponse:
        """Verify the entire local batch before installing any identifier."""
        self._require_external_source()
        for identifier in plugin_unique_identifiers:
            self._check_cached(tenant_id, identifier)
        return self._install(
            tenant_id,
            plugin_unique_identifiers,
            "package",
            [{"plugin_unique_identifier": identifier} for identifier in plugin_unique_identifiers],
        )

    def install_from_github(
        self, tenant_id: str, plugin_unique_identifier: str, repo: str, version: str, package: str
    ) -> PluginInstallTaskStartResponse:
        """Validate the cached GitHub package before installing the requested release."""
        self._require_external_source()
        self._check_cached(tenant_id, plugin_unique_identifier)
        return self._install(
            tenant_id, [plugin_unique_identifier], "github", [{"repo": repo, "version": version, "package": package}]
        )

    def _require_marketplace(self) -> None:
        """A disabled marketplace fails before policy lookup and package staging."""
        if not self.marketplace_enabled:
            raise ValueError("marketplace is not enabled")

    def install_from_marketplace_pkg(
        self, tenant_id: str, plugin_unique_identifiers: Sequence[str]
    ) -> PluginInstallTaskStartResponse:
        """Preserve batch order, substituting actual identifiers only for newly downloaded packages."""
        self._require_marketplace()
        verify = self.require_signature()
        ids = [self._stage_marketplace(tenant_id, item, verify, upgrade=False) for item in plugin_unique_identifiers]
        return self._install(tenant_id, ids, "marketplace", [{"plugin_unique_identifier": item} for item in ids])

    def _upgrade(
        self, tenant_id: str, original: str, target: str, source: str, meta: dict[str, str]
    ) -> PluginInstallTaskStartResponse:
        """Notify retention before replacing the old version and invalidate metadata after the daemon succeeds."""
        self.retain_version(tenant_id, original)
        result = self.daemon.upgrade_plugin(tenant_id, original, target, source, meta)
        self.invalidate(tenant_id)
        return result

    def upgrade_plugin_with_marketplace(
        self, tenant_id: str, original_plugin_unique_identifier: str, new_plugin_unique_identifier: str
    ) -> PluginInstallTaskStartResponse:
        """Stage a distinct package while keeping the originally requested target for the upgrade."""
        self._require_marketplace()
        if original_plugin_unique_identifier == new_plugin_unique_identifier:
            raise ValueError("you should not upgrade plugin with the same plugin")
        self._stage_marketplace(tenant_id, new_plugin_unique_identifier, self.require_signature(), upgrade=True)
        return self._upgrade(
            tenant_id,
            original_plugin_unique_identifier,
            new_plugin_unique_identifier,
            "marketplace",
            {"plugin_unique_identifier": new_plugin_unique_identifier},
        )

    def upgrade_plugin_with_github(
        self,
        tenant_id: str,
        original_plugin_unique_identifier: str,
        new_plugin_unique_identifier: str,
        repo: str,
        version: str,
        package: str,
    ) -> PluginInstallTaskStartResponse:
        """Preserve the GitHub upgrade source gate and release metadata."""
        self._require_external_source()
        return self._upgrade(
            tenant_id,
            original_plugin_unique_identifier,
            new_plugin_unique_identifier,
            "github",
            {"repo": repo, "version": version, "package": package},
        )

    def uninstall(self, tenant_id: str, plugin_installation_id: str, *, preserve_credentials: bool = False) -> bool:
        """Resolve the trusted owner before removal. Failed, unknown and replacement removals keep credentials."""
        plugins = self.daemon.list_plugins(tenant_id)
        plugin = next((item for item in plugins if item.installation_id == plugin_installation_id), None)
        if plugin is not None:
            self.retain_version(tenant_id, plugin.plugin_unique_identifier)
        if not self.daemon.uninstall(tenant_id, plugin_installation_id):
            return False
        if plugin is not None and not preserve_credentials:
            provider_ids = self.remove_credentials(tenant_id, plugin.plugin_id)
            self.invalidate_credentials(tenant_id, provider_ids)
        self.invalidate(tenant_id)
        return True

    def delete_tasks(self, tenant_id: str, task_id: str | None = None, identifier: str | None = None) -> bool:
        """Delete the requested item, task or entire workspace history, never broadening an incomplete item request."""
        if identifier is not None:
            if task_id is None:
                raise ValueError("A task ID is required to delete a task item")
            return self.daemon.delete_plugin_installation_task_item(tenant_id, task_id, identifier)
        if task_id is not None:
            return self.daemon.delete_plugin_installation_task(tenant_id, task_id)
        return self.daemon.delete_all_plugin_installation_task_items(tenant_id)

    def fetch_install_tasks(self, tenant_id: str, page: int, page_size: int) -> Sequence[PluginInstallTask]:
        """Invalidate model discovery once if the returned page contains a terminal task."""
        tasks = self.daemon.fetch_plugin_installation_tasks(tenant_id, page, page_size)
        if any(task.status in (PluginInstallTaskStatus.Success, PluginInstallTaskStatus.Failed) for task in tasks):
            self.invalidate(tenant_id)
        return tasks

    def fetch_install_task(self, tenant_id: str, task_id: str) -> PluginInstallTask:
        """Only a terminal status invalidates the tenant model cache."""
        task = self.daemon.fetch_plugin_installation_task(tenant_id, task_id)
        if task.status in (PluginInstallTaskStatus.Success, PluginInstallTaskStatus.Failed):
            self.invalidate(tenant_id)
        return task

    def _providers(self, context: RequestContext, ids: Sequence[str]) -> tuple[InstalledPlugin, ...]:
        """Resolve provider metadata once and preserve the order and duplicates of requested plugin IDs."""
        installed = self.installed_by_id(context)
        return tuple(installed[key] for key in ids if key in installed)

    def start_install(
        self, context: RequestContext, identifiers: Sequence[str]
    ) -> tuple[PluginInstallTaskStartResponse, tuple[InstalledPlugin, ...]]:
        """Only synchronous completion offers immediate credential setup for the requested plugin IDs."""
        result = self.install_from_marketplace_pkg(context.active_workspace_id, identifiers)
        if not result.all_installed:
            return result, ()
        return result, self._providers(context, [item.split(":", 1)[0] for item in identifiers])

    def progress(self, context: RequestContext, task_id: str) -> PluginTaskProgress:
        """Offer polling only for pending/running tasks and provider setup only for successful tasks."""
        task = self.fetch_install_task(context.active_workspace_id, task_id)
        providers = (
            self._providers(context, [item.plugin_id for item in task.plugins])
            if task.status == PluginInstallTaskStatus.Success
            else ()
        )
        return PluginTaskProgress(
            task, task.status in (PluginInstallTaskStatus.Pending, PluginInstallTaskStatus.Running), providers
        )

    def uninstall_by_id(self, context: RequestContext, plugin_id: str) -> None:
        """Resolve an installed plugin in the admitted workspace before requesting daemon removal."""
        plugin = self.installed_by_id(context).get(plugin_id)
        if plugin is None:
            raise PluginNotInstalledError(f"Plugin {plugin_id} is not installed.")
        if not self.uninstall(context.active_workspace_id, plugin.installation_id):
            raise PluginUninstallError()
