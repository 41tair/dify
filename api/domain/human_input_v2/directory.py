"""Credential-free snapshots used to reconcile provider identities with contacts."""

from dataclasses import dataclass
from typing import NewType

ProviderUserId = NewType("ProviderUserId", str)


@dataclass(frozen=True, slots=True)
class Avatar:
    """Downloaded provider image, independent of transport and credentials."""

    mime_type: str
    data: bytes


@dataclass(frozen=True, slots=True)
class DirectoryEntry:
    """Provider identity and downloaded avatar from one directory snapshot."""

    provider_user_id: ProviderUserId
    display_name: str | None
    email: str | None
    avatar: Avatar | None = None
