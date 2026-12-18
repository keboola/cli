"""Self-declared change attribution, independent of the authenticated GitHub login."""

import re

from ..errors import ErrorCode, KeboolaApiError

_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,38}"
_ACTOR = re.compile(
    rf"\[(?:human|(?P<mode>assisted|autonomous):(?P<agent>{_NAME}):(?P<owner>{_NAME}))\] "
)


def attributed_title(title: str, actor: str | None) -> str:
    if actor is None:
        return title
    if not _ACTOR.fullmatch(f"[{actor}] ") or _ACTOR.match(title):
        raise KeboolaApiError(
            message="Supply one --actor human, assisted:agent:owner or autonomous:agent:owner.",
            status_code=400,
            error_code=ErrorCode.INVALID_ARGUMENT,
        )
    return f"[{actor}] {title}"


def attribution(title: str) -> dict[str, str]:
    match = _ACTOR.match(title)
    if not match:
        return {"mode": "unknown"}
    return {
        "mode": match["mode"] or "human",
        "agent": match["agent"] or "",
        "delegated_by": match["owner"] or "",
        "source": "self_declared",
    }


def apply_attribution(description: str) -> dict[str, str]:
    if not re.match(r"^PR #\d+ [a-fA-F0-9]+ by [^:]+: ", description):
        return {"mode": "unknown"}
    return attribution(description.partition(": ")[2])
