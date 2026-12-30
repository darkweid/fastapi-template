import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from loggers import configure_server_logging, get_logger
from src.core.body_limit import BodyLimitMiddleware
from src.core.errors.log_scrubbing import (
    ScrubbedTracebacks,
    WebSocketQueries,
    install_log_scrubbing,
)
from src.core.middleware import register_middlewares
from src.core.proxy_headers import TrustedProxyHeadersMiddleware
from src.main.config import config
from src.main.docs import (
    DOCS_URL,
    OPENAPI_URL,
    REDOC_URL,
    docs_credentials_are_configured,
    include_protected_docs,
)
from src.main.event_subscribers import register_event_subscribers
from src.main.lifespan import lifespan
from src.main.openapi import SWAGGER_UI_PARAMETERS
from src.main.presentation import (
    UPLOAD_PATHS,
    include_exceptions_handlers,
    include_routers,
)
from src.main.route_logging import log_routes_summary
from src.main.sentry import init_sentry

# uvicorn logs whatever escapes the application here, traceback and all: an error
# raised once the response has started is past every middleware.
SERVER_ERROR_LOGGER = "uvicorn.error"

init_sentry()
configure_server_logging(ScrubbedTracebacks())
# On the logger as well as on the handler: Sentry's breadcrumbs are made from the
# record before any handler sees it.
install_log_scrubbing(SERVER_ERROR_LOGGER)
logging.getLogger(SERVER_ERROR_LOGGER).addFilter(WebSocketQueries())
register_event_subscribers()
logging.getLogger("uvicorn.access").disabled = True
logger = get_logger(__name__)


def get_application() -> FastAPI:
    docs_are_public = config.app.DEBUG
    application = FastAPI(
        title=config.app.PROJECT_NAME,
        debug=config.app.DEBUG,
        version=config.app.VERSION,
        lifespan=lifespan,
        swagger_ui_parameters=SWAGGER_UI_PARAMETERS,
        docs_url=DOCS_URL if docs_are_public else None,
        redoc_url=REDOC_URL if docs_are_public else None,
        openapi_url=OPENAPI_URL if docs_are_public else None,
        # Starlette builds the slash redirect from the Host header and drops
        # the port the proxy listens on, so a forged Host made it an open
        # redirect. A path is served exactly as declared, or answers 404.
        redirect_slashes=False,
    )

    if not docs_are_public:
        if docs_credentials_are_configured():
            include_protected_docs(application)
        else:
            logger.warning(
                "Interactive docs are not published: set DOCS_USERNAME and "
                "DOCS_PASSWORD to serve them behind HTTP Basic."
            )

    if not config.app.CORS_ALLOWED_ORIGINS:
        logger.warning(
            "CORS_ALLOWED_ORIGINS is empty: every browser call from another "
            "origin will be blocked. List the front-end origins to allow them."
        )

    # Added first, so innermost: its refusals carry the CORS and security headers,
    # and it still runs before FastAPI parses the body.
    application.add_middleware(
        BodyLimitMiddleware,
        upload_paths=UPLOAD_PATHS,
        upload_max_bytes=config.s3.S3_MAX_UPLOAD_SIZE_BYTES,
    )

    if config.app.TRUST_PROXY_HEADERS:
        application.add_middleware(
            TrustedProxyHeadersMiddleware,
            trusted_hosts=config.app.TRUST_PROXY_HOSTS,
        )

    register_middlewares(application)

    application.add_middleware(
        CORSMiddleware,  # noqa
        allow_origins=config.app.CORS_ALLOWED_ORIGINS,
        allow_credentials=config.app.CORS_ALLOWED_CREDENTIALS,
        allow_methods=config.app.CORS_ALLOWED_METHODS,
        allow_headers=config.app.CORS_ALLOWED_HEADERS,
        expose_headers=config.app.CORS_EXPOSE_HEADERS,
    )

    include_exceptions_handlers(application)

    include_routers(application)
    log_routes_summary(application, include_debug_list=config.app.DEBUG)

    return application


app = get_application()
