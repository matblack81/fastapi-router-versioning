import inspect

from collections.abc import Callable
from typing import Any

import pytest

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    WebSocketException,
    status,
)
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient

from fastapi_router_versioning import RouterVersioner, VersionFormat, VersionT, api_version


def test_default_version_applied_to_undecorated_routes() -> None:
    app = FastAPI()
    router = APIRouter()

    @router.get("/default")
    def default_route() -> dict[str, str]:
        return {"msg": "ok"}

    versioner = RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER, default_version=(4, 2))
    versioner.versionize()

    client = TestClient(app)
    assert client.get("/v4_2/default").status_code == 200


def test_sort_routes_and_empty_name() -> None:
    """Routes are sorted alphabetically when sort_routes=True; empty name does not crash FastAPI."""
    app = FastAPI()
    router = APIRouter()

    @router.get("/b", name="")
    @api_version((1, 0))
    def route_b() -> dict[str, str]:
        return {"msg": "b"}

    @router.get("/a")
    @api_version((1, 0))
    def route_a() -> dict[str, str]:
        return {"msg": "a"}

    versioner = RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER, sort_routes=True)
    versioner.versionize()

    client = TestClient(app)
    assert client.get("/v1_0/a").status_code == 200
    assert client.get("/v1_0/b").status_code == 200


def test_websockets_versioning() -> None:
    """WebSocket routes are versioned and accessible only in the declared version."""
    app = FastAPI()
    router = APIRouter()

    @router.websocket("/ws")
    @api_version((2, 0))
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("Hello Versioned WS")
        await websocket.close()

    versioner = RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER)
    versioner.versionize()

    client = TestClient(app)

    with pytest.raises(WebSocketDisconnect):
        client.websocket_connect("/v1_0/ws").__enter__()

    with client.websocket_connect("/v2_0/ws") as websocket:
        data = websocket.receive_text()
        assert data == "Hello Versioned WS"


def test_websocket_nested_router_prefix_is_preserved() -> None:
    """WebSocket inside a sub-router with a prefix must carry the full merged path when versionized."""
    app = FastAPI()
    ws_router = APIRouter()

    @ws_router.websocket("/ws")
    @api_version((1, 0))
    async def ws_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    parent_router = APIRouter(prefix="/chat")
    parent_router.include_router(ws_router)

    RouterVersioner(app=app, routers=parent_router, version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    with client.websocket_connect("/v1_0/chat/ws") as ws:
        assert ws.receive_text() == "ok"


def test_websocket_nested_router_legacy_route_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulates the route contexts of FastAPI 0.137.2-0.143.0: the fallback for them runs on
    no version the coverage job installs."""
    import fastapi_router_versioning._compat as compat_module

    real_fn = compat_module._route_contexts_fn
    if real_fn is None:
        pytest.skip("iter_route_contexts requires FastAPI >= 0.137.2")  # pragma: no cover

    class LegacyWebSocketContext:
        path = ""

        def __init__(self, route_ctx: Any) -> None:
            self.original_route = route_ctx.original_route
            self._route_context = route_ctx._route_context

    def legacy_route_contexts(routes: list[Any]) -> Any:
        for route_ctx in real_fn(routes):
            if isinstance(route_ctx.original_route, APIWebSocketRoute):
                yield LegacyWebSocketContext(route_ctx)
            else:
                yield route_ctx

    monkeypatch.setattr(compat_module, "_route_contexts_fn", legacy_route_contexts)

    calls: list[str] = []

    def record_call() -> None:
        calls.append("dependency")

    app = FastAPI()
    ws_router = APIRouter(prefix="/inner", dependencies=[Depends(record_call)])

    @ws_router.websocket("/ws")
    @api_version((1, 0))
    async def ws_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    @ws_router.get("/ping")
    @api_version((1, 0))
    def ping() -> dict[str, str]:
        return {"ping": "pong"}

    parent_router = APIRouter(prefix="/chat")
    parent_router.include_router(ws_router)

    RouterVersioner(app=app, routers=parent_router, version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    with client.websocket_connect("/v1_0/chat/inner/ws") as ws:
        assert ws.receive_text() == "ok"
    assert calls == ["dependency"]
    assert client.get("/v1_0/chat/inner/ping").json() == {"ping": "pong"}
    with pytest.raises(WebSocketDisconnect):
        client.websocket_connect("/v1_0/inner/ws").__enter__()


def test_websocket_nested_router_dependencies_are_enforced() -> None:
    """A parent router dependency is often the only authentication a WebSocket has: dropping it
    on remount would still accept connections, so this asserts a rejection, not only a call."""
    calls: list[str] = []

    def require_token(x_token: str | None = Header(default=None)) -> None:
        calls.append("router")
        if x_token != "secret":
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION)

    def record_route_call() -> None:
        calls.append("route")

    app = FastAPI()
    ws_router = APIRouter(prefix="/inner", dependencies=[Depends(require_token)])

    @ws_router.websocket("/ws", dependencies=[Depends(record_route_call)])
    @api_version((1, 0))
    async def ws_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_text("ok")
        await websocket.close()

    parent_router = APIRouter(prefix="/chat")
    parent_router.include_router(ws_router)

    RouterVersioner(app=app, routers=parent_router, version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    with client.websocket_connect("/v1_0/chat/inner/ws", headers={"x-token": "secret"}) as ws:
        assert ws.receive_text() == "ok"
    assert calls == ["router", "route"]

    with pytest.raises(WebSocketDisconnect) as exc_info:
        client.websocket_connect("/v1_0/chat/inner/ws").__enter__()
    assert exc_info.value.code == status.WS_1008_POLICY_VIOLATION


def test_unsupported_route_type_raises_error() -> None:
    """A route type RouterVersioner doesn't know how to mount (neither APIRoute nor
    APIWebSocketRoute) raises TypeError."""
    app = FastAPI()
    router = APIRouter()

    class UnsupportedRoute:
        pass

    versioner = RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER)

    with pytest.raises(TypeError, match="Unsupported route type: UnsupportedRoute"):
        versioner._builder._add_route(
            route=UnsupportedRoute(),  # type: ignore
            router=router,
            version=(1, 0),
        )


def test_custom_route_class_is_preserved_on_versioned_routes() -> None:
    """A router built with APIRouter(route_class=CustomRoute) — FastAPI's documented pattern
    for request/response interception via APIRoute.get_route_handler(), e.g. for auth checks
    run before the endpoint — must keep using that class once versioned, not silently fall
    back to plain APIRoute and drop whatever the custom class does.
    """

    class RequireApiKeyRoute(APIRoute):
        def get_route_handler(self) -> Callable[[Request], Any]:
            original_handler = super().get_route_handler()

            async def custom_handler(request: Request) -> Response:
                if request.headers.get("x-api-key") != "secret-internal-key":
                    raise HTTPException(status_code=403, detail="Missing or invalid API key")
                return await original_handler(request)

            return custom_handler

    app = FastAPI()
    router = APIRouter(route_class=RequireApiKeyRoute)

    @router.get("/admin/users")
    @api_version((1, 0))
    def list_admin_users() -> dict[str, list[str]]:
        return {"users": ["alice", "bob"]}

    RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    assert client.get("/v1_0/admin/users").status_code == 403
    assert client.get("/v1_0/admin/users", headers={"x-api-key": "wrong"}).status_code == 403
    assert client.get("/v1_0/admin/users", headers={"x-api-key": "secret-internal-key"}).status_code == 200


def test_include_router_schema_visibility_override_is_preserved_on_versioned_routes() -> None:
    """include_router(..., include_in_schema=False) hides every route of the included router
    from the OpenAPI schema without affecting routing. That override must still hold once the
    parent router is versioned, not silently revert to the route's own declared value."""
    internal_router = APIRouter()

    @internal_router.get("/debug/internal-state")
    @api_version((1, 0))
    def debug_state() -> dict[str, str]:
        return {"secret": "internal debug info"}

    parent_router = APIRouter()
    parent_router.include_router(internal_router, include_in_schema=False)

    app = FastAPI()
    RouterVersioner(app=app, routers=parent_router, version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    schema = client.get("/v1_0/openapi.json").json()
    assert "/v1_0/debug/internal-state" not in schema["paths"]
    assert client.get("/v1_0/debug/internal-state").status_code == 200


def test_include_router_deprecated_and_responses_overrides_are_preserved_on_versioned_routes() -> None:
    """FastAPI's own "Bigger Applications" tutorial passes deprecated and responses to
    include_router() to apply them to every route of the included router (e.g.
    responses={418: ...}). Those merged values must survive versioning too."""
    internal_router = APIRouter()

    @internal_router.get("/admin")
    @api_version((1, 0))
    def admin() -> dict[str, bool]:
        return {"ok": True}

    parent_router = APIRouter()
    parent_router.include_router(internal_router, deprecated=True, responses={418: {"description": "I'm a teapot"}})

    app = FastAPI()
    RouterVersioner(app=app, routers=parent_router, version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    assert client.get("/v1_0/admin").json() == {"ok": True}
    operation = client.get("/v1_0/openapi.json").json()["paths"]["/v1_0/admin"]["get"]
    assert operation["deprecated"] is True
    assert "418" in operation["responses"]


def test_router_form_limits_are_layered_under_route_form_limits_on_versioned_routes() -> None:
    """FastAPI applies APIRouter(form_limits=...) per request instead of storing it on the
    router's routes, so a versioned copy that only copies route attributes loses it. Each
    versioned route must carry its router's limits, with its own limits taking precedence
    key by key, the way FastAPI resolves them."""
    if "form_limits" not in inspect.signature(APIRouter).parameters:
        pytest.skip("form_limits requires FastAPI >= 0.165.0")  # pragma: no cover

    router = APIRouter(form_limits={"max_part_size": 100, "max_files": 3})

    @router.post("/uploads", form_limits={"max_files": 1})
    @api_version((1, 0))
    def upload() -> None: ...

    @router.post("/notes")
    @api_version((1, 0))
    def note() -> None: ...

    version_routers: list[APIRouter] = []
    app = FastAPI()
    RouterVersioner(
        app=app,
        routers=router,
        version_format=VersionFormat.SEMVER,
        callback=lambda version_router, _version, _prefix: version_routers.append(version_router),
    ).versionize()

    routes = {route.path: route for route in version_routers[0].routes if isinstance(route, APIRoute)}
    assert routes["/v1_0/uploads"].form_limits == {"max_part_size": 100, "max_files": 1}
    assert routes["/v1_0/notes"].form_limits == {"max_part_size": 100, "max_files": 3}
    assert router.form_limits == {"max_part_size": 100, "max_files": 3}


def test_nested_route_form_limits_are_preserved_on_versioned_routes() -> None:
    """A route inside a nested router reaches the builder as a RouteContext, which has no
    form_limits attribute. The limits declared on the route itself, and those of the router
    passed to RouterVersioner, must still reach the versioned copy."""
    if "form_limits" not in inspect.signature(APIRouter).parameters:
        pytest.skip("form_limits requires FastAPI >= 0.165.0")  # pragma: no cover

    items_router = APIRouter()

    @items_router.post("/items", form_limits={"max_fields": 5})
    @api_version((1, 0))
    def create_item() -> None: ...

    parent_router = APIRouter(form_limits={"max_part_size": 100})
    parent_router.include_router(items_router, prefix="/catalog")

    version_routers: list[APIRouter] = []
    app = FastAPI()
    RouterVersioner(
        app=app,
        routers=parent_router,
        version_format=VersionFormat.SEMVER,
        callback=lambda version_router, _version, _prefix: version_routers.append(version_router),
    ).versionize()

    routes = {route.path: route for route in version_routers[0].routes if isinstance(route, APIRoute)}
    assert routes["/v1_0/catalog/items"].form_limits == {"max_part_size": 100, "max_fields": 5}


def test_included_router_form_limits_are_carried_through_every_level() -> None:
    """FastAPI applies the form_limits of each include_router() level per request: those passed
    to include_router(), overridden by the included router's own, from the outermost level
    inward, with the route's own last. The versioned copy, and its latest_prefix alias, must
    end up with the same merge."""
    if "form_limits" not in inspect.signature(APIRouter).parameters:
        pytest.skip("form_limits requires FastAPI >= 0.165.0")  # pragma: no cover

    inner = APIRouter(form_limits={"max_fields": 3})

    @inner.post("/upload", form_limits={"max_part_size": 40})
    @api_version((1, 0))
    def upload() -> None: ...

    middle = APIRouter(form_limits={"max_files": 2})
    middle.include_router(inner, prefix="/inner", form_limits={"max_fields": 30, "max_files": 20})
    outer = APIRouter(form_limits={"max_part_size": 1})
    outer.include_router(middle, prefix="/middle", form_limits={"max_files": 200, "max_part_size": 100})

    version_routers: list[APIRouter] = []
    app = FastAPI()
    RouterVersioner(
        app=app,
        routers=outer,
        version_format=VersionFormat.SEMVER,
        latest_prefix="/latest",
        callback=lambda version_router, _version, _prefix: version_routers.append(version_router),
    ).versionize()

    expected = {"max_part_size": 40, "max_files": 20, "max_fields": 3}
    for version_router in version_routers:
        routes = [route for route in version_router.routes if isinstance(route, APIRoute)]
        upload_route = next(route for route in routes if route.path.endswith("/middle/inner/upload"))
        assert upload_route.form_limits == expected
    assert [router.prefix for router in version_routers] == ["/v1_0", "/latest"]


def test_router_included_twice_keeps_the_form_limits_of_each_inclusion() -> None:
    """The same router included at two prefixes with different include_router() form_limits
    serves each prefix with its own limits, and so must each versioned copy."""
    if "form_limits" not in inspect.signature(APIRouter).parameters:
        pytest.skip("form_limits requires FastAPI >= 0.165.0")  # pragma: no cover

    shared = APIRouter()

    @shared.post("/upload")
    @api_version((1, 0))
    def upload() -> None: ...

    parent_router = APIRouter()
    parent_router.include_router(shared, prefix="/small-parts", form_limits={"max_part_size": 10})
    parent_router.include_router(shared, prefix="/few-fields", form_limits={"max_fields": 2})

    version_routers: list[APIRouter] = []
    app = FastAPI()
    RouterVersioner(
        app=app,
        routers=parent_router,
        version_format=VersionFormat.SEMVER,
        callback=lambda version_router, _version, _prefix: version_routers.append(version_router),
    ).versionize()

    routes = {route.path: route for route in version_routers[0].routes if isinstance(route, APIRoute)}
    assert routes["/v1_0/small-parts/upload"].form_limits == {"max_part_size": 10}
    assert routes["/v1_0/few-fields/upload"].form_limits == {"max_fields": 2}


def test_unreadable_included_form_limits_warn_and_keep_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    """If the included routers don't expose their form_limits in the form the package reads,
    versionize() warns, naming the affected routes, and their versioned copies still get their
    own form_limits and those of the router passed to RouterVersioner."""
    if "form_limits" not in inspect.signature(APIRouter).parameters:
        pytest.skip("form_limits requires FastAPI >= 0.165.0")  # pragma: no cover

    import fastapi_router_versioning._compat as compat_module

    monkeypatch.setattr(compat_module, "_collect_included_form_limits", lambda routes, inherited, found: None)

    items_router = APIRouter()

    @items_router.post("/items", form_limits={"max_fields": 5})
    @api_version((1, 0))
    def create_item() -> None: ...

    parent_router = APIRouter(form_limits={"max_part_size": 100})
    parent_router.include_router(items_router, prefix="/catalog", form_limits={"max_files": 1})

    @parent_router.post("/notes")
    @api_version((1, 0))
    def create_note() -> None: ...

    version_routers: list[APIRouter] = []
    app = FastAPI()
    versioner = RouterVersioner(
        app=app,
        routers=parent_router,
        version_format=VersionFormat.SEMVER,
        callback=lambda version_router, _version, _prefix: version_routers.append(version_router),
    )
    with pytest.warns(RuntimeWarning, match=r"form_limits that included routers apply to /catalog/items:") as record:
        versioner.versionize()

    assert len(record) == 1
    assert record[0].filename == __file__
    assert "/notes" not in str(record[0].message)
    routes = {route.path: route for route in version_routers[0].routes if isinstance(route, APIRoute)}
    assert routes["/v1_0/catalog/items"].form_limits == {"max_part_size": 100, "max_fields": 5}
    assert routes["/v1_0/notes"].form_limits == {"max_part_size": 100}


def test_collect_included_form_limits_skips_an_included_router_it_cannot_read() -> None:
    """An included router whose include_context has no form_limits, or that has no
    effective_candidates(), is not descended into, so none of its route contexts are mapped
    and routes_with_inherited_form_limits reports them instead of guessing their limits."""
    from fastapi_router_versioning._compat import _collect_included_form_limits

    class RouteContextLike:
        pass

    hidden_leaf = RouteContextLike()

    class NoIncludeContextRouter:
        original_router = object()
        include_context = None
        effective_candidates = staticmethod(lambda: [hidden_leaf])

    class NoCandidatesRouter:
        original_router = object()
        include_context = type("IncludeContext", (), {"form_limits": {"max_files": 1}})()

    class ReadableIncludedRouter:
        original_router = object()
        include_context = type("IncludeContext", (), {"form_limits": {"max_files": 1}})()
        effective_candidates = staticmethod(lambda: [readable_leaf])

    readable_leaf = RouteContextLike()
    found: dict[int, dict[str, int]] = {}
    _collect_included_form_limits(
        [NoIncludeContextRouter(), NoCandidatesRouter(), ReadableIncludedRouter()], {"max_fields": 2}, found
    )

    assert found == {id(readable_leaf): {"max_fields": 2, "max_files": 1}}


def test_collect_included_form_limits_maps_the_context_built_by_a_route_candidate() -> None:
    """Simulates the included routes of FastAPI >= 0.168.5: effective_candidates() returns
    candidates that keep their route context on .context once it is built. The context is what
    RouteContext._route_context holds, so it is mapped instead of the candidate."""
    from fastapi_router_versioning._compat import _collect_included_form_limits

    class RouteContextLike:
        pass

    class RouteCandidateLike:
        def __init__(self) -> None:
            self.context = RouteContextLike()

    candidate = RouteCandidateLike()

    class IncludedRouter:
        original_router = object()
        include_context = type("IncludeContext", (), {"form_limits": {"max_files": 1}})()
        effective_candidates = staticmethod(lambda: [candidate])

    found: dict[int, dict[str, int]] = {}
    _collect_included_form_limits([IncludedRouter()], {"max_fields": 2}, found)

    assert found == {id(candidate.context): {"max_fields": 2, "max_files": 1}}
    assert id(candidate) not in found


def test_route_without_route_context_is_reported_as_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """An HTTP route context that has no _route_context at all can't be placed under its
    included routers: it is reported and paired with the router's form_limits, not taken for a
    route declared directly on the router, whose _route_context is None. A WebSocket route has
    no form parsing, so it gets no form_limits and is never reported."""
    from types import SimpleNamespace

    import fastapi_router_versioning._compat as compat_module

    async def ws_endpoint(websocket: WebSocket) -> None: ...

    http_route = APIRoute("/http", endpoint=lambda: None)
    direct_route = SimpleNamespace(path="/direct", original_route=http_route, _route_context=None)
    opaque_route = SimpleNamespace(path="/opaque", original_route=http_route)
    ws_route = SimpleNamespace(path="/ws", original_route=APIWebSocketRoute("/ws", endpoint=ws_endpoint))
    monkeypatch.setattr(compat_module, "iter_routes_flat", lambda routes: iter([direct_route, opaque_route, ws_route]))
    router = SimpleNamespace(routes=[], form_limits={"max_files": 1})

    with pytest.warns(RuntimeWarning, match=r"apply to /opaque: ") as record:
        paired = compat_module.routes_with_inherited_form_limits(router)

    assert len(record) == 1
    assert paired == [(direct_route, {"max_files": 1}), (opaque_route, {"max_files": 1}), (ws_route, {})]


def test_routes_with_inherited_form_limits_without_form_limits_support() -> None:
    """On FastAPI < 0.165.0 routers have no form_limits: every route is paired with an empty
    dict and nothing reads the included routers."""
    from types import SimpleNamespace

    from fastapi_router_versioning._compat import routes_with_inherited_form_limits

    router = APIRouter()

    @router.get("/status")
    def get_status() -> None: ...

    legacy_router = SimpleNamespace(routes=router.routes)
    paired = routes_with_inherited_form_limits(legacy_router)

    assert [(route.path, limits) for route, limits in paired] == [("/status", {})]


def test_route_class_without_form_limits_parameter_is_versioned() -> None:
    """add_api_route passes form_limits to the route class only when they are set, so a custom
    route class whose __init__ predates form_limits keeps working in FastAPI. The versioned
    copy must not pass an empty form_limits either, or versionize() raises."""

    class PreFormLimitsRoute(APIRoute):
        def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
            if "form_limits" in kwargs:
                raise TypeError("__init__() got an unexpected keyword argument 'form_limits'")  # pragma: no cover
            super().__init__(path, endpoint, **kwargs)

    router = APIRouter(route_class=PreFormLimitsRoute)

    @router.get("/status")
    @api_version((1, 0))
    def get_status() -> dict[str, str]:
        return {"status": "ok"}

    app = FastAPI()
    RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER).versionize()

    assert TestClient(app).get("/v1_0/status").json() == {"status": "ok"}


def test_form_limits_of_returns_a_copy_or_an_empty_dict() -> None:
    """form_limits_of reads form_limits where FastAPI has them (>= 0.165.0) and returns an
    empty dict for an object without the attribute, as routes and routers are on older
    versions. The result is a copy, so merging into it never changes the router."""
    from fastapi_router_versioning._compat import form_limits_of

    class LegacyRouter:
        pass

    class LimitedRouter:
        form_limits = {"max_part_size": 100}

    assert form_limits_of(LegacyRouter()) == {}

    limited = LimitedRouter()
    limits = form_limits_of(limited)
    assert limits == {"max_part_size": 100}
    limits["max_files"] = 1
    assert limited.form_limits == {"max_part_size": 100}


def test_versioner_callback() -> None:
    """The callback is invoked once per versioned router, including the latest_prefix alias."""
    app = FastAPI()
    router = APIRouter()
    called_versions = []

    def my_callback(rt: APIRouter, version: VersionT, prefix: str) -> None:
        called_versions.append((version, prefix))

    @router.get("/test")
    @api_version((1, 0))
    def test_route() -> dict[str, str]: ...

    versioner = RouterVersioner(
        app=app, routers=router, version_format=VersionFormat.SEMVER, callback=my_callback, latest_prefix="/vlatest"
    )
    versioner.versionize()

    assert len(called_versions) == 2
    assert called_versions[0] == ((1, 0), "/v1_0")
    assert called_versions[1] == ((1, 0), "/vlatest")


def test_versioned_app_mounted_as_real_sub_application() -> None:
    """A RouterVersioner-managed app works correctly when actually mounted via app.mount(),
    not just simulated with a root_path passed to TestClient. Covers the ASGI root_path
    FastAPI injects for real sub-applications: versioned docs/openapi and runtime behavior
    must all resolve under the mount prefix."""
    main_app = FastAPI()
    sub_app = FastAPI()
    router = APIRouter()

    @router.post("/items")
    @api_version((1, 0))
    def create_item(count: int) -> dict[str, str]: ...

    RouterVersioner(app=sub_app, routers=router, version_format=VersionFormat.SEMVER).versionize()

    main_app.mount("/sub", sub_app)

    client = TestClient(main_app)

    # Sub-app's own root schema (accessed through the mount) resolves the mount's root_path.
    sub_root_schema = client.get("/sub/openapi.json").json()
    assert "/v1_0/items" in sub_root_schema["paths"]
    assert sub_root_schema["servers"][0]["url"] == "/sub"

    # Versioned schema is consistent too.
    versioned_schema = client.get("/sub/v1_0/openapi.json").json()
    assert versioned_schema["servers"][0]["url"] == "/sub"

    # Runtime resolves correctly through the mount.
    assert client.post("/sub/v1_0/items?count=bad", json={}).status_code == 422
    assert client.get("/sub/v1_0/docs").status_code == 200


def test_custom_formats_coverage() -> None:
    """Custom prefix_format and semantic_version_format are applied correctly."""
    app = FastAPI()
    router = APIRouter()

    @router.get("/custom")
    @api_version((2, 1))
    def custom_route() -> dict[str, str]:
        return {"msg": "ok"}

    versioner = RouterVersioner(
        app=app,
        routers=router,
        version_format=VersionFormat.SEMVER,
        prefix_format="/api/ver-{major}-{minor}",
        semantic_version_format="v{major}.{minor}-custom",
    )
    versioner.versionize()

    client = TestClient(app)

    assert client.get("/api/ver-2-1/custom").status_code == 200

    response = client.get("/api/ver-2-1/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema["info"]["version"] == "v2.1-custom"


def test_api_version_wrong_type_raises_error() -> None:
    """@api_version raises TypeError immediately at decoration time when given a wrong type."""
    with pytest.raises(TypeError, match="api_version:.*'version'"):

        @api_version(1)  # type: ignore[arg-type]
        def my_func() -> None: ...

    with pytest.raises(TypeError, match="api_version:.*'deprecate_in'"):

        @api_version((1, 0), deprecate_in=2)  # type: ignore[arg-type]
        def my_func2() -> None: ...

    with pytest.raises(TypeError, match="api_version:.*'remove_in'"):

        @api_version((1, 0), remove_in=3.5)  # type: ignore[arg-type]
        def my_func3() -> None: ...


def test_versionize_on_router_with_no_routes_returns_empty_list() -> None:
    """A router with no @api_version-decorated routes at all (not even one version boundary)
    must versionize() to an empty list without raising, and must not mount anything for
    latest_prefix either — there is no "latest version" to alias."""
    app = FastAPI()
    router = APIRouter()

    versioner = RouterVersioner(app=app, routers=router, version_format=VersionFormat.SEMVER, latest_prefix="/latest")
    versions = versioner.versionize()

    assert versions == []

    client = TestClient(app)
    assert client.get("/latest").status_code == 404
    assert not any(getattr(r, "path", "").startswith("/latest") for r in app.routes)


def test_routers_as_list() -> None:
    app = FastAPI()
    router1 = APIRouter()
    router2 = APIRouter()

    @router1.get("/a")
    @api_version((1, 0))
    def route_a() -> dict[str, str]:
        return {"msg": "a"}

    @router2.get("/b")
    @api_version((1, 0))
    def route_b() -> dict[str, str]:
        return {"msg": "b"}

    RouterVersioner(app=app, routers=[router1, router2], version_format=VersionFormat.SEMVER).versionize()

    client = TestClient(app)
    assert client.get("/v1_0/a").status_code == 200
    assert client.get("/v1_0/b").status_code == 200


def test_version_gte_mismatched_types_returns_false() -> None:
    """version_gte returns False for values that aren't both tuples or both strings.

    Defensive branch: normally unreachable via the public API, since VersionScheme.validate
    enforces a single, consistent VersionT type (tuple for SEMVER, str for CALVER) per
    RouterVersioner instance.
    """
    from fastapi_router_versioning._scheme import version_gte

    assert version_gte((1, 0), "2025-01-01") is False
    assert version_gte("2025-01-01", (1, 0)) is False


def test_iter_routes_flat_fallback_without_route_context_fn() -> None:
    """Covers the _route_contexts_fn=None fallback (legacy FastAPI < 0.137.2).

    Patches the module-level variable to None to simulate an environment where
    iter_route_contexts is not available, then verifies that iter_routes_flat
    yields the raw route list unchanged.
    """
    import fastapi_router_versioning._compat as compat_module

    router = APIRouter()

    @router.get("/ping")
    def ping() -> dict[str, str]: ...

    original_fn = compat_module._route_contexts_fn
    try:
        compat_module._route_contexts_fn = None
        result = list(compat_module.iter_routes_flat(router.routes))
        assert result == list(router.routes)
    finally:
        compat_module._route_contexts_fn = original_fn
