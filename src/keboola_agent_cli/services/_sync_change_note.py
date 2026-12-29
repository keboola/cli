"""The Storage ``changeDescription`` that ``sync push`` writes (#1065, W04).

Without ``--change-description`` every write keeps the fixed text it always
had ("Updated via kbagent sync push", ...) and creates send none. With it,
every configuration and row create and update made by that push carries the
given text, so a version in Storage (and the job that ran it) traces back to
the pull request a CI pipeline pushed.

The text is held in a :class:`~contextvars.ContextVar` for the duration of one
``SyncService.push`` call instead of being threaded through every phase
helper (Phase A creates/updates, rows, promote rebind, link recovery, the
variable/shared-code/run-target backfills, data-app creates). ``push`` sets it
itself, so a ``sync push --all-projects`` worker thread sets its own copy, and
the value is reset when ``push`` returns or raises: ``sync clone`` and every
other caller keep the fixed texts.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# Storage keeps changeDescription in a MySQL TEXT column (65,535 BYTES) on the
# configuration, the row and both version tables, and the request validators
# only check the type (keboola/connection ComponentConfiguration*.php,
# Create/UpdateConfigurationRequest.php). A longer value is cut to this.
CHANGE_DESCRIPTION_MAX_BYTES = 65535

_NOTE: ContextVar[str | None] = ContextVar("kbagent_sync_push_change_description", default=None)


# Confirmed parent versions from link PUTs, scoped to one recorded push.
_LINK_WRITES: ContextVar[dict[str, list[int]] | None] = ContextVar("sync_link_writes", default=None)


@contextmanager
def collect_link_writes() -> Iterator[dict[str, list[int]]]:
    writes: dict[str, list[int]] = {}
    token = _LINK_WRITES.set(writes)
    try:
        yield writes
    finally:
        _LINK_WRITES.reset(token)


def record_link_write(component: str, config: str, version: int) -> None:
    writes = _LINK_WRITES.get()
    if writes is not None:
        writes.setdefault(f"{component}/{config}", []).append(version)


def clamp_change_description(text: str) -> str:
    """*text* cut to :data:`CHANGE_DESCRIPTION_MAX_BYTES` UTF-8 bytes, start kept.

    The cut never splits a multi-byte character: a partial trailing sequence
    is dropped, so the result is always valid UTF-8 and never longer than the
    limit. Whitespace the cut leaves at the end is removed.
    """
    encoded = text.encode("utf-8")
    if len(encoded) <= CHANGE_DESCRIPTION_MAX_BYTES:
        return text
    return encoded[:CHANGE_DESCRIPTION_MAX_BYTES].decode("utf-8", errors="ignore").rstrip()


@contextmanager
def push_change_note(text: str | None) -> Iterator[None]:
    """Make *text* the changeDescription of every write inside the block.

    ``None`` (or an empty string) keeps the fixed texts.
    """
    token = _NOTE.set(clamp_change_description(text) if text else None)
    try:
        yield
    finally:
        _NOTE.reset(token)


def scoped_change_note[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Run *func* inside :func:`push_change_note` of its ``change_description`` keyword.

    For ``SyncService.push``, whose ``change_description`` is keyword-only, so
    it always arrives in ``kwargs``. The keyword stays in its signature (and is
    passed through); the scope is reset when the call returns or raises.
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        note = kwargs.get("change_description")
        with push_change_note(note if isinstance(note, str) else None):
            return func(*args, **kwargs)

    return wrapper


def change_note(default: str) -> str:
    """The changeDescription of an update: the push's text, else *default*."""
    return _NOTE.get() or default


def create_note_kwargs() -> dict[str, str]:
    """The ``change_description`` keyword of a create, only while a text is set.

    Without ``--change-description`` a create sends no changeDescription, as
    before, and the client call is made with exactly the arguments it had.
    """
    note = _NOTE.get()
    return {"change_description": note} if note else {}
