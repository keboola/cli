"""Keboola Scheduler Service API client with retry, timeouts, and token masking.

This module communicates with the Keboola Scheduler Service, which registers
cron triggers for ``keboola.scheduler`` Storage configurations. Writing the
Storage config alone is not enough -- the service must be told to (re)load it
via ``POST /schedules`` before the cron trigger fires. Derives the Scheduler
Service URL from the Storage API stack URL by replacing 'connection.' with
'scheduler.' in the hostname.

Inherits shared retry/error logic from BaseHttpClient.
"""

import logging
from typing import Any, Self
from urllib.parse import quote

import httpx

from .http_base import BaseHttpClient

logger = logging.getLogger(__name__)


class SchedulerClient(BaseHttpClient):
    """HTTP client for the Keboola Scheduler Service API.

    Provides schedule activation (register/refresh a ``keboola.scheduler``
    config with the service) and removal of the service-side registration,
    with built-in retry logic (exponential backoff for 429/5xx), timeouts,
    and automatic token masking in error messages.

    Inherits _do_request() and _raise_api_error() from BaseHttpClient.
    """

    def __init__(self, stack_url: str, token: str, *, http_auth: httpx.Auth | None = None) -> None:
        self._stack_url = stack_url.rstrip("/")
        scheduler_base_url = self._derive_service_url(self._stack_url, "scheduler")
        headers: dict[str, str] = {}
        if http_auth is None:
            headers["X-StorageApi-Token"] = token
        # See ManageClient: with bearer auth active the static header must not be
        # sent; BearerAuth stamps Authorization + X-KBC-ProjectId per request.
        super().__init__(
            base_url=scheduler_base_url,
            token=token,
            headers=headers,
            http_auth=http_auth,
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def list_schedule_states(self) -> dict[str, str]:
        """Read live registrations, keyed by Storage scheduler configuration ID."""
        response = self._do_request("GET", "/schedules")
        schedules = response.json()
        if not isinstance(schedules, list):
            raise ValueError("Expected a list of Scheduler Service registrations")
        states: dict[str, str] = {}
        for item in schedules:
            if not isinstance(item, dict) or not isinstance(
                item.get("configurationId"), (int, str)
            ):
                raise ValueError("Scheduler Service registration has no configuration ID")
            schedule = item.get("schedule")
            state = schedule.get("state") if isinstance(schedule, dict) else None
            config_id = str(item["configurationId"])
            states[config_id] = state if state in ("enabled", "disabled") else "unknown"
        return states

    def activate_schedule(self, configuration_id: str) -> dict[str, Any]:
        """Register (or refresh) a schedule with the Scheduler Service.

        The service loads the referenced config and applies its current
        state; the operation is idempotent.

        Args:
            configuration_id: ID of the ``keboola.scheduler`` Storage
                configuration (not the target flow ID).

        Returns:
            Dict with the registered schedule as returned by the service.

        Raises:
            KeboolaApiError: On API errors (403 when the token lacks the
                schedule-activation privilege, etc.).
        """
        payload = {"configurationId": configuration_id}
        response = self._do_request("POST", "/schedules", json=payload)
        return response.json()

    def remove_schedule(self, configuration_id: str) -> None:
        """Deregister a schedule from the Scheduler Service.

        The Storage configuration itself is untouched.

        Args:
            configuration_id: ID of the ``keboola.scheduler`` Storage
                configuration.

        Raises:
            KeboolaApiError: On API errors (404 when the service has no
                registration for this configuration, etc.).
        """
        encoded_id = quote(configuration_id, safe="")
        self._do_request("DELETE", f"/configurations/{encoded_id}")
