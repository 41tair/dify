"""Detached response values for public signed file delivery and plugin uploads."""

from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, NamedTuple


class UploadPreviewKind(StrEnum):
    FILE_PREVIEW = "file-preview"
    IMAGE_PREVIEW = "image-preview"


class UploadFileDeliveryRecord(NamedTuple):
    key: str
    name: str
    size: int
    extension: str
    mime_type: str | None


class UploadFileDelivery(NamedTuple):
    content: bytes | Iterator[bytes]
    file: UploadFileDeliveryRecord


class ToolFileDownload(NamedTuple):
    content: Iterator[bytes]
    mime_type: str | None
    filename: str | None
    size: int


PluginUploadUserFrom = Literal["account", "end-user"] | None


@dataclass(frozen=True, slots=True)
class PluginFileUploadResult:
    id: str
    reference: str
    name: str
    size: int
    extension: str
    mime_type: str
    preview_url: str
    source_url: str | None
    original_url: str | None
    user_id: str
    tenant_id: str
    conversation_id: str | None
    file_key: str
