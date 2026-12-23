"""Layer-3 HTTP client for the Keboola programmatic-auth endpoints.

Communicates directly with the stack's Connection host (no `stream.`/`ai.`
style host derivation -- the auth endpoints live on the stack URL itself).
Unlike every other client in this codebase, this one carries **no** durable
credential: PKCE/device exchange and refresh are unauthenticated by design
(the authorization code / device code / refresh token themselves are the
credential being presented), `introspect` stamps a bearer header per request
rather than on the client, and `revoke` is a public endpoint that takes the
token to revoke in its request body.

Inherits shared retry/backoff (429/5xx) and error-mapping infrastructure from
:class:`BaseHttpClient`, with five deliberate exceptions that keep the mapping
but skip the retry loop: `poll_device_token` (a polling 400 is a protocol
state, not a failure), `refresh` (a blind retry would re-present the refresh
token, and it runs under a wall-clock ceiling the retry loop would outlast),
`login_password`/`verify_mfa_totp` (a blind retry against `/v1/auth/login`
burns extra requests against the account's rate-limit bucket before the
server's own `X-RateLimit-Reset` guidance is even read, and against
`/v1/auth/mfa` would replay a TOTP code the server already marked consumed --
burning one of the account's limited MFA attempts for nothing), and
`provision_project` (not idempotent: every success creates an organization, a
billable project and a credit grant, so a retried 5xx mints a second one). The
last four share `_request_bypassing_retry`, which maps transport failures
(`httpx.TimeoutException`/`httpx.TransportError`) the way `_do_request` would
have, since bypassing the retry loop must not also mean losing that mapping.
`refresh` makes one further narrow exception of its own for a rotation
deadlock, which the server reports in a form that proves nothing rotated.
See their docstrings.
"""

from __future__ import annotations

import json
import logging
import math
import time
from typing import Any, NoReturn, Self
from urllib.parse import urlencode

import httpx

from ..constants import (
    AGENT_PROVISIONING_PATH,
    AGENT_PROVISIONING_SYNC_TIMEOUT,
    AUTH_CLIENT_ID,
    AUTH_DEVICE_PATH,
    AUTH_DEVICE_TOKEN_PATH,
    AUTH_LOGIN_PATH,
    AUTH_MFA_PATH,
    AUTH_PKCE_AUTHORIZE_PATH,
    AUTH_PKCE_TOKEN_PATH,
    AUTH_REFRESH_CONTENTION_DEFAULT_DELAY,
    AUTH_REFRESH_CONTENTION_MAX_DELAY,
    AUTH_REFRESH_CONTENTION_RETRIES,
    AUTH_REFRESH_CONTENTION_STRING_CODE,
    AUTH_REFRESH_TIMEOUT,
    AUTH_SESSIONS_PATH,
    AUTH_TOKEN_INTROSPECT_PATH,
    AUTH_TOKEN_REFRESH_PATH,
    AUTH_TOKEN_REVOKE_PATH,
    MAX_API_ERROR_LENGTH,
)
from ..errors import ErrorCode, KeboolaApiError
from ..http_base import BaseHttpClient
from .models import (
    AgentProvisioningResponse,
    CliTokenResponse,
    DeviceAuthorization,
    DevicePollResult,
    DevicePollStatus,
    IntrospectResponse,
    MfaChallengeResult,
    RevokeResult,
)

logger = logging.getLogger(__name__)

# RFC 8628 error tokens (params.error / top-level error) the device-token
# endpoint answers with on a non-2xx response.
_DEVICE_ERROR_PENDING = "authorization_pending"
_DEVICE_ERROR_SLOW_DOWN = "slow_down"
_DEVICE_ERROR_DENIED = "access_denied"
_DEVICE_ERROR_EXPIRED = "expired_token"

# Substrings that identify a rejected grant in a 400 response body. Only
# consulted for 400 -- see `_is_rejected_grant` for why 401 needs no marker.
# Matched case-insensitively against the mapped error message.
#
# The OAuth token is decisive on its own.
_GRANT_REJECTION_MARKERS = ("invalid_grant",)

# Otherwise a 400 must name the credential AND pass a verdict on it. Requiring
# both halves rather than fixed phrases is what keeps two failure modes apart
# without guessing the server's exact wording: "The refresh token has expired."
# and "Refresh token revoked." are rejections whatever the word order, while
# "The refresh token must be a string." names the field and passes no verdict --
# that is a malformed request, i.e. our own bug, and purging a still-valid
# credential over it would force an avoidable re-login.
_GRANT_SUBJECT_MARKERS = ("refresh token", "refreshtoken")
_GRANT_VERDICT_MARKERS = (
    "invalid",
    "expired",
    "revoked",
    "not valid",
    "no longer valid",
    "unknown",
    "rejected",
)

# ...and must not read as a complaint about the SHAPE of the request. "invalid"
# and "unknown" describe a malformed field as naturally as a dead credential
# ("the refresh token field contains an invalid character"), and a substring test
# cannot tell which noun the verdict attaches to. Any of these vetoes the
# classification, because the two mistakes are not symmetric: refusing to purge
# leaves an error the user can clear with `auth login`, while purging wrongly
# destroys a working credential over a bug on our own side.
_REQUEST_SHAPE_MARKERS = (
    "field",
    "parameter",
    "schema",
    "must be",
    "must not",
    "character",
    "exceed",
    "length",
    "required",
    "missing",
    "malformed",
)


def _is_rejected_grant(exc: KeboolaApiError) -> bool:
    """True when a refresh failure means "this refresh token is unusable".

    Deliberately does NOT require the OAuth `invalid_grant` token to appear
    in the response. Production `connection.keboola.com` answers a replayed
    or revoked refresh token with **401 and the prose "Invalid refresh
    token."** -- no `invalid_grant` anywhere -- so the original
    substring-only check silently missed the single most common real-world
    case and let it fall through to the generic `INVALID_TOKEN` mapping.

    A 401 is treated as a rejected grant unconditionally: the refresh
    endpoint's *only* credential is the refresh token in the body, so there
    is nothing else a 401 could be about, and re-presenting the same token
    can never start succeeding.

    A 400 is ambiguous -- it can also mean we sent a malformed body, i.e.
    our own bug -- and purging on that would destroy a still-valid refresh
    token and force an avoidable re-login. So a 400 counts only when it
    carries `invalid_grant`, or names the refresh token AND passes a verdict
    on it AND does not read as a complaint about the request's shape (see the
    three marker tuples above for why all three halves are required).
    """
    if exc.status_code == 401:
        return True
    if exc.status_code == 400:
        message = (exc.message or "").lower()
        if any(marker in message for marker in _GRANT_REJECTION_MARKERS):
            return True
        names_the_token = any(marker in message for marker in _GRANT_SUBJECT_MARKERS)
        passes_a_verdict = any(marker in message for marker in _GRANT_VERDICT_MARKERS)
        about_the_request = any(marker in message for marker in _REQUEST_SHAPE_MARKERS)
        return names_the_token and passes_a_verdict and not about_the_request
    return False


def _error_string_code(response: httpx.Response) -> str | None:
    """Read the server's machine-readable string code out of an error body.

    Three shapes are accepted because the key depends on which serializer sits
    in front of the endpoint: top-level ``code``, top-level ``stringCode``, or
    nested ``exception.code``. A body that is not JSON, or not an object, has no
    code -- callers must treat `None` as "unclassifiable", never as a match.

    `RecursionError` joins `ValueError` because the two ways a body can defeat
    the decoder are not in the same exception hierarchy: malformed input raises
    `json.JSONDecodeError` (a `ValueError`), while input nested past the
    interpreter's recursion limit raises `RecursionError` (a `RuntimeError`).
    Letting the second escape would propagate out of the refresh call as neither
    `_AbandonedRefresh` nor `KeboolaApiError`, so the lease holder could not
    classify it and would leave its claim standing until the TTL expired.
    """
    try:
        body = response.json()
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict):
        return None

    for key in ("code", "stringCode"):
        value = body.get(key)
        if isinstance(value, str):
            return value
    nested = body.get("exception")
    if isinstance(nested, dict) and isinstance(nested.get("code"), str):
        return str(nested["code"])
    return None


def _contention_retry_delay(response: httpx.Response) -> float | None:
    """Seconds to wait before replaying this refresh, or `None` if it must not be.

    Only a rotation deadlock qualifies: a 503 whose body carries
    `AUTH_REFRESH_CONTENTION_STRING_CODE`. That pair is the server's own proof
    that the rotation transaction rolled back, which is what makes replaying the
    same refresh token safe here and nowhere else. The status alone is not
    enough -- a 503 from a proxy or from load shedding proves nothing about
    whether the rotation committed.

    `Retry-After` is honoured when present and parseable, clamped to
    `AUTH_REFRESH_CONTENTION_MAX_DELAY` because the wait happens inside the
    caller's wall-clock ceiling; a longer wait would only get the attempt
    abandoned mid-sleep. The returned delay is always a finite, non-negative
    number of seconds, so the caller can hand it straight to `time.sleep`.
    """
    if response.status_code != 503:
        return None
    if _error_string_code(response) != AUTH_REFRESH_CONTENTION_STRING_CODE:
        return None

    header = response.headers.get("Retry-After")
    try:
        requested = float(header) if header else AUTH_REFRESH_CONTENTION_DEFAULT_DELAY
    except ValueError:
        # An HTTP-date `Retry-After` is legal but the server sends seconds; treat
        # anything unparseable as "no guidance" rather than as a reason to skip
        # a retry the response has already proven safe.
        requested = AUTH_REFRESH_CONTENTION_DEFAULT_DELAY
    if not math.isfinite(requested):
        # `float()` accepts "nan" and "inf". Clamping cannot repair a NaN --
        # every comparison against it is False, so both `min` and `max` pass it
        # through -- and `time.sleep(nan)` raises, turning a recoverable
        # deadlock into an uncaught error the lease holder cannot classify.
        requested = AUTH_REFRESH_CONTENTION_DEFAULT_DELAY
    return min(max(requested, 0.0), AUTH_REFRESH_CONTENTION_MAX_DELAY)


class AuthClient(BaseHttpClient):
    """Layer-3 client for the Keboola programmatic-auth endpoints (no auth header).

    Every endpoint is fail-closed behind per-stack feature flags: when
    programmatic auth is off, the stack answers 404. A 404 on ANY auth
    endpoint therefore means "not enabled here", not "wrong URL" -- it is
    mapped to `AUTH_NOT_SUPPORTED_ON_STACK` with an actionable message rather
    than the generic `NOT_FOUND` (see `_map_auth_error`).
    """

    def __init__(self, stack_url: str, *, timeout: httpx.Timeout | None = None) -> None:
        """Construct a client bound to ``stack_url``.

        ``stack_url`` is expected to already be normalized (callers resolve
        the stack via `models.normalize_stack_url` before constructing this
        client, per the login algorithm) -- this module deliberately avoids
        importing the top-level `..models` to keep the auth package's
        import graph shallow (see the interface contract's import-cycle
        rules). ``token=""`` is passed to `BaseHttpClient`: none of these
        endpoints authenticate via a stored client-level credential.
        """
        self._stack_url = stack_url.rstrip("/")
        super().__init__(
            base_url=self._stack_url,
            token="",
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Password grant + MFA (unattended, CI-safe login)
    # ------------------------------------------------------------------

    def login_password(self, email: str, password: str) -> CliTokenResponse | MfaChallengeResult:
        """Password-grant login (``POST /v1/auth/login``).

        The unattended-capable login path -- unlike PKCE/device, this never
        opens a browser. Returns a token pair directly, or an
        `MfaChallengeResult` if the account has MFA configured (resolve it
        with `verify_mfa_totp`).

        Bypasses `_do_request`/the shared retry loop (see the module
        docstring): a blind retry here burns extra requests against the
        account's rate-limit bucket before `_raise_password_login_error`'s
        own `X-RateLimit-Reset` handling is ever consulted, and a retry
        after the server already created a session (e.g. a read timeout
        while the response was in flight) mints a second live session that
        never reaches `AuthService._finalize_login` -- an orphan `auth
        logout` has no record of and can never revoke.
        """
        response = self._request_bypassing_retry(
            "POST",
            AUTH_LOGIN_PATH,
            json={"grantType": "password", "email": email, "password": password},
            action="Signing in",
        )
        if response.status_code >= 400:
            self._raise_password_login_error(response, is_mfa=False)
        data = response.json()
        if data.get("mfaRequired"):
            return MfaChallengeResult.model_validate(data)
        return CliTokenResponse.model_validate(data)

    def verify_mfa_totp(self, mfa_token: str, code: str) -> CliTokenResponse:
        """Resolve a password-login MFA challenge via TOTP (``POST /v1/auth/mfa``).

        Bypasses `_do_request`/the shared retry loop -- the same deliberate
        exception `login_password`, `poll_device_token`, and `refresh`
        already make (see the module docstring). The server consumes a TOTP
        time-slice on its first submission and rejects any resubmission of
        it, so a 429/5xx retry here would resend the same code and be
        rejected by construction, burning one of the account's limited MFA
        attempts for a failure that was never the credential's fault.
        """
        response = self._request_bypassing_retry(
            "POST",
            AUTH_MFA_PATH,
            json={"mfaToken": mfa_token, "type": "totp", "code": code},
            action="Verifying the MFA code",
        )
        if response.status_code >= 400:
            self._raise_password_login_error(response, is_mfa=True)
        return CliTokenResponse.model_validate(response.json())

    # ------------------------------------------------------------------
    # PKCE
    # ------------------------------------------------------------------

    def authorize_url(self, *, redirect_uri: str, code_challenge: str, state: str) -> str:
        """Build the browser-facing PKCE authorize URL.

        No request is sent -- the caller opens this URL in the user's
        browser (or prints it) and waits for the loopback callback.
        """
        query = urlencode(
            {
                "responseType": "code",
                "clientId": AUTH_CLIENT_ID,
                "redirectUri": redirect_uri,
                "codeChallenge": code_challenge,
                "codeChallengeMethod": "S256",
                "state": state,
            }
        )
        return f"{self._base_url}{AUTH_PKCE_AUTHORIZE_PATH}?{query}"

    def exchange_pkce_code(
        self, *, code: str, state: str, redirect_uri: str, code_verifier: str
    ) -> CliTokenResponse:
        """Exchange an authorization code for a token pair (``POST .../pkce/token``)."""
        response = self._do_request(
            "POST",
            AUTH_PKCE_TOKEN_PATH,
            json={
                "clientId": AUTH_CLIENT_ID,
                "code": code,
                "state": state,
                "redirectUri": redirect_uri,
                "codeVerifier": code_verifier,
            },
        )
        return CliTokenResponse.model_validate(response.json())

    # ------------------------------------------------------------------
    # Device authorization (RFC 8628)
    # ------------------------------------------------------------------

    def start_device_authorization(self) -> DeviceAuthorization:
        """Start a device-authorization flow (``POST /v1/auth/device``)."""
        response = self._do_request(
            "POST",
            AUTH_DEVICE_PATH,
            json={"clientId": AUTH_CLIENT_ID, "scope": {"credentialType": "session"}},
        )
        return DeviceAuthorization.model_validate(response.json())

    def poll_device_token(self, device_code: str) -> DevicePollResult:
        """Issue one RFC 8628 device-token poll (``POST /v1/auth/device/token``).

        Bypasses `_do_request`/the shared retry loop entirely and calls
        `self._client.request` directly: a polling 400 is an expected
        protocol state (authorization_pending, slow_down, ...), not an API
        failure -- the shared retry loop would both sleep on it wrongly and
        raise instead of returning a typed result. Every outcome except a
        404 (feature disabled on this stack) comes back as a
        `DevicePollResult`, including a malformed/unparseable response body,
        so the polling loop in `auth/device.py` never has to catch an
        exception mid-loop.
        """
        response = self._client.request(
            "POST",
            AUTH_DEVICE_TOKEN_PATH,
            json={"clientId": AUTH_CLIENT_ID, "deviceCode": device_code},
        )

        if response.status_code == 404:
            self._map_auth_error(response)

        if response.status_code < 300:
            try:
                tokens = CliTokenResponse.model_validate(response.json())
            except Exception as exc:
                return DevicePollResult(
                    status=DevicePollStatus.ERROR,
                    message=self._truncate(f"Malformed device-token response: {exc}"),
                )
            return DevicePollResult(status=DevicePollStatus.OK, tokens=tokens)

        try:
            envelope = response.json()
        except Exception as exc:
            return DevicePollResult(
                status=DevicePollStatus.ERROR,
                message=self._truncate(f"Malformed device-token error response: {exc}"),
            )
        if not isinstance(envelope, dict):
            return DevicePollResult(
                status=DevicePollStatus.ERROR,
                message=self._truncate(f"Unexpected device-token error body: {envelope!r}"),
            )

        if response.status_code == 429:
            return DevicePollResult(
                status=DevicePollStatus.SLOW_DOWN,
                interval=self._extract_poll_interval(envelope),
            )

        error_token = self._extract_rfc8628_error(envelope)
        if error_token == _DEVICE_ERROR_PENDING:
            return DevicePollResult(status=DevicePollStatus.PENDING)
        if error_token == _DEVICE_ERROR_SLOW_DOWN:
            return DevicePollResult(
                status=DevicePollStatus.SLOW_DOWN,
                interval=self._extract_poll_interval(envelope),
            )
        if error_token == _DEVICE_ERROR_DENIED:
            return DevicePollResult(status=DevicePollStatus.DENIED, message=error_token)
        if error_token == _DEVICE_ERROR_EXPIRED:
            return DevicePollResult(status=DevicePollStatus.EXPIRED, message=error_token)

        # invalid_grant, incorrect_client_credentials, and anything unknown
        # (including a body with no recognisable error token at all) are all
        # terminal-but-unclassified: report ERROR rather than guess.
        return DevicePollResult(
            status=DevicePollStatus.ERROR,
            message=self._truncate(error_token or json.dumps(envelope)),
        )

    @staticmethod
    def _extract_rfc8628_error(envelope: dict[str, Any]) -> str:
        """Pull the RFC 8628 error token out of a device-token error envelope.

        Prefers the Keboola exception envelope's nested ``params.error``
        (the RFC 8628 token) and falls back to a top-level ``error`` string
        (also accepted per the interface contract).
        """
        params = envelope.get("params")
        if isinstance(params, dict):
            nested = params.get("error")
            if isinstance(nested, str) and nested:
                return nested
        top = envelope.get("error")
        return top if isinstance(top, str) else ""

    @staticmethod
    def _extract_poll_interval(envelope: dict[str, Any]) -> int | None:
        """Pull ``params.interval`` (the server's requested new poll interval)."""
        params = envelope.get("params")
        if isinstance(params, dict):
            interval = params.get("interval")
            if isinstance(interval, int):
                return interval
        return None

    # ------------------------------------------------------------------
    # Refresh / introspect / revoke
    # ------------------------------------------------------------------

    def refresh(self, refresh_token: str) -> CliTokenResponse:
        """Rotate a token pair (``POST /v1/auth/token/refresh``).

        The second deliberate exception to the shared retry infrastructure
        (`poll_device_token` is the other): this bypasses `_do_request` and
        issues ONE request per failure class, under `AUTH_REFRESH_TIMEOUT`
        rather than the client's default timeout. A refresh lease in
        ``auth.json`` keeps concurrent kbagent processes off this token while
        the call runs, and a waiter gives up after
        `AUTH_REFRESH_WAIT_TIMEOUT`; three retries at the default 30 s read
        timeout plus backoff would outlast that, so a merely slow auth service
        would have every other process report contention that is not really
        there.

        The single exception is a rotation deadlock, which the server reports
        as a 503 carrying `AUTH_REFRESH_CONTENTION_STRING_CODE` and a
        `Retry-After`. That response is proof the rotation rolled back whole,
        so the submitted token is still the session's current one and
        re-presenting it is an ordinary refresh rather than a replay -- the
        reasoning that forbids a blanket retry is exactly what permits this
        one. `AUTH_REFRESH_CONTENTION_RETRIES` bounds it and the lease is held
        across it, so no other process can present the token in between.

        These per-phase timeouts do not by themselves bound the call: httpx
        applies `read` / `write` per I/O operation, so a trickled response
        never trips them. The total is capped by the caller --
        `SessionTokenProvider._refresh_within_budget` enforces
        `AUTH_REFRESH_MAX_WALL_CLOCK`, which is where the lock hold is owned.

        Dropping the retry costs little: on failure the old refresh token is
        still on disk and, for as long as the server's idempotent grace window
        is open, still usable, so the next command refreshes again -- while a
        retry would re-present that same token, which is the very replay the
        grace window exists to forgive. The window is measured from the
        server's own rotation and its length is a stack-side setting, so the
        recovery holds only while nothing stalls the next attempt.

        A rejected grant (the refresh token was replayed after the grace
        window, or its whole family was revoked) is mapped to
        `ErrorCode.SESSION_EXPIRED` before the generic error path, so callers
        can distinguish "log in again" from a transient API failure. That
        distinction is load-bearing in two places, which is why it must not
        depend on the server's prose: `SessionTokenProvider._perform_refresh`
        purges the dead session from `auth.json` only for `SESSION_EXPIRED`,
        and `AuthService.status` reports "expired" only for `SESSION_EXPIRED`
        (re-raising anything else). Get the classification wrong and a dead
        session lingers forever, every command fails with an opaque 401, and
        even `auth status` -- the one command meant to diagnose it -- crashes
        instead of answering.

        A transport failure is reported as `ErrorCode.TIMEOUT` /
        `ErrorCode.CONNECTION_ERROR` (both exit 4, network) so a slow or
        unreachable auth service never masquerades as a session problem.
        """
        for attempt in range(AUTH_REFRESH_CONTENTION_RETRIES + 1):
            response = self._post_refresh(refresh_token)
            if response.status_code < 400:
                return CliTokenResponse.model_validate(response.json())

            delay = _contention_retry_delay(response)
            if delay is None:
                logger.debug(
                    "Refresh failed with status %d and no rotation-deadlock code; not retrying",
                    response.status_code,
                )
                self._raise_refresh_error(response)
            if attempt == AUTH_REFRESH_CONTENTION_RETRIES:
                logger.debug(
                    "Rotation deadlock persisted across %d attempts; giving up",
                    AUTH_REFRESH_CONTENTION_RETRIES + 1,
                )
                self._raise_contention_exhausted(response)
            logger.debug(
                "Rotation deadlock reported by %s; replaying refresh in %.1fs (attempt %d/%d)",
                self._base_url,
                delay,
                attempt + 1,
                AUTH_REFRESH_CONTENTION_RETRIES + 1,
            )
            time.sleep(delay)

        raise AssertionError("unreachable: the final attempt always returns or raises")

    def _request_bypassing_retry(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any],
        timeout: httpx.Timeout | float | None = None,
        action: str,
        repeat_unsafe: str = "",
    ) -> httpx.Response:
        """Issue one request outside the shared retry loop, still mapping
        transport failures the way `_do_request` would have.

        Shared by `login_password`, `verify_mfa_totp`, `refresh` (via
        `_post_refresh`) and `provision_project` -- each bypasses the retry
        loop for its own reason (see their docstrings and the module
        docstring), but bypassing retry must not also mean losing the
        `TimeoutException`/`TransportError` -> structured-error mapping
        `_do_request` gives every other call; without it, a network blip
        would escape as a raw traceback instead of a `--json` error
        envelope. `action` names what the caller was doing
        ("Signing in", "Refreshing your Keboola login", ...), reused in
        every message template below.

        `repeat_unsafe`, when non-empty, says the call MUST NOT simply be
        repeated and carries the remedy to print instead. It only changes
        what happens on a timeout that was already delivered, and it exists
        because "timed out" is two different events: a connect/pool timeout
        never reached the server and is always safe to repeat, while a
        read/write timeout means the request WAS sent and its outcome is
        unknown. `BaseHttpClient._do_request` already draws exactly that
        line (and `_non_idempotent_note` says so in prose); flattening it
        here would tell the caller of a non-idempotent write to run it
        again, which for `provision_project` means a second organization, a
        second billable project and a second credit grant.
        """
        kwargs: dict[str, Any] = {"json": json}
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            return self._client.request(method, path, **kwargs)
        except httpx.TimeoutException as exc:
            delivered = not isinstance(exc, httpx.ConnectTimeout | httpx.PoolTimeout)
            if repeat_unsafe and delivered:
                raise KeboolaApiError(
                    message=(
                        f"{action} at {self._base_url} timed out after the request had "
                        f"been sent, so it may have succeeded anyway. {repeat_unsafe}"
                    ),
                    status_code=0,
                    error_code=ErrorCode.TIMEOUT,
                    retryable=False,
                ) from exc
            raise KeboolaApiError(
                message=f"{action} at {self._base_url} timed out. Run the command again.",
                status_code=0,
                error_code=ErrorCode.TIMEOUT,
                retryable=True,
            ) from exc
        except httpx.TransportError as exc:
            raise KeboolaApiError(
                message=f"Cannot reach {self._base_url} ({action}: {type(exc).__name__}).",
                status_code=0,
                error_code=ErrorCode.CONNECTION_ERROR,
                retryable=True,
            ) from exc

    def _post_refresh(self, refresh_token: str) -> httpx.Response:
        """Issue one refresh request, mapping transport failures to network codes."""
        return self._request_bypassing_retry(
            "POST",
            AUTH_TOKEN_REFRESH_PATH,
            json={"refreshToken": refresh_token},
            timeout=AUTH_REFRESH_TIMEOUT,
            action="Refreshing your Keboola login",
        )

    def _raise_contention_exhausted(self, response: httpx.Response) -> NoReturn:
        """Report a rotation deadlock that survived every replay.

        Carries its own message rather than the mapped one because the mapped
        message is not stable across stacks: the generic extractor prefers an
        `exception` key over `message`, so on the serializer that nests the
        string code the user would read a JSON fragment instead of prose. The
        classification is left exactly as the generic mapping produced it -- a
        database lock is a transient API failure, never a verdict on the
        credential -- and the mapped error stays attached as the cause so the
        server's own detail is still there for anyone debugging.
        """
        try:
            self._map_auth_error(response)
        except KeboolaApiError as exc:
            raise KeboolaApiError(
                message=(
                    f"The Keboola stack at {self._base_url} was too busy to rotate your "
                    "login (database contention). Run the command again."
                ),
                status_code=exc.status_code,
                error_code=exc.error_code,
                retryable=True,
            ) from exc
        raise AssertionError("unreachable: _map_auth_error always raises")

    def _raise_refresh_error(self, response: httpx.Response) -> NoReturn:
        """Map a failed refresh response, escalating a rejected grant."""
        try:
            self._map_auth_error(response)
        except KeboolaApiError as exc:
            if _is_rejected_grant(exc):
                raise KeboolaApiError(
                    message=(
                        "Your Keboola login expired or was revoked. Run "
                        "`kbagent auth login` to sign in again."
                    ),
                    status_code=exc.status_code,
                    error_code=ErrorCode.SESSION_EXPIRED,
                    retryable=False,
                ) from exc
            raise
        raise AssertionError("unreachable: _map_auth_error always raises")

    # ------------------------------------------------------------------
    # Agent provisioning
    # ------------------------------------------------------------------

    def provision_project(
        self,
        *,
        project_name: str = "",
        backend: str | None = None,
        sync_backend_init: bool = False,
    ) -> AgentProvisioningResponse:
        """Provision a brand-new Keboola project (``POST /manage/programmatic-projects``).

        Unauthenticated by design -- this is the one endpoint reachable from a
        machine with no Keboola identity at all. Answers a project-pinned,
        Manage-less programmatic session plus a single-use ``confirmUrl`` for
        the human who will take ownership.

        Bypasses `_do_request`/the shared retry loop -- the same deliberate
        exception `login_password`, `verify_mfa_totp` and `refresh` already
        make (see the module docstring), and here for the strongest reason of
        the four: the call is **not idempotent**. Every success creates an
        organization, a billable project and a free-credit grant, so a blind
        retry of a 5xx (or of a read timeout on a response that was already in
        flight) mints a second project nobody asked for, holding a second slot
        against the stack's unconfirmed-project cap, with a confirm link the
        caller never sees. A 503 here is contention on the stack-wide
        provisioning lock and means nothing was created; it comes back as a
        retryable error for the *user* to repeat, deliberately not for this
        client to repeat on its own.

        A timeout is classified, not lumped together: a connect/pool timeout
        never reached the stack and is reported retryable, while a read
        timeout means the POST was delivered and may well have succeeded --
        that one is reported NON-retryable and points at `auth status`, whose
        stored session (and claim link) is the evidence of whether a project
        exists. Telling the caller to "run the command again" there is how a
        second organization, project and credit grant get created over a lost
        response.

        ``sync_backend_init`` also buys a much longer read budget
        (`AGENT_PROVISIONING_SYNC_TIMEOUT`): that flag exists to hold the
        request open until the backend is ready, so the default 30 s would
        make the timeout above the EXPECTED outcome rather than the rare one.
        Note it can outlast an agent's foreground tool-shell timeout -- the
        async default (no flag) is the one to use there.

        ``backend`` of None keeps the stack maintainer's own default. The
        ``clientId`` is sent for audit attribution: every org/project event of
        this flow carries the stack's shared agent admin as actor, so without
        it the audit log says only "the shared admin did it".
        """
        body: dict[str, Any] = {"clientId": AUTH_CLIENT_ID}
        if project_name:
            body["projectName"] = project_name
        if backend:
            body["backend"] = backend
        if sync_backend_init:
            body["syncBackendInit"] = True

        response = self._request_bypassing_retry(
            "POST",
            AGENT_PROVISIONING_PATH,
            json=body,
            # `--sync-backend-init` keeps the response open until the backend
            # is ready, well past the 30 s client default.
            timeout=AGENT_PROVISIONING_SYNC_TIMEOUT if sync_backend_init else None,
            action="Creating a Keboola project",
            repeat_unsafe=(
                "Do NOT just run it again -- that would create a second project. "
                "Check with `kbagent auth status --stack "
                f"{self._base_url}`: if a session is reported, the project was "
                "created and the claim link is printed there."
            ),
        )
        if response.status_code >= 400:
            self._raise_provisioning_error(response)
        return AgentProvisioningResponse.model_validate(response.json())

    def _raise_provisioning_error(self, response: httpx.Response) -> NoReturn:
        """Map a failed provisioning response, naming the right remedy on 404.

        A 404 means the `agent-provisioning` stack feature
        (STACK_FEATURES__AGENT_PROVISIONING) is off -- the endpoint is
        fail-closed exactly like the rest of this client's surface, and the
        command itself is always registered, so this response is the ONLY
        place a caller learns the capability is missing here. The message
        therefore has to carry the whole answer: what is missing, who can
        turn it on, and what to do instead meanwhile.

        It cannot go through `_map_auth_error`, whose 404 message is about
        *browser login*: that one tells the caller to paste a token, which
        is exactly what a caller of THIS command does not have.

        The body is never parsed here. A stack without the route can answer
        404 as HTML from a legacy dispatcher, and reading a server message
        out of that would replace a useful sentence with markup.
        """
        if response.status_code == 404:
            raise KeboolaApiError(
                message=(
                    f"Creating a Keboola project from the CLI is not available on "
                    f"{self._base_url}. It needs the `agent-provisioning` stack feature "
                    "(STACK_FEATURES__AGENT_PROVISIONING), which is off on this stack -- "
                    "ask the stack operator to enable it, or use another stack. To use a "
                    f"project that already exists: create one at {self._base_url} in a "
                    f"browser, then connect it with `kbagent auth login --stack "
                    f"{self._base_url}` or `kbagent project add --alias <alias> --url "
                    f"{self._base_url} --token-stdin`."
                ),
                status_code=404,
                error_code=ErrorCode.AUTH_NOT_SUPPORTED_ON_STACK,
                retryable=False,
            )
        super()._raise_api_error(response, self._base_url)
        raise AssertionError("unreachable: BaseHttpClient._raise_api_error always raises")

    def introspect(self, access_token: str) -> IntrospectResponse:
        """Fetch session metadata + accessible projects for a live access token.

        The bearer header is set **per request**, never stored on the
        client -- `AuthClient` has no notion of "the current session", it is
        handed whichever access token the caller wants to introspect.
        """
        response = self._do_request(
            "GET",
            AUTH_TOKEN_INTROSPECT_PATH,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        return IntrospectResponse.model_validate(response.json())

    def revoke(self, token: str, *, token_type_hint: str = "refreshToken") -> RevokeResult:
        """Revoke a token (``POST /v1/auth/token/revoke``).

        This is a **public** endpoint: the token to revoke travels in the
        JSON body (``{"token": ..., "tokenTypeHint": ...}``), not an
        `Authorization` header -- a header-only call 400s. This method
        never raises: logout must proceed with local credential cleanup
        even when the remote revoke call fails or the network is down, so
        any failure comes back as `RevokeResult(confirmed=False, ...)`
        rather than an exception the caller would have to guard against.
        """
        try:
            response = self._client.request(
                "POST",
                AUTH_TOKEN_REVOKE_PATH,
                json={"token": token, "tokenTypeHint": token_type_hint},
            )
        except httpx.HTTPError as exc:
            return RevokeResult(
                confirmed=False,
                message=self._truncate(f"{type(exc).__name__}: {exc}"),
            )

        if response.status_code < 300:
            return RevokeResult(confirmed=True)
        return RevokeResult(
            confirmed=False,
            message=self._truncate(self._extract_error_message(response)),
        )

    def delete_session(self, session_id: str, access_token: str) -> RevokeResult:
        """Kill a specific server session by id (``DELETE /v1/auth/sessions/{id}``).

        This is the primitive for retrying a recorded *orphan* during logout
        (review B-1): an orphan only ever has a session id on hand, never
        that session's refresh token, so it cannot go through `revoke` (which
        needs an actual token value). Session management is authenticated
        (unlike the public `revoke` endpoint), so this stamps a per-request
        bearer header rather than sending the session id as a body/credential.

        Like `revoke`, this never raises: logout must proceed with local
        cleanup regardless of what the remote call does, so any failure
        comes back as ``RevokeResult(confirmed=False, ...)``. A 404 is
        treated as the desired end state already reached (the session is
        simply gone -- already revoked, expired, or never existed) and
        reported as ``confirmed=True``, not as a feature-flag error: unlike
        the other auth endpoints, a 404 here is scoped to one session id, not
        to whether programmatic auth is enabled on the stack at all.
        """
        try:
            response = self._client.request(
                "DELETE",
                f"{AUTH_SESSIONS_PATH}/{session_id}",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.HTTPError as exc:
            return RevokeResult(
                confirmed=False,
                message=self._truncate(f"{type(exc).__name__}: {exc}"),
            )

        if response.status_code < 300 or response.status_code == 404:
            return RevokeResult(confirmed=True)
        return RevokeResult(
            confirmed=False,
            message=self._truncate(self._extract_error_message(response)),
        )

    @staticmethod
    def _extract_error_message(response: httpx.Response) -> str:
        """Best-effort human message from a failed response body.

        Mirrors `BaseHttpClient._raise_api_error`'s body-parsing priority
        without raising -- `revoke()` must always return a `RevokeResult`,
        never propagate an exception.
        """
        try:
            body = response.json()
        except Exception:
            return response.text
        if not isinstance(body, dict):
            return json.dumps(body)
        err_field = body.get("error")
        message = (
            err_field
            if isinstance(err_field, str) and err_field
            else (
                body.get("exception")
                or body.get("message")
                or body.get("description")
                or body.get("detail")
                or body.get("errors")
                or json.dumps(body)
            )
        )
        return message if isinstance(message, str) else json.dumps(message)

    # ------------------------------------------------------------------
    # Shared error mapping
    # ------------------------------------------------------------------

    def _raise_api_error(
        self,
        response: httpx.Response,
        base_url: str | None = None,
        *,
        hint: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        """Escalate a 404 before falling back to the shared error mapping.

        `BaseHttpClient._do_request` calls this method for every
        `_do_request`-based call in this client, so overriding it here
        (rather than adding a check in each method) covers all of them at
        once. `poll_device_token` bypasses `_do_request` entirely and calls
        `_map_auth_error` directly for the same 404 case.

        `hint` / `retryable` are the base class's 5xx guidance; they are
        forwarded untouched so an auth-endpoint 500 reads the same as any
        other (issue #599). A 404 is escalated before they matter.
        """
        self._map_auth_error(response, hint=hint, retryable=retryable)

    def _map_auth_error(
        self,
        response: httpx.Response,
        *,
        hint: str | None = None,
        retryable: bool | None = None,
    ) -> NoReturn:
        """Map a failed auth-endpoint response, escalating 404 to a dedicated code.

        `login_password`/`verify_mfa_totp` never reach this method -- both
        bypass `_do_request` and call `_raise_password_login_error` directly
        (they already know which of the two password-grant endpoints they
        are; sniffing it back out of the response would just be re-deriving
        what the caller already had), so this stays purely the generic
        mapping shared by every other auth endpoint.

        A 404 here means programmatic auth (or the specific flow) is not
        enabled on this stack -- a fail-closed feature flag -- not "wrong
        URL". Surfacing the generic `NOT_FOUND` code would send the user
        chasing a routing bug that does not exist; this maps it to
        `AUTH_NOT_SUPPORTED_ON_STACK` with a message naming the static-token
        fallback instead. Every other status delegates to the shared
        `BaseHttpClient` mapping -- no retry loop is added around the 404
        case, since a disabled feature flag will not become enabled by
        retrying.
        """
        if response.status_code == 404:
            raise KeboolaApiError(
                message=(
                    f"Browser login is not enabled on this Keboola stack yet "
                    f"({self._base_url}). For CI and unattended runs, use a legacy "
                    "Storage token from Settings -> API tokens in the project instead: "
                    "kbagent project add --alias <alias> --url <stack> --legacy-token "
                    "--token-stdin."
                ),
                status_code=404,
                error_code=ErrorCode.AUTH_NOT_SUPPORTED_ON_STACK,
                retryable=False,
            )
        super()._raise_api_error(response, self._base_url, hint=hint, retryable=retryable)
        # BaseHttpClient._raise_api_error always raises; the static type
        # checker cannot see that across the base-class call, so make the
        # divergence explicit rather than relax this method's NoReturn type.
        raise AssertionError("unreachable: BaseHttpClient._raise_api_error always raises")

    def _raise_password_login_error(self, response: httpx.Response, *, is_mfa: bool) -> NoReturn:
        """Map a failed `/v1/auth/login` or `/v1/auth/mfa` response.

        These two endpoints are the password-grant login path
        (`login_password` / `verify_mfa_totp`) and see a different failure
        surface than every other auth endpoint: there is no client-level
        credential to be "invalid or expired" here, only a submitted email,
        password, or TOTP code that the server rejected outright. `is_mfa`
        is passed explicitly by the caller -- `login_password` and
        `verify_mfa_totp` already know unambiguously which endpoint they
        just called, so there is nothing to gain from re-deriving it by
        inspecting `response.request.url.path` (which, past being needless,
        is also fragile: `httpx.Response.request` raises `RuntimeError`
        rather than returning `None` when unset, so a bare
        `httpx.Response(...)` built directly -- as tests elsewhere in this
        repo do -- would crash this method instead of falling through).

        - 401 -- wrong email/password on `/v1/auth/login`, or a wrong/expired
          TOTP code on `/v1/auth/mfa`; the message is picked by which path
          failed. Mapped to `AUTH_FLOW_DENIED` (already used for a denied
          PKCE/device flow), not the inherited "Invalid or expired token"
          wording -- there is no client-level token to be stale here.
        - 403 -- the server's own message is surfaced verbatim and
          `kbagent auth login` is named, because the two real causes here
          (an SSO-enforced account, or a super-admin account whose MFA the
          password grant cannot resolve) both require the browser flow, not
          a retry of this one.
        - 404 -- unlike every other auth endpoint this is *not* browser
          login, so the message says "programmatic auth" rather than
          "Browser login".
        - 429 -- `/v1/auth/login` rate-limits by email and by IP over a
          15-minute window and reports the tightest bucket via
          `X-RateLimit-Reset` on every response from these two endpoints
          specifically so a client can self-throttle. Surfacing it turns a
          generic `API error 429` into "try again at <time>".
        """
        status = response.status_code
        if status == 401:
            message = "Invalid or expired TOTP code." if is_mfa else "Invalid email or password."
            raise KeboolaApiError(
                message=message,
                status_code=401,
                error_code=ErrorCode.AUTH_FLOW_DENIED,
                retryable=False,
            )
        if status == 403:
            raise KeboolaApiError(
                message=(
                    f"{self._truncate(self._extract_error_message(response))} If this "
                    "account requires SSO or its MFA cannot be resolved without a "
                    "browser, use `kbagent auth login` instead."
                ),
                status_code=403,
                error_code=ErrorCode.ACCESS_DENIED,
                retryable=False,
            )
        if status == 404:
            raise KeboolaApiError(
                message=(
                    f"Programmatic auth is not enabled on this Keboola stack yet "
                    f"({self._base_url}). For CI and unattended runs, use a legacy "
                    "Storage token from Settings -> API tokens in the project instead: "
                    "kbagent project add --alias <alias> --url <stack> --legacy-token "
                    "--token-stdin."
                ),
                status_code=404,
                error_code=ErrorCode.AUTH_NOT_SUPPORTED_ON_STACK,
                retryable=False,
            )
        if status == 429:
            reset = response.headers.get("X-RateLimit-Reset")
            when = f" Try again after {reset}." if reset else " Try again later."
            raise KeboolaApiError(
                message=f"Too many failed login attempts.{when}",
                status_code=429,
                error_code=ErrorCode.API_ERROR,
                retryable=False,
            )
        super()._raise_api_error(response, self._base_url)
        raise AssertionError("unreachable: BaseHttpClient._raise_api_error always raises")

    @staticmethod
    def _truncate(message: str) -> str:
        """Cap a message to `MAX_API_ERROR_LENGTH`, matching the base client's truncation."""
        if len(message) > MAX_API_ERROR_LENGTH:
            return message[:MAX_API_ERROR_LENGTH] + "..."
        return message


__all__ = ["AuthClient"]
