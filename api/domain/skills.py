"""File kinds and published identity shared by the Skill editor and Agent runtime."""

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict

from domain.agent.config_names import validate_config_skill_name


class SkillFileKind(StrEnum):
    """Draft file entry kind."""

    FILE = "file"
    DIRECTORY = "directory"


class SkillFileStorage(StrEnum):
    """How a draft file's content is stored."""

    TEXT = "text"
    TOOL_FILE = "tool_file"


class SkillVersionManifestFile(BaseModel):
    """One file entry captured in a published Skill snapshot manifest."""

    path: str
    mime_type: str | None = None
    size: int
    hash: str

    model_config = ConfigDict(extra="forbid")


class SkillVersionManifest(BaseModel):
    """Published Skill snapshot file index."""

    files: list[SkillVersionManifestFile]
    name: str | None = None
    display_name: str | None = None
    description: str | None = None

    model_config = ConfigDict(extra="forbid")


@dataclass(frozen=True, slots=True)
class SkillIdentity:
    """The public identity used for a Skill in both its manifest and SKILL.md."""

    name: str
    display_name: str
    description: str

    @classmethod
    def from_manifest(
        cls, *, name: str | None, display_name: str | None, description: str | None
    ) -> "SkillIdentity | None":
        """Use only the published metadata. A missing name selects legacy archive resolution."""
        if name is None:
            return None
        return cls(name, display_name or " ".join(part.capitalize() for part in name.split("-")), description or "")


def validate_skill_name(name: str) -> str:
    """Return a normalized Workspace Skill name or raise ValueError before looking up any bindings."""
    normalized = validate_config_skill_name(name)
    if normalized.startswith("-") or normalized.endswith("-") or "--" in normalized:
        raise ValueError("skill name must not start/end with '-' or contain consecutive '-'")
    if "_" in normalized:
        raise ValueError("skill name must use '-' instead of '_'")
    return normalized
