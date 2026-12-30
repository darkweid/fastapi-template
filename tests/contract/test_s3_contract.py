from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from src.core.errors.exceptions import InstanceProcessingException
from src.core.storage.s3.adapter import S3Adapter
from src.core.storage.s3.interface import MAX_PRESIGN_SECONDS, S3ClientProtocol
from tests.fakes.s3 import InMemoryS3Client


@pytest.fixture(params=["fake", "adapter"])
async def s3(request: pytest.FixtureRequest) -> AsyncIterator[S3ClientProtocol]:
    if request.param == "fake":
        yield InMemoryS3Client()
        return
    async with S3Adapter(
        bucket="media",
        region="eu-south-1",
        access_key="access",
        secret_key="secret",
        default_presign_ttl=60,
    ) as adapter:
        yield adapter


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
