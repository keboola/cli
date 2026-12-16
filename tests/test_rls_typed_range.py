"""Typed range conditions (``rls-policy`` schema 1.3.0): local checks, preview, version rules, wizard."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from keboola_agent_cli.errors import KeboolaApiError
from keboola_agent_cli.services._rls_condition import (
    compile_condition_preview,
    validate_condition_ops,
    validate_rules_local,
)
from keboola_agent_cli.services._rls_typed_range import (
    condition_uses_typed_keys,
    policy_uses_typed_keys,
    typed_ranges_for_version,
)
from test_rls_service import _make_service, _make_store, _policy_item


def _range(
    value: Any, kind: str | None = "number", op: str = "gte", **extra: Any
) -> dict[str, Any]:
    condition: dict[str, Any] = {"column": "c", "op": op, "value": value, **extra}
    if kind is not None:
        condition["type"] = kind
    return condition


def _date(value: Any, date_format: str | None = None) -> dict[str, Any]:
    extra = {"format": date_format} if date_format else {}
    return _range(value, "date", **extra)


# ---------------------------------------------------------------------------
# Values per type
# ---------------------------------------------------------------------------


class TestNumberValues:
    @pytest.mark.parametrize(
        "value",
        [
            10,
            -3,
            2.5,
            0,
            "10",
            "-12.5",
            "0.000000001",
            "1" * 29,
            "0" * 29,
            "-0.000000000",
            "00012.5",
            "1.000000000",
            "99999999999999999999999999999.5",
        ],
    )
    def test_accepted(self, value: Any) -> None:
        assert validate_condition_ops(_range(value), typed_ranges=True) == []

    @pytest.mark.parametrize(
        "value",
        [
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
            "1e5",
            "+1",
            " 1",
            "1 ",
            "1.",
            ".5",
            "abc",
            "1" * 30,
            "0.0000000001",
            "12345678901234567890.1234567891",
            # A string must match the schema pattern as written: leading and trailing zeros count.
            "0" * 40 + "1",
            "0" * 30,
            "1.100000000000",
            "2.500000000000",
            "0.1000000000",
            "1\n",
            [1],
            {"$identity": "email"},
        ],
    )
    def test_refused(self, value: Any) -> None:
        errors = validate_condition_ops(_range(value), typed_ranges=True)
        assert len(errors) == 1
        assert "type 'number'" in errors[0] or "only with type 'text'" in errors[0]


class TestDateValues:
    @pytest.mark.parametrize(
        ("value", "date_format"),
        [
            ("2024-01-05", None),
            ("2024-01-05", "YYYY-MM-DD"),
            ("01/05/2024", "MM/DD/YYYY"),
            ("05.01.2024", "DD.MM.YYYY"),
            ("2024-02-29", "YYYY-MM-DD"),
            ("2024-01-05T10:00:00", "ISO8601"),
            ("2024-01-05T10:00:00+02:00", "ISO8601"),
            ("2024-01-05T10:00:00Z", "ISO8601"),
            ("2024-01-05", "ISO8601"),
        ],
    )
    def test_accepted(self, value: str, date_format: str | None) -> None:
        assert validate_condition_ops(_date(value, date_format), typed_ranges=True) == []

    @pytest.mark.parametrize(
        ("value", "date_format"),
        [
            ("1/5/2024", "MM/DD/YYYY"),  # not zero-padded
            ("02/30/2024", "MM/DD/YYYY"),  # impossible date
            ("2023-02-29", None),
            ("2024-1-05", "YYYY-MM-DD"),
            ("01/05/2024", "YYYY-MM-DD"),  # another format than declared
            ("5.1.2024", "DD.MM.YYYY"),
            ("2024-01-05T25:00:00", "ISO8601"),
            ("yesterday", "ISO8601"),
            (20240105, "YYYY-MM-DD"),
            ({"$identity": "email"}, "YYYY-MM-DD"),
        ],
    )
    def test_refused(self, value: Any, date_format: str | None) -> None:
        assert len(validate_condition_ops(_date(value, date_format), typed_ranges=True)) == 1

    @pytest.mark.parametrize("value", ["0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-01:00"])
    def test_an_iso_value_whose_utc_is_out_of_range_is_refused(self, value: str) -> None:
        assert validate_condition_ops(_date(value, "ISO8601"), typed_ranges=True) == [
            (
                "condition with op 'gte' and type 'date' (format 'ISO8601') needs a value written "
                f"as an ISO 8601 date or timestamp (the format of the cells), got {value!r}"
            )
        ]

    def test_the_error_names_the_format(self) -> None:
        assert validate_condition_ops(_date("1/5/2024", "MM/DD/YYYY")) == [
            (
                "condition with op 'gte' and type 'date' (format 'MM/DD/YYYY') needs a value written "
                "as MM/DD/YYYY (the format of the cells), got '1/5/2024'"
            )
        ]


class TestTextValues:
    @pytest.mark.parametrize("value", ["abc", "2024", "", {"$identity": "email"}])
    def test_accepted(self, value: Any) -> None:
        assert validate_condition_ops(_range(value, "text"), typed_ranges=True) == []

    @pytest.mark.parametrize("value", [1, 2.5, True, ["a"], {"$identity": "groups"}])
    def test_refused(self, value: Any) -> None:
        errors = validate_condition_ops(_range(value, "text"), typed_ranges=True)
        assert len(errors) == 1
        assert "type 'text' needs a string" in errors[0]


# ---------------------------------------------------------------------------
# type / format keys
# ---------------------------------------------------------------------------


class TestTypeAndFormatKeys:
    @pytest.mark.parametrize(
        "condition",
        [
            {"column": "c", "op": "eq", "value": 1, "type": "number"},
            {"column": "c", "op": "ne", "value": "a", "type": "text"},
            {"column": "c", "op": "in", "values": [1], "type": "number"},
            {"column": "c", "op": "not_in", "values": [1], "format": "YYYY-MM-DD"},
            {"column": "c", "op": "is_null", "type": "date"},
            {"column": "c", "op": "is_not_null", "type": "text"},
        ],
    )
    @pytest.mark.parametrize("typed_ranges", [True, False, None])
    def test_on_a_non_range_op_is_refused(
        self, condition: dict[str, Any], typed_ranges: bool | None
    ) -> None:
        errors = validate_condition_ops(condition, typed_ranges=typed_ranges)
        keys = "/".join(repr(k) for k in ("type", "format") if k in condition)
        assert errors == [
            f"condition with op {condition['op']!r} cannot have {keys}: only gt/gte/lt/lte take a type"
        ]

    @pytest.mark.parametrize("kind", ["number", "text"])
    def test_format_without_date_is_refused(self, kind: str) -> None:
        errors = validate_condition_ops(_range("1", kind, format="YYYY-MM-DD"))
        assert errors == [
            f"condition with op 'gte' and type {kind!r} cannot have 'format' (only type 'date' takes one)"
        ]

    def test_format_without_type_is_refused(self) -> None:
        errors = validate_condition_ops(_range("2024-01-05", None, format="YYYY-MM-DD"))
        assert errors == [
            "condition with op 'gte' has 'format' without 'type': 'format' needs \"type\": \"date\""
        ]

    def test_unknown_type_is_refused(self) -> None:
        assert "unknown type 'timestamp'" in validate_condition_ops(_range("1", "timestamp"))[0]

    def test_unknown_format_is_refused(self) -> None:
        errors = validate_condition_ops(_date("2024/01/05", "YYYY/MM/DD"))
        assert "unknown date format 'YYYY/MM/DD'" in errors[0]

    @pytest.mark.parametrize("op", ["gt", "gte", "lt", "lte"])
    def test_an_untyped_range_needs_a_type_from_1_3_0(self, op: str) -> None:
        errors = validate_condition_ops({"column": "c", "op": op, "value": 1}, typed_ranges=True)
        assert len(errors) == 1
        assert errors[0].startswith(f"condition with op {op!r} needs a 'type'")
        assert '"type": "number" | "date" | "text"' in errors[0]
        assert '{"column": "amount", "op": "gte", "type": "number", "value": 10}' in errors[0]

    @pytest.mark.parametrize("typed_ranges", [False, None])
    def test_an_untyped_range_is_unchanged_before_1_3_0(self, typed_ranges: bool | None) -> None:
        assert validate_condition_ops(_range(1, None), typed_ranges=typed_ranges) == []
        assert validate_condition_ops(_range(None, None), typed_ranges=typed_ranges) == [
            "condition with op 'gte' cannot compare to null; use op 'is_null' / 'is_not_null'"
        ]

    def test_a_typed_range_with_a_null_value_keeps_the_null_error(self) -> None:
        assert validate_condition_ops(_range(None), typed_ranges=True) == [
            "condition with op 'gte' cannot compare to null; use op 'is_null' / 'is_not_null'"
        ]

    def test_nested_in_and_or(self) -> None:
        tree = {
            "or": [
                {"and": [_range("x"), {"column": "c", "op": "lt", "value": 1}]},
                {"column": "c", "op": "eq", "value": 1, "type": "number"},
            ]
        }
        errors = validate_condition_ops(tree, typed_ranges=True)
        assert len(errors) == 3
        assert "type 'number' needs" in errors[0]
        assert "op 'lt' needs a 'type'" in errors[1]
        assert "op 'eq' cannot have 'type'" in errors[2]

    def test_rules_pass_the_flag_down(self) -> None:
        rules = [{"groups": ["*"], "condition": {"column": "c", "op": "gt", "value": 1}}]
        assert validate_rules_local(rules) == []
        assert validate_rules_local(rules, typed_ranges=True)[0].startswith(
            "rules[0].condition with op 'gt' needs a 'type'"
        )


class TestVersionHelpers:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("1.3.0", True),
            ("1.4.0", True),
            ("2.0.0", True),
            ("1.10.0", True),
            ("1.2.0", False),
            ("1.0.0", False),
            (None, None),
            ("latest", None),
        ],
    )
    def test_typed_ranges_for_version(self, version: str | None, expected: bool | None) -> None:
        assert typed_ranges_for_version(version) is expected

    def test_policy_uses_typed_keys(self) -> None:
        untyped = [{"groups": ["*"], "condition": {"column": "c", "op": "gt", "value": 1}}]
        nested = [{"groups": ["*"], "condition": {"and": [{"true": True}, _date("2024-01-05")]}}]
        assert not policy_uses_typed_keys(untyped)
        assert policy_uses_typed_keys(nested)
        assert policy_uses_typed_keys(untyped, _range(1))
        assert not policy_uses_typed_keys(untyped, {"false": True})

    def test_a_range_nested_only_under_or_is_found(self) -> None:
        typed_or = {"or": [{"true": True}, _date("2024-01-05")]}
        untyped_or = {"or": [{"true": True}, _range(1, None)]}
        assert condition_uses_typed_keys(typed_or)
        assert not condition_uses_typed_keys(untyped_or)
        assert policy_uses_typed_keys([{"groups": ["*"], "condition": typed_or}])
        assert not policy_uses_typed_keys([{"groups": ["*"], "condition": untyped_or}])


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


class TestPreview:
    @pytest.mark.parametrize(
        ("condition", "snowflake", "bigquery"),
        [
            (
                _range("2.50"),
                'TRY_CAST(CAST("c" AS VARCHAR) AS DECIMAL(38, 9)) >= 2.5',
                "SAFE_CAST(`c` AS NUMERIC) >= 2.5",
            ),
            (
                _date("01/05/2024", "MM/DD/YYYY"),
                "TRY_TO_DATE(CAST(\"c\" AS VARCHAR), 'MM/DD/YYYY') >= CAST('2024-01-05' AS DATE)",
                "SAFE.PARSE_DATE('%m/%d/%Y', CAST(`c` AS STRING)) >= CAST('2024-01-05' AS DATE)",
            ),
            (
                _date("2024-01-05"),
                "TRY_TO_DATE(CAST(\"c\" AS VARCHAR), 'YYYY-MM-DD') >= CAST('2024-01-05' AS DATE)",
                "SAFE.PARSE_DATE('%Y-%m-%d', CAST(`c` AS STRING)) >= CAST('2024-01-05' AS DATE)",
            ),
            (
                _date("05.01.2024", "DD.MM.YYYY"),
                "TRY_TO_DATE(CAST(\"c\" AS VARCHAR), 'DD.MM.YYYY') >= CAST('2024-01-05' AS DATE)",
                "SAFE.PARSE_DATE('%d.%m.%Y', CAST(`c` AS STRING)) >= CAST('2024-01-05' AS DATE)",
            ),
            (
                _date("2024-01-05T12:00:00+02:00", "ISO8601"),
                (
                    'TRY_TO_TIMESTAMP_TZ(CAST("c" AS VARCHAR)) >= '
                    "CAST('2024-01-05T10:00:00+00:00' AS TIMESTAMPTZ)"
                ),
                (
                    "SAFE_CAST(CAST(`c` AS STRING) AS TIMESTAMP) >= "
                    "CAST('2024-01-05T10:00:00+00:00' AS TIMESTAMP)"
                ),
            ),
            (
                _range("O'Neil", "text"),
                "CAST(\"c\" AS VARCHAR) >= 'O''Neil'",
                "CAST(`c` AS STRING) >= 'O''Neil'",
            ),
            (
                _range({"$identity": "email"}, "text"),
                'CAST("c" AS VARCHAR) >= <identity.email>',
                "CAST(`c` AS STRING) >= <identity.email>",
            ),
        ],
    )
    def test_each_type_and_dialect(
        self, condition: dict[str, Any], snowflake: str, bigquery: str
    ) -> None:
        assert compile_condition_preview(condition, "snowflake") == snowflake
        assert compile_condition_preview(condition, "bigquery") == bigquery

    @pytest.mark.parametrize(
        ("value", "literal"),
        [
            (10, "10"),
            ("-0", "0"),
            (-0.0, "0"),
            ("2.50", "2.5"),
            (1e20, "100000000000000000000"),
            ("007", "7"),
        ],
    )
    def test_number_literals_are_plain_decimals(self, value: Any, literal: str) -> None:
        assert compile_condition_preview(_range(value, op="lt"), "bigquery") == (
            f"SAFE_CAST(`c` AS NUMERIC) < {literal}"
        )

    def test_an_iso_value_without_an_offset_is_utc(self) -> None:
        assert compile_condition_preview(
            _date("2024-01-05T10:00:00", "ISO8601"), "bigquery"
        ).endswith("CAST('2024-01-05T10:00:00+00:00' AS TIMESTAMP)")

    def test_an_untyped_range_previews_as_before(self) -> None:
        assert compile_condition_preview(_range(10, None), "snowflake") == '"c" >= 10'
        assert compile_condition_preview(_range("2024", None), "bigquery") == "`c` >= '2024'"


# ---------------------------------------------------------------------------
# Service: the policy's schema version decides
# ---------------------------------------------------------------------------


def _rules(condition: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"groups": ["sales"], "condition": condition}]


def _schemas_by_version(default: str) -> Any:
    """``get_schema`` of a metastore whose default is ``default``; every version accepts any object."""

    def get_schema(item_type: str, version: str | None = None) -> dict[str, Any]:
        if version is None:
            return {"versions": [{"version": default, "isDefault": True}, {"version": "1.2.0"}]}
        return {"type": "object", "version": version}

    return get_schema


class TestServiceCreate:
    @pytest.mark.parametrize("default", ["1.3.0", "1.4.0"])
    @pytest.mark.parametrize(
        "condition",
        [_range(10), _date("01/05/2024", "MM/DD/YYYY"), _range("m", "text", op="lt")],
    )
    def test_typed_ranges_are_accepted(
        self, tmp_path: Path, default: str, condition: dict[str, Any]
    ) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version(default)

        result = service.create_policy(
            "prod", table="in.c-crm.t", rules=_rules(condition), dry_run=True
        )

        assert result["rules"] == _rules(condition)
        assert "warnings" not in result

    def test_typed_date_range_is_previewed(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")

        result = service.create_policy(
            "prod",
            table="in.c-crm.t",
            rules=_rules(_date("01/05/2024", "MM/DD/YYYY")),
            dry_run=True,
        )

        assert result["preview"][0]["condition"] == (
            "TRY_TO_DATE(CAST(\"c\" AS VARCHAR), 'MM/DD/YYYY') >= CAST('2024-01-05' AS DATE)"
        )

    @pytest.mark.parametrize("default", ["1.3.0", "1.4.0"])
    def test_an_untyped_range_is_refused_with_a_hint(self, tmp_path: Path, default: str) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version(default)

        with pytest.raises(KeboolaApiError, match=r"needs a 'type'.*\"type\": \"number\""):
            service.create_policy("prod", table="t", rules=_rules(_range(10, None)))

        mock.post_item.assert_not_called()

    def test_an_untyped_range_in_the_default_is_refused(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")

        with pytest.raises(
            KeboolaApiError, match=r"default\.condition with op 'lt' needs a 'type'"
        ):
            service.create_policy(
                "prod",
                table="t",
                rules=_rules({"true": True}),
                default={"column": "c", "op": "lt", "value": 1},
            )

    def test_misplaced_type_is_refused(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")

        with pytest.raises(KeboolaApiError, match="op 'eq' cannot have 'type'"):
            service.create_policy(
                "prod",
                table="t",
                rules=_rules({"column": "c", "op": "eq", "value": 1, "type": "number"}),
            )

    def test_misplaced_format_is_refused(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")

        with pytest.raises(KeboolaApiError, match="cannot have 'format'"):
            service.create_policy(
                "prod", table="t", rules=_rules(_range("1", "number", format="YYYY-MM-DD"))
            )

    def test_a_valid_untyped_policy_is_unchanged_on_1_2_0(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.2.0")

        result = service.create_policy(
            "prod", table="t", rules=_rules(_range(10, None)), dry_run=True
        )

        assert result["preview"][0]["condition"] == '"c" >= 10'

    def test_type_on_1_2_0_names_the_default_version(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.2.0")

        with pytest.raises(KeboolaApiError) as excinfo:
            service.create_policy("prod", table="t", rules=_rules(_range(10)))

        assert excinfo.value.message == (
            "RLS policy is invalid: typed ranges ('type'/'format' on gt/gte/lt/lte) need rls-policy schema "
            "1.3.0 or later; this stack's default is 1.2.0"
        )

    @pytest.mark.parametrize("condition", [_range(10), _range(10, None)])
    def test_an_unreadable_schema_checks_neither_way(
        self, tmp_path: Path, condition: dict[str, Any]
    ) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = KeboolaApiError(message="n/a", status_code=404)

        result = service.create_policy("prod", table="t", rules=_rules(condition), dry_run=True)

        assert result["warnings"] == ["Live schema validation was skipped: n/a"]

    def test_an_unreadable_schema_still_checks_present_keys(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = KeboolaApiError(message="n/a", status_code=404)

        with pytest.raises(KeboolaApiError, match="type 'number' needs"):
            service.create_policy("prod", table="t", rules=_rules(_range("1e3")))


# The number branch of a typed range ``value`` in rls-policy schema 1.3.0.
_NUMBER_BRANCH = {
    "type": "number",
    "exclusiveMinimum": -1e29,
    "exclusiveMaximum": 1e29,
    "multipleOf": 1e-09,
}


class TestSchemaNumberBranch:
    """The service applies the live schema's ``multipleOf: 1e-09`` exactly, as the metastore does.

    The exact check itself is covered by ``TestDraft7ExactMultipleOf`` in tests/test_json_utils.py.
    """

    @staticmethod
    def _schema_with_number_branch(item_type: str, version: str | None = None) -> dict[str, Any]:
        if version is None:
            return {"versions": [{"version": "1.3.0", "isDefault": True}]}
        condition = {"type": "object", "properties": {"value": _NUMBER_BRANCH}}
        rule = {"type": "object", "properties": {"condition": condition}}
        return {
            "type": "object",
            "version": version,
            "properties": {"rules": {"type": "array", "items": rule}},
        }

    def test_service_accepts_a_decimal_value(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = self._schema_with_number_branch

        result = service.create_policy(
            "prod", table="in.c-crm.t", rules=_rules(_range(0.7)), dry_run=True
        )

        assert result["rules"] == _rules(_range(0.7))
        assert "warnings" not in result

    def test_service_refuses_too_many_fraction_digits(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = self._schema_with_number_branch

        with pytest.raises(KeboolaApiError, match="RLS policy is invalid"):
            service.create_policy("prod", table="t", rules=_rules(_range(0.1234567891)))

        mock.post_item.assert_not_called()


class TestServiceUpdate:
    @staticmethod
    def _stored(version: str) -> dict[str, Any]:
        item = _policy_item(rules=_rules({"true": True}))
        item["meta"]["schemaVersion"] = version
        return item

    def test_a_1_2_0_policy_refuses_type_even_when_the_default_is_1_3_0(
        self, tmp_path: Path
    ) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")
        mock.get_item.return_value = self._stored("1.2.0")

        with pytest.raises(KeboolaApiError) as excinfo:
            service.update_policy("prod", "p-1", rules=_rules(_range(10)))

        assert excinfo.value.message.endswith(
            "need rls-policy schema 1.3.0 or later; this policy is stored at 1.2.0 and keeps that "
            "version (recreate it to use typed ranges)"
        )
        mock.patch_item.assert_not_called()

    def test_a_1_2_0_policy_keeps_untyped_ranges(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")
        mock.get_item.return_value = self._stored("1.2.0")

        result = service.update_policy("prod", "p-1", rules=_rules(_range(10, None)), dry_run=True)

        assert result["preview"][0]["condition"] == '"c" >= 10'

    @pytest.mark.parametrize("version", ["1.3.0", "1.4.0"])
    def test_a_1_3_0_policy_requires_type(self, tmp_path: Path, version: str) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.2.0")
        mock.get_item.return_value = self._stored(version)

        with pytest.raises(KeboolaApiError, match="needs a 'type'"):
            service.update_policy("prod", "p-1", rules=_rules(_range(10, None)))

        result = service.update_policy("prod", "p-1", rules=_rules(_range(10)), dry_run=True)
        assert "warnings" not in result

    def test_the_stored_version_decides_when_the_schema_is_unreadable(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = KeboolaApiError(message="n/a", status_code=404)
        mock.get_item.return_value = self._stored("1.3.0")

        with pytest.raises(KeboolaApiError, match="needs a 'type'"):
            service.update_policy("prod", "p-1", rules=_rules(_range(10, None)))

    @pytest.mark.parametrize(
        ("rules", "default"),
        [
            pytest.param(_rules(_range(10, None)), _range(10), id="typed-default"),
            pytest.param(_rules({"or": [{"true": True}, _range(10)]}), None, id="typed-under-or"),
        ],
    )
    def test_a_1_2_0_policy_refuses_type_when_the_schema_is_unreadable(
        self, tmp_path: Path, rules: list[dict[str, Any]], default: dict[str, Any] | None
    ) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = KeboolaApiError(message="n/a", status_code=404)
        mock.get_item.return_value = self._stored("1.2.0")

        with pytest.raises(KeboolaApiError) as excinfo:
            service.update_policy("prod", "p-1", rules=rules, default=default)

        assert excinfo.value.message.endswith(
            "need rls-policy schema 1.3.0 or later; this policy is stored at 1.2.0 and keeps that "
            "version (recreate it to use typed ranges)"
        )
        mock.patch_item.assert_not_called()


class TestDefaultSchemaVersion:
    def test_reads_the_default_version(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = _schemas_by_version("1.3.0")

        assert service.default_schema_version("prod") == "1.3.0"

    def test_none_when_the_schema_is_unreadable(self, tmp_path: Path) -> None:
        service, mock = _make_service(_make_store(tmp_path))
        mock.get_schema.side_effect = KeboolaApiError(message="n/a", status_code=404)

        assert service.default_schema_version("prod") is None


# ---------------------------------------------------------------------------
# rls setup wizard
# ---------------------------------------------------------------------------


class TestWizardCondition:
    @staticmethod
    def _answer(answers: list[str], typed_ranges: bool | None) -> dict[str, Any]:
        from keboola_agent_cli.commands.rls import _prompt_condition

        with patch("keboola_agent_cli.commands.rls.typer.prompt", side_effect=answers) as prompt:
            condition = _prompt_condition(MagicMock(), typed_ranges)
        assert prompt.call_count == len(answers)
        return condition

    def test_number(self) -> None:
        assert self._answer(["1", "amount", "gte", "number", "10"], True) == {
            "column": "amount",
            "op": "gte",
            "type": "number",
            "value": "10",
        }

    def test_number_keeps_the_text_typed(self) -> None:
        answers = ["1", "amount", "gte", "number", " 1234567890.123456789 "]
        assert self._answer(answers, True)["value"] == "1234567890.123456789"

    # "0.1000000000": the engine accepts it, the schema pattern does not (trailing zeros count).
    @pytest.mark.parametrize("refused", ["0.10000000000000000001", "abc", "1e3", "0.1000000000"])
    def test_number_asks_again_until_the_engine_accepts_it(self, refused: str) -> None:
        answers = ["1", "amount", "lt", "number", refused, "0.1"]
        assert self._answer(answers, True)["value"] == "0.1"

    def test_date_with_format(self) -> None:
        assert self._answer(["1", "d", "lt", "date", "MM/DD/YYYY", "01/05/2024"], True) == {
            "column": "d",
            "op": "lt",
            "type": "date",
            "format": "MM/DD/YYYY",
            "value": "01/05/2024",
        }

    @pytest.mark.parametrize(
        ("date_format", "refused", "good"),
        [
            ("YYYY-MM-DD", "2024-1-5", "2024-01-05"),
            ("MM/DD/YYYY", "02/30/2024", "02/28/2024"),
            ("YYYY-MM-DD", "abc", "2024-01-05"),
        ],
    )
    def test_date_asks_again_until_the_engine_accepts_it(
        self, date_format: str, refused: str, good: str
    ) -> None:
        answers = ["1", "d", "lt", "date", date_format, refused, good]
        assert self._answer(answers, True) == {
            "column": "d",
            "op": "lt",
            "type": "date",
            "format": date_format,
            "value": good,
        }

    def test_text_stays_a_string(self) -> None:
        assert self._answer(["1", "code", "gt", "text", "2024"], True)["value"] == "2024"

    @pytest.mark.parametrize("typed_ranges", [False, None])
    def test_prompts_are_unchanged_before_1_3_0(self, typed_ranges: bool | None) -> None:
        assert self._answer(["1", "amount", "gte", "10"], typed_ranges) == {
            "column": "amount",
            "op": "gte",
            "value": 10,
        }

    def test_setup_reads_the_default_version_once_and_asks_for_the_type(
        self, tmp_path: Path
    ) -> None:
        from test_rls_cli import _run, _setup_config

        store = _setup_config(tmp_path / "cfg", {"prod": {}})
        service = MagicMock()
        service.default_schema_version.return_value = "1.3.0"
        service.create_policy.return_value = {"id": "p-1", "rules": [], "preview": []}
        storage = MagicMock()
        storage.list_tables.return_value = {"tables": [{"id": "in.c-crm.a", "rows_count": 1}]}
        # selector, condition kind, column, op, type, value, "add another rule?"
        answers = "everyone\n1\namount\ngte\nnumber\n10\nn\n"

        with (
            patch("keboola_agent_cli.commands.rls._stdio_is_tty", return_value=True),
            patch("keboola_agent_cli.commands.rls.checkbox_select", return_value=[0]),
        ):
            result = _run(
                ["rls", "setup", "--project", "prod", "--yes"],
                store,
                service,
                answers,
                storage_service=storage,
            )

        assert result.exit_code == 0, result.output
        service.default_schema_version.assert_called_once_with(alias="prod")
        assert service.create_policy.call_args.kwargs["rules"] == [
            {
                "groups": ["*"],
                "condition": {"column": "amount", "op": "gte", "type": "number", "value": "10"},
            }
        ]

    def test_eq_is_never_typed(self) -> None:
        assert self._answer(["1", "region", "eq", "EU"], True) == {
            "column": "region",
            "op": "eq",
            "value": "EU",
        }
