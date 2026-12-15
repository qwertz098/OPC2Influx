"""FastAPI dependency injection helpers."""
from __future__ import annotations

from fastapi import HTTPException, Request

from app.state import RuntimeState


def get_state(request: Request) -> RuntimeState:
    return request.app.state.runtime


def require_json_post(request: Request) -> None:
    """POST only with Content-Type application/json. A cross-site HTML form can only send
    form or text bodies, so this keeps other web pages from switching on writes to
    devices (the app has no login and no CSRF token)."""
    if request.method == "POST":
        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HTTPException(status_code=415, detail="Content-Type must be application/json")
