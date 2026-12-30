import asyncio
from collections.abc import AsyncIterator
import math
import re
from types import TracebackType
from typing import Any, Self
from urllib.parse import quote

import aioboto3
from botocore.config import Config
from botocore.exceptions import ClientError
from starlette.datastructures import UploadFile

from loggers import get_logger
from src.core.errors.describe import describe_error
from src.core.errors.exceptions import (
    InfrastructureException,
    InstanceNotFoundException,
    InstanceProcessingException,
    PayloadTooLargeException,
)
from src.core.storage.s3.interface import (
    DEFAULT_MULTIPART_PART_SIZE_BYTES,
    OBJECT_MISSING,
    OBJECT_TOO_LARGE,
    S3ClientProtocol,
    StoredObject,
    validate_presign,
)

MIN_MULTIPART_PART_SIZE_BYTES = 5 * 1024 * 1024
MAX_MULTIPART_PARTS = 10_000
MAX_LIST_PAGE_SIZE = 1000
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
# The checksum botocore adds to each part by itself.
MULTIPART_CHECKSUM = "CRC32"
# A cancelled request and close() wait for the abort, inside the 30s gunicorn
# drains in and the 35s of stop_grace_period.
ABORT_TIMEOUT_SECONDS = 5
logger = get_logger(__name__)


_UNSAFE_FILENAME_CHARS = re.compile(r'[^\x20-\x7e]|["\\;%]')


def _attachment_disposition(download_name: str) -> str:
    """RFC 6266 header: an ASCII fallback plus the exact UTF-8 name (RFC 5987). A
    percent sign never reaches the fallback raw, since some user agents decode it."""
    fallback = _UNSAFE_FILENAME_CHARS.sub("_", download_name)
    encoded = quote(download_name, safe="")
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{encoded}"


class S3Adapter(S3ClientProtocol):
    def __init__(
        self,
        *,
        bucket: str,
        region: str,
        access_key: str,
        secret_key: str,
        default_presign_ttl: int,
        endpoint_url: str | None = None,
        addressing_style: str | None = None,
        signature_version: str = "s3v4",
        verify_ssl: bool = True,
        ca_bundle: str | None = None,
        treat_access_denied_as_missing: bool = False,
        connect_timeout_seconds: int = 5,
        read_timeout_seconds: int = 60,
        retry_max_attempts: int = 3,
        retry_mode: str = "standard",
        max_upload_size_bytes: int = 10 * 1024 * 1024,
    ) -> None:
        self._bucket = bucket
        self._region = region
        self._access_key = access_key
        self._secret_key = secret_key
        self._default_presign_ttl = default_presign_ttl
        self._endpoint_url = endpoint_url
        self._verify_ssl = verify_ssl
        self._ca_bundle = ca_bundle
        self._treat_access_denied_as_missing = treat_access_denied_as_missing
        self._max_upload_size_bytes = max_upload_size_bytes
        self._session = aioboto3.Session()
        self._client_cm: Any = None
        self._client: Any = None
        # A task nothing refers to may be collected before it finishes.
        self._aborts: set[asyncio.Task[None]] = set()
        self._client_config = Config(
            signature_version=signature_version,
            # "auto" presigns for the global host, which regions opened after March
            # 2019 refuse. botocore still puts a dotted bucket name into the path.
            s3={
                "addressing_style": addressing_style
                or ("path" if endpoint_url else "virtual")
            },
            connect_timeout=connect_timeout_seconds,
            read_timeout=read_timeout_seconds,
            # `max_attempts` would count the retries only, without the first request.
            retries={"total_max_attempts": retry_max_attempts, "mode": retry_mode},
            # Not every S3-compatible storage accepts the checksum trailer botocore
            # adds to each upload by default.
            **(
                {
                    "request_checksum_calculation": "when_required",
                    "response_checksum_validation": "when_required",
                }
                if endpoint_url
                else {}
            ),
        )

    async def __aenter__(self) -> Self:
        self._client_cm = self._session.client(
            "s3",
            region_name=self._region,
            aws_access_key_id=self._access_key,
            aws_secret_access_key=self._secret_key,
            endpoint_url=self._endpoint_url or None,
            config=self._client_config,
            verify=self._ca_bundle or self._verify_ssl,
        )
        self._client = await self._client_cm.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # The work inside the block is done: a client that fails to close must
        # neither report it as failed nor replace the error it raised.
        try:
            await self.close(exc_type, exc, tb)
        except Exception as error:
            logger.warning(
                "[S3Adapter] client failed to close: %s", describe_error(error)
            )

    def _get_bucket(self, bucket: str | None) -> str:
        return bucket or self._bucket

    def _ensure_client(self) -> Any:
        if self._client is None:
            raise InfrastructureException(
                "S3 client is not initialized. Use 'async with S3Adapter(...):'."
            )
        return self._client

    async def upload_bytes(
        self,
        key: str,
        data: bytes,
        *,
        bucket: str | None = None,
        content_type: str | None = None,
        cache_control: str | None = None,
    ) -> None:
        """`cache_control` is served back as the `Cache-Control` header of every GET."""
        client = self._ensure_client()
        put_kwargs: dict[str, Any] = {
            "Bucket": self._get_bucket(bucket),
            "Key": key,
            "Body": data,
        }
        if content_type:
            put_kwargs["ContentType"] = content_type
        if cache_control:
            put_kwargs["CacheControl"] = cache_control
        await client.put_object(**put_kwargs)

    async def upload_uploadfile(
        self,
        key: str,
        file: UploadFile,
        *,
        content_type: str,
        bucket: str | None = None,
    ) -> None:
        """For small files.

        `content_type` is the caller's decision: the type the client declared may be
        text/html, which a browser would open on the bucket's domain.
        """
        client = self._ensure_client()
        if file.size is None:
            await self.upload_bytes(
                key=key,
                data=await self._read_uploadfile_with_limit(file),
                bucket=bucket,
                content_type=content_type,
            )
            return
        self._check_upload_size(file.size, self._max_upload_size_bytes)
        await file.seek(0)
        await client.put_object(
            Bucket=self._get_bucket(bucket),
            Key=key,
            Body=file.file,
            ContentType=content_type,
        )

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
        """Upload a large UploadFile using multipart upload.

        `max_size_bytes` is checked against the declared size and the bytes read,
        since a declared size may lie. A failed or cancelled upload is aborted; one
        whose abort fails, or that is cancelled while being created, is left to the
        bucket's lifecycle rule for incomplete uploads.
        """
        if part_size_bytes < MIN_MULTIPART_PART_SIZE_BYTES:
            raise InfrastructureException("Multipart part size must be at least 5 MB.")
        size = file.size or 0
        self._check_upload_size(size, max_size_bytes)
        # A declared size may lie, so an empty or missing one is asked for a byte.
        if size == 0 and not await self._has_body(file):
            await self.upload_bytes(
                key=key,
                data=b"",
                bucket=bucket,
                content_type=content_type,
                cache_control=cache_control,
            )
            return
        part_size_bytes = max(
            part_size_bytes,
            self._round_up_to_megabyte(math.ceil(size / MAX_MULTIPART_PARTS)),
        )
        client = self._ensure_client()
        await file.seek(0)
        bucket_name = self._get_bucket(bucket)
        create_kwargs: dict[str, Any] = {
            "Bucket": bucket_name,
            "Key": key,
            "ContentType": content_type,
        }
        if cache_control:
            create_kwargs["CacheControl"] = cache_control
        if not self._endpoint_url:
            # S3 wants the algorithm of the parts named here.
            create_kwargs["ChecksumAlgorithm"] = MULTIPART_CHECKSUM

        response = await client.create_multipart_upload(**create_kwargs)
        upload_id = response["UploadId"]
        parts: list[dict[str, Any]] = []

        try:
            bytes_read = 0
            while chunk := await file.read(part_size_bytes):
                bytes_read += len(chunk)
                self._check_upload_size(bytes_read, max_size_bytes)
                part_number = len(parts) + 1
                if part_number > MAX_MULTIPART_PARTS:
                    raise PayloadTooLargeException(
                        "Multipart upload exceeds the maximum number of parts."
                    )
                upload_response = await client.upload_part(
                    Bucket=bucket_name,
                    Key=key,
                    PartNumber=part_number,
                    UploadId=upload_id,
                    Body=chunk,
                )
                parts.append(self._completed_part(upload_response, part_number))
            if not parts:
                raise InfrastructureException("Empty stream for non-empty file.")

            await client.complete_multipart_upload(
                Bucket=bucket_name,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )
        except BaseException:
            # A cancelled request must not cancel the abort: it runs on, and
            # close() waits for it.
            abort = asyncio.create_task(
                self._abort_multipart_upload(
                    client, Bucket=bucket_name, Key=key, UploadId=upload_id
                )
            )
            self._aborts.add(abort)
            abort.add_done_callback(self._aborts.discard)
            await asyncio.shield(abort)
            raise

    def _completed_part(
        self, response: dict[str, Any], part_number: int
    ) -> dict[str, Any]:
        part = {"ETag": response["ETag"], "PartNumber": part_number}
        checksum = f"Checksum{MULTIPART_CHECKSUM}"
        if checksum in response:
            part[checksum] = response[checksum]
        return part

    async def _has_body(self, file: UploadFile) -> bool:
        await file.seek(0)
        return bool(await file.read(1))

    async def _abort_multipart_upload(self, client: Any, **upload: str) -> None:
        try:
            async with asyncio.timeout(ABORT_TIMEOUT_SECONDS):
                await client.abort_multipart_upload(**upload)
        except Exception as error:
            logger.warning(
                "[S3Adapter] multipart upload %s not aborted: %s",
                upload["UploadId"],
                describe_error(error),
            )

    def _check_upload_size(self, size: int, max_size_bytes: int) -> None:
        if size > max_size_bytes:
            raise PayloadTooLargeException("Upload file size exceeds configured limit.")

    async def download_bytes(
        self, key: str, *, max_size_bytes: int, bucket: str | None = None
    ) -> bytes:
        """Download a small object into memory. Raises InstanceNotFoundException for a
        missing one and PayloadTooLargeException for one over `max_size_bytes`."""
        client = self._ensure_client()
        try:
            response = await client.get_object(Bucket=self._get_bucket(bucket), Key=key)
        except ClientError as exc:
            if self._is_missing(exc):
                raise InstanceNotFoundException(OBJECT_MISSING) from None
            raise
        body = response["Body"]
        data = bytearray()
        # Leaving the block drops the connection of a body that was not read
        # whole.
        async with body:
            while chunk := await body.read(DOWNLOAD_CHUNK_BYTES):
                data.extend(chunk)
                if len(data) > max_size_bytes:
                    raise PayloadTooLargeException(OBJECT_TOO_LARGE)
        return bytes(data)

    def _round_up_to_megabyte(self, size_bytes: int) -> int:
        megabyte = 1024 * 1024
        return math.ceil(size_bytes / megabyte) * megabyte

    async def _read_uploadfile_with_limit(self, file: UploadFile) -> bytes:
        await file.seek(0)
        buffer = bytearray()
        while chunk := await file.read(DOWNLOAD_CHUNK_BYTES):
            buffer.extend(chunk)
            self._check_upload_size(len(buffer), self._max_upload_size_bytes)
        return bytes(buffer)

    async def delete_object(self, key: str, *, bucket: str | None = None) -> None:
        client = self._ensure_client()
        await client.delete_object(Bucket=self._get_bucket(bucket), Key=key)

    async def list_keys(
        self,
        *,
        prefix: str | None = None,
        bucket: str | None = None,
        max_keys: int | None = None,
    ) -> list[str]:
        client = self._ensure_client()
        if max_keys is not None and max_keys <= 0:
            return []
        kwargs: dict[str, Any] = {"Bucket": self._get_bucket(bucket)}
        if prefix:
            kwargs["Prefix"] = prefix
        if max_keys is not None:
            kwargs["PaginationConfig"] = {
                "MaxItems": max_keys,
                "PageSize": min(max_keys, MAX_LIST_PAGE_SIZE),
            }
        paginator = client.get_paginator("list_objects_v2")
        return [
            item["Key"]
            async for page in paginator.paginate(**kwargs)
            for item in page.get("Contents") or []
        ]

    async def generate_presigned_get_url(
        self,
        key: str,
        *,
        expires_in: int | None = None,
        bucket: str | None = None,
        download_name: str | None = None,
    ) -> str:
        """Signed GET link. `download_name` is the file name it is saved under, not a
        path; the caller bounds its length."""
        extra_params = (
            {"ResponseContentDisposition": _attachment_disposition(download_name)}
            if download_name
            else None
        )
        return await self._generate_presigned_url(
            key=key,
            bucket=bucket,
            expires_in=expires_in,
            method="get_object",
            extra_params=extra_params,
        )

    async def generate_presigned_put_url(
        self,
        key: str,
        *,
        content_type: str,
        content_length: int,
        expires_in: int | None = None,
        bucket: str | None = None,
    ) -> str:
        """Signed PUT link for one body of exactly this type and length in bytes: S3
        refuses any other."""
        url = await self._generate_presigned_url(
            key=key,
            bucket=bucket,
            expires_in=expires_in,
            method="put_object",
            content_length=content_length,
            extra_params={
                "ContentType": content_type,
                "ContentLength": content_length,
            },
        )
        # Signature v2 leaves the length out without an error.
        if "SignedHeaders=content-length" not in url:
            raise InfrastructureException("The S3 signature does not cover the length.")
        return url

    async def _generate_presigned_url(
        self,
        *,
        key: str,
        bucket: str | None,
        expires_in: int | None,
        method: str,
        extra_params: dict[str, Any] | None = None,
        content_length: int = 0,
    ) -> str:
        client = self._ensure_client()
        ttl = self._default_presign_ttl if expires_in is None else expires_in
        validate_presign(key, ttl, content_length)
        params: dict[str, Any] = {"Bucket": self._get_bucket(bucket), "Key": key}
        if extra_params:
            params.update(extra_params)

        url_or_coro = client.generate_presigned_url(
            ClientMethod=method,
            Params=params,
            ExpiresIn=ttl,
        )
        if asyncio.iscoroutine(url_or_coro):
            return str(await url_or_coro)
        return str(url_or_coro)

    def _is_missing(self, exc: ClientError) -> bool:
        error_code = exc.response.get("Error", {}).get("Code")
        if error_code in {"404", "NoSuchKey", "NotFound"}:
            return True
        return self._treat_access_denied_as_missing and error_code in {
            "403",
            "AccessDenied",
            "Forbidden",
        }

    async def object_exists(self, key: str, *, bucket: str | None = None) -> bool:
        return await self.head_object(key, bucket=bucket) is not None

    async def list_objects(
        self, *, prefix: str, bucket: str | None = None, page_size: int = 1000
    ) -> AsyncIterator[StoredObject]:
        """Every object under the prefix, read a page at a time."""
        if not 1 <= page_size <= MAX_LIST_PAGE_SIZE:
            raise ValueError(f"page_size must be within 1..{MAX_LIST_PAGE_SIZE}.")
        client = self._ensure_client()
        paginator = client.get_paginator("list_objects_v2")
        async for page in paginator.paginate(
            Bucket=self._get_bucket(bucket),
            Prefix=prefix,
            PaginationConfig={"PageSize": page_size},
        ):
            for item in page.get("Contents") or []:
                yield StoredObject(
                    key=item["Key"],
                    size=int(item["Size"]),
                    etag=str(item["ETag"]).strip('"'),
                    last_modified=item["LastModified"],
                )

    async def head_object(
        self, key: str, *, bucket: str | None = None
    ) -> StoredObject | None:
        """The object's metadata, or None when the bucket has no such key. Other
        failures raise."""
        client = self._ensure_client()
        try:
            response = await client.head_object(
                Bucket=self._get_bucket(bucket), Key=key
            )
        except ClientError as exc:
            if self._is_missing(exc):
                return None
            raise
        return StoredObject(
            key=key,
            size=int(response["ContentLength"]),
            etag=str(response["ETag"]).strip('"'),
            last_modified=response["LastModified"],
        )

    async def copy_object(
        self, source_key: str, destination_key: str, *, bucket: str | None = None
    ) -> None:
        """Server-side copy inside one bucket that keeps the content type and
        Cache-Control.

        A missing source raises InstanceNotFoundException. S3 refuses a source over
        5 GB with a ClientError; multipart copy is not implemented.
        """
        if source_key == destination_key:
            raise InstanceProcessingException(
                "S3 copy source and destination must differ."
            )
        client = self._ensure_client()
        name = self._get_bucket(bucket)
        try:
            await client.copy_object(
                Bucket=name,
                Key=destination_key,
                CopySource={"Bucket": name, "Key": source_key},
                MetadataDirective="COPY",
            )
        except ClientError as exc:
            if self._is_missing(exc):
                raise InstanceNotFoundException(OBJECT_MISSING) from None
            raise

    async def close(
        self,
        exc_type: type[BaseException] | None = None,
        exc: BaseException | None = None,
        tb: TracebackType | None = None,
    ) -> None:
        client_cm = self._client_cm
        self._client = None
        self._client_cm = None
        try:
            if self._aborts:
                await asyncio.wait(self._aborts)
        finally:
            if client_cm:
                await client_cm.__aexit__(exc_type, exc, tb)
