from typing import Annotated

from fastapi import APIRouter, Depends

from src.core.utils.datetime_utils import get_utc_now
from src.system.dependencies import get_health_service, get_readiness_service
from src.system.schemas import HealthCheckResponse, ProbeResponse, ServerTimeResponse
from src.system.services import HealthService, ReadinessService

router = APIRouter()


@router.get("/live/")
@router.head("/live/", include_in_schema=False)
async def check_liveness() -> ProbeResponse:
    """Liveness probe: answers as long as the process itself is running."""
    return ProbeResponse()


@router.get("/ready/")
@router.head("/ready/", include_in_schema=False)
async def check_readiness(
    readiness_service: Annotated[ReadinessService, Depends(get_readiness_service)],
) -> ProbeResponse:
    """Readiness probe: reports whether the service can reach its database."""
    await readiness_service.ensure_ready()
    return ProbeResponse()


@router.get("/health/")
@router.head("/health/", include_in_schema=False)
async def check_health(
    health_service: Annotated[HealthService, Depends(get_health_service)],
) -> HealthCheckResponse:
    """Detailed health report with the status of every dependency."""
    return await health_service.get_status()


@router.get("/time/")
def get_utc_time() -> ServerTimeResponse:
    """The current server time in UTC, to the second."""
    return ServerTimeResponse(time=get_utc_now().replace(microsecond=0))
