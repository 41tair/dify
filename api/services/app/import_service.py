"""DSL import use cases shared by account and delegated enterprise callers."""

from typing import Protocol
from uuid import uuid4

from machinery.context import RequestContext
from services.dsl_content import YamlUrlFetchError, required_yaml_source
from services.entities.account_entities import AccountSnapshot
from services.entities.dsl_entities import AppImportParams, CheckDependenciesResult, DraftGuardedImportParams, Import
from services.entities.dsl_import_status import ImportMode, ImportStatus
from services.workflow.dsl_import import DslImportService


class ImportAccounts(Protocol):
    def find_by_email(self, email: str) -> AccountSnapshot | None: ...


class AppDefinitionImports(Protocol):
    def import_dsl(
        self, context: RequestContext, params: AppImportParams, *, preserve_agent_bindings: bool = False
    ) -> Import: ...

    def confirm_definition(self, context: RequestContext, import_id: str) -> Import: ...

    def check_dependencies(self, context: RequestContext, app_id: str) -> CheckDependenciesResult: ...


class AppImportService:
    def __init__(self, *, accounts: ImportAccounts, definitions: AppDefinitionImports, rules: DslImportService) -> None:
        """Use the additional graph and revision rules only for guarded imports."""
        self._rules = rules
        self._accounts = accounts
        self._definitions = definitions

    def import_app(
        self, context: RequestContext, params: AppImportParams, *, preserve_agent_bindings: bool = False
    ) -> Import:
        return self._definitions.import_dsl(context, params, preserve_agent_bindings=preserve_agent_bindings)

    def import_checked(self, context: RequestContext, params: DraftGuardedImportParams) -> Import:
        """Check an admitted source before writing. Preserve the revision for the locked check and confirmation."""
        mode = ImportMode(params.mode)
        source = required_yaml_source(mode=mode, yaml_url=params.yaml_url, yaml_content=params.yaml_content)
        try:
            yaml_content = self._rules.prepare(
                context, mode=mode, source=source, app_id=params.app_id, draft_hash=params.draft_hash
            )
        except YamlUrlFetchError as error:
            return Import(id=str(uuid4()), status=ImportStatus.FAILED, error=str(error))
        prepared = params.model_copy(
            update={"mode": ImportMode.YAML_CONTENT.value, "yaml_content": yaml_content, "yaml_url": None}
        )
        return self.import_app(context, prepared)

    def import_as_creator(
        self,
        *,
        workspace_id: str,
        creator_email: str,
        params: AppImportParams,
        request_id: str,
        trace_id: str | None,
    ) -> Import | None:
        account = self._accounts.find_by_email(creator_email)
        if account is None or account.status != "active" or account.email != creator_email:
            return None
        context = RequestContext(request_id, trace_id, account.id, workspace_id)
        return self.import_app(context, params)

    def confirm_import(self, context: RequestContext, import_id: str) -> Import:
        return self._definitions.confirm_definition(context, import_id)

    def check_dependencies(self, context: RequestContext, app_id: str) -> CheckDependenciesResult:
        return self._definitions.check_dependencies(context, app_id)
