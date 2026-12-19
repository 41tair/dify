"""Exercise real inner composition with in-memory object storage and no provider connections."""

from dataclasses import dataclass

from flask import Flask
from sqlalchemy.orm import sessionmaker

from extensions.application_services.knowledge_fs import KnowledgeFSInnerServices, build_inner_services
from repositories.knowledge_fs.query_image_file_repository import SQLAlchemyQueryImageFileRepository
from services.knowledge_fs.object_storage import KnowledgeFSObjectStorageService
from tests.helpers.unit.knowledge_fs_storage import FakeStorage


@dataclass(frozen=True)
class _KnowledgeFS:
    inner: KnowledgeFSInnerServices


@dataclass(frozen=True)
class _Services:
    knowledge_fs: _KnowledgeFS


def bind_inner(app: Flask, inner: KnowledgeFSInnerServices | None = None) -> KnowledgeFSInnerServices:
    if inner is None:
        inner = build_inner_services(
            objects=KnowledgeFSObjectStorageService(backend=FakeStorage()),
            files=SQLAlchemyQueryImageFileRepository(session_maker=sessionmaker()),
        )
    app.extensions["application_services"] = _Services(_KnowledgeFS(inner))
    return inner
