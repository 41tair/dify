"""Validated metadata shared by remote file readers and the Console schema."""

from pydantic import BaseModel


class FileInfo(BaseModel):
    filename: str
    extension: str
    mimetype: str
    size: int
