"""Deny by default: every route needs a session except an explicit allow-list; roles enforced."""

import inspect
import re
from collections.abc import Iterator
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, RouteContext, iter_route_contexts
from httpx import AsyncClient

from app.api.deps import current_user, require_role
from tests.conftest import ORIGIN, LoggedIn

PUBLIC = {
    ("POST", "/api/v1/auth/login"),
    ("GET", "/api/v1/health"),
    ("HEAD", "/api/v1/health"),
    ("GET", "/api/v1/ready"),
}


def _endpoints(app: FastAPI) -> Iterator[tuple[str, RouteContext]]:
    """(method, route) for every effective API route, including routers nested by include."""
    for ctx in iter_route_contexts(app.routes):
        if isinstance(ctx.original_route, APIRoute):
            for method in sorted(ctx.methods or ()):
                yield method, ctx


def _calls(dependant: Dependant) -> Iterator[Any]:
    for dep in dependant.dependencies:
        yield dep.call
        yield from _calls(dep)


def _required_role(route: RouteContext) -> str | None:
    for call in _calls(route.dependant):
        if call is not None and call.__qualname__.startswith("require_role."):
            role: str = inspect.getclosurevars(call).nonlocals["role"]
            return role
    return None


def _url(route: RouteContext) -> str:
    return re.sub(r"\{[^}]+\}", str(uuid4()), route.path)


def _add_admin_probe(app: FastAPI) -> None:
    probe = APIRouter(prefix="/api/v1/_probe", dependencies=[Depends(require_role("admin"))])

    @probe.post("/admin-only")
    async def admin_only() -> dict[str, bool]:
        return {"ok": True}

    app.include_router(probe)


def test_only_the_allow_list_is_public(app: FastAPI) -> None:
    unprotected = {
        (method, route.path)
        for method, route in _endpoints(app)
        if current_user not in set(_calls(route.dependant))
    }
    assert unprotected == PUBLIC


def test_route_templates_are_absolute(app: FastAPI) -> None:
    # Request logs use scope["route"].path; it only equals the full template without include
    # prefixes, so routers must carry API_PREFIX themselves.
    for _, route in _endpoints(app):
        assert route.path == route.original_route.path, route.path


async def test_every_protected_route_is_401_anonymously(app: FastAPI, client: AsyncClient) -> None:
    checked = 0
    for method, route in _endpoints(app):
        if (method, route.path) in PUBLIC:
            continue
        r = await client.request(method, _url(route), headers={"Origin": ORIGIN})
        assert r.status_code == 401, (method, route.path, r.status_code)
        assert r.json()["code"] == "UNAUTHENTICATED"
        checked += 1
    assert checked >= 2  # logout and me today; grows with every phase


async def test_reviewer_gets_403_on_admin_routes(
    app: FastAPI, reviewer: LoggedIn, admin: LoggedIn
) -> None:
    _add_admin_probe(app)
    admin_routes = [(m, r) for m, r in _endpoints(app) if _required_role(r) == "admin"]
    assert admin_routes
    for method, route in admin_routes:
        url = _url(route)
        as_reviewer = await reviewer.client.request(
            method, url, headers={"X-CSRF-Token": reviewer.csrf}
        )
        assert as_reviewer.status_code == 403, (method, route.path)
        as_admin = await admin.client.request(method, url, headers={"X-CSRF-Token": admin.csrf})
        assert as_admin.status_code != 403, (method, route.path)
