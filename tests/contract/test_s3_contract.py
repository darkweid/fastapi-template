from collections.abc import AsyncIterator
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
from starlette.datastructures import UploadFile

from src.core.errors.exceptions import (
    InfrastructureException,
    InstanceNotFoundException,
    InstanceProcessingException,
    PayloadTooLargeException,
)
from src.core.storage.s3.adapter import S3Adapter
from src.core.storage.s3.interface import MAX_PRESIGN_SECONDS, S3ClientProtocol
from tests.fakes.s3 import InMemoryS3Client

LIMIT = 10


class Bucket:
    """The part of the S3 API the adapter calls, over plain HTTP."""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    async def answer(self, request: web.Request) -> web.Response:
        key = request.match_info["key"]
        if request.method == "PUT":
            source = request.headers.get("x-amz-copy-source")
            if source is None:
                self._objects[key] = await request.read()
                return web.Response(headers={"ETag": '"e"'})
            copied = self._objects.get(unquote(source).partition("/")[2])
            if copied is None:
                return self._missing()
            self._objects[key] = copied
            return web.Response(
                text="<CopyObjectResult><ETag>e</ETag></CopyObjectResult>",
                content_type="application/xml",
            )
        if not key:
            listed = "".join(
                f"<Contents><Key>{name}</Key></Contents>"
                for name in sorted(self._objects)
                if name.startswith(request.query.get("prefix", ""))
            )
            return web.Response(
                text=f"<ListBucketResult>{listed}</ListBucketResult>",
                content_type="application/xml",
            )
        if key not in self._objects:
            return self._missing()
        return web.Response(body=self._objects[key], headers={"ETag": '"e"'})

    def _missing(self) -> web.Response:
        return web.Response(
            status=404,
            text="<Error><Code>NoSuchKey</Code></Error>",
            content_type="application/xml",
        )


@pytest.fixture(params=["fake", "adapter"])
async def s3(request: pytest.FixtureRequest) -> AsyncIterator[S3ClientProtocol]:
    if request.param == "fake":
        yield InMemoryS3Client(max_upload_size_bytes=LIMIT)
        return
    app = web.Application()
    app.router.add_route("*", "/media{slash:/?}{key:.*}", Bucket().answer)
    async with (
        TestServer(app) as server,
        S3Adapter(
            bucket="media",
            region="eu-south-1",
            access_key="access",
            secret_key="secret",
            default_presign_ttl=60,
            endpoint_url=str(server.make_url("/")),
            max_upload_size_bytes=LIMIT,
        ) as adapter,
    ):
        yield adapter


def half_read_upload(data: bytes) -> UploadFile:
    file = BytesIO(data)
    file.seek(len(data) // 2)
    return UploadFile(file, size=len(data), filename="a.txt")


async def sign(s3: S3ClientProtocol, method: str, key: str, **kwargs: Any) -> str:
    if method == "get":
        return await s3.generate_presigned_get_url(key, **kwargs)
    return await s3.generate_presigned_put_url(
        key, **({"content_type": "image/png", "content_length": 1} | kwargs)
    )


@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize("expires_in", [-1, 0, MAX_PRESIGN_SECONDS + 1])
async def test_a_link_lifetime_s3_cannot_sign_is_refused(
    s3: S3ClientProtocol, method: str, expires_in: int
) -> None:
    """Zero used to mean the default lifetime, and S3 refuses a longer link only
    when somebody opens it."""
    with pytest.raises(ValueError, match="expires_in"):
        await sign(s3, method, "a", expires_in=expires_in)


@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize(
    ("expires_in", "signed"),
    [(None, 60), (1, 1), (MAX_PRESIGN_SECONDS, MAX_PRESIGN_SECONDS)],
)
async def test_a_link_lives_as_long_as_asked(
    s3: S3ClientProtocol, method: str, expires_in: int | None, signed: int
) -> None:
    link = await sign(s3, method, "a", expires_in=expires_in)

    query = parse_qs(urlsplit(link).query)
    assert query.get("X-Amz-Expires", query.get("expires_in")) == [str(signed)]


@pytest.mark.parametrize("method", ["get", "put"])
async def test_a_url_is_not_a_key(s3: S3ClientProtocol, method: str) -> None:
    with pytest.raises(InstanceProcessingException):
        await sign(s3, method, "https://example.com/file")


@pytest.mark.parametrize("method", ["get", "put"])
async def test_a_key_may_start_with_http(s3: S3ClientProtocol, method: str) -> None:
    assert "http-guide.pdf" in await sign(s3, method, "http-guide.pdf")


async def test_an_upload_link_needs_a_possible_length(s3: S3ClientProtocol) -> None:
    with pytest.raises(ValueError, match="content_length"):
        await sign(s3, "put", "a", content_length=-1)


async def test_a_missing_object_is_one_project_error(s3: S3ClientProtocol) -> None:
    """A caller of a copy must not go on to delete the original."""
    with pytest.raises(InstanceNotFoundException, match="does not exist"):
        await s3.download_bytes("gone", max_size_bytes=LIMIT)
    with pytest.raises(InstanceNotFoundException, match="does not exist"):
        await s3.copy_object("gone", "copy")
    assert await s3.head_object("gone") is None
    assert not await s3.object_exists("copy")


async def test_a_copy_onto_itself_is_refused(s3: S3ClientProtocol) -> None:
    await s3.upload_bytes("a", b"x")

    with pytest.raises(InstanceProcessingException):
        await s3.copy_object("a", "a")


async def test_a_download_stops_at_its_limit(s3: S3ClientProtocol) -> None:
    await s3.upload_bytes("a", b"12345")

    assert await s3.download_bytes("a", max_size_bytes=5) == b"12345"
    with pytest.raises(PayloadTooLargeException):
        await s3.download_bytes("a", max_size_bytes=4)


async def test_a_file_read_before_the_upload_is_stored_whole(
    s3: S3ClientProtocol,
) -> None:
    """A route reads the first bytes of a file to check its type."""
    await s3.upload_uploadfile(
        "small", half_read_upload(b"123456"), content_type="text/plain"
    )
    assert await s3.download_bytes("small", max_size_bytes=LIMIT) == b"123456"


async def test_an_upload_over_the_limit_stores_nothing(s3: S3ClientProtocol) -> None:
    upload = half_read_upload(b"x" * (LIMIT + 1))

    with pytest.raises(PayloadTooLargeException):
        await s3.upload_uploadfile("a", upload, content_type="text/plain")
    with pytest.raises(PayloadTooLargeException):
        await s3.upload_large_uploadfile(
            "a", upload, content_type="text/plain", max_size_bytes=LIMIT
        )

    assert not await s3.object_exists("a")


async def test_a_part_s3_would_refuse_is_refused(s3: S3ClientProtocol) -> None:
    with pytest.raises(InfrastructureException):
        await s3.upload_large_uploadfile(
            "a",
            half_read_upload(b"12"),
            content_type="text/plain",
            max_size_bytes=LIMIT,
            part_size_bytes=1,
        )


async def test_keys_are_listed_in_order(s3: S3ClientProtocol) -> None:
    for key in ("b/2", "b/1", "a/1"):
        await s3.upload_bytes(key, b"x")

    assert await s3.list_keys() == ["a/1", "b/1", "b/2"]
    assert await s3.list_keys(prefix="b/") == ["b/1", "b/2"]
    assert await s3.list_keys(max_keys=2) == ["a/1", "b/1"]
    assert await s3.list_keys(max_keys=-1) == []
