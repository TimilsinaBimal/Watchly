import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.security import TOKEN_PATTERN, redact_token

# What a client sees when something failed in a way we didn't anticipate. The cause
# goes to the log instead: interpolating it into the response has previously exposed
# upstream error text and internal URLs.
GENERIC_ERROR = "Something went wrong. Please try again."


def _loggable_path(request: Request) -> str:
    """The request path with a leading account token redacted.

    Only a first segment followed by more path is treated as one: that is the
    shape of every authenticated route, and it leaves /health and /configure alone.
    """
    first, slash, rest = request.url.path.lstrip("/").partition("/")
    if slash and TOKEN_PATTERN.match(first):
        return f"/{redact_token(first)}/{rest}"
    return request.url.path


def register_exception_handlers(app: FastAPI) -> None:
    """Turn exceptions into responses in one place.

    Endpoints used to repeat this per route, which meant the routes that didn't —
    dashboard, manifest, status — returned a bare 500 with nothing logged at all.
    Handlers here cover every route, including ones added later.
    """

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Deliberate answers rather than faults, so they keep the status and message
        # the raising code chose. Logged only so failures are visible.
        log = logger.error if exc.status_code >= 500 else logger.warning
        log(f"{request.method} {_loggable_path(request)} -> {exc.status_code}: {exc.detail}")
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default body puts a list of pydantic errors in `detail`. The
        # configure page renders `detail` as a string, so that surfaced to users as
        # "[object Object]". Only loc and type are logged: each error's `input` echoes
        # the rejected value, which can be an API key or password.
        problems = [(e["loc"], e["type"]) for e in exc.errors()]
        logger.warning(f"{request.method} {_loggable_path(request)} -> 422: {problems}")
        return JSONResponse(status_code=422, content={"detail": "Invalid request."})

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        where = f"{request.method} {_loggable_path(request)} -> unhandled {type(exc).__name__}"
        if isinstance(exc, httpx.HTTPError):
            # Its text and traceback carry the request URL, and TMDB and Simkl put
            # the user's key in the query string.
            logger.error(where)
        else:
            logger.exception(f"{where}: {exc}")
        return JSONResponse(status_code=500, content={"detail": GENERIC_ERROR})
