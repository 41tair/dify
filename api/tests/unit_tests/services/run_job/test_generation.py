from collections.abc import Iterable

import pytest

from enums.app import AppMode
from enums.creator import CreatorUserRole
from runtime_contracts.generation import InvokeFrom
from services.run_job import JobOwner
from services.run_job.generation import OpenApiRunService
from tests.unit_tests.services.run_job.fakes import ClosableFrames


def test_failed_audit_releases_the_undelivered_stream() -> None:
    frames = ClosableFrames()

    class Runtime:
        def generate(self, **_kwargs: object) -> Iterable[str]:
            return frames

    def fail_audit(**_kwargs: str) -> None:
        raise RuntimeError("audit failed")

    service = OpenApiRunService(runtime=Runtime(), audit=fail_audit)
    with pytest.raises(RuntimeError, match="audit failed"):
        service.generate(
            owner=JobOwner(
                tenant_id="workspace", app_id="app", caller_role=CreatorUserRole.ACCOUNT, caller_id="caller"
            ),
            mode=AppMode.CHAT,
            resource_access=False,
            args={},
            invoke_from=InvokeFrom.OPENAPI,
            plan=None,
        )
    assert frames.closed
