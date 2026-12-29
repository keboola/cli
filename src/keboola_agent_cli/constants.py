"""Shared constants for Keboola Agent CLI.

All magic numbers, default values, retry parameters, timeout settings,
and environment variable names are centralized here to avoid duplication
and ensure consistency across the codebase.
"""

from importlib.metadata import PackageNotFoundError, version

import httpx

# --- Application identity ---
# Distribution name used for the importlib.metadata version lookup and the
# User-Agent product token that signs every Keboola API call.
#
# Resolved DYNAMICALLY so one codebase runs correctly under BOTH the current
# distribution (`keboola-cli`) and the legacy pre-0.63 name
# (`keboola-agent-cli`). The PyPI rename (#424) ships a migration-bridge wheel
# under the legacy name so already-installed <=0.62 users self-update in place;
# under that distribution `version("keboola-cli")` raises PackageNotFoundError,
# which would break `kbagent version` if APP_NAME were a fixed literal.
#
# NOTE: this is the PyPI/distribution identity ONLY. The on-disk config dir
# (`~/.config/keboola-agent-cli/`) is a SEPARATE fixed literal in
# config_store.py -- it must not move with the distribution name or existing
# users would lose their config location.
APP_NAME_CANDIDATES: tuple[str, ...] = ("keboola-cli", "keboola-agent-cli")


def _resolve_app_name() -> str:
    """Return the installed distribution name, preferring the current one.

    Falls back to the first (current) candidate when neither is importable --
    an editable/source checkout without built metadata -- so callers always get
    a stable product token.
    """
    for name in APP_NAME_CANDIDATES:
        try:
            version(name)
            return name
        except PackageNotFoundError:
            continue
    return APP_NAME_CANDIDATES[0]


APP_NAME: str = _resolve_app_name()

# --- Sentinel for missing metadata keys ---
# Distinguishes "key absent" from "value is None/null" in branch metadata lookups.
METADATA_NOT_FOUND = object()

# --- HTTP Retry Constants ---
RETRYABLE_STATUS_CODES: set[int] = {429, 500, 502, 503, 504}
MAX_RETRIES: int = 3
BACKOFF_BASE: float = 1.0  # seconds; delays: 1s, 2s, 4s

# RFC 9110 idempotent methods -- the only ones a 5xx or a read timeout may be
# repeated on. A failed POST/PATCH can have taken effect server-side before the
# error surfaced: Keboola's own token mint persists the token row BEFORE the
# step that can throw, so retrying a 500 from `POST /v2/storage/tokens` can
# leave live credentials behind that the caller never sees (issue #599).
# 429 is exempt from this gate -- the server states it did not process the
# request, so repeating it is safe regardless of method.
RETRY_SAFE_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})

# Cap on the server-supplied `exceptionId` echoed into a 5xx error message.
# The value is untrusted input rendered into a Rich-markup console, so it gets
# the same "bounded before it reaches a terminal" treatment as the API's own
# error text (MAX_API_ERROR_LENGTH). Real Keboola ids run ~70 chars
# ("com-keboola-gcp-europe-west3-connection-<32 hex>"), so this is generous.
MAX_EXCEPTION_ID_LENGTH: int = 128

# --- HTTP Timeout ---
DEFAULT_TIMEOUT: httpx.Timeout = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)

# --- API Error Handling ---
MAX_API_ERROR_LENGTH: int = 500

# Substrings that mark an HTTP 401 body as genuinely describing a bad or
# expired credential ("Invalid access token", "Access token expired",
# "Authentication failed", ...). Matched case-insensitively against the
# server's own error text.
#
# A 401 is NOT automatically a token problem. Keboola Metastore answers
# `{"exception": "Failed to create project scope"}` with a 401 when its
# internal project-scope resolution fails, for a token the Storage API
# accepts on the very same stack (issue #711). Labelling that "Invalid or
# expired token" sends the operator off checking expiry and master-token
# status for a fault that is entirely server-side. When none of these markers
# appear, kbagent reports the upstream rejection verbatim under
# `ErrorCode.AUTH_REJECTED` instead of asserting the credential is bad.
# Error texts that carry no information at all -- an empty body, or the
# json.dumps() of an empty container that `_raise_api_error` falls back to.
# A 401 that says NOTHING is the textbook "your credential was rejected",
# so these keep the long-standing INVALID_TOKEN mapping: only a server that
# actually said something else earns AUTH_REJECTED.
UNINFORMATIVE_ERROR_MESSAGES: frozenset[str] = frozenset({"", "{}", "[]", "null", "none"})

TOKEN_VALIDITY_ERROR_MARKERS: tuple[str, ...] = (
    "token",
    "credential",
    "authenticat",
    "unauthorized",
    "unauthorised",
    "not authorized",
    "not authorised",
    "expired",
    "log in",
    "login",
    "sign in",
)

# Ceiling for the server-supplied `params` context copied into
# KeboolaApiError.details["api_error_params"] (serialized JSON length).
# The message above is capped, so this structured sibling must be too --
# a merge 409's params.errors carries one entry per conflicting config and
# an agent-consumed --json envelope must not grow unbounded with it. When
# over the cap, top-level lists are truncated to
# MAX_API_ERROR_PARAMS_LIST_ITEMS entries; if still over, params is dropped
# (details carries api_error_params_truncated: true either way).
MAX_API_ERROR_PARAMS_LENGTH: int = 8192
MAX_API_ERROR_PARAMS_LIST_ITEMS: int = 20

# --- Developer Portal MFA ---
# Challenge type sent on the second `/auth/login` step (after the first call
# returns a `session` token). The apiary spec documents `SOFTWARE_TOKEN_MFA`
# (TOTP authenticator app) as the default and `SMS_MFA` as the only other
# member, but in practice the server 404s when the field is omitted, so we
# send it explicitly. If apps-api ever adds a third member (e.g. EMAIL_OTP),
# wire it in here and add a per-identity `mfa_challenge` field.
DP_MFA_CHALLENGE_TYPE: str = "SOFTWARE_TOKEN_MFA"

# --- UNEXPECTED_ERROR truncation ---
# Unhandled ``Exception`` messages surfaced to per-project error envelopes are
# truncated to this many characters before being returned. Exceptions can
# otherwise embed URLs with query params, response-buffer fragments, or, with
# ``--with-state``, OAuth refresh tokens from the runtime state dict. CWE-209.
UNEXPECTED_ERROR_MAX_MESSAGE_LEN: int = 256

# --- Default Stack URL ---
DEFAULT_STACK_URL: str = "https://connection.keboola.com"

# --- Token Description ---
DEFAULT_TOKEN_DESCRIPTION: str = "kbagent-cli"

# --- Project Member Roles ---
# Allowed values for project membership / invitation `role` field. Lifted from
# the Manage API's own validation error: `Role "X" is not valid. Allowed roles
# are: admin, guest, readOnly, share`. Verified empirically 2026-05-01 against
# connection.us-east4.gcp.keboola.com. If the API ever extends the list, the
# fix is to extend this tuple -- the engine already returns the new options in
# its validation error message.
PROJECT_ROLES: tuple[str, ...] = ("admin", "guest", "readOnly", "share")

# --- Bulk Invite Defaults ---
DEFAULT_INVITE_WORKERS: int = 8

# --- Storage token last-used derivation (issue #622) ---
# How far back the Storage API keeps events. Past this horizon a token's event
# feed is empty whether it was never used or merely dormant for longer, so the
# two are only separable by comparing against the token's own creation date:
# created INSIDE the window + empty feed proves "never used"; created BEFORE it
# leaves the question genuinely unanswerable ("unknown"). Reporting the latter
# as "never used" would be a confident lie about exactly the tokens someone is
# most likely to go and revoke.
TOKEN_EVENTS_RETENTION_DAYS: int = 180

# Worker count for the last-used fan-out when there is no config.json to read
# one from -- i.e. the importable SDK, which is deliberately config-dir-free.
# Mirrors the `max_parallel_workers` default in `models.py`.
DEFAULT_MAX_PARALLEL_WORKERS: int = 10
# --- Bucket Sharing ---
# Stage a `sharing link` bucket lands in when --stage is omitted. Kept at "in"
# for backwards compatibility: the MCP `link_shared_bucket` tool instead derives
# the stage from the source bucket, so an out.* source lands in "out" there.
DEFAULT_LINK_STAGE: str = "in"
BUCKET_STAGES: tuple[str, ...] = ("in", "out")

# --- Job Limits ---
DEFAULT_JOB_LIMIT: int = 50
DEFAULT_JOBS_PER_CONFIG: int = 5
# Max groups: constrained by API rule jobsPerGroup * limit <= 500
DEFAULT_GROUPED_JOBS_LIMIT: int = 100
MAX_JOB_LIMIT: int = 500

# Queue API `GET /search/jobs` sort controls. The allowlist mirrors what the
# Queue API accepts (and what keboola-mcp-server's get_jobs exposes) so a typo
# fails locally with exit 2 instead of silently returning an unsorted page.
JOB_SORT_FIELDS: tuple[str, ...] = (
    "startTime",
    "endTime",
    "createdTime",
    "durationSeconds",
    "id",
)
JOB_SORT_ORDERS: tuple[str, ...] = ("asc", "desc")
DEFAULT_JOB_SORT_BY: str = "startTime"
DEFAULT_JOB_SORT_ORDER: str = "desc"

# --- Retry-After Header ---
MAX_RETRY_AFTER_SECONDS: int = 60

# --- Storage Job Polling ---
STORAGE_JOB_POLL_INTERVAL: float = 1.0  # seconds between polls
STORAGE_JOB_MAX_WAIT: float = 60.0  # max seconds to wait for a storage job
IMPORT_JOB_MAX_WAIT: float = 600.0  # 10 min for table import jobs (large files)
MERGE_JOB_MAX_WAIT: float = 600.0  # 10 min for merge-request merge jobs (many-config branches)
# Server-side caps on merge-request fields (MergeRequestRejectRequest::REASON_MAX_LENGTH,
# Assert\Length(max: 255) on externalId in the create/update DTOs). Validated ONCE, in
# MergeRequestService, so the CLI and the serve router cannot drift on the number.
MERGE_REQUEST_REASON_MAX_LENGTH = 1000
MERGE_REQUEST_EXTERNAL_ID_MAX_LENGTH = 255

# A create-table-from-source (BigQuery repartition copy) and the swap that
# puts it in place both move real data, yet both used to inherit the 60s
# STORAGE_JOB_MAX_WAIT meant for metadata operations. Measured on an 800 MB
# BigQuery table: create 15s, swap 31s -- so a table a few times larger
# blows the budget and reports STORAGE_JOB_TIMEOUT for a job that is still
# running and will succeed. Giving up locally never cancels the job, so a
# too-short budget buys nothing and costs a false negative.
TABLE_DATA_JOB_MAX_WAIT: float = 300.0  # 5 min default for data-moving table jobs

# --- Workspace Table Loading ---
# A workspace load is NOT fire-and-forget: when the local poller gives up, the
# server-side job keeps running (and keeps consuming warehouse resources). The
# 60s STORAGE_JOB_MAX_WAIT default was far too short for a real COPY, so a
# perfectly healthy load routinely surfaced as a timeout. A zero-copy CLONE
# finishes in seconds; a COPY of a multi-GB table can take minutes.
WORKSPACE_LOAD_JOB_MAX_WAIT: float = 300.0  # 5 min default wait for workspace-load jobs
# Workspace create/delete run as Storage jobs (workspaceCreate / workspaceDrop).
# Both provision or drop a backend user + schema, which can outlast the 60s
# metadata-job default under queue load; a create that times out locally keeps
# running and leaves a workspace kbagent never reported.
WORKSPACE_JOB_MAX_WAIT: float = 300.0  # 5 min default wait for workspace create/delete jobs
# A dev branch create/delete can wait in the project's Storage queue: a 2 s
# devBranchCreate was measured queued for 171 s, which failed a PR preview.
DEV_BRANCH_JOB_MAX_WAIT: float = 300.0  # 5 min default wait for branch create/delete jobs
# Above this on-disk size, a COPY (physical data movement, billed warehouse
# time) needs an explicit confirmation or --force. CLONE is zero-copy and is
# never guarded.
WORKSPACE_LOAD_COPY_GUARD_BYTES: int = 1024**3  # 1 GiB
# Load types accepted by `workspace load --load-type` (lowercase on the CLI,
# uppercased on the wire -- the Storage API validator matches the uppercase
# enum). Omitting the flag means "auto": CLONE where eligible, else COPY.
WORKSPACE_LOAD_TYPES: tuple[str, ...] = ("clone", "copy", "view")

# --- Queue Job Polling ---
# Piecewise curve matching FIIA's existing Queue API polling contract
# (same cadence as the official keboola-as-code Go CLI): fast initial polls
# to catch short jobs, then relax so multi-hour orchestrations don't spam
# the API. Each tuple is (interval_seconds, max_polls_at_this_interval);
# count=0 means "continue at this interval indefinitely" (only valid on the
# last segment). Total first-phase time: 2s * 30 + 5s * 48 = 300s = 5 min,
# after which we settle at 15s forever.
JOB_POLL_CURVE: tuple[tuple[float, int], ...] = (
    (2.0, 30),
    (5.0, 48),
    (15.0, 0),
)
VALID_POLL_STRATEGIES: frozenset[str] = frozenset({"exponential", "fixed"})
DEFAULT_POLL_STRATEGY: str = "exponential"
# Queue API "mode" body field for job creation. "run" is the normal execution
# path (writes to mapped output tables); "debug" runs the component the same
# way but redirects the output to a Storage File tagged "debug-" + the job id
# instead of into destination buckets. Useful for dry-runs and reproducing
# failures without touching production tables.
VALID_JOB_MODES: frozenset[str] = frozenset({"run", "debug"})
DEFAULT_JOB_MODE: str = "run"
# Client-side job idempotency store (issue #427). Lives in the config-dir
# alongside config.json; maps idempotency_key -> prior job so a replayed
# `kbagent job run --idempotency-key` does not fire a duplicate side effect.
JOB_IDEMPOTENCY_FILENAME: str = "job_idempotency.json"
# Sidecar lock, never the state file itself: `os.replace()` cannot rename over a
# file Windows still holds open, which made every `record()` fail there.
JOB_IDEMPOTENCY_LOCK_FILENAME: str = "job_idempotency.json.lock"
# How long to wait for a competing kbagent to finish its read-modify-write. The
# critical section is a small JSON rewrite, so contention should clear in
# milliseconds; this only bounds the wait on a process that died holding it.
JOB_IDEMPOTENCY_LOCK_TIMEOUT: float = 30.0
# Default log-tail length surfaced on FAILED/WARNING/TERMINATED jobs.
DEFAULT_LOG_TAIL_LINES: int = 200
# Upper bound to prevent accidentally pulling tens of thousands of events
# from a long-running job.
MAX_LOG_TAIL_LINES: int = 5000
# Seconds to wait after issuing kill_job() during timeout-cancellation for
# the job to transition to a terminal state before we return.
JOB_TERMINATE_GRACE_SECONDS: float = 10.0
# Poll cadence while waiting inside the terminate grace window; capped so we
# never overshoot the deadline by more than one interval on latency-sensitive
# callers (see _terminate_and_wait in services/job_service.py).
JOB_TERMINATE_POLL_INTERVAL: float = 1.0

# --- File Upload Timeout ---
FILE_UPLOAD_TIMEOUT: httpx.Timeout = httpx.Timeout(
    connect=30.0, read=300.0, write=3600.0, pool=30.0
)

# Max chars of a failed cloud-storage response body to inspect/log. Provider
# error XMLs are well under 1 KB; the cap keeps a pathological body from
# bloating the DEBUG log or the error-code regex scan.
CLOUD_UPLOAD_ERROR_BODY_LIMIT: int = 1500

# --- S3 multipart upload (AWS federation-token uploads, client/_s3_multipart.py) ---
# A single S3 PutObject is capped at 5 GiB and kbagent's single PUT holds the
# whole file in RAM, so anything above the threshold goes through multipart
# upload instead. The threshold equals the default part size: a file of at
# most one part gains nothing from the three-call multipart protocol.
S3_MULTIPART_THRESHOLD: int = 64 * 1024 * 1024
# Default part size. 64 MiB x 10,000 parts covers 625 GiB before the part
# size has to grow; a 200 GB file is ~3,000 parts. Peak memory is roughly
# S3_MULTIPART_CONCURRENCY x part size of in-flight payload buffers (256 MiB
# at the defaults) plus httpx overhead -- independent of the file size.
S3_MULTIPART_PART_SIZE: int = 64 * 1024 * 1024
# S3 hard limits: at most 10,000 parts; every part but the last is between
# 5 MiB and 5 GiB. A file needing parts above the max (> ~48.8 TiB) is
# refused before any request is sent.
S3_MULTIPART_MAX_PARTS: int = 10_000
S3_MULTIPART_MIN_PART_SIZE: int = 5 * 1024 * 1024
S3_MULTIPART_MAX_PART_SIZE: int = 5 * 1024 * 1024 * 1024
# Part sizes are rounded up to this granularity (whole MiB keeps them readable
# in logs and S3 listings).
S3_MULTIPART_PART_ALIGNMENT: int = 1024 * 1024
# Parts uploaded in parallel. Four saturates a typical uplink without
# multiplying the memory ceiling above; never more parts than this are read
# into memory at once.
S3_MULTIPART_CONCURRENCY: int = 4
# Attempts per multipart step -- Create, every part, and Complete (total, like
# MAX_RETRIES). Higher than the general budget because any one of those steps
# failing aborts the whole upload: with exponential backoff
# (1+2+4+8+16 s) a step rides out a ~30 s network blip instead of throwing
# away hours of a 200 GB upload.
S3_MULTIPART_PART_ATTEMPTS: int = 6

# --- File Download Timeout ---
FILE_DOWNLOAD_TIMEOUT: httpx.Timeout = httpx.Timeout(
    connect=30.0, read=3600.0, write=10.0, pool=30.0
)

# --- File Download Streaming ---
# Chunk size for streamed downloads. Bounded buffer keeps peak RSS small even
# for multi-GB tables (see GitHub issue #187: 200MB parquet slices OOM'd on 2GB RAM
# hosts when loaded whole-body via response.content).
FILE_DOWNLOAD_CHUNK_SIZE: int = 1024 * 1024  # 1 MiB

# --- Transfer progress (`--progress` on storage upload/download commands) ---
# Without a terminal (CI logs, an AI agent capturing stderr) `--progress` prints
# one plain line per interval instead of redrawing a bar.
PROGRESS_LOG_INTERVAL_SECONDS: float = 10.0
# Speed (and so the ETA) is measured over this trailing window, not since the
# start: S3 multipart reports once per finished part, so an instantaneous rate
# jumps between zero and a burst, while the all-time average lags a speed change
# for hours on a 200 GB upload. The final line reports the overall average.
PROGRESS_RATE_WINDOW_SECONDS: float = 30.0

# --- Export Job ---
EXPORT_JOB_MAX_WAIT: float = 600.0  # 10 min for table export jobs (large tables)

# --- Parallel Workers ---
MAX_PARALLEL_WORKERS_LIMIT: int = 100

# --- Config Resolution ---
ENV_CONFIG_DIR: str = "KBAGENT_CONFIG_DIR"
LOCAL_CONFIG_DIR_NAME: str = ".kbagent"

# --- Project Pin ---
# Overrides the persisted `default_project` pin for a single invocation/session.
ENV_KBAGENT_PROJECT: str = "KBAGENT_PROJECT"

# --- Headless / env-only project (issue #359) ---
# Opt-in flag that makes ConfigStore synthesize an in-memory project from
# KBC_TOKEN + KBC_STORAGE_API_URL, so a daemon / container / CI can run kbagent
# (CLI or `serve`) with no `kbagent project add` and no config.json on disk.
# Explicit opt-in (not mere presence of KBC_TOKEN) avoids a phantom project
# surprising a dev who exported KBC_TOKEN only for `kbagent project add`.
ENV_PROJECT_FROM_ENV: str = "KBAGENT_PROJECT_FROM_ENV"
# Reserved alias for the synthesized project. Double-underscore marks it as a
# synthetic, never-persisted entry that cannot collide with a user alias.
ENV_PROJECT_ALIAS: str = "__env__"

# --- Environment Variable Names ---
ENV_MAX_PARALLEL_WORKERS: str = "KBAGENT_MAX_PARALLEL_WORKERS"
ENV_KBC_TOKEN: str = "KBC_TOKEN"
# Opt-in for the legacy Storage API token input on `project add` / `project
# edit` without passing --legacy-token on every call (CI sets it once).
ENV_KBAGENT_LEGACY_TOKEN: str = "KBAGENT_LEGACY_TOKEN"
ENV_KBC_STORAGE_API_URL: str = "KBC_STORAGE_API_URL"
ENV_KBC_MANAGE_API_TOKEN: str = "KBC_MANAGE_API_TOKEN"
ENV_KBC_MASTER_TOKEN: str = "KBC_MASTER_TOKEN"
# `auth login-password` (since 0.81.0) -- the unattended, CI-safe login path.
# Mirrors KBC_TOKEN's env-injection convention so a workflow can set these
# once in a step's `env:` block instead of piping secrets through stdin/files.
ENV_KBC_LOGIN_EMAIL: str = "KBC_LOGIN_EMAIL"
ENV_KBC_LOGIN_PASSWORD: str = "KBC_LOGIN_PASSWORD"
ENV_KBC_LOGIN_TOTP_SECRET: str = "KBC_LOGIN_TOTP_SECRET"
ENV_CONVERSATION_ID: str = "KBAGENT_CONVERSATION_ID"

# --- Command telemetry (since 0.93.0) ---
# Per-invocation usage event posted best-effort to the project's own Storage
# events (POST /v2/storage/events), the same mechanism the kbc CLI uses. It is
# NOT the audit trail: mutations are recorded server-side by Connection
# regardless of this event (see docs). Default ON; either env var (any truthy
# value) turns it off. DO_NOT_TRACK is the cross-tool console-telemetry
# convention (https://consoledonottrack.com/); KBAGENT_DISABLE_TELEMETRY is the
# kbagent-specific kill switch.
ENV_DISABLE_TELEMETRY: str = "KBAGENT_DISABLE_TELEMETRY"
ENV_DO_NOT_TRACK: str = "DO_NOT_TRACK"
# componentId sent in the event; Connection stores it as `ext.<component>.<configId>`.
# CLI invocations send no configId -> `ext.keboola.cli.`; serve sends `serve` ->
# `ext.keboola.cli.serve`, so the two interfaces are separable in telemetry.
TELEMETRY_COMPONENT_ID: str = "keboola.cli"
TELEMETRY_SERVE_CONFIG_ID: str = "serve"
# Short per-request timeout (seconds) for the fire-and-forget event POST, so a
# slow or firewall-blocked events endpoint never stalls the actual command.
TELEMETRY_TIMEOUT: float = 3.0

# --- Serve subprocess context (since v0.7.x) ---
# Injected by `kbagent serve` into scheduled-agent subprocess env so AI CLIs
# (claude / codex / gemini) and plain `kbagent` invocations can talk to the
# live HTTP API instead of reading possibly-stale local config. Pair them:
# ENV_KBAGENT_SERVE_URL points at the FastAPI bind URL and ENV_KBAGENT_SERVE_TOKEN
# is the bearer token printed at serve startup. Used by `kbagent http <verb>`.
ENV_KBAGENT_SERVE_URL: str = "KBAGENT_SERVE_URL"
ENV_KBAGENT_SERVE_TOKEN: str = "KBAGENT_SERVE_TOKEN"

# --- AI-agent extra_args opt-in (since 0.60.2) ---
# extra_args on an ai_agent task are passed verbatim to the AI CLI, so they can
# carry rail-disabling flags (permission-skip / unrestricted-exec). They are
# IGNORED unless the serve operator opts in by setting this to a truthy value
# (1/true/yes/on) -- mirroring the --allow-env-manage-token opt-in. See
# GHSA-777j-6p95-qv3m.
ENV_ALLOW_AI_EXTRA_ARGS: str = "KBAGENT_ALLOW_AI_EXTRA_ARGS"

# --- Upstream-chain context (set when a task is triggered as a downstream) ---
# Populated only on runs spawned by another task's ``trigger`` field; absent
# on cron-driven or manually-invoked runs. AI agents read these to fetch the
# upstream output via `kbagent http get /agents/<task>/runs/<run>`.
ENV_KBAGENT_UPSTREAM_TASK_ID: str = "KBAGENT_UPSTREAM_TASK_ID"
ENV_KBAGENT_UPSTREAM_RUN_ID: str = "KBAGENT_UPSTREAM_RUN_ID"
ENV_KBAGENT_UPSTREAM_STATUS: str = "KBAGENT_UPSTREAM_STATUS"

# Default timeout for `kbagent http` requests. AI agents poll endpoints
# during multi-step tasks; long enough for slow Storage table listings,
# short enough to fail fast on a dead serve.
HTTP_DEFAULT_TIMEOUT: float = 60.0

# --- AI helper subprocess timeouts (seconds) ---
# Each of the three stateless AI helpers spawns a local claude / codex /
# gemini CLI via stream_ai_agent_events; these caps protect against a stuck
# CLI camping on the SSE connection. Centralised here so they stay
# governable from one place instead of three router files.
#
# - Prompt helper:  rewrite a draft prompt for a scheduled agent. Short
#   single-turn task, no tool calls expected -> 180s.
# - SQL helper:     write workspace SQL. May round-trip through
#   `kbagent storage bucket-detail` + INFORMATION_SCHEMA queries -> 180s.
# - Chat helper:    generic Local AI co-pilot. Can involve several tool
#   invocations + a longer summary -> 300s, matching the longest
#   credible single-turn budget without leaving stuck connections open.
AI_PROMPT_HELPER_TIMEOUT: float = 180.0
AI_SQL_HELPER_TIMEOUT: float = 180.0
AI_CHAT_HELPER_TIMEOUT: float = 300.0

# --- Version Check ---
VERSION_CHECK_TIMEOUT: float = 4.0  # seconds for fetching latest version from remote
KBAGENT_GITHUB_REPO: str = "keboola/cli"
# Base of the git source install. Always used with "@v<version>": without a tag uv
# builds `main`, which can carry the next major before it is released (#791).
KBAGENT_INSTALL_SOURCE: str = "git+https://github.com/keboola/cli"

# --- Auto-Update ---
ENV_AUTO_UPDATE: str = "KBAGENT_AUTO_UPDATE"
ENV_SKIP_UPDATE: str = "KBAGENT_SKIP_UPDATE"
AUTO_UPDATE_CHECK_INTERVAL: int = 3600  # 1 hour TTL for version cache
VERSION_CACHE_FILENAME: str = "version_cache.json"
# Major-version gate (CLI-40, #791 section 4.3). An installed client of major N
# moves to N+1 at M = `published_at` of the GitHub release `v<N+1>.0.0` plus
# this delay; before M it stays on N unless `kbagent update --major` is given.
MAJOR_MIGRATION_DELAY_SECONDS: int = 28 * 86_400
# Page size of `GET /releases`, read only for --beta, when /releases/latest
# names a higher major, or to find the newest release of a crossing.
RELEASE_LIST_PAGE_SIZE: int = 100
# Older pages are read only to find a release of the running major.
RELEASE_LIST_MAX_PAGES: int = 3
# The release `v<N+1>.0.0` is read again at most this often before M.
NEXT_MAJOR_RECHECK_SECONDS: int = 86_400
# The human deprecation notice prints once per this interval ...
DEPRECATION_NOTICE_INTERVAL_SECONDS: int = 86_400
# ... and on every run in this last window before M.
DEPRECATION_NOTICE_FINAL_WINDOW_SECONDS: int = 72 * 3600
MIGRATION_GUIDE_URL_TEMPLATE: str = (
    f"https://github.com/{KBAGENT_GITHUB_REPO}/blob/main/docs/migrate-to-{{major}}.0.md"
)


def migration_guide_url(major: int) -> str:
    """The migration guide of major version ``major`` (``docs/migrate-to-<major>.0.md``)."""
    return MIGRATION_GUIDE_URL_TEMPLATE.format(major=major)


# Self-update subprocess timeout. Previously a hardcoded 120s in two places,
# which falsely tripped on WSL where the git+ source build (npm/React SPA) runs
# for minutes (issue #353). The prebuilt-wheel install is a seconds download, so
# 300s is ample; KBAGENT_UPDATE_TIMEOUT raises it for the slow git+ fallback.
UPDATE_TIMEOUT_SECONDS: int = 300
ENV_UPDATE_TIMEOUT: str = "KBAGENT_UPDATE_TIMEOUT"

# --- Deferred (out-of-process) self-update -- issue #528 ---
#
# `uv tool install` recreates a tool environment by REMOVING it and then
# creating a fresh venv at the same path (`uv-tool/src/lib.rs`:
# create_environment -> "Remove any existing environment" -> create_venv).
# The removal is not atomic and has no rollback. On POSIX that is harmless --
# unlinking a file another process holds open leaves that process's inode
# intact. On Windows the running `kbagent.exe` trampoline keeps the tool
# venv's interpreter DLL and extension modules locked, so the removal deletes
# whatever it can and then aborts, leaving a GUTTED venv (upstream: astral-sh/
# uv#11930). That is exactly the reported corruption -- `rich/_windows.py` and
# `typer/rich_utils.py` missing from packages that otherwise still exist.
#
# The only safe sequencing is therefore to run the reinstall from a process
# that does NOT live in the environment being replaced, once no kbagent
# process is left holding it open.
ENV_DEFER_UPDATE: str = "KBAGENT_DEFER_UPDATE"
DEFERRED_UPDATE_MARKER_FILENAME: str = "pending_update.json"
DEFERRED_UPDATE_EXIT_FILENAME: str = "pending_update.exit"
DEFERRED_UPDATE_LOG_FILENAME: str = "pending_update.log"
# Written after an automatic update to a higher major. The first write or
# destructive command claims it and is refused once (#791 row 28, CLI-51).
CROSSING_PENDING_FILENAME: str = "crossing_pending.json"
# The install log is appended to by every update (inline and deferred), so it
# is rolled once it passes this size rather than growing for the life of the
# install.
DEFERRED_UPDATE_LOG_MAX_BYTES: int = 1_048_576
# How much of a run's own output is carried back in the result. Only the bytes
# this run appended are ever read, so this bounds one transcript, not the file.
DEFERRED_UPDATE_OUTPUT_MAX_CHARS: int = 4000
# Written by the helper into the exit file when kbagent never stopped running
# within the wait window, so nothing was installed and nothing was mutated.
DEFERRED_UPDATE_ABANDONED_MARKER: str = "abandoned"
# Executable name the helper waits on. uv's Windows trampoline loads the venv
# interpreter in-process, so the shim keeps the process named `kbagent`.
DEFERRED_UPDATE_PROCESS_NAME: str = "kbagent"
DEFERRED_UPDATE_POLL_SECONDS: int = 2
# Give up (without installing anything) if a kbagent process is still alive
# after this long -- e.g. a long-lived `kbagent serve` or `kbagent repl`.
DEFERRED_UPDATE_MAX_WAIT_SECONDS: int = 900
# A marker older than this whose helper never wrote an exit file is treated as
# lost (helper killed, machine rebooted mid-wait) and reported once.
DEFERRED_UPDATE_STALE_SECONDS: int = 86400
# Text in uv's error chain when a hardlink failed and uv did not fall back
# ("Caused by: failed to hardlink file from ... (os error 396)", issue #786,
# OneDrive / cloud-synced volume). The helper retries the install once in copy
# link mode only when a failed install printed this. Matched case-sensitively:
# uv's warning "Failed to hardlink files; falling back to full copy" means the
# fallback worked, so it must not trigger a retry.
DEFERRED_UPDATE_HARDLINK_FAILURE_TEXT: str = "failed to hardlink file"

# --- Native (frozen / PyInstaller) distribution ---
# kbagent also ships as a self-contained PyInstaller binary with NO Python
# runtime (see build/package/ and .github/workflows/release-kbagent.yml). Such
# a binary is placed by a native package manager -- Chocolatey, WinGet,
# Homebrew, apt, dnf -- or unpacked by hand from a signed archive. It is NOT a
# uv/pip tool environment, so neither the inline nor the deferred self-update
# path above may run there: `uv tool install` would install a SECOND, unrelated
# copy of kbagent that can shadow the real binary on PATH while leaving it
# untouched (see frozen_dist.py).
#
# Package identity across every native channel. `keboola-cli2` is the
# Chocolatey package id, the Homebrew formula name (tap
# keboola/homebrew-keboola-cli2) AND the deb/rpm package name -- one literal,
# because the release workflow uses one name everywhere. The BINARY is still
# `kbagent`; this is the PACKAGE name.
NATIVE_PACKAGE_NAME: str = "keboola-cli2"
# WinGet uses its own Publisher.Package identifier form, not the package name.
NATIVE_WINGET_PACKAGE_ID: str = "Keboola.KeboolaCLI2"
# Every per-OS archive (.zip + .sha256) and the .deb / .rpm are attached to the
# GitHub Release, so the releases page is a always-valid, browsable fallback for
# a hand-unpacked install whose channel we cannot identify. The list page, not
# /releases/latest: during the migration window of a new major, "latest" still
# names the previous major (#791), and the list shows the newest release of both.
NATIVE_RELEASES_URL: str = f"https://github.com/{KBAGENT_GITHUB_REPO}/releases"

# Path markers used to identify which channel placed the running binary. Matched
# as substrings against the binary's own path, lower-cased and with backslashes
# normalized to forward slashes, so the Windows markers are testable from any OS.
NATIVE_CHOCOLATEY_PATH_MARKERS: tuple[str, ...] = ("/chocolatey/",)
NATIVE_WINGET_PATH_MARKERS: tuple[str, ...] = ("/winget/packages/", "/winget/links/")
# Homebrew keeps the real file under <prefix>/Cellar/... and symlinks it into
# <prefix>/bin. Both forms are matched because sys.executable may report either.
NATIVE_HOMEBREW_PATH_MARKERS: tuple[str, ...] = (
    "/cellar/",
    "/opt/homebrew/",
    "/linuxbrew/",
)
# nfpm installs to /usr/bin/kbagent (see build/package/nfpm.yaml) and nothing we
# ship ever writes /usr/local/bin -- which is precisely where a hand-unpacked
# archive lands. Listing it would hand those users `apt-get install
# --only-upgrade keboola-cli2` for a package that was never installed; they must
# degrade to ARCHIVE and the release page instead. Only consulted on Linux, since
# deb/rpm do not exist elsewhere.
NATIVE_SYSTEM_BIN_PREFIXES: tuple[str, ...] = ("/usr/bin/",)

# --- AI Service ---
AI_SERVICE_TIMEOUT: httpx.Timeout = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)

# --- Data Streams (Stream API) ---
# The Stream control-plane API lives on a separate host derived from the
# Storage URL by replacing 'connection.' with 'stream.' (same scheme as
# 'ai.'/'queue.'), authenticated with the Storage API token (X-StorageApi-Token).
# The OTLP *ingestion* endpoint (stream-in.<region>/otlp/...) is NOT derived --
# it is returned by the API in the source's `otlp.url` field.
STREAM_API_TIMEOUT: httpx.Timeout = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
# Branch ref used by the Stream API path /v1/branches/<branch>/...; "default"
# targets the project's default (production) branch.
STREAM_DEFAULT_BRANCH: str = "default"
# Source/delete operations return an async Task; poll GET /v1/tasks/<id> until
# `isFinished`. Interval between polls and the overall ceiling.
STREAM_TASK_POLL_INTERVAL: float = 1.0  # seconds between task polls
STREAM_TASK_TIMEOUT: float = 60.0  # max seconds to wait for a Stream task
# OTLP/HTTP per-signal sub-paths appended to the source's base endpoint, and the
# wire protocol every OTLP source speaks. Surfaced by `kbagent stream detail`.
OTLP_SIGNAL_PATHS: tuple[str, ...] = ("v1/logs", "v1/traces", "v1/metrics")
OTLP_PROTOCOL: str = "http/protobuf"
# Signals (and their destination table names) auto-provisioned for an OTLP source.
# Creating a source via the raw Stream API does NOT create sinks, so kbagent
# provisions one table sink per signal (matching the Keboola UI) so data actually
# lands. Bucket = OTLP_BUCKET_PREFIX + sourceId; table = the signal name.
OTLP_SINK_SIGNALS: tuple[str, ...] = ("logs", "metrics", "traces")
OTLP_BUCKET_PREFIX: str = "in.c-otlp-"
# Universal, signal-agnostic sink mapping: an auto id, the ingest datetime, and a
# `body` column that captures the full flattened OTLP record as JSON. Users can
# refine per-signal column mappings in the Keboola UI afterwards.
OTLP_SINK_COLUMNS: tuple[dict[str, str], ...] = (
    {"type": "uuid", "name": "id"},
    {"type": "datetime", "name": "datetime"},
    {"type": "body", "name": "body"},
)

# --- Project Feature Flags ---
# `storage-branches` enables the modern dev-branch storage isolation:
# transformation runner / output-mapping consult bucket metadata
# (KBC.createdBy.branch.id) and use the /v2/storage/branch/<id>/* endpoints.
# Projects WITHOUT this feature still accept POST /v2/storage/branch/<id>/buckets,
# but the runner ignores those buckets and creates parallel `out.c-<branch_id>-*`
# buckets in the default branch (legacy "fake-branch" path). kbagent's
# branch-aware writes surface a `legacy_branch_storage: true` flag on such
# projects so callers know the materialized bucket will be unused by the runner.
# See plugins/kbagent/skills/kbagent/references/storage-types-workflow.md.
STORAGE_BRANCHES_FEATURE: str = "storage-branches"

# Error `code` of the HTTP 400 Storage answers when a table-definition PUT
# fails validation. Storage uses it for a PUT that changes nothing (e.g. the
# stored description sent again) and for other validation failures, so the
# code alone does not prove the request was a no-op.
DEFINITION_VALIDATION_ERROR_CODE: str = "storage.tables.definitionUpdateValidationFailed"
# Error `code` of the HTTP 422 Storage answers when it refuses a clustering change.
CLUSTERING_UPDATE_NOT_ALLOWED_CODE: str = "storage.tables.clusteringUpdateNotAllowed"

# --- Merge Requests (Branches 2.0) ---
# Feature flag gating the non-SOX merge-request flow. Layer 3
# (client/merge_requests.py) does no feature check itself -- a missing
# feature is a 403 identical to a role denial -- so the service layer calls
# has_feature() with this constant before writes and words the error. It
# also doubles as the SOX fence: server-side, the six MR writes accept
# `protected-default-branch` OR `branches-merge-requests` (only /rebase
# requires this flag specifically), so checking for this flag keeps SOX
# projects out of a flow whose approvals semantics kbagent does not cover --
# but the fence holds ONLY as long as a SOX project never also carries
# `branches-merge-requests`. The pre-flight is thus deliberately stricter
# than the server for a project with only `protected-default-branch`.
BRANCHES_MERGE_REQUESTS_FEATURE: str = "branches-merge-requests"

# The SOX flavour of protected branches. kbagent does NOT support its
# approvals flow; the constant exists so the merge-request pre-flight can
# tell "this is a SOX project (unsupported)" from "merge requests are simply
# not enabled" when wording its refusal -- the features cache is already
# loaded at that point, so the distinction is free.
PROTECTED_DEFAULT_BRANCH_FEATURE: str = "protected-default-branch"

# --- OAuth ---
# Host of the Keboola-hosted OAuth wizard used by ``kbagent config oauth-url``.
# Constant across all stacks (EU/US/AWS/GCP/Azure); the per-stack difference
# is reflected in the ``sapiUrl`` query parameter, not the wizard host.
OAUTH_HOST: str = "external.keboola.com"
OAUTH_PATH: str = "/oauth/index.html"

# --- Kai (Keboola AI Assistant) ---
KAI_FEATURE_FLAG: str = "agent-chat"
KAI_REQUEST_TIMEOUT: float = 300.0  # 5 min for non-streaming requests
KAI_STREAM_TIMEOUT: float = 600.0  # 10 min for SSE streaming responses
SECRET_PLACEHOLDER: str = "<YOUR_SECRET>"

# --- Billing / Pay-As-You-Go (issue #594) ---
# The billing service (GET /credits on the `billing.<stack-suffix>` host)
# speaks CREDITS natively; the Keboola UI displays MINUTES = credits * 60.
# kbagent surfaces the API's native unit and DERIVES minutes from it (never
# the reverse) so a client-side unit bug can never invert into a wrong
# credits figure.
MINUTES_PER_CREDIT: int = 60
# `owner.features` flag from `GET /v2/storage/tokens/verify` that gates
# whether a project has a PAYG credit balance at all. Projects without it may
# resolve to a billing host that does not exist on that stack (e.g.
# `billing.eu-central-1.keboola.com` is NXDOMAIN) -- checking this flag FIRST
# lets the billing service return a clear PAYG_NOT_AVAILABLE error instead of
# an opaque connection/DNS failure.
PAYG_FEATURE: str = "pay-as-you-go"

# --- Changelog rendering ---
# `kbagent changelog` shows headlines by default (--full expands): every
# BREAKING note of a version, plus its first other notes until at least
# CHANGELOG_SUMMARY_NOTES show. A headline is the note's first sentence, capped at this many chars
# (cut on a word boundary) so a verbose release note collapses to a scannable
# headline instead of a wall of text.
CHANGELOG_HEADLINE_MAX_CHARS: int = 160
CHANGELOG_SUMMARY_NOTES: int = 2

# --- Job Run ---
DEFAULT_JOB_RUN_TIMEOUT: float = 300.0  # 5 min default for --wait polling
DEFAULT_GIT_BRANCH = "main"  # data-app deploy backfill branch for a never-deployed managed app

# --- Job Terminate ---
# States where POST /jobs/{id}/kill returns HTTP 200; any other state yields 400.
KILLABLE_JOB_STATUSES: frozenset[str] = frozenset({"created", "waiting", "processing"})

# --- Workspace Query Service compatibility (since v0.42.0, closes #304) ---
# Storage API workspace endpoint exposes `connection.loginType`. The Query
# Service (POST /v2/storage/branch/{ID}/workspaces/{WS}/query) accepts only a
# subset of these and rejects the rest with HTTP 400 and
# `code: storage.executeQuery.notSupportedLoginType`. Before #304 the only
# way to learn whether a workspace was Query-Service-compatible was to fire a
# query and read the failure -- the issue cost ~30 min of trial-and-error
# per data-app onboarding.
#
# Conservative WHITELIST semantics (false negatives over false positives):
#   present  -> qs_compatible=True (confirmed working in production)
#   absent   -> qs_compatible=False; hint to try anyway because the policy
#               varies per stack (snowflake-legacy-service worked on
#               connection.keboola.com but failed on the GCP us-east4 stack
#               in the original issue report)
#
# Verified 2026-05-18 against project 901 on connection.keboola.com:
#   snowflake-service-keypair: PASS
#   snowflake-person-sso:      PASS
#   snowflake-person-keypair:  PASS (required for new Snowflake sandboxes)
#   snowflake-legacy-service:  PASS here, FAIL on GCP us-east4 (issue #304)
#   default (legacy 2016 ws):  FAIL ('JWT token is invalid')
#
# Extend ONLY after empirical confirmation across at least one non-AWS stack.
#
# This whitelist is SNOWFLAKE-SCOPED. BigQuery compatibility lives in its own
# set below because the `default` loginType means opposite things per backend
# (see BIGQUERY_WORKSPACE_LOGIN_TYPE). Compatibility is therefore keyed by
# (backend, loginType) -- see `_classify_qs_compatibility`.
SNOWFLAKE_WORKSPACE_LOGIN_TYPE: str = "snowflake-person-keypair"
# A governed workspace has no login at all: nobody but Query Service obtains its credentials, so
# `workspace password` and a direct warehouse connection are refused and Query Service applies the
# row- and column-level policies of the project. Snowflake and BigQuery. A Snowflake one is on
# QUERY_SERVICE_COMPATIBLE_LOGIN_TYPES; a BigQuery one stays off the BigQuery list until a query
# against one has been verified on a stack (that list is "confirmed", not "expected").
GOVERNED_WORKSPACE_LOGIN_TYPE: str = "governed"
GOVERNED_WORKSPACE_BACKENDS: frozenset[str] = frozenset({"snowflake", "bigquery"})

# --- Policy bindings (`rls bind`) ---
# The stack segment of a workspace KID, `KID:<stack>:project-<n>:workspace-<n>`. Query Service takes
# it from its own configuration (QUERY_RLS_STACK_ID); no Storage, Manage or Connection API exposes it,
# so kbagent needs it from --stack-id or this variable. A value that differs from the Query Service
# one writes a binding nothing reads: the workspace silently keeps every policy of the project.
ENV_STACK_ID: str = "KBAGENT_STACK_ID"
STACK_ID_EXAMPLE: str = "dev-keboola-aws-eu-west-1"
QUERY_SERVICE_COMPATIBLE_LOGIN_TYPES: frozenset[str] = frozenset(
    {
        "snowflake-service-keypair",
        "snowflake-person-sso",
        SNOWFLAKE_WORKSPACE_LOGIN_TYPE,
        GOVERNED_WORKSPACE_LOGIN_TYPE,
    }
)

# --- BigQuery Query Service compatibility (since v0.58.0) ---
# BigQuery workspaces carry a single `default` loginType -- the sandbox API does
# not expose Snowflake-style variants for BigQuery. The Query Service accepts it:
# verified 2026-06-04 against project 9621 on connection.keboola.com, where a
# `SELECT` against a read-only `default` BigQuery workspace returns rows.
#
# CRITICAL: `default` is on the BigQuery whitelist but deliberately OFF the
# Snowflake one above. Snowflake ALSO mints a `default` loginType (legacy 2016
# workspaces) which the Query Service REJECTS ('JWT token is invalid'). Keying
# compatibility on loginType alone would wrongly green-light those legacy
# Snowflake workspaces, so `_classify_qs_compatibility` dispatches on backend.
BIGQUERY_WORKSPACE_LOGIN_TYPE: str = "default"
QUERY_SERVICE_COMPATIBLE_LOGIN_TYPES_BIGQUERY: frozenset[str] = frozenset(
    {BIGQUERY_WORKSPACE_LOGIN_TYPE}
)

# --- Permission Exit Code ---
EXIT_PERMISSION_DENIED: int = 6
# --- Job-timeout Exit Code ---
# Distinct from the general "1" exit code so scripts can tell
# "local --timeout elapsed and we cancelled the remote job" apart
# from "job failed on its own". The retryable-with-longer-timeout
# QUEUE_JOB_TIMEOUT case (kill itself failed) stays at exit 4.
EXIT_JOB_TIMEOUT_TERMINATED: int = 7

# --- Domain Validation Constants ---
VALID_COMPONENT_TYPES: list[str] = ["extractor", "writer", "transformation", "application"]
VALID_STATUSES: list[str] = ["processing", "terminated", "cancelled", "success", "error"]

# --- Query Service ---
QUERY_JOB_POLL_INTERVAL: float = 1.0  # seconds between polls for query job status
QUERY_JOB_MAX_WAIT: float = 120.0  # max seconds to wait for a query job
# Fast inline result path (GET .../results) -- reads the already-computed result
# set as JSON instead of materializing a CSV file via the warehouse UNLOAD path
# (GET .../export). The default path fetches at most QUERY_RESULTS_DEFAULT_LIMIT
# rows, accumulated in pages of QUERY_RESULTS_PAGE_SIZE and trimmed to the limit.
# The endpoint enforces 100 <= pageSize <= 100000, so QUERY_RESULTS_PAGE_SIZE is a
# fixed valid page size -- it is NOT derived from --limit (a small limit would 400).
# Two DISTINCT concepts that happen to share the value 500:
#   DEFAULT_LIMIT = user-facing row cap (the --limit default; freely tunable).
#   PAGE_SIZE     = API wire constraint -- rows per /results request, which the
#                   endpoint requires to be within 100..100000. Independent of
#                   --limit; the service pages by PAGE_SIZE and trims to --limit.
QUERY_RESULTS_DEFAULT_LIMIT: int = 500  # default --limit for `workspace query` fast path
QUERY_RESULTS_PAGE_SIZE: int = 500  # rows per /results page (API requires 100..100000)

# --- Data Science API (data apps) ---
# GET /apps is paginated (default page = 100 items) and mixes workspace
# deployments with data apps, so list_apps() pages with limit/offset until a
# short page (#798). MAX_PAGES only guards against a server that ignores
# ``offset`` (500 * 200 = 100k deployments, far beyond any real project).
DATA_SCIENCE_APPS_PAGE_SIZE: int = 500  # items per GET /apps page
DATA_SCIENCE_APPS_MAX_PAGES: int = 200  # safety cap on pages fetched by list_apps()

# --- Workspace Defaults ---
DEFAULT_WORKSPACE_BACKEND: str = "snowflake"

# --- Sync / Git Workflow ---
KEBOOLA_DIR_NAME: str = ".keboola"
MANIFEST_FILENAME: str = "manifest.json"
BRANCH_MAPPING_FILENAME: str = "branch-mapping.json"
CONFIG_FILENAME: str = "_config.yml"
MANIFEST_VERSION: int = 3
DEFAULT_NAMING_BRANCH: str = "{branch_name}"
DEFAULT_NAMING_CONFIG: str = "{component_type}/{component_id}/{config_name}"
DEFAULT_NAMING_CONFIG_ROW: str = "rows/{config_row_name}"
DEFAULT_NAMING_SCHEDULER: str = "schedules/{config_name}"
DEFAULT_NAMING_SHARED_CODE: str = "_shared/{target_component_id}"
DEFAULT_NAMING_SHARED_CODE_ROW: str = "codes/{config_row_name}"
DEFAULT_NAMING_VARIABLES: str = "variables"
DEFAULT_NAMING_VARIABLES_VALUES: str = "values/{config_row_name}"
DEFAULT_NAMING_DATA_APP: str = "app/{component_id}/{config_name}"
# _config.yml file-format version is independent of the manifest schema version.
# Manifest v3 introduces ManifestConfigRow.metadata (row-level pull hashes) but does
# not change the on-disk YAML shape, so CONFIG_YML_VERSION stays at 2.
CONFIG_YML_VERSION: int = 2
# Shape version of the manifest's ``pull_config_hash``, stored per entry under
# ``metadata.config_hash_version`` (issue #686). Version 2 = SQL transformation
# ``script[]`` normalized to one element per statement. An entry WITHOUT the key
# predates the fix: its stored hash may be the legacy collapsed shape, which
# `sync diff` / `sync pull` accept leniently until the next pull re-stamps it.
CONFIG_HASH_VERSION: int = 2
CONFIG_HASH_VERSION_KEY: str = "config_hash_version"
SANITIZE_NAME_MAX_LENGTH: int = 100
# How many `orphaned` rows `sync diff` / `sync push` print in human mode before
# collapsing the rest into a count. A manifest re-targeted by
# `sync pull --branch` orphans EVERY config at once (issue #649), so the list is
# project-sized; --json always carries all of them.
SYNC_ORPHAN_PREVIEW_LIMIT: int = 10

# --- Sync Pull: Storage & Jobs ---
JOBS_FILENAME: str = "_jobs.jsonl"
STORAGE_DIR_NAME: str = "storage"
STORAGE_BUCKETS_FILENAME: str = "buckets.json"
STORAGE_SAMPLES_DIR_NAME: str = "samples"
DEFAULT_SAMPLE_LIMIT: int = 100
DEFAULT_MAX_SAMPLES: int = 50
ENCRYPTED_COLUMN_PREFIX: str = "#"
ENCRYPTED_COLUMN_MASK: str = "***ENCRYPTED***"
# Read-only snapshots of objects sync does not govern (manifest ``syncSnapshots``):
# table triggers, notification subscriptions, Storage tokens.
SNAPSHOTS_DIR_NAME: str = "snapshots"

# --- Ignored Components ---
# Components that are always excluded from sync operations (pull/push/diff).
# These are managed through separate APIs and have volatile internal state.
# A project may extend this set per working tree via the manifest's
# ``ignoredComponents`` field -- see ``_sync_workspace.effective_ignored_components``.
ALWAYS_IGNORED_COMPONENTS: frozenset[str] = frozenset(
    {
        "keboola.sandboxes",  # Workspaces API; parameters.id is volatile
        # MCP server workspace record: an empty configuration created
        # automatically once per project by the Keboola MCP server. Carries no
        # user-authored state, so syncing it is pure noise in every tree.
        "keboola.mcp-server-tool",
    }
)

# --- Lineage HTML: Mermaid.js from the CDN (issue #271 sec-16) ---
# Every lineage HTML page (`lineage show --format html`, the `lineage server`
# browser and its "Download HTML" file) loads Mermaid.js from jsDelivr. The URL
# names one exact release, and the SRI hash makes the browser refuse a file that
# is different from that release. To upgrade: set the new version, then compute
# the hash of `dist/mermaid.min.js` from the npm tarball of that version
# (`openssl dgst -sha384 -binary mermaid.min.js | base64`) and replace it here.
MERMAID_VERSION: str = "11.17.2"
MERMAID_CDN_URL: str = f"https://cdn.jsdelivr.net/npm/mermaid@{MERMAID_VERSION}/dist/mermaid.min.js"
MERMAID_SRI_HASH: str = "sha384-EOXBFmc3gx5mb+vn0vPvvGqACToJD24hhacX5Yx+8NUUQrHIle/Qi5Bg9o3zKwW2"
MERMAID_SCRIPT_ATTRS: str = (
    f'src="{MERMAID_CDN_URL}" integrity="{MERMAID_SRI_HASH}" crossorigin="anonymous"'
)

# --- Diff Engine ---
DIFF_MAX_DEPTH: int = 3  # max nesting depth for deep_diff detail output
DIFF_MAX_LINES: int = 20  # max number of diff detail lines per config change
ENCRYPTED_PLACEHOLDER: str = "<ENCRYPTED>"  # placeholder for encrypted values during comparison

# --- config update / config row-update --set sibling-path guard (issue #593 Part A) ---
# `--set PATH=VALUE` is documented as editing `configuration.*` only. These
# are the OTHER top-level keys of the Storage API config-detail response
# (`config update`) and config-row response (`config row-update`) -- writing
# through `--set <key>...=<value>` where <key> is one of these used to
# silently land inside `configuration.<key>` instead of touching the real
# field (e.g. `--set 'state.x=y'` created `configuration.state.x`, leaving
# the actual runtime `state` untouched). See `ConfigService.validate_set_paths`.
CONFIG_SET_GUARDED_PREFIXES: frozenset[str] = frozenset(
    {
        "state",
        "rows",
        "name",
        "description",
        "id",
        "version",
        "currentVersion",
        "changeDescription",
        "created",
        "creatorToken",
        "isDeleted",
        "isDisabled",
    }
)

# Per-prefix guidance for the sibling-path guard error message: which real
# tool/flag to use instead of `--set <prefix>...`. A prefix absent from this
# map falls back to a generic "not settable via --set" message.
CONFIG_SET_GUARD_HINTS: dict[str, str] = {
    "state": "`kbagent config state-set`",
    "name": "the `--name` option",
    "description": "the `--description` option",
    "isDisabled": (
        "`config row-update --is-disabled/--is-enabled` (for a row) -- the "
        "config-level isDisabled flag is not settable at all via --set"
    ),
}

# --- Config State (PUT .../state, issue #593) ---
# Storage API caps the serialized `state` request body at 4 MB. Enforced by
# the service layer (ConfigService.set_config_state) before the round-trip --
# the client layer (update_config_state / update_config_row_state) sends the
# body as-is and relies on the caller to have already validated it.
CONFIG_STATE_MAX_BYTES: int = 4 * 1024 * 1024

# --- Programmatic Auth (browser login: PKCE + device authorization) ---
# Keboola Connection issues a "programmatic session": a short-lived access token
# (kbc_at_*) plus a rotating refresh token (kbc_rt_*), used as
# `Authorization: Bearer` + `X-KBC-ProjectId` against Storage and Manage.
# See docs/programmatic-auth-login-plan.md.

AUTH_CLIENT_ID: str = "keboola-cli"

# Sibling state file next to config.json. Session metadata AND the tokens live
# here in cleartext at 0600 -- the same posture as the static Storage tokens
# already in config.json (deliberate RFC deviation, plan section 4.2).
AUTH_STATE_FILENAME: str = "auth.json"
AUTH_STATE_LOCK_FILENAME: str = "auth.json.lock"
AUTH_STATE_VERSION: int = 1

# Sentinel written into ProjectConfig.token for a session-registered project.
# Keeps config.json's schema (and CURRENT_CONFIG_VERSION) unchanged so older
# kbagent builds still load the file.
SESSION_TOKEN_PREFIX: str = "kbc-session://"

# Server endpoints, relative to the stack base URL.
# Password-grant login (since 0.81.0) -- the CI-safe, unattended alternative
# to the browser-only PKCE/device flows. See AuthService.login_password.
AUTH_LOGIN_PATH: str = "/v1/auth/login"
AUTH_MFA_PATH: str = "/v1/auth/mfa"
AUTH_PKCE_AUTHORIZE_PATH: str = "/admin/auth/pkce/authorize"
AUTH_PKCE_TOKEN_PATH: str = "/v1/auth/pkce/token"
AUTH_DEVICE_PATH: str = "/v1/auth/device"
AUTH_DEVICE_TOKEN_PATH: str = "/v1/auth/device/token"
AUTH_TOKEN_REFRESH_PATH: str = "/v1/auth/token/refresh"
AUTH_TOKEN_INTROSPECT_PATH: str = "/v1/auth/token/introspect"
AUTH_TOKEN_REVOKE_PATH: str = "/v1/auth/token/revoke"
# Session management by id -- DELETE {AUTH_SESSIONS_PATH}/{session_id} kills a
# specific server session (used to retry a recorded orphan during logout,
# which only ever has a session id on hand, never that session's refresh
# token -- see plan review B-1/B-2).
AUTH_SESSIONS_PATH: str = "/v1/auth/sessions"

# Agent provisioning (DMD-1940): create a brand-new Keboola project from a
# machine with no Keboola identity at all. Unauthenticated POST -- the request
# itself is the credential -- answering a project-pinned, Manage-less
# programmatic session (the same AT/RT pair every other flow here produces)
# plus a single-use `confirmUrl` a human opens to take ownership. Gated by the
# stack feature `agent-provisioning`; a stack without it answers 404.
#
# Lives under /manage, not /v1/auth, because the public surface is named
# "programmatic projects" while the internal feature kept the shipped
# `agent-provisioning` name (keboola/connection#8081).
AGENT_PROVISIONING_PATH: str = "/manage/programmatic-projects"

# `--sync-backend-init` holds the provisioning request open until the stack has
# finished initializing the storage backend, which routinely outlasts the
# client default read timeout (30 s). Timing out there is the WORST outcome
# this command has -- the project was created, the response was lost, and the
# confirm link with it -- so the synchronous variant gets its own budget.
# Connect/write/pool stay short: only the wait for the body is long.
AGENT_PROVISIONING_SYNC_TIMEOUT: httpx.Timeout = httpx.Timeout(
    connect=10.0, read=300.0, write=10.0, pool=5.0
)

AUTH_DEVICE_DEFAULT_INTERVAL: int = 5  # RFC 8628 default poll interval (s)
AUTH_DEVICE_MAX_INTERVAL: int = 60  # cap after repeated slow_down
AUTH_DEVICE_SLOW_DOWN_INCREMENT: int = 5  # bump when the server sends no interval

# Refresh the access token this many seconds BEFORE it expires, so a request
# never starts with a token that dies mid-flight.
AUTH_REFRESH_MARGIN: int = 120
# Cross-process advisory lock (filelock) acquisition timeout for auth.json.
AUTH_LOCK_TIMEOUT: float = 30.0

# Timeout for the token-refresh request alone. Tighter than DEFAULT_TIMEOUT on
# every phase: a refresh that takes longer than this is useless anyway.
AUTH_REFRESH_TIMEOUT: httpx.Timeout = httpx.Timeout(connect=5.0, read=5.0, write=2.0, pool=2.0)
# Hard ceiling on the wall clock a whole refresh call may take, ENFORCED by
# `SessionTokenProvider._refresh_within_budget` around the call rather than
# inferred from AUTH_REFRESH_TIMEOUT: httpx applies `read` and `write` per I/O
# operation, not per request, and exposes no total-duration option, so a server
# that trickles a response one chunk at a time stays inside those per-phase
# deadlines indefinitely. The value is the sum of the phases -- the lowest
# ceiling that cannot fire before a single attempt has had each of its own
# chances. It bounds the call, not each attempt: `AuthClient.refresh` stays
# outside `BaseHttpClient`'s retry loop, and its one narrow replay (a rotation
# deadlock, see AUTH_REFRESH_CONTENTION_RETRIES) shares this budget rather than
# extending it, so a replay that no longer fits is abandoned like any other
# overrun and left to the next command.
AUTH_REFRESH_MAX_WALL_CLOCK: float = sum(
    phase
    for phase in (
        AUTH_REFRESH_TIMEOUT.connect,
        AUTH_REFRESH_TIMEOUT.read,
        AUTH_REFRESH_TIMEOUT.write,
        AUTH_REFRESH_TIMEOUT.pool,
    )
    if phase is not None
)

# The one refresh failure that is safe to retry in place. A rotation that
# deadlocks on `bi_programmaticSessions` / `bi_manageTokens` is rolled back
# whole, so nothing rotated and the submitted token is still the session's
# CURRENT one -- re-presenting it is an ordinary refresh, not the replay a retry
# normally would be. The server says so itself: it answers `503` with this string
# code and a `Retry-After`, and its own documentation asks the client to replay
# the request. Identified by the code rather than by the status alone, because a
# plain 503 (proxy, load shedding) carries no such proof.
#
# The body key varies with the serializer in front of the endpoint (`code`,
# `stringCode`, or nested `exception.code`), so readers must try all three.
AUTH_REFRESH_CONTENTION_STRING_CODE: str = "auth.token.refreshContention"
# One retry only. Deadlock contention that survives a second attempt is not
# transient any more, and the caller's own retry -- the next command, with the
# token still current -- is a better place for it than a lease held longer.
AUTH_REFRESH_CONTENTION_RETRIES: int = 1
# `Retry-After` is honoured but clamped: the retry runs inside
# `AUTH_REFRESH_MAX_WALL_CLOCK`, so a server asking for longer than this would
# only get the attempt abandoned mid-sleep. Anything above the clamp is better
# served by the next command than by stalling this one.
AUTH_REFRESH_CONTENTION_MAX_DELAY: float = 2.0
# Used when the header is absent or unparseable. Mirrors the server's own
# `DEADLOCK_RETRY_AFTER_SECONDS`, which is what it sends in practice.
AUTH_REFRESH_CONTENTION_DEFAULT_DELAY: float = 1.0

# Refresh-lease parameters. The lease -- not the file lock -- is what keeps two
# requests from presenting the same refresh token at once, which is the shape
# that triggers server-side family revocation. `auth.json.lock` is therefore
# held only for local reads and writes, never across the network call.
#
# TTL covers one whole attempt, so it must not expire while the holder is still
# legitimately working.
AUTH_REFRESH_LEASE_TTL: float = AUTH_REFRESH_MAX_WALL_CLOCK + 2.0
# When the ceiling fires, the request may still be in flight and its token still
# live on the wire, so the lease is EXTENDED rather than released -- but only
# briefly, as an anti-stampede pause, NOT to outlast the server's grace window.
#
# Waiting out that window is the one thing this value must not do. The server
# opens its refresh transaction with `SELECT ... FOR UPDATE` on the session row,
# so a second presentation of the same token blocks until the first commits and
# is then answered from the rotation cache -- an idempotent replay, whichever
# request lands first. What it does not forgive is a presentation after the
# window closes, and the window is measured from the instant the SERVER rotated,
# not from the instant we gave up. Every second spent here is therefore taken
# from a budget we cannot see: the window is a stack-side setting
# (`PROGRAMMATIC_AUTH_GRACE_PERIOD_SECONDS`, default 30 s, floor 1 s) reported on
# no response, and a replay is served from cache without restarting it. Retrying
# promptly is what gives the recovery its best chance under an unknown window.
#
# It is not a guarantee, and the limit is worth naming: the earliest a retry can
# land is AUTH_REFRESH_MAX_WALL_CLOCK plus this pause, so recovery from an
# abandoned refresh is only reliable on a stack whose window comfortably exceeds
# that sum. Below it the retry arrives past the window and the user re-logs in.
# No value here can close that gap -- the ceiling alone already exceeds the
# documented floor, and it fires before we know there is anything to retry -- so
# the remedy for a stack that shrinks its window is a shorter ceiling, not a
# shorter pause.
AUTH_REFRESH_ABANDON_GRACE: float = 3.0
# How long a caller that lost the lease waits for the holder's rotated pair
# before giving up. Not bounded by AUTH_LOCK_TIMEOUT -- a waiter holds no file
# lock -- but must exceed AUTH_REFRESH_LEASE_TTL so a normal attempt is awaited
# to completion instead of being reported as contention.
AUTH_REFRESH_WAIT_TIMEOUT: float = AUTH_REFRESH_LEASE_TTL + 4.0
AUTH_REFRESH_POLL_INTERVAL: float = 0.2
# A lease crosses process boundaries, so its expiry has to be a wall-clock
# instant -- and the clock that wrote it may have been wrong. An expiry further
# out than any TTL this code ever grants cannot have come from a correct clock, so
# a reader treats it as unusable rather than honouring it: otherwise a claim
# written by a host whose clock ran an hour fast would lock every later process
# out of the stack for that hour, with no recovery short of logging out. Twice
# the longest grant, to leave room for ordinary clock jitter -- taken over both
# TTLs, because a horizon below either of them would reject the very claims this
# code writes and wedge the stack in the opposite direction.
AUTH_REFRESH_LEASE_MAX_HORIZON: float = max(AUTH_REFRESH_LEASE_TTL, AUTH_REFRESH_ABANDON_GRACE) * 2

# The backend closes the PKCE callback window at
# AUTH_PKCE_CALLBACK_TIMEOUT_SECONDS = 120; wait slightly less so we never sit
# waiting for a callback the server can no longer deliver. Tracks the backend value.
AUTH_CALLBACK_TIMEOUT: float = 115.0

# CSPRNG sizes: token_urlsafe(48) -> 64 chars (384 bit), inside RFC 7636's
# 43..128 range; state gets 256 bit.
AUTH_PKCE_VERIFIER_BYTES: int = 48
AUTH_PKCE_STATE_BYTES: int = 32

# Token value prefixes, used only for masking/validation -- never for auth logic.
AUTH_ACCESS_TOKEN_PREFIX: str = "kbc_at_"
AUTH_REFRESH_TOKEN_PREFIX: str = "kbc_rt_"

# --- Components whose configurationSchema describes the configuration ROOT ---
# For almost every component the AI Service `configurationSchema` describes the
# CONTENTS of `configuration.parameters` (issue #587). Conditional flows are the
# exception: `phases` / `tasks` ARE the configuration root and the schema
# describes that root, so their body must be validated whole. Keying that
# exemption on the component -- rather than on "the body happens to carry no
# `parameters` key" -- is what stops a body that merely FORGOT the wrapper from
# validating clean and being created broken (issue #605).
ROOT_LEVEL_CONFIG_COMPONENTS: frozenset[str] = frozenset(
    {
        "keboola.flow",
        "keboola.orchestrator",  # legacy flows; kbagent cannot write them, but reads share this path
    }
)

# --- Components whose runs can be started by triggers invisible to `schedule list` ---
# A flow/orchestration run with no matching cron schedule is NOT necessarily
# manual: table triggers (Storage `/v2/storage/triggers`) and cross-project
# trigger-queue configs also start them, and neither is a `keboola.scheduler`
# config (issue #714). `job detail` uses this set to attach a trigger_hint
# pointing at `flow triggers` instead of letting the investigation dead-end.
ORCHESTRATION_JOB_COMPONENTS: frozenset[str] = frozenset(
    {
        "keboola.flow",
        "keboola.orchestrator",
    }
)

# Legacy metadata key of a configuration's UI folder. The Storage API now has a
# ``folder`` field on the configuration itself (DMD-2348), which is what kbagent
# reads and writes. The key survives only as the name the sync manifest stores
# the folder under (existing trees and scaffolds use it). Never write it to the
# metadata API.
FOLDER_METADATA_KEY: str = "KBC.configuration.folderName"


# ---------------------------------------------------------------------------
# PR-mode Drift PRs (`sync drift` / `reconcile` / `drift-merge`, #1065)
# ---------------------------------------------------------------------------

# GitHub label, branch prefix and commit prefix of a Drift PR; `sync report`
# (#1068) counts drift by the same three conventions.
DRIFT_LABEL: str = "kbagent-drift"
# The label a reviewer adds to a Drift PR to REJECT it (#1065 W16): only a Drift
# PR closed without a merge AND carrying this label is reconciled. A plain close
# changes nothing in Keboola.
DRIFT_REJECT_LABEL: str = "kbagent-reject"
DRIFT_BRANCH_PREFIX: str = "kbagent-drift/"
DRIFT_COMMIT_PREFIX: str = "drift:"
# A change this many minutes or more after the previous one starts a new cascade.
DRIFT_DEFAULT_GAP_MINUTES: int = 60
DRIFT_MAX_GAP_MINUTES: int = 10080
# Rows kept in a Drift PR block and body: GitHub caps a body at 65536 characters.
DRIFT_MAX_CHANGE_ROWS: int = 200
DRIFT_MAX_DESCRIPTION_CHARS: int = 200
DRIFT_MAX_TITLE_AUTHORS: int = 3
# Open Drift PRs one `gh pr list` reads; reaching it is a warning.
DRIFT_GH_PR_LIMIT: int = 200
# Seconds one git or gh command may take.
DRIFT_COMMAND_TIMEOUT: int = 120
# Drift branches without a PR that one run inspects (a fetch and a gh call each).
DRIFT_MAX_ORPHAN_BRANCHES: int = 50
# Configuration versions read per drifted config (newest first).
DRIFT_VERSION_PAGE_SIZE: int = 100
# Apply receipts (#1065, W14). The record Keboola keeps of the last apply is one
# branch metadata value; Storage refuses a value over 65535 characters
# (keboola/connection MetadataConstraint::METADATA_VALUE_MAX_LENGTH). The record
# is serialized ASCII-only and cut to fit well below it.
APPLY_RECORD_KEY: str = "KBC.kbagent.applyReceipt"
APPLY_RECORD_MAX_CHARS: int = 60000
APPLY_RECORD_MAX_ITEMS: int = 200
APPLY_DESCRIPTION_MAX_CHARS: int = 1000
# `sync receipt prs` (#1065 E2E D2): `gh pr view` can fail or answer without an
# author right after a merge; it is tried this many times, pausing
# attempt x this many seconds, before the GitHub API and the merge commit.
RECEIPT_PR_VIEW_ATTEMPTS: int = 3
RECEIPT_PR_VIEW_BACKOFF_SECONDS: float = 2.0
# `sync recover` adopts by name only objects created after the apply started,
# minus this margin: Keboola's `created` has second precision and comes from the
# server clock, the start time from the runner's (clock skew).
APPLY_RECOVER_CLOCK_MARGIN_SECONDS: int = 600
# Replaces a plaintext `#` value pulled from production in a Drift PR. `sync diff` and
# `sync push` treat a file that still holds it as invalid (SYNC_LOCAL_FILE_INVALID).
DRIFT_MASK_PLACEHOLDER: str = "***PLAINTEXT-SECRET-MASKED-BY-KBAGENT-DRIFT***"

# --- PR-mode project marker (#1065 W17) ---
# Storage branch metadata key (default branch) that `sync init --pr-mode` writes:
# it tells every kbagent write path, wherever it runs, that the project is in PR mode.
PR_MODE_MARKER_KEY: str = "KBC.kbagent.prMode"
# The marker key of the 1.5.0 betas, before the rename to PR mode. Nothing reads
# it: `sync init --pr-mode` / `--no-pr-mode` delete a leftover entry, and
# `sync doctor` warns while it is there.
LEGACY_PR_MODE_MARKER_KEY: str = "KBC.kbagent.codeFirst"
# The marker read is one GET with this budget and no retry: a slow or failing
# read never holds up a write (or a `kbagent serve` request) for long.
PR_MODE_MARKER_TIMEOUT: httpx.Timeout = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)
# How long a process keeps a marker read (a CLI command reads it at most once;
# `kbagent serve` re-reads it after this many seconds, so turning it off is seen).
PR_MODE_MARKER_CACHE_SECONDS: float = 300.0
# A FAILED read is kept only this long: a Storage blip must not switch the
# guard off for five minutes.
PR_MODE_MARKER_FAILURE_CACHE_SECONDS: float = 30.0
# `sync preview` (#1065 W24): a pull request's tree run in a Keboola dev branch.
# The dev branch of PR N is named PREVIEW_BRANCH_PREFIX + N.
PREVIEW_BRANCH_PREFIX: str = "kbagent-pr-"
# Seconds all preview jobs together may take. A job still running then keeps
# running (it is never killed) and the jobs after it are not started.
PREVIEW_DEFAULT_TIMEOUT_SECONDS: int = 1800
# With fewer seconds left than this, the next preview job is not started.
PREVIEW_MIN_JOB_SECONDS: int = 10
# Page size (the Queue API maximum) and page cap of the running-job check of a
# preview branch. The search has no branch filter, so every active job is read;
# more pages than the cap = the check is incomplete and the branch counts as busy.
PREVIEW_JOB_PAGE_SIZE: int = 500
PREVIEW_JOB_MAX_PAGES: int = 40
# Job statuses that mean "still running" for the busy check (terminating too).
PREVIEW_ACTIVE_JOB_STATUSES: tuple[str, ...] = ("created", "waiting", "processing", "terminating")
# At most this many jobs per preview; the rest are listed as skipped with a warning.
PREVIEW_MAX_JOBS: int = 20
# First word of the description kbagent stamps on a preview branch it creates:
# `kbagent-preview {"repo": ..., "pr": N}`. Only a branch with this repository's
# stamp for that PR is ever deleted.
PREVIEW_BRANCH_STAMP: str = "kbagent-preview"

# How long `kbagent serve` keeps one read of the PR-mode team view
# (`GET /pr-mode/overview`, #1065 D9): its GitHub and Keboola reads take
# several seconds, so a page switch must not repeat them. `?refresh=true`
# reads again; the payload's `as_of` says how old the data is.
PR_MODE_TEAM_VIEW_CACHE_SECONDS: float = 300.0
