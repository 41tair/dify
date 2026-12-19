"""Enable KnowledgeFS for tests of its trusted inner API routes."""

from collections.abc import Callable

import pytest
from flask import Flask

from enums import DeploymentEdition
from extensions.application_services.knowledge_fs import KnowledgeFSInnerServices
from tests.helpers.unit.knowledge_fs_inner import bind_inner


@pytest.fixture(autouse=True)
def _enabled_knowledge_fs(config_overrides: Callable[..., None]) -> None:
    config_overrides(
        DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY,
        KNOWLEDGE_FS_ENABLED=True,
        KNOWLEDGE_FS_COMMUNITY_DEV_ENABLED=True,
    )


@pytest.fixture
def app() -> Flask:
    return Flask(__name__)


@pytest.fixture(autouse=True)
def inner(app: Flask) -> KnowledgeFSInnerServices:
    return bind_inner(app)
