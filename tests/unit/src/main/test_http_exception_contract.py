"""HTTPExceptions the frameworks raise themselves: missing credentials and an unmatched
path must answer the flat {"code", "message"} contract too.

The plain `async_client` suffices: the Security(header) check fails before the
database is touched.
"""

import httpx2
import pytest


@pytest.mark.asyncio
async def test_unmatched_route_answers_the_error_contract(
    async_client: httpx2.AsyncClient,
) -> None:
    response = await async_client.get("/nonexistent")

    assert response.status_code == 404
    assert response.json() == {"code": "not_found", "message": "Not Found"}


@pytest.mark.asyncio
async def test_missing_credentials_answers_the_error_contract(
    async_client: httpx2.AsyncClient,
) -> None:
    response = await async_client.get("/v1/users/me")

    assert response.status_code == 401
    assert response.json() == {"code": "unauthorized", "message": "Not authenticated"}
