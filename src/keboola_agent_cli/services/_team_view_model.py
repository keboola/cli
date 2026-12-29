"""Pure assembly of the PR-mode team view (#1065, D9): changes, attention, people, controls.

No I/O here: :class:`TeamInputs` carries what the service read (GitHub, git,
receipts, ``sync report``, ``sync doctor``, ``OWNERS.yml``), and the functions
below join them. Kept pure so every rule is unit-tested without ``gh``.

Owner decisions this module implements (PRD D9, 2026-12-03):

- WHO works on WHAT and how it turned out; effort is never measured (no
  hours, lines or commit counts per person), no composite score, no rank.
- Every number links to the pull requests, runs or receipts behind it.
- A job that failed after a change is a *possible link*, never blame.
- A source that could not be read, or a control that is not running, is
  ``unknown`` -- never ``ok``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..sync import apply_receipt as receipts
from ..sync.owners import Owners, TreeConfigRef
from ._change_actor import attribution
from ._change_status import apply_needs_recovery, receipt_summary
from ._sync_report_sources import parse_time
from ._team_view_github import GhResult, last_run

# An apply normally starts within minutes of the merge; until then a merged
# change is `pending`, after it `not_applied`.
APPLY_GRACE = timedelta(hours=1)
# A pull request waiting this long for a review needs attention.
REVIEW_WAIT = timedelta(days=2)
# The drift workflow is late when its last run is older than this (hourly
# cron: 3 hours; any other schedule: a day and two hours).
DRIFT_LATE_HOURLY = timedelta(hours=3)
DRIFT_LATE_OTHER = timedelta(hours=26)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# `sync drift` writes the email with a zero-width space after the `@` so
# GitHub does not turn it into a mention.
_INVISIBLE = dict.fromkeys(map(ord, "\u200b‌‍﻿"), None)
HIGH, MEDIUM, LOW = "high", "medium", "low"
OK, WARN, FAIL, UNKNOWN = "ok", "warn", "fail", "unknown"


@dataclass
class TeamInputs:
    """Everything the service read for one team view.

    Attributes:
        now: The time of the read (UTC).
        since: Start of the period.
        prs: Normalized pull requests (``_team_view_github.normalize_pr``).
        prs_reason: Why the pull requests are unknown, or None.
        apply_runs: Runs of ``kbagent-apply.yml``.
        drift_runs: Runs of ``kbagent-drift.yml``.
        drift_hourly: The drift workflow's cron specifies an hourly schedule.
        receipts: ``(file name, receipt)`` of the local tree, oldest first.
        report: ``sync report`` data for the period, or None.
        report_reason: Why it is None.
        doctor: ``sync doctor`` data, or None.
        doctor_reason: Why it is None.
        owners: Parsed ``OWNERS.yml``, or None.
        owners_reason: Why it is None ("" when there simply is none).
        tree_configs: Configurations of the production tree.
        identities: Lower-case email -> GitHub login (from merge commits).
        ui_base: ``https://<stack>/admin/projects/<id>``, or None.
        apply_record: Summary of the Keboola record of the last apply, or None.
        apply_record_reason: Why it is None (not read, not there).
    """

    now: datetime
    since: datetime
    prs: list[dict[str, Any]] = field(default_factory=list)
    prs_reason: str | None = None
    apply_runs: GhResult = field(default_factory=GhResult)
    drift_runs: GhResult = field(default_factory=GhResult)
    drift_hourly: bool = True
    receipts: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    report: dict[str, Any] | None = None
    report_reason: str | None = None
    doctor: dict[str, Any] | None = None
    doctor_reason: str | None = None
    owners: Owners | None = None
    owners_reason: str = ""
    tree_configs: list[TreeConfigRef] = field(default_factory=list)
    identities: dict[str, str] = field(default_factory=dict)
    ui_base: str | None = None
    apply_record: dict[str, Any] | None = None
    apply_record_reason: str | None = None


def _age_days(when: datetime | None, now: datetime) -> float | None:
    return round((now - when).total_seconds() / 86400, 1) if when else None


def email_login(text: str | None, identities: dict[str, str]) -> str | None:
    """The login of the first email in ``text`` (``Name <a@b>`` or a title), else the email."""
    logins = email_logins(text, identities)
    return logins[0] if logins else None


def email_logins(text: str | None, identities: dict[str, str]) -> list[str]:
    """The logins of every email in ``text``, in order, each once; an unknown email stays an email.

    A Drift PR title names all its authors (``by a@x, b@y``); a name cut off
    as ``+N more`` is not guessed.
    """
    found: list[str] = []
    for match in _EMAIL.finditer((text or "").translate(_INVISIBLE)):
        email = match.group(0).lower()
        login = identities.get(email, email)
        if login not in found:
            found.append(login)
    return found


# --------------------------------------------------------------------------- #
# Changes: PR -> apply receipt -> config versions -> jobs
# --------------------------------------------------------------------------- #


def _receipts_by_pr(inputs: TeamInputs) -> dict[int, tuple[str, dict[str, Any]]]:
    """The newest receipt that includes each PR."""
    found: dict[int, tuple[str, dict[str, Any]]] = {}
    for name, receipt in inputs.receipts:
        for number in receipt.get("included_prs") or []:
            if isinstance(number, int):
                found[number] = (name, receipt)
    return found


def _runs_by_sha(runs: GhResult) -> dict[str, dict[str, Any]]:
    by_sha: dict[str, dict[str, Any]] = {}
    for run in sorted(runs.items, key=lambda r: str(r.get("createdAt") or "")):
        if run.get("headSha"):
            by_sha[str(run["headSha"])] = run
    return by_sha


def _config_url(ui_base: str | None, component_id: str, config_id: str) -> str | None:
    if not ui_base or not component_id or not config_id:
        return None
    return f"{ui_base}/components/{component_id}/{config_id}"


def _versions(receipt: dict[str, Any], inputs: TeamInputs) -> list[dict[str, Any]]:
    rows = []
    for cfg in receipt.get("configs") or []:
        if not isinstance(cfg, dict):
            continue
        component, config = str(cfg.get("component_id") or ""), str(cfg.get("config_id") or "")
        path = str(cfg.get("path") or "")
        owner = inputs.owners.owner_of(component, path) if inputs.owners else None
        rows.append(
            {
                "component_id": component,
                "config_id": config,
                "path": path,
                "change_type": cfg.get("change_type"),
                "version_before": cfg.get("version_before"),
                "version": cfg.get("version"),
                "error": cfg.get("error") or None,
                "team": owner.team if owner else None,
                "service": owner.service if owner else None,
                "url": _config_url(inputs.ui_base, component, config),
            }
        )
    return rows


def _apply(pr: dict[str, Any], inputs: TeamInputs, by_pr: Any, runs: Any) -> dict[str, Any] | None:
    """How the merge of ``pr`` reached Keboola; None for a PR that is not merged."""
    if pr.get("state") != "MERGED":
        return None
    found = by_pr.get(pr.get("number"))
    if found:
        name, receipt = found
        summary = receipt_summary(f".keboola/receipts/{name}", receipt)
        run = runs.get(str(receipt.get("source_sha") or ""))
        return {
            "status": receipt.get("status") or UNKNOWN,
            "receipt": name,
            # `receipt` (a file in .keboola/receipts) or `keboola_record` (the
            # record Keboola keeps of the last apply; no file for a no-op apply).
            "source": receipt.get("source") or "receipt",
            # A no-op apply (nothing to push) commits no receipt file; Keboola's
            # record still says it ran and ended `ok`.
            "no_op": bool(receipt.get("no_op")),
            "coalesced_with": [n for n in summary["included_prs"] if n != pr.get("number")],
            "finished_at": receipt.get("finished_at"),
            "state_persisted": receipt.get("state_persisted"),
            "recovery_required": apply_needs_recovery(summary),
            "errors": summary["errors"],
            "run_url": run.get("url") if run else None,
            "configs": _versions(receipt, inputs),
        }
    run = runs.get(str(pr.get("merge_sha") or ""))
    base: dict[str, Any] = {
        "receipt": None,
        "configs": [],
        "run_url": run.get("url") if run else None,
    }
    if run:
        conclusion = str(run.get("conclusion") or "").lower()
        if run.get("status") != "completed":
            return {**base, "status": "running"}
        if conclusion == "success":
            # The apply ran and wrote no receipt: nothing to push, or a run
            # from before receipts existed.
            return {**base, "status": "no_receipt"}
        return {**base, "status": "run_failed"}
    merged = parse_time(pr.get("merged_at"))
    if merged and inputs.now - merged < APPLY_GRACE:
        return {**base, "status": "pending"}
    if pr.get("kind") != "change":
        return {**base, "status": "not_applicable"}
    # Without the full run history a missing run proves nothing: the apply
    # (a no-op one leaves no receipt) may be among the runs not read.
    if inputs.apply_runs.unavailable_reason or inputs.apply_runs.limit_reached:
        return {**base, "status": UNKNOWN}
    return {**base, "status": "not_applied"}


def _jobs_by_pr(inputs: TeamInputs) -> dict[int, list[dict[str, Any]]]:
    jobs: dict[int, list[dict[str, Any]]] = {}
    failures = (inputs.report or {}).get("failures") or {}
    for job in failures.get("jobs") or []:
        numbers = job.get("prs") or ([job["pr"]] if job.get("pr") else [])
        url = f"{inputs.ui_base}/queue/{job.get('job_id')}" if inputs.ui_base else None
        entry = {
            "job_id": job.get("job_id"),
            "component_id": job.get("component_id"),
            "config_id": job.get("config_id"),
            "config_version": job.get("config_version"),
            "created": job.get("created"),
            "message": job.get("message"),
            "url": url,
            "possible_link": True,
        }
        for number in numbers:
            jobs.setdefault(int(number), []).append(entry)
    return jobs


def in_period(pr: dict[str, Any], since: datetime) -> bool:
    """Open now, or created, merged or closed in the period."""
    if pr.get("state") == "OPEN":
        return True
    return any(
        (when := parse_time(pr.get(key))) is not None and when >= since
        for key in ("created_at", "merged_at", "closed_at")
    )


def build_changes(inputs: TeamInputs) -> list[dict[str, Any]]:
    """The PRs of the period, newest first, each joined to its apply, versions and jobs."""
    by_pr, runs, jobs = (
        _receipts_by_pr(inputs),
        _runs_by_sha(inputs.apply_runs),
        _jobs_by_pr(inputs),
    )
    changes = []
    for pr in inputs.prs:
        if not in_period(pr, inputs.since):
            continue
        apply = _apply(pr, inputs, by_pr, runs)
        configs = (apply or {}).get("configs") or []
        change = {
            **pr,
            "actor": pr.get("actor") or attribution(str(pr.get("title") or "")),
            "age_days": _age_days(parse_time(pr.get("created_at")), inputs.now),
            "apply": apply,
            "teams": sorted({c["team"] for c in configs if c.get("team")}),
            "services": sorted({c["service"] for c in configs if c.get("service")}),
            "jobs_after": jobs.get(int(pr.get("number") or 0), []),
            # A Drift PR names who changed Keboola outside git.
            "ui_changed_by": email_logins(pr["title"], inputs.identities)
            if pr.get("kind") == "drift"
            else [],
        }
        changes.append(change)
    epoch = inputs.since - timedelta(days=36500)

    def newest(change: dict[str, Any]) -> datetime:
        keys = ("merged_at", "closed_at", "created_at")
        return max((parse_time(change.get(k)) or epoch for k in keys), default=epoch)

    return sorted(changes, key=newest, reverse=True)


# --------------------------------------------------------------------------- #
# Needs attention: work items, not people
# --------------------------------------------------------------------------- #


def _item(kind: str, severity: str, title: str, **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "severity": severity, "title": title, "links": [], "people": [], **extra}


def _pr_link(change: dict[str, Any]) -> dict[str, Any]:
    return {"label": f"PR #{change['number']}", "url": change.get("url")}


def _attention_for_change(change: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    people = [p for p in [change.get("author")] if p]
    common = {"pr": change["number"], "people": people, "age_days": change.get("age_days")}
    apply = change.get("apply") or {}
    links = [_pr_link(change)]
    if apply.get("run_url"):
        links.append({"label": "apply run", "url": apply["run_url"]})
    status = apply.get("status")
    if apply.get("recovery_required"):
        items.append(
            _item("apply_recovery_required", HIGH, f"Apply of PR #{change['number']} needs recovery "
                  "(APPLY_RECOVERY_REQUIRED): the next apply refuses until 'kbagent sync recover' runs",
                  **common, links=links)
        )  # fmt: skip
    elif status in (receipts.STATUS_PARTIAL, receipts.STATUS_FAILED, "run_failed"):
        items.append(
            _item("apply_failed", HIGH, f"Apply of PR #{change['number']} ended '{status}'",
                  **common, links=links)
        )  # fmt: skip
    elif status == "not_applied":
        items.append(
            _item("merged_not_applied", HIGH, f"PR #{change['number']} merged but not applied to Keboola",
                  **common, links=links)
        )  # fmt: skip
    for job in change.get("jobs_after") or []:
        items.append(
            _item("job_failed_after_change", MEDIUM,
                  f"Job {job['job_id']} failed on a version from PR #{change['number']} (possible link)",
                  **common, links=[*links[:1], {"label": f"job {job['job_id']}", "url": job.get("url")}])
        )  # fmt: skip
    if change.get("state") != "OPEN":
        return items
    if change.get("kind") == "drift":
        items.append(
            _item("open_drift_pr", MEDIUM, f"Drift PR #{change['number']} open: {change['title']}",
                  **{**common, "people": list(change.get("ui_changed_by") or [])}, links=links)
        )  # fmt: skip
        return items
    if change.get("checks") == "failing":
        items.append(
            _item("failed_checks", MEDIUM, f"PR #{change['number']} has failing checks", **common, links=links)
        )  # fmt: skip
    created = parse_time(change.get("created_at"))
    waiting = change.get("review_decision") != "APPROVED" and not change.get("draft")
    if waiting and created and now - created > REVIEW_WAIT:
        reviewers = change.get("review_requests") or []
        items.append(
            _item("waiting_for_review", MEDIUM,
                  f"PR #{change['number']} waits for a review ({change['age_days']} days)"
                  + (f"; requested: {', '.join(reviewers)}" if reviewers else "; no reviewer requested"),
                  **common, links=links)
        )  # fmt: skip
    return items


def direct_writes_entries(
    inputs: TeamInputs, changes: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Direct writes of the period, each with the first PR opened after it (follow-up)."""
    entries = []
    opened = sorted(
        ((parse_time(c.get("created_at")), c) for c in changes if c.get("created_at")),
        key=lambda pair: pair[0] or inputs.since,
    )
    for entry in ((inputs.report or {}).get("direct_writes") or {}).get("entries") or []:
        when = parse_time(entry.get("time"))
        follow = next((c for t, c in opened if when and t and t >= when), None)
        entries.append(
            {
                **entry,
                "login": email_login(entry.get("user"), inputs.identities),
                "follow_up_pr": follow["number"] if follow else None,
                "follow_up_url": follow.get("url") if follow else None,
            }
        )
    return entries


def unowned_configs(inputs: TeamInputs) -> list[dict[str, Any]] | None:
    """Production-tree configs no ``OWNERS.yml`` rule owns; None without an owners file."""
    if inputs.owners is None:
        return None
    return [
        {"component_id": c.component_id, "path": c.path}
        for c in inputs.tree_configs
        if inputs.owners.owner_of(c.component_id, c.path) is None
    ]


_ORDER = {HIGH: 0, MEDIUM: 1, LOW: 2}


def build_attention(
    inputs: TeamInputs, changes: list[dict[str, Any]], glass: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Work items that need someone, most urgent first (severity, then age)."""
    items = [item for change in changes for item in _attention_for_change(change, inputs.now)]
    record = inputs.apply_record
    if record and apply_needs_recovery(record):
        items.append(
            _item("apply_recovery_required", HIGH,
                  "Keboola's record of the last apply says it did not finish "
                  "(APPLY_RECOVERY_REQUIRED): run 'kbagent sync recover'",
                  age_days=_age_days(parse_time(record.get("finished_at")), inputs.now))
        )  # fmt: skip
    for entry in glass:
        if entry.get("follow_up_pr") is None:
            items.append(
                _item("direct_writes_without_pr", MEDIUM,
                      f"Direct write '{entry.get('command')}' ({entry.get('reason')}) has no PR opened since",
                      people=[p for p in [entry.get("login")] if p],
                      age_days=_age_days(parse_time(entry.get("time")), inputs.now))
            )  # fmt: skip
    unowned = unowned_configs(inputs)
    if unowned:
        items.append(
            _item("configs_without_owner", LOW,
                  f"{len(unowned)} configuration(s) have no owner in OWNERS.yml",
                  configs=unowned)
        )  # fmt: skip
    return sorted(items, key=lambda i: (_ORDER[i["severity"]], -(i.get("age_days") or 0)))


# --------------------------------------------------------------------------- #
# Controls: unknown is never green
# --------------------------------------------------------------------------- #

_DOCTOR_CHECKS = {
    "environment": "Required reviewers before production (Environment)",
    "branch_protection": "Branch protection of the base branch",
    "secrets": "Apply and drift tokens (secrets)",
    "workflows": "kbagent workflows as ci-init writes them",
    "kbagent_version": "kbagent version the workflows pin",
    "project_marker": "Project marker (writes outside git flagged)",
    "last_apply": "Last apply",
    "push_token": "Push token for state commits",
}
_UNKNOWN_HINTS = ("cannot read", "unknown", "could not", "not read")


def _doctor_status(check: dict[str, Any]) -> str:
    status = str(check.get("status") or "")
    if status == "pass":
        return OK
    if status == "fail":
        return FAIL
    if status == "warn" and not any(
        h in str(check.get("message", "")).lower() for h in _UNKNOWN_HINTS
    ):
        return WARN
    return UNKNOWN


def _drift_control(inputs: TeamInputs) -> dict[str, Any]:
    control = {"name": "drift_workflow", "label": "Drift detection runs", "fix": None, "url": None}
    if inputs.drift_runs.unavailable_reason:
        return {
            **control,
            "status": UNKNOWN,
            "message": f"Runs not read: {inputs.drift_runs.unavailable_reason}",
        }
    run = last_run(inputs.drift_runs)
    if run is None:
        return {**control, "status": UNKNOWN, "message": "The drift workflow has never run."}
    when = parse_time(run.get("createdAt"))
    late = DRIFT_LATE_HOURLY if inputs.drift_hourly else DRIFT_LATE_OTHER
    hours = round((inputs.now - when).total_seconds() / 3600, 1) if when else None
    control = {**control, "url": run.get("url"), "last_run": run.get("createdAt")}
    if when is None or inputs.now - when > late:
        return {**control, "status": UNKNOWN,
                "message": f"Last run {hours} h ago: drift outside git is not being detected."}  # fmt: skip
    if run.get("status") == "completed" and str(run.get("conclusion")).lower() not in (
        "success",
        "skipped",
    ):
        return {
            **control,
            "status": FAIL,
            "message": f"Last run {hours} h ago ended '{run.get('conclusion')}'.",
        }
    return {**control, "status": OK, "message": f"Last run {hours} h ago."}


def build_controls(inputs: TeamInputs) -> list[dict[str, Any]]:
    """Control health. A control that could not be read is ``unknown``."""
    controls = [_drift_control(inputs)]
    checks = {str(c.get("check")): c for c in (inputs.doctor or {}).get("checks") or []}
    for name, label in _DOCTOR_CHECKS.items():
        check = checks.get(name)
        if check is None:
            reason = inputs.doctor_reason or "sync doctor did not run this check"
            controls.append({"name": name, "label": label, "status": UNKNOWN, "message": reason,
                             "fix": None, "url": None})  # fmt: skip
            continue
        controls.append(
            {
                "name": name,
                "label": label,
                "status": _doctor_status(check),
                "message": check.get("message"),
                "fix": check.get("fix"),
                "url": None,
            }
        )
    return controls


# --------------------------------------------------------------------------- #
# People: one row per person, no rank, no effort
# --------------------------------------------------------------------------- #


def _person(login: str) -> dict[str, Any]:
    return {
        "login": login,
        "name": None,
        "bot": False,
        "teams": [],
        "open": [],
        "shipped": [],
        "reviews": [],
        "drift": [],
        # Non-drift PRs this person merged for someone else (a role, not shipping).
        "merged_for_others": [],
        "direct_writes": [],
        "job_failures": [],
        "outcomes": {},
        "areas": [],
        "services": [],
    }


def _ref(change: dict[str, Any]) -> dict[str, Any]:
    keys = ("number", "title", "url", "kind", "state", "risk", "areas", "teams", "services",
            "age_days", "created_at", "merged_at", "checks", "review_decision", "draft")  # fmt: skip
    ref = {k: change.get(k) for k in keys}
    ref["apply_status"] = (change.get("apply") or {}).get("status")
    return ref


def _teams_of(owners: Owners | None) -> dict[str, list[str]]:
    teams: dict[str, list[str]] = {}
    if owners is None:
        return teams
    for team, handles in owners.teams.items():
        for handle in handles:
            login = handle.lstrip("@")
            if login and "/" not in login:
                teams.setdefault(login, []).append(team)
    return teams


def build_people(
    inputs: TeamInputs, changes: list[dict[str, Any]], glass: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """One entry per person seen in the period or in ``OWNERS.yml``, by name (no rank)."""
    people: dict[str, dict[str, Any]] = {}

    def get(login: str) -> dict[str, Any]:
        return people.setdefault(login, _person(login))

    for login, teams in _teams_of(inputs.owners).items():
        get(login)["teams"] = sorted(set(teams))
    for change in changes:
        author = change.get("author")
        if author:
            person = get(author)
            person["bot"] = person["bot"] or bool(change.get("author_bot"))
            person["name"] = person["name"] or change.get("author_name")
            merged = parse_time(change.get("merged_at"))
            if change.get("state") == "OPEN":
                person["open"].append(_ref(change))
            elif merged and merged >= inputs.since:
                person["shipped"].append(_ref(change))
                status = (change.get("apply") or {}).get("status") or UNKNOWN
                person["outcomes"][status] = person["outcomes"].get(status, 0) + 1
                for job in change.get("jobs_after") or []:
                    person["job_failures"].append({**job, "pr": change["number"]})
        for review in change.get("reviews") or []:
            when = parse_time(review.get("submitted_at"))
            if review["login"] != author and when and when >= inputs.since:
                get(review["login"])["reviews"].append(
                    {"pr": change["number"], "url": change.get("url"), "state": review.get("state"),
                     "submitted_at": review.get("submitted_at"), "title": change.get("title")}
                )  # fmt: skip
        merger = change.get("merged_by")
        merged_at = parse_time(change.get("merged_at"))
        in_period = merged_at is not None and merged_at >= inputs.since
        if change.get("kind") != "drift" and merger and merger != author and in_period:
            get(merger)["merged_for_others"].append(_ref(change))
        if change.get("kind") == "drift":
            roles: dict[str, list[str]] = {}
            for login in change.get("ui_changed_by") or []:
                roles.setdefault(login, []).append("changed in Keboola UI")
            if change.get("state") == "MERGED" and change.get("merged_by"):
                roles.setdefault(change["merged_by"], []).append("accepted (merged)")
            for login, what in roles.items():
                get(login)["drift"].append({**_ref(change), "roles": what})
    for entry in glass:
        if entry.get("login"):
            get(entry["login"])["direct_writes"].append(entry)
    for person in people.values():
        shipped = person["shipped"]
        person["areas"] = sorted({a for c in shipped for a in c.get("areas") or []})
        person["services"] = sorted({s for c in shipped for s in c.get("services") or []})
        person["teams"] = sorted(
            set(person["teams"]) | {t for c in shipped for t in c.get("teams") or []}
        )
    return sorted(people.values(), key=lambda p: (p["bot"], p["login"].lower()))


def build_sources(inputs: TeamInputs) -> list[dict[str, Any]]:
    """Each source the view read, ``ok`` or ``unknown`` with the reason."""
    report = inputs.report or {}
    newest = inputs.receipts[-1][1].get("finished_at") if inputs.receipts else None

    def src(name: str, label: str, reason: str | None, detail: str = "") -> dict[str, Any]:
        return {"name": name, "label": label, "status": UNKNOWN if reason else OK,
                "detail": reason or detail}  # fmt: skip

    activity = report.get("activity") or {}
    failures = report.get("failures") or {}
    git_reason = inputs.report_reason or (
        None if activity.get("git_available") else "git history not read"
    )
    jobs_reason = inputs.report_reason or (
        None if failures.get("checked") else "no Keboola project registered for this tree"
    )
    return [
        src("github_prs", "GitHub pull requests", inputs.prs_reason, f"{len(inputs.prs)} PRs read"),
        src("apply_runs", "Apply workflow runs", inputs.apply_runs.unavailable_reason,
            f"{len(inputs.apply_runs.items)} runs read"),
        src("drift_runs", "Drift workflow runs", inputs.drift_runs.unavailable_reason,
            f"{len(inputs.drift_runs.items)} runs read"),
        src("receipts", "Apply receipts (local checkout)", None,
            f"{len(inputs.receipts)} receipts, newest {newest or 'none'}"),
        src("git", "git history", git_reason, f"{activity.get('commits', 0)} commits in the period"),
        src("keboola_jobs", "Keboola failed jobs", jobs_reason, f"{len(failures.get('jobs') or [])} failed jobs"),
        src("owners", "OWNERS.yml", inputs.owners_reason or None,
            "present" if inputs.owners else "no OWNERS.yml"),
        src("doctor", "sync doctor (controls)", inputs.doctor_reason, "checks read"),
        src("apply_record", "Keboola record of the last apply", inputs.apply_record_reason,
            str((inputs.apply_record or {}).get("finished_at") or "")),
    ]  # fmt: skip
