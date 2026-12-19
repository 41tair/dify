"""Bind the inner KnowledgeFS reader to the same tenant records as the writer."""

from dataclasses import replace

import pytest

from extensions.ext_application_services import ApplicationServices
from extensions.ext_storage import storage
from services.knowledge_fs.query_image_service import QueryImageService


@pytest.fixture
def image_reader(application_service_graph: ApplicationServices) -> QueryImageService:
    """Keep the real composition and defer the storage read to each test's in-memory backend."""
    return replace(
        application_service_graph.knowledge_fs.inner.images, open_stream=lambda key: storage.load(key, stream=True)
    )
