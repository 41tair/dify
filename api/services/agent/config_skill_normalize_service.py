"""Normalize uploaded config skills into one canonical ToolFile reference.

This service keeps the existing skill package validation rules, enforces the
requested stable name, stores the normalized archive as one ToolFile, and
returns the persisted Soul reference metadata used by ``AgentConfigService``.
"""

from __future__ import annotations

from typing import Protocol

from domain.agent.config_names import validate_config_skill_name
from domain.agent.skill_package import NormalizedSkillPackage, SkillPackageError
from models.agent_config_entities import AgentConfigSkillRefConfig
from services.entities.file_access import StoredToolFile


class ConfigSkillPackages(Protocol):
    def validate_and_normalize(self, *, content: bytes, filename: str) -> NormalizedSkillPackage:
        """Validate an uploaded archive or raise SkillPackageError."""
        ...


class ConfigSkillFiles(Protocol):
    def create_file_by_raw(
        self,
        *,
        user_id: str,
        tenant_id: str,
        conversation_id: str | None,
        file_binary: bytes,
        mimetype: str,
        filename: str,
    ) -> StoredToolFile:
        """Store a normalized Skill archive and return its committed metadata."""
        ...


class ConfigSkillNormalizeService:
    """Validate, normalize, and persist one config skill archive."""

    def __init__(
        self,
        *,
        package_service: ConfigSkillPackages,
        tool_file_manager: ConfigSkillFiles,
    ) -> None:
        """Bind archive validation and storage without acquiring a database session."""
        self._package = package_service
        self._tool_files = tool_file_manager

    def normalize(
        self,
        *,
        content: bytes,
        filename: str,
        requested_name: str | None,
        tenant_id: str,
        user_id: str,
    ) -> AgentConfigSkillRefConfig:
        """Return a new file reference only when the archive matches the requested Skill."""
        package = self._package.validate_and_normalize(content=content, filename=filename)
        normalized_name = validate_config_skill_name(requested_name or package.manifest.name)
        if package.manifest.name != normalized_name:
            raise SkillPackageError(
                "skill_name_mismatch",
                "skill package name must match the requested config skill name",
                status_code=400,
            )

        tool_file = self._tool_files.create_file_by_raw(
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=None,
            file_binary=package.archive_bytes,
            mimetype="application/zip",
            filename=f"{normalized_name}.zip",
        )
        return AgentConfigSkillRefConfig(
            name=normalized_name,
            description=package.manifest.description,
            file_id=tool_file.id,
            size=tool_file.size,
            hash=package.manifest.hash,
            mime_type=tool_file.mimetype,
        )


__all__ = ["ConfigSkillNormalizeService"]
