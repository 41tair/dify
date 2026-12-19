"""Issue version-specific upload grants and retain the workflow initiator's file ownership.

Grants only authorize uploads, not approvals. Recheck the delivery's current
recipient authorization and both form deadlines for every upload. Storage and
remote fetching take place after closing all authorization/owner read sessions.
"""

from collections.abc import Callable
from typing import Literal

import jwt
from pydantic import BaseModel, ConfigDict, ValidationError

from libs.datetime_utils import to_utc_timestamp
from services.entities.remote_file import RemoteFileUploadResult
from services.human_input_file_upload_service import resolve_upload_owner
from services.human_input_v2.upload_contracts import (
    V2_UPLOAD_TOKEN_PREFIX,
    FormFileWriter,
    HumanInputUploadToken,
    HumanInputV2UploadContext,
    InvalidUploadTokenError,
    PublicUploadForms,
    RemoteUploads,
    UploadOwners,
)
from services.workflow.run_queries import RunReader

_UPLOAD_AUDIENCE = "human-input-v2-file-upload"


class _PublicGrant(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    surface: Literal["public"] = "public"
    form_token: str


class HumanInputV2FileUploadService:
    def __init__(
        self,
        *,
        forms: PublicUploadForms,
        owners: UploadOwners,
        runs: RunReader,
        files: FormFileWriter,
        remote_files: RemoteUploads,
        sign_file: Callable[[str], str],
        secret_key: Callable[[], str],
    ) -> None:
        """Bind versioned grants to the same scoped readers and file capabilities used at submission."""
        self._forms = forms
        self._owners = owners
        self._runs = runs
        self._files = files
        self._remote_files = remote_files
        self._sign_file = sign_file
        self._secret_key = secret_key

    def issue_public_upload_token(self, form_token: str) -> HumanInputUploadToken:
        grant = _PublicGrant(form_token=form_token)
        form = self._forms.authorize_public_form(form_token=form_token)
        resolve_upload_owner(form, self._runs, self._owners)
        expires_at = min(form.expiration_time, form.global_timeout_deadline)
        claims = {**grant.model_dump(), "aud": _UPLOAD_AUDIENCE, "exp": to_utc_timestamp(expires_at)}
        token = jwt.encode(claims, self._secret_key(), algorithm="HS256")
        return HumanInputUploadToken(upload_token=V2_UPLOAD_TOKEN_PREFIX + token, expires_at=expires_at)

    def validate_upload_token(self, upload_token: str) -> HumanInputV2UploadContext:
        if not upload_token.startswith(V2_UPLOAD_TOKEN_PREFIX):
            raise InvalidUploadTokenError()
        try:
            claims = jwt.decode(
                upload_token.removeprefix(V2_UPLOAD_TOKEN_PREFIX),
                self._secret_key(),
                algorithms=["HS256"],
                audience=_UPLOAD_AUDIENCE,
                options={"require": ["exp", "aud"]},
            )
            grant = _PublicGrant.model_validate(claims)
        except (jwt.PyJWTError, ValidationError) as exc:
            raise InvalidUploadTokenError() from exc
        form = self._forms.authorize_public_form(form_token=grant.form_token)
        return HumanInputV2UploadContext(form=form, owner=resolve_upload_owner(form, self._runs, self._owners))

    def upload_local_file(
        self, *, context: HumanInputV2UploadContext, filename: str, content: bytes, mimetype: str
    ) -> RemoteFileUploadResult:
        uploaded = self._files.upload_file(
            filename=filename,
            content=content,
            mimetype=mimetype,
            actor=context.owner,
            tenant_id=str(context.form.tenant_id),
        )
        return RemoteFileUploadResult(
            id=uploaded.id,
            name=uploaded.name,
            size=uploaded.size,
            extension=uploaded.extension,
            url=self._sign_file(uploaded.id),
            mime_type=uploaded.mime_type,
            created_by=uploaded.created_by,
            created_at=uploaded.created_at,
        )

    def upload_remote_file(self, *, context: HumanInputV2UploadContext, url: str) -> RemoteFileUploadResult:
        return self._remote_files.upload_from_url(url=url, actor=context.owner, tenant_id=str(context.form.tenant_id))
