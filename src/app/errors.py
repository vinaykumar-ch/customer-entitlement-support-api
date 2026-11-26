"""RFC 9457 problem+json error model, used for every non-2xx response."""
from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .logging import correlation_id_var, get_logger

log = get_logger("app.errors")

PROBLEM_JSON = "application/problem+json"

_TITLES = {
    "validation-error": "Request validation failed",
    "unauthorized": "Authentication required",
    "forbidden": "Insufficient scope",
    "not-found": "Resource not found",
    "invalid-state-transition": "Invalid state transition",
    "already-escalated": "Case already escalated",
    "idempotency-in-progress": "Request with this Idempotency-Key is in progress",
    "idempotency-key-reuse": "Idempotency-Key reused with a different request",
    "precondition-failed": "Precondition failed (stale ETag)",
    "precondition-required": "Precondition required (If-Match)",
    "invalid-cursor": "Invalid pagination cursor",
    "rate-limited": "Rate limit exceeded",
    "upstream-unavailable": "Upstream system unavailable",
    "upstream-timeout": "Upstream system timed out",
    "upstream-bad-response": "Upstream returned an invalid response",
    "internal-error": "Internal server error",
}


class ProblemException(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        detail: str | None = None,
        *,
        errors: list[dict] | None = None,
        headers: dict[str, str] | None = None,
        **extensions: Any,
    ) -> None:
        super().__init__(detail or code)
        self.status = status
        self.code = code
        self.detail = detail
        self.errors = errors
        self.headers = headers or {}
        self.extensions = extensions


def problem_body(status: int, code: str, detail: str | None, instance: str, **ext: Any) -> dict:
    body: dict[str, Any] = {
        "type": settings.problem_base + code,
        "title": _TITLES.get(code, code),
        "status": status,
        "code": code,
        "instance": instance,
        "correlationId": correlation_id_var.get(),
    }
    if detail:
        body["detail"] = detail
    body.update({k: v for k, v in ext.items() if v is not None})
    return body


def problem_response(request: Request, exc: ProblemException) -> JSONResponse:
    body = problem_body(exc.status, exc.code, exc.detail, request.url.path, errors=exc.errors, **exc.extensions)
    return JSONResponse(body, status_code=exc.status, media_type=PROBLEM_JSON, headers=exc.headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ProblemException)
    async def _problem(request: Request, exc: ProblemException):
        return problem_response(request, exc)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        errors = []
        for e in exc.errors():
            loc = ".".join(str(p) for p in e.get("loc", []))
            errors.append({"location": loc, "message": e.get("msg", "invalid")})
        return problem_response(
            request,
            ProblemException(400, "validation-error", f"{len(errors)} validation error(s)", errors=errors),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = {404: "not-found", 401: "unauthorized", 403: "forbidden", 405: "validation-error"}.get(
            exc.status_code, "internal-error"
        )
        return problem_response(request, ProblemException(exc.status_code, code, str(exc.detail)))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("unhandled error")
        return problem_response(request, ProblemException(500, "internal-error", "Unexpected error"))
