from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from starlette.datastructures import UploadFile

from src.core.errors.exceptions import InstanceProcessingException

# Held in memory one at a time, per upload in flight.
DEFAULT_MULTIPART_PART_SIZE_BYTES = 8 * 1024 * 1024
# Signature v4 allows no longer lifetime.
MAX_PRESIGN_SECONDS = 7 * 24 * 60 * 60
OBJECT_MISSING = "The file does not exist."
OBJECT_TOO_LARGE = "The file exceeds the size limit."


@dataclass(frozen=True, slots=True)
class StoredObject:
    """One object as the bucket reports it. `etag` comes without the quotes
    S3 wraps it in, so two reports of one object compare equal."""

    key: str
    size: int
    etag: str
    last_modified: datetime


def validate_presign(key: str, expires_in: int, content_length: int = 0) -> None:
    """The checks every `S3ClientProtocol` runs before signing a link, so a test
    fake refuses what the real adapter refuses."""
    if "://" in key:
        raise InstanceProcessingException("S3 object key must not be a URL.")
    if not 1 <= expires_in <= MAX_PRESIGN_SECONDS:
        raise ValueError(f"expires_in must be within 1..{MAX_PRESIGN_SECONDS}.")
    if content_length < 0:
        raise ValueError("content_length cannot be negative.")


class S3ClientProtocol(Protocol):
    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> None: ...
    async def upload_uploadfile(
        self,
        key: str,
        file: UploadFile,
        *,
        content_type: str,
        bucket: str | None = None,
    ) -> None: ...
    async def upload_large_uploadfile(
        self,
        key: str,
        file: UploadFile,
        *,
        content_type: str,
        bucket: str | None = None,
        max_size_bytes: int,
        part_size_bytes: int = DEFAULT_MULTIPART_PART_SIZE_BYTES,
        cache_control: str | None = None,
    ) -> None: ...
    async def download_bytes(
        self, key: str, *, max_size_bytes: int, bucket: str | None = None
    ) -> bytes: ...
    async def delete_object(self, key: str, *, bucket: str | None = None) -> None: ...
    async def list_keys(
        self,
        *,
        prefix: str | None = None,
        bucket: str | None = None,
        max_keys: int | None = None,
    ) -> list[str]: ...
    def list_objects(
        self, *, prefix: str, bucket: str | None = None, page_size: int = 1000
    ) -> AsyncIterator[StoredObject]: ...
    async def head_object(
        self, key: str, *, bucket: str | None = None
    ) -> StoredObject | None: ...
    async def copy_object(
        self, source_key: str, destination_key: str, *, bucket: str | None = None
    ) -> None: ...
    async def generate_presigned_get_url(
        self,
        key: str,
        *,
        expires_in: int | None = None,
        bucket: str | None = None,
        download_name: str | None = None,
    ) -> str: ...
    async def generate_presigned_put_url(
        self,
        key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int | None = None,
        bucket: str | None = None,
    ) -> str: ...
    async def object_exists(self, key: str, *, bucket: str | None = None) -> bool: ...
    async def close(self) -> None: ...
