"""Tests for SearchService — textual and config-based search across projects."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from keboola_agent_cli.config_store import ConfigStore
from keboola_agent_cli.errors import ConfigError, ErrorCode, KeboolaApiError
from keboola_agent_cli.models import ProjectConfig, TokenVerifyResponse
from keboola_agent_cli.services.search_service import (
    SearchService,
    _normalise_item,
    _resolve_api_types,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

TEST_TOKEN = "test-token-12345"
TEST_STACK_URL = "https://connection.keboola.com"


def _make_store(tmp_path: Path, projects: dict[str, dict] | None = None) -> ConfigStore:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    store = ConfigStore(config_dir=config_dir)
    if projects:
        for alias, info in projects.items():
            store.add_project(
                alias,
                ProjectConfig(
                    stack_url=info.get("stack_url", TEST_STACK_URL),
                    token=info.get("token", TEST_TOKEN),
                    project_name=info.get("project_name", alias),
                    project_id=info.get("project_id", 1234),
                ),
            )
    return store


def _make_verify_response(project_id: int = 1234) -> TokenVerifyResponse:
    return TokenVerifyResponse(
        token_id="1",
        token_description="test",
        project_id=project_id,
        project_name="Test Project",
        owner_name="Test Project",
        default_backend="snowflake",
        features=[],
    )


def _make_mock_client(
    project_id: int = 1234,
    global_search_result: dict | None = None,
) -> MagicMock:
    mock = MagicMock()
    mock.verify_token.return_value = _make_verify_response(project_id)
    mock.global_search.return_value = global_search_result or {"all": 0, "items": []}
    return mock


# ---------------------------------------------------------------------------
# Unit tests for helpers
# ---------------------------------------------------------------------------


class TestResolveApiTypes:
    def test_none_returns_empty(self) -> None:
        assert _resolve_api_types(None) == []

    def test_empty_returns_empty(self) -> None:
        assert _resolve_api_types([]) == []

    def test_table_maps_correctly(self) -> None:
        assert _resolve_api_types(["table"]) == ["table"]

    def test_bucket_maps_correctly(self) -> None:
        assert _resolve_api_types(["bucket"]) == ["bucket"]

    def test_config_maps_to_configuration(self) -> None:
        assert _resolve_api_types(["config"]) == ["configuration"]

    def test_flow_maps_correctly(self) -> None:
        assert _resolve_api_types(["flow"]) == ["flow"]

    def test_multiple_types_deduped(self) -> None:
        # A repeated type, plus two spellings ("config" and the raw API
        # "configuration") that resolve to the same API value. Each API type
        # appears once, in first-seen order.
        result = _resolve_api_types(["table", "config", "bucket", "table", "configuration"])
        assert result == ["table", "configuration", "bucket"]

    def test_unknown_type_passed_through(self) -> None:
        # Unknown types are passed directly to the API.
        result = _resolve_api_types(["unknown-type"])
        assert result == ["unknown-type"]


class TestNormaliseItem:
    def test_table_item(self) -> None:
        raw = {
            "id": "in.c-main.orders",
            "name": "orders",
            "type": "table",
            "fullPath": {"description": "Order data"},
            "componentId": None,
            "projectId": 42,
            "projectName": "Prod",
        }
        result = _normalise_item("prod", raw)
        assert result["project_alias"] == "prod"
        assert result["type"] == "table"
        assert result["id"] == "in.c-main.orders"
        assert result["name"] == "orders"
        assert result["description"] == "Order data"
        assert result["project_id"] == 42

    def test_config_item(self) -> None:
        raw = {
            "id": "123",
            "name": "My Extractor",
            "type": "configuration",
            "fullPath": {},
            "componentId": "keboola.ex-db-snowflake",
            "projectId": 1,
            "projectName": "Dev",
        }
        result = _normalise_item("dev", raw)
        assert result["component_id"] == "keboola.ex-db-snowflake"
        assert result["type"] == "configuration"


# ---------------------------------------------------------------------------
# SearchService.search() — textual mode
# ---------------------------------------------------------------------------


class TestSearchServiceTextual:
    def test_single_project_success(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client(
            global_search_result={
                "all": 1,
                "items": [
                    {
                        "id": "in.c-main.orders",
                        "name": "orders",
                        "type": "table",
                        "fullPath": {},
                        "componentId": None,
                        "projectId": 1234,
                        "projectName": "Prod",
                    }
                ],
            }
        )
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )
        result = service.search(query="orders")

        assert result["stats"]["projects_searched"] == 1
        assert result["stats"]["results_found"] == 1
        assert result["errors"] == []
        assert len(result["results"]) == 1
        assert result["results"][0]["project_alias"] == "prod"
        assert result["results"][0]["type"] == "table"
        assert result["results"][0]["id"] == "in.c-main.orders"

    def test_no_results(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client(global_search_result={"all": 0, "items": []})
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )
        result = service.search(query="xyzzy_nonexistent")

        assert result["stats"]["results_found"] == 0
        assert result["results"] == []
        assert result["errors"] == []

    def test_multi_project_fan_out(self, tmp_path: Path) -> None:
        store = _make_store(
            tmp_path,
            {
                "prod": {"token": TEST_TOKEN, "project_id": 1},
                "dev": {"token": "other-token", "project_id": 2},
            },
        )

        def factory(url: str, token: str) -> MagicMock:
            pid = 1 if token == TEST_TOKEN else 2
            return _make_mock_client(
                project_id=pid,
                global_search_result={
                    "all": 1,
                    "items": [
                        {
                            "id": f"bucket-{pid}",
                            "name": "sales",
                            "type": "bucket",
                            "fullPath": {},
                            "componentId": None,
                            "projectId": pid,
                            "projectName": f"Project {pid}",
                        }
                    ],
                },
            )

        service = SearchService(config_store=store, client_factory=factory)
        result = service.search(query="sales")

        assert result["stats"]["projects_searched"] == 2
        assert result["stats"]["results_found"] == 2
        assert result["errors"] == []
        project_aliases = {r["project_alias"] for r in result["results"]}
        assert project_aliases == {"prod", "dev"}

    def test_project_api_error_accumulates(self, tmp_path: Path) -> None:
        from keboola_agent_cli.errors import ErrorCode, KeboolaApiError

        store = _make_store(
            tmp_path,
            {
                "prod": {"token": TEST_TOKEN},
                "broken": {"token": "bad-token"},
            },
        )

        def factory(url: str, token: str) -> MagicMock:
            mock = MagicMock()
            if token == "bad-token":
                mock.verify_token.side_effect = KeboolaApiError(
                    "Token is invalid.", error_code=ErrorCode.INVALID_TOKEN
                )
            else:
                mock.verify_token.return_value = _make_verify_response()
                mock.global_search.return_value = {"all": 0, "items": []}
            return mock

        service = SearchService(config_store=store, client_factory=factory)
        result = service.search(query="test")

        assert result["stats"]["projects_searched"] == 1
        assert len(result["errors"]) == 1
        assert result["errors"][0]["project_alias"] == "broken"

    def test_type_filter_passed_to_client(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client()
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )
        service.search(query="test", item_types=["table", "bucket"])

        # Verify global_search was called with the correct types.
        call_kwargs = mock_client.global_search.call_args
        types_arg = (
            call_kwargs.kwargs.get("types") or call_kwargs[1].get("types") or call_kwargs[0][2]
        )
        assert "table" in types_arg
        assert "bucket" in types_arg

    def test_specific_project_alias(self, tmp_path: Path) -> None:
        store = _make_store(
            tmp_path,
            {
                "prod": {"token": TEST_TOKEN},
                "dev": {"token": "other-token"},
            },
        )
        mock_client = _make_mock_client()
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )
        result = service.search(query="test", aliases=["prod"])

        # Only one project searched.
        assert result["stats"]["projects_searched"] == 1

    def test_unknown_project_alias_raises_config_error(self, tmp_path: Path) -> None:
        from keboola_agent_cli.errors import ConfigError

        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        service = SearchService(config_store=store)

        with pytest.raises(ConfigError):
            service.search(query="test", aliases=["nonexistent"])


# ---------------------------------------------------------------------------
# SearchService.search() — config-based mode
# ---------------------------------------------------------------------------


class TestSearchServiceConfigBased:
    def test_config_based_delegates_to_config_service(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        service = SearchService(config_store=store)

        mock_result = {
            "matches": [
                {
                    "project_alias": "prod",
                    "component_id": "keboola.ex-db-snowflake",
                    "config_id": "123",
                    "config_name": "My Extractor",
                    "description": "",
                    "match_count": 2,
                    "match_locations": ["parameters.db.host"],
                }
            ],
            "errors": [],
            "stats": {
                "projects_searched": 1,
                "configs_searched": 5,
                "matches_found": 1,
            },
        }

        with patch("keboola_agent_cli.services.search_service.ConfigService") as MockConfigService:
            mock_cs = MagicMock()
            mock_cs.search_configs.return_value = mock_result
            MockConfigService.return_value = mock_cs

            result = service.search(query="snowflake", search_type="config-based")

        assert result["stats"]["results_found"] == 1
        assert len(result["results"]) == 1
        assert result["results"][0]["type"] == "configuration"
        assert result["results"][0]["id"] == "123"
        assert result["results"][0]["name"] == "My Extractor"
        assert result["results"][0]["component_id"] == "keboola.ex-db-snowflake"
        # Uniform JSON shape: config-based results also carry matched_columns.
        assert result["results"][0]["matched_columns"] == []

    def test_config_based_asks_config_service_for_case_insensitive_match(
        self, tmp_path: Path
    ) -> None:
        """The delegation pins ignore_case=True (issue #569)."""
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        service = SearchService(config_store=store)

        with patch("keboola_agent_cli.services.search_service.ConfigService") as MockConfigService:
            mock_cs = MagicMock()
            mock_cs.search_configs.return_value = {
                "matches": [],
                "errors": [],
                "stats": {"projects_searched": 1, "configs_searched": 0, "matches_found": 0},
            }
            MockConfigService.return_value = mock_cs

            service.search(query="DCFAmount", search_type="config-based")

        assert mock_cs.search_configs.call_args.kwargs["ignore_case"] is True

    def test_config_based_finds_differently_cased_table_reference(self, tmp_path: Path) -> None:
        """Regression for #569 -- the real matcher, not a mocked ConfigService.

        A DB-sourced table is referenced in ``storage.input.tables[].source``
        in upper case while users search for the mixed-case row name. Both
        spellings must return the same match.
        """
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = MagicMock()
        mock_client.list_components_with_configs.return_value = [
            {
                "id": "keboola.snowflake-transformation",
                "name": "Snowflake SQL",
                "type": "transformation",
                "configurations": [
                    {
                        "id": "900",
                        "name": "Daily aggregation",
                        "configuration": {
                            "storage": {
                                "input": {
                                    "tables": [
                                        {
                                            "source": "in.c-finance.DCFAMOUNT",
                                            "destination": "dcf.csv",
                                        }
                                    ]
                                }
                            }
                        },
                        "rows": [],
                    }
                ],
            }
        ]
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        for query in ("DCFAmount", "DCFAMOUNT", "dcfamount"):
            result = service.search(query=query, search_type="config-based")
            assert result["stats"]["results_found"] == 1, f"missed match for {query!r}"
            assert result["results"][0]["id"] == "900"

    def test_config_based_empty_result(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        service = SearchService(config_store=store)

        mock_result = {
            "matches": [],
            "errors": [],
            "stats": {"projects_searched": 1, "configs_searched": 3, "matches_found": 0},
        }

        with patch("keboola_agent_cli.services.search_service.ConfigService") as MockConfigService:
            mock_cs = MagicMock()
            mock_cs.search_configs.return_value = mock_result
            MockConfigService.return_value = mock_cs

            result = service.search(query="xyzzy", search_type="config-based")

        assert result["results"] == []
        assert result["stats"]["results_found"] == 0


# ---------------------------------------------------------------------------
# Feature-flag pre-flight check
# ---------------------------------------------------------------------------


class TestGlobalSearchWithoutAFeatureCheck:
    """Textual search calls the API directly: no project feature gates it (DMD-1728)."""

    def test_no_feature_lookup_before_the_call(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client(
            global_search_result={"items": [{"type": "table", "id": "t1", "name": "t1"}]},
        )
        service = SearchService(config_store=store, client_factory=lambda url, token: mock_client)

        result = service.search(query="anything")

        assert result["errors"] == []
        assert len(result["results"]) == 1
        mock_client.global_search.assert_called_once()
        mock_client.has_feature.assert_not_called()
        mock_client.get_project_features.assert_not_called()

    @pytest.mark.parametrize(
        ("status", "code"),
        [(404, ErrorCode.NOT_FOUND), (403, ErrorCode.ACCESS_DENIED)],
    )
    def test_endpoint_refusal_is_a_per_project_error(self, tmp_path, status, code) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client()
        mock_client.global_search.side_effect = KeboolaApiError(
            message=f"API error {status}: refused", status_code=status, error_code=code
        )
        service = SearchService(config_store=store, client_factory=lambda url, token: mock_client)

        result = service.search(query="anything")

        assert result["results"] == []
        (err,) = result["errors"]
        assert err["error_code"] == code
        assert "--search-type config-based" in err["message"]
        assert "feature" not in err["message"].lower()

    def test_other_api_errors_pass_through_unchanged(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client()
        mock_client.global_search.side_effect = KeboolaApiError(
            message="API error 400: Invalid regex", status_code=400, error_code=ErrorCode.API_ERROR
        )
        service = SearchService(config_store=store, client_factory=lambda url, token: mock_client)

        (err,) = service.search(query="(", regex=True)["errors"]
        assert err["message"] == "API error 400: Invalid regex"


# ---------------------------------------------------------------------------
# data-app vs config post-filter
# ---------------------------------------------------------------------------


class TestDataAppPostFilter:
    """`--type data-app` only returns configurations of `keboola.data-apps`."""

    def test_data_app_filters_to_data_apps_component_id(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client(
            global_search_result={
                "items": [
                    {
                        "type": "configuration",
                        "id": "cfg-1",
                        "name": "Data App",
                        "componentId": "keboola.data-apps",
                    },
                    {
                        "type": "configuration",
                        "id": "cfg-2",
                        "name": "MySQL Extractor",
                        "componentId": "keboola.ex-mysql",
                    },
                ]
            }
        )
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = service.search(query="x", item_types=["data-app"])

        # Only the keboola.data-apps row survives the post-filter.
        assert len(result["results"]) == 1
        assert result["results"][0]["component_id"] == "keboola.data-apps"

    def test_config_does_not_post_filter(self, tmp_path: Path) -> None:
        """`--type config` returns all configurations (no post-filter)."""
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client(
            global_search_result={
                "items": [
                    {
                        "type": "configuration",
                        "id": "cfg-1",
                        "name": "Data App",
                        "componentId": "keboola.data-apps",
                    },
                    {
                        "type": "configuration",
                        "id": "cfg-2",
                        "name": "MySQL Extractor",
                        "componentId": "keboola.ex-mysql",
                    },
                ]
            }
        )
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = service.search(query="x", item_types=["config"])

        assert len(result["results"]) == 2

    def test_config_and_data_app_together_keeps_all_configs(self, tmp_path: Path) -> None:
        """When both `config` and `data-app` are requested, NO post-filter is applied."""
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        mock_client = _make_mock_client(
            global_search_result={
                "items": [
                    {
                        "type": "configuration",
                        "id": "cfg-1",
                        "name": "Data App",
                        "componentId": "keboola.data-apps",
                    },
                    {
                        "type": "configuration",
                        "id": "cfg-2",
                        "name": "MySQL Extractor",
                        "componentId": "keboola.ex-mysql",
                    },
                ]
            }
        )
        service = SearchService(
            config_store=store,
            client_factory=lambda url, token: mock_client,
        )

        result = service.search(query="x", item_types=["config", "data-app"])

        assert len(result["results"]) == 2


class TestSearchRegexThreading:
    """regex flag is forwarded to client.global_search on the textual path."""

    def test_regex_true_forwarded_to_client(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {}})
        mock_client = _make_mock_client()
        service = SearchService(config_store=store, client_factory=lambda url, tok: mock_client)

        service.search(query=".*orders.*", search_type="textual", regex=True)

        _, kwargs = mock_client.global_search.call_args
        assert kwargs["regex"] is True

    def test_regex_defaults_false(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path, {"prod": {}})
        mock_client = _make_mock_client()
        service = SearchService(config_store=store, client_factory=lambda url, tok: mock_client)

        service.search(query="orders", search_type="textual")

        _, kwargs = mock_client.global_search.call_args
        assert kwargs["regex"] is False

    def test_regex_with_config_based_raises_config_error(self, tmp_path: Path) -> None:
        """Validated in the service so both the CLI and REST /search inherit it."""
        store = _make_store(tmp_path, {"prod": {}})
        mock_client = _make_mock_client()
        service = SearchService(config_store=store, client_factory=lambda url, tok: mock_client)

        with pytest.raises(ConfigError, match="config-based"):
            service.search(query=".*orders.*", search_type="config-based", regex=True)

        mock_client.global_search.assert_not_called()


class TestSearchScopes:
    """`search --scope` narrows config-based hits to parts of the configuration.

    Scopes are written the way they appear in a configuration body
    (``parameters``, ``storage.input``) -- the ``configuration.`` /
    ``rows[N].configuration.`` wrapper that ConfigService reports in
    ``match_locations`` is normalised away first.
    """

    @staticmethod
    def _mock_result(locations: list[str]) -> dict:
        return {
            "matches": [
                {
                    "project_alias": "prod",
                    "component_id": "keboola.ex-db-snowflake",
                    "config_id": "123",
                    "config_name": "My Extractor",
                    "description": "",
                    "match_count": len(locations),
                    "match_locations": locations,
                }
            ],
            "errors": [],
            "stats": {"projects_searched": 1, "configs_searched": 5, "matches_found": 1},
        }

    def _search_with_scopes(self, tmp_path: Path, locations: list[str], scopes: list[str]) -> dict:
        store = _make_store(tmp_path, {"prod": {"token": TEST_TOKEN}})
        service = SearchService(config_store=store)
        with patch("keboola_agent_cli.services.search_service.ConfigService") as MockConfigService:
            mock_cs = MagicMock()
            mock_cs.search_configs.return_value = self._mock_result(locations)
            MockConfigService.return_value = mock_cs
            return service.search(query="orders", search_type="config-based", scopes=scopes)

    def test_scope_keeps_only_matching_locations(self, tmp_path: Path) -> None:
        result = self._search_with_scopes(
            tmp_path,
            [
                "configuration.parameters.db.host",
                "configuration.storage.input.tables[0].source",
            ],
            ["storage.input"],
        )

        assert result["results"][0]["match_locations"] == [
            "configuration.storage.input.tables[0].source"
        ]
        assert result["results"][0]["match_count"] == 1

    def test_scope_matches_inside_config_rows(self, tmp_path: Path) -> None:
        result = self._search_with_scopes(
            tmp_path,
            ["rows[2].configuration.storage.output.tables[0].destination"],
            ["storage.output"],
        )

        assert result["results"][0]["match_count"] == 1

    def test_scope_drops_configs_with_no_in_scope_match(self, tmp_path: Path) -> None:
        result = self._search_with_scopes(
            tmp_path, ["configuration.parameters.db.host"], ["storage.input"]
        )

        assert result["results"] == []
        assert result["stats"]["results_found"] == 0

    def test_scope_does_not_match_a_partial_segment(self, tmp_path: Path) -> None:
        """`storage.in` must not match `storage.input` -- segment boundaries only."""
        result = self._search_with_scopes(
            tmp_path, ["configuration.storage.input.tables[0].source"], ["storage.in"]
        )

        assert result["results"] == []

    def test_multiple_scopes_are_unioned(self, tmp_path: Path) -> None:
        result = self._search_with_scopes(
            tmp_path,
            [
                "configuration.parameters.db.host",
                "configuration.storage.input.tables[0].source",
                "configuration.storage.output.tables[0].destination",
            ],
            ["storage.input", "storage.output"],
        )

        assert result["results"][0]["match_count"] == 2

    def test_top_level_field_match_is_out_of_scope(self, tmp_path: Path) -> None:
        """`name`/`description` live outside the configuration body."""
        result = self._search_with_scopes(tmp_path, ["description"], ["parameters"])

        assert result["results"] == []

    def test_no_scopes_keeps_every_location(self, tmp_path: Path) -> None:
        result = self._search_with_scopes(
            tmp_path,
            ["configuration.parameters.db.host", "description"],
            [],
        )

        assert result["results"][0]["match_count"] == 2

    def test_scopes_with_textual_search_raises_config_error(self, tmp_path: Path) -> None:
        """Validated in the service so the CLI and REST /search both inherit it."""
        store = _make_store(tmp_path, {"prod": {}})
        mock_client = _make_mock_client()
        service = SearchService(config_store=store, client_factory=lambda url, tok: mock_client)

        with pytest.raises(ConfigError, match="config-based"):
            service.search(query="orders", search_type="textual", scopes=["parameters"])

        mock_client.global_search.assert_not_called()


class TestNormaliseMatchedColumns:
    """_normalise_item surfaces matchedColumns as matched_columns."""

    def test_matched_columns_parsed(self) -> None:
        item = {
            "type": "table",
            "id": "in.c-main.orders",
            "name": "orders",
            "matchedColumns": ["email", "name"],
        }
        result = _normalise_item("prod", item)
        assert result["matched_columns"] == ["email", "name"]

    def test_matched_columns_absent_defaults_empty(self) -> None:
        item = {"type": "table", "id": "in.c-main.orders", "name": "orders"}
        result = _normalise_item("prod", item)
        assert result["matched_columns"] == []

    def test_matched_columns_explicit_null_defaults_empty(self) -> None:
        item = {"type": "table", "id": "in.c-main.orders", "name": "orders", "matchedColumns": None}
        result = _normalise_item("prod", item)
        assert result["matched_columns"] == []
