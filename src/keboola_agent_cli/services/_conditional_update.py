"""A configuration PUT that writes only while the configuration is at a known version.

The PUT carries ``If-Match`` with the version the caller read. The Storage API
answers 412 when the configuration (or one of its rows) changed since. A 412
can also answer a transport retry of a PUT that already landed, so the
configuration is read back: when it holds exactly the sent fields, the write
counts as done. Otherwise the caller's own conflict error is raised.

Used by ``sync push`` (``_sync_push_update``) and by the data-app writable
tables (``_data_app_writable_tables``).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

from ..errors import KeboolaApiError


@dataclass(frozen=True)
class SentUpdate:
    """The fields one config PUT sends; a 412 is verified against exactly these.

    ``None`` means the field is not sent, so it is not compared either.
    """

    name: str | None = None
    description: str | None = None
    configuration: dict[str, Any] = field(default_factory=dict)
    is_disabled: bool | None = None


@dataclass(frozen=True)
class PutAnswer:
    """The config after a conditional PUT, and whether a 412 read verified it (R2)."""

    response: dict[str, Any]
    verified_by_readback: bool = False


def _empty_container(value: Any) -> bool:
    return isinstance(value, dict | list) and not value


def same_json(a: Any, b: Any) -> bool:
    """True iff *a* and *b* are the same JSON value, types included (F8).

    ``true`` is not ``1`` and ``1`` is not ``1.0``, as JSON distinguishes
    them. The one equivalence kept: an empty object equals an empty list
    (the API returns ``[]`` for an empty ``{}``).
    """
    if _empty_container(a) and _empty_container(b):
        return True
    if isinstance(a, dict):
        return (
            isinstance(b, dict)
            and a.keys() == b.keys()
            and all(same_json(a[key], b[key]) for key in a)
        )
    if isinstance(a, list):
        return (
            isinstance(b, list)
            and len(a) == len(b)
            and all(same_json(x, y) for x, y in zip(a, b, strict=True))
        )
    if isinstance(a, bool | int | float) or isinstance(b, bool | int | float):
        return type(a) is type(b) and a == b
    return a == b


def decoded_configuration(raw: Any) -> Any:
    """A Storage ``configuration`` with a JSON-string shape decoded; anything else unchanged.

    Storage can return ``configuration`` as a JSON string. A string that is not
    valid JSON is returned as it is, so the caller decides what an unreadable
    value means.
    """
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def holds_sent(remote: dict[str, Any] | None, sent: SentUpdate) -> bool:
    """True iff *remote* holds every field *sent* sets (R1, R2).

    The exact outgoing configuration -- encrypted values compared as the
    ciphertext sent -- plus name, description and the enabled state when the
    PUT sent them. A configuration returned as a JSON string is decoded first;
    one that cannot be decoded does not match.
    """
    if not isinstance(remote, dict):
        return False
    configuration = decoded_configuration(remote.get("configuration")) or {}
    if not same_json(configuration, sent.configuration or {}):
        return False
    if sent.name is not None and (remote.get("name") or "") != sent.name:
        return False
    if sent.description is not None and (remote.get("description") or "") != sent.description:
        return False
    return sent.is_disabled is None or bool(remote.get("isDisabled")) == sent.is_disabled


def put_if_unchanged(
    client: Any,
    *,
    component_id: str,
    config_id: str,
    branch_id: int | None,
    expected_version: int | None,
    sent: SentUpdate,
    change_description: str,
    conflict_error: Callable[[KeboolaApiError], KeboolaApiError],
) -> PutAnswer:
    """PUT *sent* only while the config is at *expected_version*.

    Without *expected_version* the PUT has no precondition. An error other
    than 412 is raised unchanged. On a 412 the config is read back: when it
    holds *sent*, that read is returned marked ``verified_by_readback`` (it
    proves the config's own fields, never that no row changed); otherwise
    ``conflict_error(exc)`` is raised from the 412.
    """
    precondition = {} if expected_version is None else {"expected_version": expected_version}
    optional = {
        key: value
        for key, value in (("name", sent.name), ("description", sent.description))
        if value is not None
    }
    try:
        result = client.update_config(
            component_id=component_id,
            config_id=config_id,
            **optional,
            configuration=sent.configuration,
            change_description=change_description,
            is_disabled=sent.is_disabled,
            branch_id=branch_id,
            **precondition,
        )
    except KeboolaApiError as exc:
        if exc.status_code != HTTPStatus.PRECONDITION_FAILED:
            raise
        remote = client.get_config_detail(
            component_id=component_id, config_id=config_id, branch_id=branch_id
        )
        if holds_sent(remote, sent):
            return PutAnswer(remote, verified_by_readback=True)
        raise conflict_error(exc) from exc
    return PutAnswer(result if isinstance(result, dict) else {})
