"""Detect deprecated workspace queries in stored data-app snippets."""

import re
from collections.abc import Mapping
from typing import Any

_BLOCK_MARKER = re.compile(r"#\s*###\s*(?P<end>END_OF_)?INJECTED_CODE\s*####")
_LEGACY_QUERY_PATH = re.compile(r"/workspaces/[^\s/'\"]*/query(?!\w)")

_DEPRECATED_ENDPOINT = (
    "This data app's stored script uses the deprecated Storage API workspace query endpoint "
    "(`POST /v2/storage/branch/{branch}/workspaces/{id}/query`) in an injected `query_data` block."
)
_REMEDY = (
    "Replace the legacy `query_data` function with a Query Service implementation, then save the "
    "edited script with `kbagent config update` and redeploy with `kbagent data-app deploy`. "
    "Query Service returns SQL NULL as null (None in Python) instead of an empty string, booleans as "
    '"true"/"false" instead of "1"/"", and BYTES as a Go byte list such as "[104 105]".'
)
_MISSING_END = (
    " The `# ### END_OF_INJECTED_CODE ####` marker is missing. Locate the end of the legacy "
    "function manually so you preserve the rest of the script."
)


def deprecated_query_endpoint_notice(configuration: Mapping[str, Any]) -> str | None:
    """Scan non-overlapping injected blocks, preferring a missing-marker warning."""
    parameters = configuration.get("parameters")
    script = parameters.get("script") if isinstance(parameters, Mapping) else None
    if not isinstance(script, list):
        return None
    text = "\n".join(line for line in script if isinstance(line, str))

    content_start: int | None = None
    found_legacy = False
    for marker in _BLOCK_MARKER.finditer(text):
        is_end = marker.group("end") is not None
        if content_start is not None and _LEGACY_QUERY_PATH.search(
            text, content_start, marker.start()
        ):
            if not is_end:
                return f"{_DEPRECATED_ENDPOINT}{_MISSING_END} {_REMEDY}"
            found_legacy = True
        content_start = None if is_end else marker.end()

    if content_start is not None and _LEGACY_QUERY_PATH.search(text, content_start):
        return f"{_DEPRECATED_ENDPOINT}{_MISSING_END} {_REMEDY}"
    return f"{_DEPRECATED_ENDPOINT} {_REMEDY}" if found_legacy else None
