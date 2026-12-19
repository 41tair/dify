"""Shared file mapping and signed URI request contracts for trusted inner callers."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from runtime_contracts.file_reference import is_canonical_file_reference


class RequestRequestUploadFile(BaseModel):
    """
    Request to upload file
    """

    filename: str
    mimetype: str
    conversation_id: str | None = None


class RequestDownloadFileMapping(BaseModel):
    """File mapping accepted by trusted download-request control-plane APIs."""

    transfer_method: Literal["local_file", "tool_file", "datasource_file", "remote_url"]
    reference: str | None = None
    url: str | None = None

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="after")
    def validate_locator(self) -> "RequestDownloadFileMapping":
        if self.transfer_method == "remote_url":
            if not self.url:
                raise ValueError("url is required when transfer_method is remote_url")
            if self.reference is not None:
                raise ValueError("reference is not allowed when transfer_method is remote_url")
            return self
        if not self.reference:
            raise ValueError("reference is required for non-remote file mappings")
        if not is_canonical_file_reference(self.reference):
            raise ValueError("reference must be a canonical Dify file reference")
        if self.url is not None:
            raise ValueError("url is not allowed for non-remote file mappings")
        return self


class RequestRequestDownloadFile(BaseModel):
    """Request to resolve a signed download URL for one runtime file mapping."""

    tenant_id: str
    user_id: str
    user_from: Literal["account", "end-user"]
    invoke_from: Literal[
        "service-api",
        "openapi",
        "web-app",
        "trigger",
        "explore",
        "debugger",
        "published",
        "validation",
    ]
    file: RequestDownloadFileMapping
    for_external: bool = True

    model_config = ConfigDict(extra="forbid")
