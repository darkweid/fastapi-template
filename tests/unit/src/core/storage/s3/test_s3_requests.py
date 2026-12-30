import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from io import BytesIO
from typing import Any
from urllib.parse import parse_qs, urlsplit

from aiobotocore.awsrequest import AioAWSResponse
from aiohttp import web
from aiohttp.test_utils import TestServer
from botocore.awsrequest import AWSPreparedRequest
from botocore.compat import HTTPHeaders
from botocore.retries.standard import ExponentialBackoff
import pytest
from starlette.datastructures import UploadFile

from src.core.errors.exceptions import InfrastructureException, PayloadTooLargeException
from src.core.storage.s3.adapter import DOWNLOAD_CHUNK_BYTES, S3Adapter

CUSTOM_ENDPOINT = "https://s3.example.com"


class _Sent(Exception):
    """Ends a call once its request is built, before anything reaches a network."""


class _Body:
    def __init__(self, content: bytes) -> None:
        self._content = content

    async def read(self) -> bytes:
        return self._content


def s3_adapter(**overrides: Any) -> S3Adapter:
    settings: dict[str, Any] = {
        "bucket": "media",
        "region": "eu-south-1",
        "access_key": "access",
        "secret_key": "secret",
        "default_presign_ttl": 60,
    }
    return S3Adapter(**(settings | overrides))


async def request_of(
    adapter: S3Adapter, call: Callable[[S3Adapter], Awaitable[object]]
) -> AWSPreparedRequest:
    sent: list[AWSPreparedRequest] = []

    def stop(request: AWSPreparedRequest, **_: object) -> None:
        sent.append(request)
        raise _Sent

    async with adapter as s3:
        s3._client.meta.events.register("before-send.s3", stop)
        with pytest.raises(_Sent):
            await call(s3)
    return sent[0]


async def request_of_an_upload(adapter: S3Adapter) -> AWSPreparedRequest:
    return await request_of(adapter, lambda s3: s3.upload_bytes("a/b.txt", b"hello"))


@asynccontextmanager
async def failing_storage() -> AsyncIterator[tuple[str, list[str]]]:
    calls: list[str] = []

    async def unavailable(request: web.Request) -> web.Response:
        calls.append(request.method)
        return web.Response(status=503)

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", unavailable)
    server = TestServer(app)
    await server.start_server()
    try:
        yield str(server.make_url("/")), calls
    finally:
        await server.close()


@pytest.mark.parametrize(
    ("overrides", "address"),
    [
        ({}, "https://media.s3.eu-south-1.amazonaws.com/a/b.txt"),
        (
            {"bucket": "media.example.com"},
            "https://s3.eu-south-1.amazonaws.com/media.example.com/a/b.txt",
        ),
        (
            {"addressing_style": "path"},
            "https://s3.eu-south-1.amazonaws.com/media/a/b.txt",
        ),
        (
            {"endpoint_url": CUSTOM_ENDPOINT},
            "https://s3.example.com/media/a/b.txt",
        ),
        (
            {"endpoint_url": CUSTOM_ENDPOINT, "addressing_style": "virtual"},
            "https://media.s3.example.com/a/b.txt",
        ),
    ],
    ids=["aws", "aws dotted bucket", "aws path", "endpoint", "endpoint virtual"],
)
async def test_a_link_and_a_request_go_to_the_same_regional_address(
    overrides: dict[str, Any], address: str
) -> None:
    """A region opened after March 2019 answers 400 on the global host, and no
    wildcard certificate covers a dotted bucket name in the host."""
    async with s3_adapter(**overrides) as s3:
        link = await s3.generate_presigned_get_url("a/b.txt")
    request = await request_of_an_upload(s3_adapter(**overrides))

    assert urlsplit(link)._replace(query="").geturl() == address
    assert request.url == address


@pytest.mark.parametrize(
    ("endpoint_url", "has_checksum"), [(None, True), (CUSTOM_ENDPOINT, False)]
)
async def test_only_aws_gets_the_checksum_trailer(
    endpoint_url: str | None, has_checksum: bool
) -> None:
    request = await request_of_an_upload(s3_adapter(endpoint_url=endpoint_url))

    headers = {name.lower() for name in request.headers}
    assert ("x-amz-trailer" in headers) is has_checksum
    assert ("x-amz-sdk-checksum-algorithm" in headers) is has_checksum


@pytest.mark.parametrize(
    ("endpoint_url", "asks_for_checksum"), [(None, True), (CUSTOM_ENDPOINT, False)]
)
async def test_only_aws_is_asked_for_the_checksum_of_a_download(
    endpoint_url: str | None, asks_for_checksum: bool
) -> None:
    request = await request_of(
        s3_adapter(endpoint_url=endpoint_url),
        lambda s3: s3.download_bytes("a", max_size_bytes=1),
    )

    headers = {name.lower() for name in request.headers}
    assert ("x-amz-checksum-mode" in headers) is asks_for_checksum


@pytest.mark.parametrize("on_aws", [True, False])
async def test_a_multipart_upload_names_one_checksum_in_every_request(
    on_aws: bool,
) -> None:
    """S3 wants the algorithm of the parts named when the upload is created, and
    then the checksum of each part when it is completed."""
    sent: list[AWSPreparedRequest] = []

    def answer(request: AWSPreparedRequest, **_: object) -> AioAWSResponse:
        sent.append(request)
        checksum = {"x-amz-checksum-crc32": "NhCmhg=="} if on_aws else {}
        body = (
            b"<R><UploadId>u</UploadId></R>"
            if request.url.endswith("?uploads")
            else b""
        )
        headers = HTTPHeaders.from_dict({"ETag": "e"} | checksum)
        return AioAWSResponse(request.url, 200, headers, _Body(body))

    async with s3_adapter(endpoint_url=None if on_aws else CUSTOM_ENDPOINT) as s3:
        s3._client.meta.events.register("before-send.s3", answer)
        await s3.upload_large_uploadfile(
            "a",
            UploadFile(BytesIO(b"hello"), size=5),
            content_type="text/plain",
            max_size_bytes=5,
        )

    created, part, completed = sent
    assert created.headers.get("x-amz-checksum-algorithm") == (
        b"CRC32" if on_aws else None
    )
    assert part.headers.get("x-amz-sdk-checksum-algorithm") == (
        b"CRC32" if on_aws else None
    )
    assert (b"<ChecksumCRC32>NhCmhg==</ChecksumCRC32>" in completed.body) is on_aws


async def test_the_attempts_setting_counts_the_first_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ExponentialBackoff, "delay_amount", lambda *_: 0)
    async with (
        failing_storage() as (url, calls),
        s3_adapter(endpoint_url=url, retry_max_attempts=2) as s3,
    ):
        with pytest.raises(Exception, match="503"):
            await s3.head_object("a")

    assert calls == ["HEAD", "HEAD"]


async def test_refused_downloads_give_their_connections_back() -> None:
    """botocore opens 10 connections, and an unread body holds the one it is on."""

    async def large(request: web.Request) -> web.Response:
        return web.Response(body=b"x" * (4 * DOWNLOAD_CHUNK_BYTES))

    app = web.Application()
    app.router.add_get("/{tail:.*}", large)
    refusals: list[PayloadTooLargeException] = []

    async with (
        asyncio.timeout(10),
        TestServer(app) as server,
        s3_adapter(endpoint_url=str(server.make_url("/"))) as s3,
    ):
        for _ in range(11):
            with pytest.raises(PayloadTooLargeException) as caught:
                await s3.download_bytes("a", max_size_bytes=1)
            # The traceback keeps the body alive, or collecting it would close it.
            refusals.append(caught.value)

    assert len(refusals) == 11


async def test_an_upload_link_signs_the_length_and_the_type() -> None:
    async with s3_adapter() as s3:
        link = await s3.generate_presigned_put_url(
            "a.png", content_type="image/png", content_length=5
        )

    signed = parse_qs(urlsplit(link).query)["X-Amz-SignedHeaders"]
    assert signed == ["content-length;content-type;host"]


async def test_no_upload_link_is_given_when_the_length_stays_unsigned() -> None:
    """Signature v2 drops the length without an error."""
    async with s3_adapter(signature_version="s3") as s3:
        with pytest.raises(InfrastructureException):
            await s3.generate_presigned_put_url(
                "content-length", content_type="image/png", content_length=5
            )
