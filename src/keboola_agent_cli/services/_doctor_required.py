"""Merge requirements, separate from the apply bot's ability to push state."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._doctor_github import DoctorReport, GhReply


def _contexts(items: Any) -> set[str]:
    return {
        entry["context"]
        for entry in items or []
        if isinstance(entry, dict) and isinstance(entry.get("context"), str)
    }


def plan_refusal(*responses: GhReply) -> bool:
    return any(
        "upgrade to github pro" in reply.message.lower()
        for reply in responses
        if reply.status != "ok"
    )


def check_required(
    report: DoctorReport, base: str, classic: GhReply, rules: GhReply, variables: GhReply
) -> None:
    from ._doctor_github import FAIL, PASS, WARN

    known = variables.status == "ok" and isinstance(variables.data, list)
    output = known and any(
        isinstance(v, dict) and v.get("name") == "KBAGENT_OUTPUT_CHECK" and v.get("value")
        for v in variables.data
    )
    expected = {"kbagent-check", "kbagent-output-check"} if output else {"kbagent-check"}
    fix = (
        f"Settings > Rules > Rulesets > New branch ruleset > Active > target '{base}' > "
        "Require status checks to pass > Add checks > "
        + ", ".join(sorted(expected))
        + ". Keep the state-commit identity able to push."
    )
    if plan_refusal(classic, rules):
        report.add(
            "required_checks",
            FAIL,
            f"Missing required checks on '{base}': {', '.join(sorted(expected))}. GitHub refuses protection on this private repository's plan (Upgrade to GitHub Pro).",
            "Upgrade to GitHub Pro. " + fix,
        )
        return
    data = classic.data if isinstance(classic.data, dict) else {}
    status = data.get("required_status_checks") or {}
    contexts = set(status.get("contexts") or []) | _contexts(status.get("checks"))
    enforced = (data.get("enforce_admins") or {}).get("enabled") is True
    active = set()
    for rule in rules.data if isinstance(rules.data, list) else []:
        if isinstance(rule, dict) and rule.get("type") == "required_status_checks":
            active.update(_contexts((rule.get("parameters") or {}).get("required_status_checks")))
    missing = expected - contexts - active
    unread = (
        classic.status != "not_found"
        and (classic.status != "ok" or not isinstance(classic.data, dict))
    ) or (
        rules.status != "not_found" and (rules.status != "ok" or not isinstance(rules.data, list))
    )
    if missing:
        label = "Cannot verify required checks" if unread else "Missing required checks"
        report.add(
            "required_checks",
            WARN if unread else FAIL,
            f"{label} on '{base}': {', '.join(sorted(missing))}.",
            fix,
        )
        return
    message = f"'{base}' requires {', '.join(sorted(expected))}."
    warnings = []
    if not known:
        warnings.append("Cannot tell whether KBAGENT_OUTPUT_CHECK requires kbagent-output-check.")
    if not enforced or not expected <= contexts:
        if not enforced and (expected & contexts) - active:
            warnings.append(
                "Classic protection does not enforce checks for admins. An admin merge is not blocked by those checks."
            )
        if expected & active:
            warnings.append("Ruleset bypass actors are unknown. An admin merge may not be blocked.")
    report.add(
        "required_checks",
        WARN if warnings else PASS,
        " ".join([message, *warnings]),
        "Settings > Branches > Edit > Do not allow bypassing the above settings. Review Settings > Rules > Rulesets > Bypass list."
        if warnings
        else None,
    )
