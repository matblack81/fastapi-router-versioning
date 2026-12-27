import warnings

from collections.abc import Callable, Iterator
from typing import Any

import fastapi.routing

from fastapi.routing import APIRoute, APIWebSocketRoute

# iter_route_contexts was introduced in FastAPI 0.137.2. On older versions the
# attribute does not exist and getattr returns None, activating the fallback path.
_route_contexts_fn: Callable[..., Any] | None = getattr(fastapi.routing, "iter_route_contexts", None)


def iter_routes_flat(routes: list[Any]) -> Iterator[Any]:
    """Flattens the route tree, or yields it unchanged where iter_route_contexts is missing."""
    if _route_contexts_fn is None:
        yield from routes
        return

    for route_ctx in _route_contexts_fn(routes):
        original = route_ctx.original_route
        if isinstance(original, APIRoute):
            # RouteContext merges path/tags/deps via __getattr__; use the context directly.
            yield route_ctx
        elif isinstance(original, APIWebSocketRoute):
            if route_ctx.path:
                yield route_ctx
            else:
                # FastAPI 0.137.2-0.143.0 resolve a nested WebSocket context to an empty path,
                # name and dependencies (fixed in 0.143.1). The fully resolved route is only on
                # the private _route_context; those releases are frozen, so it cannot move.
                yield route_ctx._route_context.starlette_route
        else:
            yield original  # pragma: no cover


def form_limits_of(route_or_router: Any) -> dict[str, int]:
    """A copy of the form_limits declared on an APIRoute or APIRouter, empty if none."""
    # form_limits was introduced in FastAPI 0.165.0; older routes and routers have no such attribute.
    return dict(getattr(route_or_router, "form_limits", None) or {})


_MISSING = object()


def routes_with_inherited_form_limits(router: Any) -> list[tuple[Any, dict[str, int]]]:
    """Each route iter_routes_flat yields for router.routes, paired with the form_limits FastAPI
    applies to it per request before the route's own, empty for a WebSocket route: the router's, then those of every
    include_router() level the route sits under, outermost first.

    Warns, and pairs the affected routes with the router's form_limits only, when a route has
    no _route_context or the included routers above it don't expose their form_limits in the
    form this reads. A _route_context of None marks a route declared directly on router.
    """
    routes = list(iter_routes_flat(router.routes))
    if not hasattr(router, "form_limits"):
        return [(route, {}) for route in routes]

    router_limits = form_limits_of(router)
    included_limits: dict[int, dict[str, int]] = {}
    _collect_included_form_limits(router.routes, {}, included_limits)

    paired: list[tuple[Any, dict[str, int]]] = []
    unreadable: list[str] = []
    for route in routes:
        context = getattr(route, "_route_context", _MISSING)
        if not isinstance(unwrap_route(route), APIRoute):
            paired.append((route, {}))
        elif context is None:
            paired.append((route, router_limits))
        elif context is not _MISSING and id(context) in included_limits:
            paired.append((route, {**router_limits, **included_limits[id(context)]}))
        else:
            paired.append((route, router_limits))
            unreadable.append(route.path)

    if unreadable:
        warnings.warn(
            f"RouterVersioner could not read the form_limits that included routers apply to "
            f"{', '.join(unreadable)}: the versioned copies of these routes only keep their own "
            f"form_limits and those of the router passed to RouterVersioner.",
            RuntimeWarning,
            stacklevel=4,
        )
    return paired


def _collect_included_form_limits(
    routes: list[Any], inherited: dict[str, int], found: dict[int, dict[str, int]]
) -> None:
    """Maps id() of every route context reached through an included router to the form_limits
    of the inclusions above it, merged outermost first. An included router whose form_limits
    or routes can't be read is skipped, so its route contexts stay out of found.

    Expects the route contexts to be built already, as iterating iter_routes_flat does.
    """
    for route in routes:
        if not hasattr(route, "original_router"):
            # From FastAPI 0.168.5 an included route whose class is exactly APIRoute is a
            # candidate that builds its route context on first use and keeps it on .context.
            found[id(getattr(route, "context", None) or route)] = inherited
            continue
        limits = getattr(getattr(route, "include_context", None), "form_limits", None)
        candidates = getattr(route, "effective_candidates", None)
        if isinstance(limits, dict) and callable(candidates):
            _collect_included_form_limits(candidates(), {**inherited, **limits}, found)


def unwrap_route(route: Any) -> Any:
    # RouteContext (FastAPI >= 0.137.2) wraps the original route.
    # Attributes like response_model, status_code, operation_id live on the original.
    return getattr(route, "original_route", route)
