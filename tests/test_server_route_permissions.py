"""Tests for the app-wide route firewall on ``kbagent serve`` (issue #655).

``tests/test_server_permissions.py`` pins the SEAM #677 built -- the engine on
``app.state``, ``require_permission``, and the 403 envelope. This file pins the
COVERAGE #655 asked for: every route on the app is classified, the
classification is checked on every request, and an unclassified route is
refused rather than silently exempted.

The completeness tests are the load-bearing ones. They are what makes the
runtime fail-closed branch unreachable in a released build: a route added
without a table entry fails here long before anyone meets its 403.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any, ClassVar

import pytest

if importlib.util.find_spec("fastapi") is None:  # pragma: no cover
    pytest.skip(
        "FastAPI not installed; run `uv pip install -e '.[server]'`", allow_module_level=True
    )

from fastapi.testclient import TestClient

from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import PermissionDeniedError
from keboola_agent_cli.models import AppConfig, PermissionPolicy, ProjectConfig
from keboola_agent_cli.permissions import OPERATION_REGISTRY, SERVE_ONLY_OPERATIONS
from keboola_agent_cli.server import create_app
from keboola_agent_cli.server.dependencies import PERMISSION_DEPENDENCY_MARKER
from keboola_agent_cli.server.route_permissions import (
    LEAF_PATH_PARAMS,
    ROUTE_OPERATIONS,
    UNGUARDED_PATHS,
    is_unguarded,
    resolve_route_operation,
    unknown_operations,
)

TOKEN = "route-perm-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _persist_policy(config_dir: Path, policy: PermissionPolicy) -> None:
    store = ConfigStore(config_dir=config_dir)
    config = store.load()
    config.permissions = policy
    store.save(config)


def _app(tmp_path: Path, **kwargs: Any) -> Any:
    return create_app(config_dir=str(tmp_path), auth_token=TOKEN, **kwargs)


def _client(tmp_path: Path, **kwargs: Any) -> TestClient:
    return TestClient(_app(tmp_path, **kwargs))


def _iter_api_routes(app: Any) -> list[Any]:
    """Every real ``APIRoute`` on ``app``, expanding lazy router includes.

    FastAPI 0.137 stopped flattening ``include_router`` eagerly: ``app.routes``
    holds one ``_IncludedRouter`` proxy per include (35 of them here) instead of
    the 236 routes they stand for, and nothing materialises them -- not
    ``app.openapi()``, not ``TestClient`` startup. Request handling is
    unaffected (``request.scope["route"]`` is still the real ``APIRoute``, with
    its full path template), but a test that walks ``app.routes`` naively would
    audit four routes, find nothing wrong, and pass. A coverage test that can
    pass by seeing nothing is worse than no coverage test, hence the recursion.

    The result keeps match order: each include is expanded in place, in the
    order Starlette tries the routes. The shadowing test depends on this.
    """
    seen: set[int] = set()
    routes: list[Any] = []

    def walk(items: list[Any]) -> None:
        for route in items:
            if id(route) in seen:
                continue
            seen.add(id(route))
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
            elif getattr(route, "methods", None):
                routes.append(route)

    walk(list(app.routes))
    return routes


def _live_routes(app: Any) -> set[tuple[str, str]]:
    """Every (method, path template) the app answers, minus HEAD/OPTIONS."""
    return {
        (method, route.path)
        for route in _iter_api_routes(app)
        for method in route.methods
        if method not in ("HEAD", "OPTIONS")
    }


def _declares_inline_guard(app: Any, method: str, path: str) -> bool:
    for route in _iter_api_routes(app):
        if route.path != path or method not in route.methods:
            continue
        for dependant in getattr(route, "dependencies", ()) or ():
            call = getattr(dependant, "dependency", None)
            if getattr(call, PERMISSION_DEPENDENCY_MARKER, None) is not None:
                return True
    return False


def _inline_guard_operations(app: Any) -> dict[tuple[str, str], str]:
    """(method, path) -> operation of every route that declares ``require_permission``."""
    guarded: dict[tuple[str, str], str] = {}
    for route in _iter_api_routes(app):
        for dependant in getattr(route, "dependencies", ()) or ():
            operation = getattr(
                getattr(dependant, "dependency", None), PERMISSION_DEPENDENCY_MARKER, None
            )
            if operation is None:
                continue
            for method in route.methods - {"HEAD", "OPTIONS"}:
                guarded[(method, route.path)] = operation
    return guarded


def _openapi_operations(app: Any) -> set[tuple[str, str]]:
    """Every (method, path) in the app's OpenAPI spec, with ``{name:path}`` put back.

    The spec drops path converters (``{table_id}``), ``APIRoute.path`` keeps them
    (``{table_id:path}``). The spec is built by FastAPI itself, not by
    :func:`_iter_api_routes`, so it is an independent list of the routes.
    """
    converters = {
        re.sub(r"\{(\w+):[^}]+\}", r"{\1}", route.path): route.path
        for route in _iter_api_routes(app)
    }
    return {
        (method.upper(), converters.get(path, path))
        for path, item in app.openapi()["paths"].items()
        for method in item
        if method.upper() not in ("HEAD", "OPTIONS")
    }


def test_unguarded_exemption_covers_reads_only() -> None:
    """A write route on a bootstrap path is not exempt; it needs a table entry."""
    for path in UNGUARDED_PATHS:
        assert is_unguarded("GET", path)
        assert is_unguarded("head", path)
        assert not is_unguarded("POST", path)
        assert not is_unguarded("PUT", path)
        assert not is_unguarded("DELETE", path)


class TestTableCoversTheLiveApp:
    """The three-way partition: mapped, exempt, or inline-guarded. No fourth case."""

    def test_every_route_is_classified(self, tmp_path: Path) -> None:
        app = _app(tmp_path)
        unclassified = sorted(
            f"{method} {path}"
            for method, path in _live_routes(app)
            if (method, path) not in ROUTE_OPERATIONS
            and not is_unguarded(method, path)
            and not _declares_inline_guard(app, method, path)
        )
        assert unclassified == [], (
            "These routes have no permission classification and would be REFUSED at "
            "runtime. Add an entry to ROUTE_OPERATIONS in server/route_permissions.py, "
            "or list the path in UNGUARDED_PATHS if it is bootstrap surface: "
            f"{unclassified}"
        )

    def test_no_stale_entries(self, tmp_path: Path) -> None:
        """A table entry for a route that no longer exists is dead weight.

        Worse than dead: it reads as coverage during a security review while
        classifying nothing at all.
        """
        live = _live_routes(_app(tmp_path))
        stale = sorted(
            f"{method} {path}" for method, path in ROUTE_OPERATIONS if (method, path) not in live
        )
        assert stale == [], f"ROUTE_OPERATIONS entries matching no live route: {stale}"

    def test_every_operation_is_a_registry_key(self) -> None:
        """A typo'd operation silently defaults to 'write' and matches no exact pattern."""
        assert unknown_operations() == []

    def test_route_walk_sees_every_openapi_operation(self, tmp_path: Path) -> None:
        """The completeness checks above audit only the routes the walk finds.

        A walk that misses a router (a new FastAPI version, a new kind of
        include) would let an unmapped route pass them. The OpenAPI spec is an
        independent list of the same routes, so it must be a subset of the walk.
        """
        app = _app(tmp_path)
        missed = sorted(
            f"{method} {path}" for method, path in _openapi_operations(app) - _live_routes(app)
        )
        assert missed == [], f"_iter_api_routes does not see these routes: {missed}"

    def test_inline_guards_name_registry_operations(self, tmp_path: Path) -> None:
        """An inline ``require_permission`` with a typo is as silent as a table typo."""
        unknown = sorted(
            f"{method} {path} -> {operation}"
            for (method, path), operation in _inline_guard_operations(_app(tmp_path)).items()
            if operation not in OPERATION_REGISTRY
        )
        assert unknown == [], f"Inline guards naming no OPERATION_REGISTRY key: {unknown}"

    def test_auth_routes_are_covered_by_their_inline_guards(self, tmp_path: Path) -> None:
        """#677's three routes stay enforced without a table entry."""
        app = _app(tmp_path)
        for method, path in [
            ("GET", "/auth/projects"),
            ("GET", "/auth/status"),
            ("POST", "/auth/register-projects"),
        ]:
            assert (method, path) not in ROUTE_OPERATIONS
            assert _declares_inline_guard(app, method, path), f"{method} {path} lost its guard"


def test_no_route_is_shadowed_by_an_earlier_route(tmp_path: Path) -> None:
    """A static path declared after a parameterized one with the same method never matches.

    ``POST /data-apps/{project}`` took ``/data-apps/validate-repo`` (422 for a
    missing ``name``), and ``GET /schedules/{project}/{schedule_id}`` took
    ``/schedules/find/query``. Each path parameter is replaced by a sample value:
    when an earlier route of the same method matches the result, that route
    answers every request meant for the later one.

    The sample value "sample" matches only the ``str`` and ``path`` converters,
    the only ones the app uses. A typed converter such as ``{id:int}`` needs a
    sample value of its own here.
    """
    routes = _iter_api_routes(_app(tmp_path))
    shadowed = []
    for index, later in enumerate(routes):
        sample = re.sub(r"\{[^}]+\}", "sample", later.path)
        for earlier in routes[:index]:
            methods = (earlier.methods & later.methods) - {"HEAD", "OPTIONS"}
            if methods and earlier.path_regex.match(sample):
                shadowed.append(f"{sorted(methods)} {later.path} <- {earlier.path}")
    assert shadowed == [], f"Routes taken by an earlier route: {shadowed}"


class TestResolveRouteOperation:
    def test_exempt_path_resolves_to_none(self) -> None:
        assert resolve_route_operation("GET", "/health/ping") is None

    def test_mapped_route_resolves(self) -> None:
        assert resolve_route_operation(
            "DELETE", "/configs/{project}/{component_id}/{config_id}"
        ) == ("config.delete")

    def test_method_is_part_of_the_key(self) -> None:
        """Same path, different verb, different risk -- the classic mapping bug."""
        path = "/configs/{project}/{component_id}/{config_id}"
        assert resolve_route_operation("GET", path) == "config.detail"
        assert resolve_route_operation("DELETE", path) == "config.delete"

    def test_lowercase_method_is_accepted(self) -> None:
        assert resolve_route_operation("get", "/projects") == "project.list"

    def test_unmapped_route_resolves_to_none(self) -> None:
        assert resolve_route_operation("GET", "/nope/not/a/route") is None


class TestEnforcementOnRealRoutes:
    """The behaviour #655 reported missing, on routes it named."""

    def test_destructive_route_is_denied(self, tmp_path: Path) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["cli:destructive"]))
        response = _client(tmp_path).request(
            "DELETE", "/storage/buckets/demo", headers=AUTH, json={}
        )
        assert response.status_code == 403
        body = response.json()
        assert body["error"]["code"] == "PERMISSION_DENIED"
        assert "storage.delete-bucket" in body["error"]["message"]

    def test_read_route_still_allowed_under_a_destructive_deny(self, tmp_path: Path) -> None:
        """The firewall must stay surgical -- denying deletes cannot break listing."""
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["cli:destructive"]))
        response = _client(tmp_path).get("/projects", headers=AUTH)
        assert response.status_code == 200

    def test_deny_writes_flag_blocks_a_write_route(self, tmp_path: Path) -> None:
        client = _client(tmp_path, deny_writes=True)
        response = client.post("/jobs/demo/run", headers=AUTH, json={})
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "PERMISSION_DENIED"

    def test_deny_writes_flag_leaves_reads_alone(self, tmp_path: Path) -> None:
        client = _client(tmp_path, deny_writes=True)
        assert client.get("/version", headers=AUTH).status_code == 200

    def test_deny_writes_checks_validate_repo_as_a_read(self, tmp_path: Path) -> None:
        """validate-repo is checked as its own read operation, not as data-app.create."""
        client = _client(tmp_path, deny_writes=True)
        # An empty repo URL stops in the handler before any network call.
        validate = client.post("/data-apps/validate-repo", headers=AUTH, json={"git_repo": ""})
        assert validate.status_code != 403, validate.text
        assert validate.json()["error"]["code"] == "MISSING_PARAMETER"
        create = client.post("/data-apps/demo", headers=AUTH, json={"name": "n", "slug": "s"})
        assert create.status_code == 403
        assert "data-app.create" in create.json()["error"]["message"]

    def test_token_delete_is_denied_by_an_exact_pattern(self, tmp_path: Path) -> None:
        """Exact-name patterns work over REST, not just category ones."""
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["token.delete"]))
        client = _client(tmp_path)
        assert client.post("/token/demo/delete", headers=AUTH, json={}).status_code == 403

    def test_default_install_denies_nothing(self, tmp_path: Path) -> None:
        """No policy configured -> the surface behaves exactly as before #655."""
        client = _client(tmp_path)
        assert client.get("/projects", headers=AUTH).status_code == 200
        assert client.get("/version", headers=AUTH).status_code == 200

    def test_mode_deny_still_serves_bootstrap_paths(self, tmp_path: Path) -> None:
        """A locked-down server must still be able to say who it is.

        Denying `/health/ping` would leave a client unable to distinguish a
        policy refusal from a dead process.
        """
        _persist_policy(tmp_path, PermissionPolicy(mode="deny", allow=[]))
        client = _client(tmp_path)
        assert client.get("/health/ping").status_code == 200
        assert client.get("/health/auth-info", headers=AUTH).status_code == 200

    def test_mode_deny_blocks_an_unlisted_read(self, tmp_path: Path) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="deny", allow=["project.list"]))
        client = _client(tmp_path)
        assert client.get("/projects", headers=AUTH).status_code == 200
        assert client.get("/storage/buckets", headers=AUTH).status_code == 403


class TestUnmappedRouteFailsClosed:
    def test_route_added_without_a_table_entry_is_refused(self, tmp_path: Path) -> None:
        app = _app(tmp_path)

        @app.get("/_unclassified")
        def _unclassified() -> dict[str, str]:  # pragma: no cover - never reached
            return {"status": "ok"}

        response = TestClient(app).get("/_unclassified", headers=AUTH)
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "PERMISSION_DENIED"
        assert "ROUTE_OPERATIONS" in response.json()["error"]["message"]

    def test_inline_guarded_route_without_a_table_entry_is_allowed(self, tmp_path: Path) -> None:
        """The per-route override still works -- that is what keeps /auth/* alive."""
        from fastapi import Depends

        from keboola_agent_cli.server.dependencies import require_permission

        app = _app(tmp_path)

        @app.get("/_inline", dependencies=[Depends(require_permission("config.list"))])
        def _inline() -> dict[str, str]:
            return {"status": "ok"}

        client = TestClient(app)
        assert client.get("/_inline", headers=AUTH).status_code == 200

    def test_inline_guarded_route_is_still_subject_to_its_own_policy(self, tmp_path: Path) -> None:
        from fastapi import Depends

        from keboola_agent_cli.server.dependencies import require_permission

        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["config.list"]))
        app = _app(tmp_path)

        @app.get("/_inline", dependencies=[Depends(require_permission("config.list"))])
        def _inline() -> dict[str, str]:  # pragma: no cover - never reached
            return {"status": "ok"}

        assert TestClient(app).get("/_inline", headers=AUTH).status_code == 403


class TestRoutesAddedAfterTheTable:
    """Routes added to `main` after the table was first written are enforced too."""

    @pytest.mark.parametrize(
        ("method", "path", "operation"),
        [
            ("GET", "/flows/demo/1/triggers", "flow.triggers"),
            ("POST", "/notifications/demo", "notification.create"),
            ("DELETE", "/notifications/demo/1", "notification.delete"),
            ("POST", "/notifications/demo/1/replace-recipient", "notification.replace-recipient"),
            ("POST", "/notifications/demo/1/clone", "notification.clone"),
        ],
    )
    def test_exact_operation_deny_blocks_the_route(
        self, tmp_path: Path, method: str, path: str, operation: str
    ) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=[operation]))
        response = _client(tmp_path).request(method, path, headers=AUTH, json={})
        assert response.status_code == 403
        assert response.json()["error"]["message"] == PermissionDeniedError(operation).message


# Minimal valid body per semantic-layer write that can land at organization
# scope: (method, path, body without `scope`, escalated operation, inherits).
_SL = "/semantic-layer"
_ORG_SCOPE_WRITES = [
    ("POST", f"{_SL}/models", {"project": "demo", "name": "m"}, "model.create", False),
    (
        "POST",
        f"{_SL}/items/metric",
        {"project": "demo", "name": "n", "sql": "1", "dataset": "d"},
        "add.metric",
        True,
    ),
    (
        "POST",
        f"{_SL}/items/dataset",
        {"project": "demo", "name": "n", "table_id": "t"},
        "add.dataset",
        True,
    ),
    (
        "POST",
        f"{_SL}/items/relationship",
        {"project": "demo", "name": "n", "from": "a", "to": "b", "on": "x"},
        "add.relationship",
        True,
    ),
    (
        "POST",
        f"{_SL}/items/constraint",
        {"project": "demo", "name": "n", "constraint_type": "c", "rule": "r", "metrics": ["m"]},
        "add.constraint",
        True,
    ),
    (
        "POST",
        f"{_SL}/items/glossary",
        {"project": "demo", "term": "t", "definition": "d"},
        "add.glossary",
        True,
    ),
    ("POST", f"{_SL}/import", {"project": "demo", "snapshot": {}}, "import", True),
    ("POST", f"{_SL}/promote", {"from_project": "a", "to_project": "demo"}, "promote", True),
]
_ORG_SCOPE_IDS = [f"{method} {path}" for method, path, *_ in _ORG_SCOPE_WRITES]


class TestOrganizationScopeEscalation:
    """`--scope organization` is destructive-class over REST too (FLAG_ESCALATIONS).

    The route table checks only the base `write` key, so without the in-handler
    check a REST caller under `--deny-destructive` could still make an
    irreversible organization elevation the CLI refuses.
    """

    @staticmethod
    def _client(
        tmp_path: Path, inherited: str = "project", **kwargs: Any
    ) -> tuple[TestClient, Any]:
        from unittest.mock import MagicMock

        from keboola_agent_cli.server.dependencies import ServiceRegistry, get_registry

        sl = MagicMock()
        sl.child_scope.return_value = inherited
        for method in (
            "create_model",
            "add_metric",
            "add_dataset",
            "add_relationship",
            "add_constraint",
            "add_glossary",
            "import_snapshot_from_dict",
            "promote_model",
            "build_model",
            "scope_set",
        ):
            # A bare MagicMock return value is not JSON-serializable.
            getattr(sl, method).return_value = {}
        registry = ServiceRegistry.__new__(ServiceRegistry)
        registry.semantic_layer = sl
        app = _app(tmp_path, **kwargs)
        app.dependency_overrides[get_registry] = lambda: registry
        return TestClient(app), sl

    @staticmethod
    def _assert_denied(response: Any, operation: str) -> None:
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "PERMISSION_DENIED"
        assert f"{operation} --scope organization" in response.json()["error"]["message"]

    def test_scope_set_organization_is_denied(self, tmp_path: Path) -> None:
        client, sl = self._client(tmp_path, deny_destructive=True)
        item = {"project": "demo", "type": "dataset"}
        response = client.put(
            f"{_SL}/scope/d1", headers=AUTH, json={**item, "scope": "organization"}
        )
        self._assert_denied(response, "semantic-layer.scope.set")
        sl.scope_set.assert_not_called()
        targets = {**item, "target_projects": ["a"]}
        assert client.put(f"{_SL}/scope/d1", headers=AUTH, json=targets).status_code == 200

    @pytest.mark.parametrize(
        ("method", "path", "body", "op", "inherits"), _ORG_SCOPE_WRITES, ids=_ORG_SCOPE_IDS
    )
    def test_typed_organization_scope_is_denied(
        self, tmp_path: Path, method: str, path: str, body: dict[str, Any], op: str, inherits: bool
    ) -> None:
        client, _ = self._client(tmp_path, deny_destructive=True)
        org = {**body, "scope": "organization"}
        self._assert_denied(
            client.request(method, path, headers=AUTH, json=org), f"semantic-layer.{op}"
        )
        assert (
            client.request(
                method, path, headers=AUTH, json={**body, "scope": "project"}
            ).status_code
            == 200
        )

    @pytest.mark.parametrize(
        ("method", "path", "body", "op", "inherits"), _ORG_SCOPE_WRITES, ids=_ORG_SCOPE_IDS
    )
    def test_inherited_organization_scope_is_denied(
        self, tmp_path: Path, method: str, path: str, body: dict[str, Any], op: str, inherits: bool
    ) -> None:
        client, sl = self._client(tmp_path, inherited="organization", deny_destructive=True)
        response = client.request(method, path, headers=AUTH, json=body)
        if inherits:
            self._assert_denied(response, f"semantic-layer.{op}")
            # The scope is looked up on the project the items land in (`to_project` for promote).
            sl.child_scope.assert_called_once_with(alias="demo", model_name_or_uuid=None)
        else:  # a new model has no model to inherit from: it is created project-scoped
            assert response.status_code == 200
        sl.child_scope.return_value = "project"
        assert client.request(method, path, headers=AUTH, json=body).status_code == 200

    def test_build_into_an_organization_model_is_denied(self, tmp_path: Path) -> None:
        body = {"project": "demo", "tables": ["in.c-a.t"]}
        client, sl = self._client(tmp_path, inherited="organization", deny_destructive=True)
        self._assert_denied(
            client.post(f"{_SL}/build", headers=AUTH, json={**body, "model": "m"}),
            "semantic-layer.build",
        )
        assert client.post(f"{_SL}/build", headers=AUTH, json=body).status_code == 200
        sl.child_scope.assert_called_once()  # only the `model` call looked the scope up

    def test_leaf_escalation_pattern_is_per_kind(self, tmp_path: Path) -> None:
        policy = PermissionPolicy(
            mode="allow", deny=["semantic-layer.add.metric --scope organization"]
        )
        _persist_policy(tmp_path, policy)
        client, _ = self._client(tmp_path)
        metric = {
            "project": "demo",
            "name": "n",
            "sql": "1",
            "dataset": "d",
            "scope": "organization",
        }
        glossary = {"project": "demo", "term": "t", "definition": "d", "scope": "organization"}
        self._assert_denied(
            client.post(f"{_SL}/items/metric", headers=AUTH, json=metric),
            "semantic-layer.add.metric",
        )
        assert client.post(f"{_SL}/items/glossary", headers=AUTH, json=glossary).status_code == 200

    def test_no_policy_skips_the_model_lookup(self, tmp_path: Path) -> None:
        client, sl = self._client(tmp_path, inherited="organization")
        body = {"project": "demo", "term": "t", "definition": "d"}
        assert client.post(f"{_SL}/items/glossary", headers=AUTH, json=body).status_code == 200
        sl.child_scope.assert_not_called()


class TestVariablesReplaceEscalation:
    """`replace: true` is destructive-class over REST too, like `--replace` on the CLI."""

    def test_replace_is_denied_and_merge_is_allowed(self, tmp_path: Path) -> None:
        from unittest.mock import MagicMock

        from keboola_agent_cli.server.dependencies import ServiceRegistry, get_registry

        variables = MagicMock()
        variables.set_variables.return_value = {}
        registry = ServiceRegistry.__new__(ServiceRegistry)
        registry.variables = variables
        app = _app(tmp_path, deny_destructive=True)
        app.dependency_overrides[get_registry] = lambda: registry
        client = TestClient(app)
        path = "/configs/demo/keboola.x/cfg-1/variables"

        response = client.put(path, headers=AUTH, json={"variables": {"k": "v"}, "replace": True})
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "PERMISSION_DENIED"
        assert "config.variables-set --replace" in response.json()["error"]["message"]
        variables.set_variables.assert_not_called()

        response = client.patch(path, headers=AUTH, json={"variables": {"k": "v"}})
        assert response.status_code == 200, response.text
        variables.set_variables.assert_called_once()


_METRIC = {"project": "demo", "name": "n", "sql": "1", "dataset": "d"}
_GLOSSARY = {"project": "demo", "term": "t", "definition": "d"}


class TestLeafKeysFromPathParam:
    """`/semantic-layer/items/{kind}` checks the per-kind leaf key, like the CLI.

    The CLI checks `semantic-layer.add` and `semantic-layer.add.<kind>`. A leaf
    pattern does not match the parent key (fnmatch), so without the second
    check a policy that works on the CLI would not apply over REST.
    """

    @staticmethod
    def _client(tmp_path: Path, policy: PermissionPolicy) -> tuple[TestClient, Any]:
        _persist_policy(tmp_path, policy)
        client, sl = TestOrganizationScopeEscalation._client(tmp_path)
        for method in ("edit_metric", "edit_glossary", "remove_item"):
            getattr(sl, method).return_value = {}
        return client, sl

    @staticmethod
    def _assert_denied(response: Any, operation: str) -> None:
        assert response.status_code == 403, response.text
        assert response.json()["error"]["code"] == "PERMISSION_DENIED"
        assert operation in response.json()["error"]["message"]

    def test_exact_leaf_deny_blocks_only_that_kind(self, tmp_path: Path) -> None:
        policy = PermissionPolicy(mode="allow", deny=["semantic-layer.add.metric"])
        client, sl = self._client(tmp_path, policy)
        self._assert_denied(
            client.post(f"{_SL}/items/metric", headers=AUTH, json=_METRIC),
            "semantic-layer.add.metric",
        )
        sl.add_metric.assert_not_called()
        assert client.post(f"{_SL}/items/glossary", headers=AUTH, json=_GLOSSARY).status_code == 200

    def test_leaf_glob_and_exact_leaves_block_add_edit_and_remove(self, tmp_path: Path) -> None:
        policy = PermissionPolicy(
            mode="allow",
            deny=[
                "semantic-layer.add.*",
                "semantic-layer.edit.metric",
                "semantic-layer.remove.metric",
            ],
        )
        client, sl = self._client(tmp_path, policy)
        edit = {"project": "demo", "new_description": "x"}
        self._assert_denied(
            client.post(f"{_SL}/items/glossary", headers=AUTH, json=_GLOSSARY),
            "semantic-layer.add.glossary",
        )
        self._assert_denied(
            client.patch(f"{_SL}/items/metric/x", headers=AUTH, json=edit),
            "semantic-layer.edit.metric",
        )
        self._assert_denied(
            client.delete(f"{_SL}/items/metric/x", headers=AUTH, params={"project": "demo"}),
            "semantic-layer.remove.metric",
        )
        sl.add_glossary.assert_not_called()
        sl.edit_metric.assert_not_called()
        sl.remove_item.assert_not_called()
        # Other kinds of edit and remove stay allowed.
        # PATCH refuses a field the kind does not have (V9): a glossary term has a definition.
        glossary_edit = {"project": "demo", "new_definition": "x"}
        response = client.patch(f"{_SL}/items/glossary/t", headers=AUTH, json=glossary_edit)
        assert response.status_code == 200, response.text
        response = client.delete(
            f"{_SL}/items/glossary/t", headers=AUTH, params={"project": "demo"}
        )
        assert response.status_code == 200

    def test_deny_mode_needs_both_parent_and_leaf(self, tmp_path: Path) -> None:
        """As on the CLI: allowing the parent key alone does not allow a kind."""
        parent_only = PermissionPolicy(mode="deny", allow=["semantic-layer.add"])
        client, _ = self._client(tmp_path, parent_only)
        self._assert_denied(
            client.post(f"{_SL}/items/metric", headers=AUTH, json=_METRIC),
            "semantic-layer.add.metric",
        )
        both = PermissionPolicy(
            mode="deny", allow=["semantic-layer.add", "semantic-layer.add.metric"]
        )
        client, _ = self._client(tmp_path, both)
        assert client.post(f"{_SL}/items/metric", headers=AUTH, json=_METRIC).status_code == 200

    def test_every_composed_leaf_is_a_registry_key(self) -> None:
        """A leaf key missing from the registry would never match an exact-name pattern."""
        from typing import get_args

        from keboola_agent_cli.server.routers.semantic_layer import ItemKind

        for route, param in LEAF_PATH_PARAMS.items():
            assert param == "kind"
            parent = ROUTE_OPERATIONS[route]
            for kind in get_args(ItemKind):
                assert f"{parent}.{kind}" in OPERATION_REGISTRY, (route, kind)


class TestDenialEnvelope:
    """A firewall denial looks like every other `kbagent serve` error."""

    @staticmethod
    def _shape(body: dict[str, Any]) -> tuple[list[str], str, list[str]]:
        return sorted(body), body["status"], sorted(body["error"])

    def test_table_inline_and_unmapped_denials_share_one_envelope(self, tmp_path: Path) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["cli:destructive"]))
        app = _app(tmp_path)

        @app.get("/_unclassified")
        def _unclassified() -> dict[str, str]:  # pragma: no cover - never reached
            return {"status": "ok"}

        client = TestClient(app)
        table = client.request("DELETE", "/storage/buckets/demo", headers=AUTH, json={})
        inline = client.post("/merge-requests/demo/1/merge", headers=AUTH)
        unmapped = client.get("/_unclassified", headers=AUTH)
        not_found = client.get("/no-such-route", headers=AUTH)

        for response in (table, inline, unmapped):
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "PERMISSION_DENIED"
        # Same keys as any other error the server returns, here a plain 404.
        assert not_found.status_code == 404
        expected = self._shape(not_found.json())
        # The error object has the fields of the CLI error object (spec V4).
        assert expected == (
            ["error", "status"],
            "error",
            ["code", "error_type", "message", "project", "retryable"],
        )
        for response in (table, inline, unmapped):
            assert self._shape(response.json()) == expected

    def test_table_denial_carries_the_cli_message(self, tmp_path: Path) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["cli:destructive"]))
        response = _client(tmp_path).request(
            "DELETE", "/storage/buckets/demo", headers=AUTH, json={}
        )
        expected = PermissionDeniedError("storage.delete-bucket").message
        assert response.json()["error"]["message"] == expected

    def test_unmapped_denial_message_is_not_wrapped_as_an_operation_name(
        self, tmp_path: Path
    ) -> None:
        app = _app(tmp_path)

        @app.get("/_unclassified")
        def _unclassified() -> dict[str, str]:  # pragma: no cover - never reached
            return {"status": "ok"}

        message = TestClient(app).get("/_unclassified", headers=AUTH).json()["error"]["message"]
        assert message.startswith("GET /_unclassified has no permission classification")
        assert "is blocked by the active permission policy" not in message

    def test_denial_comes_before_the_project_id_translation(self, tmp_path: Path) -> None:
        """A denied route answers 403 even when its `{project}` would fail to resolve.

        Project ID 77 is registered under two aliases on two stacks, so
        `translate_project_refs` refuses it with 400 CONFIG_ERROR. The firewall
        runs first, so the caller learns about the policy, and the translation
        does no work for a request that is refused anyway.
        """
        token = "901-55555-fakeTestTokenDoNotUseXXXXXXXX"
        projects = {
            "a": ProjectConfig(
                stack_url="https://connection.keboola.com", token=token, project_id=77
            ),
            "b": ProjectConfig(
                stack_url="https://connection.eu-central-1.keboola.com", token=token, project_id=77
            ),
        }
        ConfigStore(config_dir=tmp_path).save(
            AppConfig(projects=projects, permissions=PermissionPolicy(deny=["cli:destructive"]))
        )
        client = _client(tmp_path)
        denied = client.request("DELETE", "/storage/buckets/77", headers=AUTH, json={})
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "PERMISSION_DENIED"
        # Control: the same ID on an allowed route does reach the translation.
        allowed = client.get("/storage/buckets?project=77", headers=AUTH)
        assert allowed.status_code == 400
        assert allowed.json()["error"]["code"] == "CONFIG_ERROR"


class TestPermissionsShowEndpoint:
    def test_reports_no_policy_when_clean(self, tmp_path: Path) -> None:
        body = _client(tmp_path).get("/permissions/show", headers=AUTH).json()
        assert body == {"active": False, "policy": None}

    def test_reports_the_persisted_policy(self, tmp_path: Path) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="deny", allow=["cli:read"], deny=[]))
        body = _client(tmp_path).get("/permissions/show", headers=AUTH).json()
        assert body["active"] is True
        assert body["policy"] == {"mode": "deny", "allow": ["cli:read"], "deny": []}

    def test_reports_the_effective_policy_including_session_flags(self, tmp_path: Path) -> None:
        """The merged view is the point: a REST caller cannot see the daemon's flags."""
        body = (
            _client(tmp_path, deny_destructive=True).get("/permissions/show", headers=AUTH).json()
        )
        assert body["active"] is True
        assert body["policy"]["deny"] == ["cli:destructive"]

    def test_surfaces_inert_patterns(self, tmp_path: Path) -> None:
        _persist_policy(tmp_path, PermissionPolicy(mode="allow", deny=["tool:write"]))
        body = _client(tmp_path).get("/permissions/show", headers=AUTH).json()
        assert body["inert_patterns"] == ["tool:write"]
        assert "inert_since_version" not in body
        assert "kbagent permissions list" in body["inert_hint"]

    def test_is_reachable_under_a_total_deny(self, tmp_path: Path) -> None:
        """Discovery must survive the policy it describes, or it is useless."""
        _persist_policy(tmp_path, PermissionPolicy(mode="deny", allow=[]))
        response = _client(tmp_path).get("/permissions/show", headers=AUTH)
        assert response.status_code == 200
        assert response.json()["active"] is True

    def test_still_requires_the_bearer_token(self, tmp_path: Path) -> None:
        assert _client(tmp_path).get("/permissions/show").status_code == 401


class TestServeOnlyOperationsAreRegistered:
    """New serve-only keys must be real registry entries AND declared serve-only."""

    @pytest.mark.parametrize("operation", ["ai.chat", "workspace.sql-improve"])
    def test_operation_is_registered_and_declared_serve_only(self, operation: str) -> None:
        assert operation in OPERATION_REGISTRY
        assert operation in SERVE_ONLY_OPERATIONS


class TestVerbAndRiskClassAgree:
    """Cheap structural checks that catch the mapping mistakes worth catching.

    Neither is a law of nature -- HTTP verbs and risk classes are different
    vocabularies -- so both carry an explicit allowlist. The point is that a
    disagreement has to be *chosen*: a new DELETE quietly classified ``read``
    would be a firewall hole nothing else notices.
    """

    # POST because the request needs a request BODY, not because it mutates.
    _NON_MUTATING_POSTS: ClassVar[set[str]] = {
        "POST /data-apps/validate-repo",
        "POST /data-apps/{project}/git-repo/check",
        "POST /documentation/query",
        "POST /flows/validate",
        "POST /kai/ask",
        "POST /lineage/build",
        "POST /lineage/show",
        "POST /semantic-layer/diff",
    }
    # DELETE of a grant or a pending request, not of data: it narrows an item's
    # visibility or withdraws an elevation request, and the CLI classifies both
    # `write`. Mirroring that class is CLI parity.
    _NON_DESTRUCTIVE_DELETES: ClassVar[set[str]] = {
        "DELETE /semantic-layer/scope/{context_id}/target-projects",
        "DELETE /semantic-layer/scope/{context_id}/elevation-request",
    }

    def test_every_delete_route_is_destructive_or_admin(self) -> None:
        offenders = sorted(
            f"{method} {path}"
            for (method, path), op in ROUTE_OPERATIONS.items()
            if method == "DELETE" and OPERATION_REGISTRY[op] not in ("destructive", "admin")
        )
        assert set(offenders) <= self._NON_DESTRUCTIVE_DELETES, (
            "A DELETE route classified below `destructive` slips through "
            f"--deny-destructive: {sorted(set(offenders) - self._NON_DESTRUCTIVE_DELETES)}"
        )

    def test_mutating_verbs_are_not_classified_read(self) -> None:
        offenders = sorted(
            f"{method} {path}"
            for (method, path), op in ROUTE_OPERATIONS.items()
            if method in ("POST", "PUT", "PATCH") and OPERATION_REGISTRY[op] == "read"
        )
        assert set(offenders) <= self._NON_MUTATING_POSTS, (
            "New mutating route classified `read` -- it would survive "
            f"--deny-writes: {sorted(set(offenders) - self._NON_MUTATING_POSTS)}"
        )

    def test_get_routes_are_reads(self) -> None:
        offenders = sorted(
            f"{method} {path}"
            for (method, path), op in ROUTE_OPERATIONS.items()
            if method == "GET" and OPERATION_REGISTRY[op] != "read"
        )
        assert offenders == [], (
            f"A GET classified above `read` is blocked by --deny-writes: {offenders}"
        )
