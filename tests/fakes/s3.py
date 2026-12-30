from collections.abc import AsyncIterator
from datetime import UTC, datetime
import hashlib

from starlette.datastructures import UploadFile

from src.core.errors.exceptions import (
    InfrastructureException,
    InstanceNotFoundException,
    InstanceProcessingException,
    PayloadTooLargeException,
)
from src.core.storage.s3.adapter import (
    MAX_LIST_PAGE_SIZE,
    MIN_MULTIPART_PART_SIZE_BYTES,
)
from src.core.storage.s3.interface import (
    DEFAULT_MULTIPART_PART_SIZE_BYTES,
    OBJECT_MISSING,
    OBJECT_TOO_LARGE,
    StoredObject,
    validate_presign,
)

DEFAULT_PRESIGN_SECONDS = 60


class InMemoryS3Client:
    def __init__(
        self,
        default_bucket: str = "test-bucket",
        max_upload_size_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        self._max_upload_size_bytes = max_upload_size_bytes
        self._default_bucket = default_bucket
        self._buckets: dict[str, dict[str, bytes]] = {}
        self._modified: dict[str, dict[str, datetime]] = {}
        self.closed = False

    def _get_modified(self, bucket: str | None) -> dict[str, datetime]:
        return self._modified.setdefault(bucket or self._default_bucket, {})

    def _stored(self, key: str, bucket: str | None) -> StoredObject:
        data = self._get_bucket(bucket)[key]
        return StoredObject(
            key=key,
            size=len(data),
            etag=hashlib.md5(data, usedforsecurity=False).hexdigest(),
            last_modified=self._get_modified(bucket)[key],
        )

    def set_last_modified(
        self, key: str, value: datetime, *, bucket: str | None = None
    ) -> None:
        if value.tzinfo is None:
            raise ValueError("last_modified must be timezone-aware.")
        if key not in self._get_bucket(bucket):
            raise InstanceNotFoundException(OBJECT_MISSING)
        self._get_modified(bucket)[key] = value

    def _get_bucket(self, bucket: str | None) -> dict[str, bytes]:
        name = bucket or self._default_bucket
        if name not in self._buckets:
            self._buckets[name] = {}
        return self._buckets[name]

    @property
    def objects(self) -> dict[str, bytes]:
        """Contents of the default bucket, keyed by object key."""
        return self._get_bucket(None)

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> None:
        target = self._get_bucket(bucket)
        target[key] = data
        self._get_modified(bucket)[key] = datetime.now(UTC)

    async def upload_uploadfile(
        self,
        key: str,
        file: UploadFile,
        *,
        content_type: str,
        bucket: str | None = None,
    ) -> None:
        await file.seek(0)
        data = await file.read()
        if len(data) > self._max_upload_size_bytes:
            raise PayloadTooLargeException("Upload file size exceeds configured limit.")
        await self.upload_bytes(key, data, bucket=bucket, content_type=content_type)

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
    ) -> None:
        if part_size_bytes < MIN_MULTIPART_PART_SIZE_BYTES:
            raise InfrastructureException("Multipart part size must be at least 5 MB.")
        await file.seek(0)
        data = await file.read()
        if len(data) > max_size_bytes:
            raise PayloadTooLargeException("Upload file size exceeds configured limit.")
        await self.upload_bytes(
            key,
            data,
            bucket=bucket,
            content_type=content_type,
            cache_control=cache_control,
        )

    async def download_bytes(
        self, key: str, *, max_size_bytes: int, bucket: str | None = None
    ) -> bytes:
        source = self._get_bucket(bucket)
        if key not in source:
            raise InstanceNotFoundException(OBJECT_MISSING)
        if len(source[key]) > max_size_bytes:
            raise PayloadTooLargeException(OBJECT_TOO_LARGE)
        return source[key]

    async def delete_object(self, key: str, *, bucket: str | None = None) -> None:
        source = self._get_bucket(bucket)
        source.pop(key, None)
        self._get_modified(bucket).pop(key, None)

    async def list_keys(
        self,
        *,
        prefix: str | None = None,
        bucket: str | None = None,
        max_keys: int | None = None,
    ) -> list[str]:
        source = self._get_bucket(bucket)
        keys = sorted(key for key in source if key.startswith(prefix or ""))
        return keys if max_keys is None else keys[: max(max_keys, 0)]

    async def generate_presigned_get_url(
        self,
        key: str,
        *,
        expires_in: int | None = None,
        bucket: str | None = None,
        download_name: str | None = None,
    ) -> str:
        name = bucket or self._default_bucket
        ttl = DEFAULT_PRESIGN_SECONDS if expires_in is None else expires_in
        validate_presign(key, ttl)
        return f"https://s3.local/{name}/{key}?op=get&expires_in={ttl}"

    async def generate_presigned_put_url(
        self,
        key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int | None = None,
        bucket: str | None = None,
    ) -> str:
        name = bucket or self._default_bucket
        ttl = DEFAULT_PRESIGN_SECONDS if expires_in is None else expires_in
        validate_presign(key, ttl, content_length)
        return f"https://s3.local/{name}/{key}?op=put&expires_in={ttl}"

    async def object_exists(self, key: str, *, bucket: str | None = None) -> bool:
        source = self._get_bucket(bucket)
        return key in source

    async def list_objects(
        self, *, prefix: str, bucket: str | None = None, page_size: int = 1000
    ) -> AsyncIterator[StoredObject]:
        if not 1 <= page_size <= MAX_LIST_PAGE_SIZE:
            raise ValueError(f"page_size must be within 1..{MAX_LIST_PAGE_SIZE}.")
        for key in sorted(self._get_bucket(bucket)):
            if key.startswith(prefix):
                yield self._stored(key, bucket)

    async def head_object(
        self, key: str, *, bucket: str | None = None
    ) -> StoredObject | None:
        if key not in self._get_bucket(bucket):
            return None
        return self._stored(key, bucket)

    async def copy_object(
        self, source_key: str, destination_key: str, *, bucket: str | None = None
    ) -> None:
        if source_key == destination_key:
            raise InstanceProcessingException(
                "S3 copy source and destination must differ."
            )
        source = self._get_bucket(bucket)
        if source_key not in source:
            raise InstanceNotFoundException(OBJECT_MISSING)
        source[destination_key] = source[source_key]
        self._get_modified(bucket)[destination_key] = datetime.now(UTC)

    async def close(self) -> None:
        self.closed = True
