"""Human and Markdown output of ``sync validate`` and ``sync plan`` (#1065)."""

from __future__ import annotations

from typing import Any

from rich.markup import escape

from ..sync.pr_mode import OWNERSHIP_LINE
from ..sync.pr_mode import markdown_cell as _cell
from ._sync_owners_render import ownership_markdown, print_ownership

# The first line of `sync plan --format markdown`: CI finds its own earlier
# comment by it and updates that comment instead of adding a new one.
PLAN_MARKER = "<!-- kbagent-sync-plan -->"
# Impact is read from the local tree; a flow or schedule only in Keboola is not seen.
IMPACT_NOTE = "flows and schedules of the local tree only"
_SYMBOLS = {"create": "+", "adopt": "=", "update": "~", "delete": "-"}


def change_label(change: dict[str, Any]) -> str:
    """``component/config id`` of one change; a new config (no id yet) by its path.

    The path is relative to the branch tree (``other/keboola.scheduler/x``), so
    it is used only when there is no id. A row reads ``component/config row id``.
    The name is shown next to the label, not in it.
    """
    component = change.get("component_id", "")
    own = change.get("config_id") or change.get("path") or change.get("config_name") or ""
    if change.get("is_row"):
        parent = change.get("parent_config_id") or change.get("parent_path") or "?"
        return f"{component}/{parent} row {own}".rstrip()
    if change.get("adopt") and change.get("pending_create_id"):  # push adopts this id
        return f"{component}/{change['pending_create_id']}"
    return f"{component}/{own}" if own else component


def risk_text(change: dict[str, Any]) -> str:
    """``write`` / ``destructive``, plus ``changes what runs`` for a flow or schedule."""
    risk = str(change.get("risk", ""))
    return f"{risk}, changes what runs" if change.get("changes_what_runs") else risk


# ---------------------------------------------------------------------------
# sync validate
# ---------------------------------------------------------------------------


def print_validate(formatter: Any, result: dict[str, Any]) -> None:
    """One ``Error:`` line per error on stdout; the tree, warnings and skipped checks on stderr."""
    tree = result.get("tree") or {}
    if tree:
        formatter.err_console.print(
            f"Checked tree: {tree['branch_path']}/ (chosen by {tree['chosen_by']})",
            style="dim",
            markup=False,
        )
    for skipped in result.get("skipped_checks", []):
        subject = skipped.get("path") or skipped.get("component_id") or ""
        where = f" {subject}" if subject else ""
        formatter.err_console.print(
            f"Not checked ({skipped['reason']}): {skipped['check']}{where}",
            style="dim",
            markup=False,
        )
    for warning in result.get("warnings", []):
        formatter.warning(escape(warning["message"]), code=warning.get("code", "WARNING"))
    for error in result.get("errors", []):
        item = f"{error.get('component_id', '')}/{error.get('path', '')}"
        formatter.item_error(item, f"[{error['code']}] {error['message']}")


def validate_summary(result: dict[str, Any]) -> str:
    """The headline text after ``Success:`` (HO2)."""
    summary = result["summary"]
    text = f"{summary['configs']} config(s) validated"
    if summary["warnings"]:
        text += f", {summary['warnings']} warning(s)"
    skipped = len(result.get("skipped_checks", []))
    if skipped:
        # A pass with checks that did not run must not read as a full pass.
        text += f", {skipped} check(s) not run (see skipped_checks)"
    return text + "."


# ---------------------------------------------------------------------------
# sync plan
# ---------------------------------------------------------------------------


def plan_summary(result: dict[str, Any]) -> str:
    """One sentence: what push would do and what it holds back."""
    s = result["summary"]
    # A plain push deletes nothing: deletions are held back (counted below).
    adopt = s.get("adopt", 0)  # found again by a pending id (`sync recover`), not created
    total = s["create"] + adopt + s["update"]
    found = f", {adopt} adopt" if adopt else ""
    text = f"{total} change(s) planned: {s['create']} create{found}, {s['update']} update"
    if s["changes_what_runs"]:
        # Right after the planned changes, so "them" can only mean those.
        runs = s["changes_what_runs"]
        text += f" ({runs} of them change{'s' if runs == 1 else ''} what runs)"
    if s.get("refused_creates"):
        text += f", {s['refused_creates']} create(s) refused"
    if s["skipped_deletions"]:
        text += f", {s['skipped_deletions']} deletion(s) held back (need --force)"
    if s["conflicts"]:
        text += f", {s['conflicts']} conflict(s)"
    if s["remote_changes"]:
        text += f", {s['remote_changes']} remote change(s) to pull"
    if s.get("remote_only"):
        text += f", {s['remote_only']} new in Keboola"
    if s.get("errors"):
        text += f", {s['errors']} error(s)"
    return text + "."


def action_text(change: dict[str, Any]) -> str:
    """The plan's word for a change; an edit of only encrypted values says so (#1065)."""
    action = str(change["action"])
    return f"{action}, encrypted value" if change.get("secret_only") else action


def _impact_lines(impact: dict[str, Any]) -> list[str]:
    lines = []
    for flow in impact.get("flows", []):
        runs = ", ".join(flow["runs_changed"])
        lines.append(f"Flow '{flow['name']}' ({flow['label']}) runs changed {runs}")
    for schedule in impact.get("schedules", []):
        lines.append(
            f"Schedule '{schedule['name']}' ({schedule['label']}) "
            f"starts {schedule['target']} ({schedule['target_is']})"
        )
    return lines


def _remote_only(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Configs and rows that exist only in Keboola, as change-like entries."""
    entries = [{**c, "change_type": "remote_only"} for c in result.get("remote_only", [])]
    for row in result.get("remote_only_rows", []):
        entries.append(
            {
                "change_type": "remote_only",
                "component_id": row.get("component_id", ""),
                "config_name": row.get("row_name") or row.get("row_id", ""),
                "is_row": True,
                "parent_config_id": row.get("parent_config_id", ""),
            }
        )
    return entries


def _conflicts_title(result: dict[str, Any], pull: str) -> str:
    """A PR-mode conflict carries its own way out (``hint``); pull does not resolve it."""
    if any(c.get("hint") for c in result.get("conflicts") or []):
        return "Conflicts (changed in Keboola and in git)"
    return f"Conflicts (both sides changed; run {pull})"


def print_plan(formatter: Any, result: dict[str, Any]) -> None:
    """The human text plan on stdout; warnings on stderr; errors as ``Error:`` lines."""
    out = formatter.console
    changes = result["changes"]
    if not changes:
        out.print("No changes for push to apply.", markup=False)
    else:
        out.print(f"Push would apply ({result['branch_path']}/):", markup=False)
        for change in changes:
            symbol = _SYMBOLS.get(change["action"], "?")
            out.print(
                f"  {symbol} {change['action'].upper():<6} {change_label(change)}  "
                f"[{risk_text(change)}]{' (encrypted value)' if change.get('secret_only') else ''}",
                markup=False,
            )
    sections = (
        ("Creates push would refuse (see the errors)", result.get("refused_creates", [])),
        ("Deletions held back (need 'sync push --force')", result["skipped_deletions"]),
        (_conflicts_title(result, "'sync pull'"), result["conflicts"]),
        ("Remote changes (run 'sync pull')", result["remote_changes"]),
        ("New in Keboola, not in the tree (run 'sync pull')", _remote_only(result)),
    )
    for title, entries in sections:
        if entries:
            out.print(f"\n{title}:", markup=False)
            for change in entries:
                out.print(f"  {change['change_type']}: {change_label(change)}", markup=False)
                if change.get("hint"):
                    out.print(f"    {change['hint']}", markup=False)
    impact = _impact_lines(result["impact"])
    if impact:
        out.print(f"\nImpact ({IMPACT_NOTE}):", markup=False)
        for line in impact:
            out.print(f"  {line}", markup=False)
    for skipped in result.get("skipped_checks", []):
        formatter.err_console.print(
            f"Not checked ({skipped['reason']}): {skipped['check']}", style="dim", markup=False
        )
    print_ownership(out, result, change_label)
    for warning in result.get("warnings", []):
        formatter.warning(escape(warning["message"]), code=warning.get("code", "WARNING"))
    for error in result.get("errors", []):
        formatter.item_error(change_label(error), error.get("message", ""))


def _code(text: Any) -> str:
    """Inline code, also inside a table cell.

    Nothing in a code span renders as markup, HTML or a mention. A backtick
    would end the span (dropped), a line break the line, and a pipe the table
    cell (GitHub reads ``\\|`` inside a code span as a literal pipe).
    """
    flat = str(text).replace("`", "").replace("\r", " ").replace("\n", " ")
    return "`" + flat.replace("|", "\\|") + "`"


def plan_markdown(result: dict[str, Any], *, pr_mode: bool = True) -> str:
    """The plan as a PR comment: marker line, summary, change table, impact, held-back items."""
    changes = result["changes"]
    count = len(changes)
    sentence = f"Keboola would apply {count} edit{'s' if count != 1 else ''}."
    if not count:
        sentence = "There are no changes ready to apply."
    elif (
        count == 1
        and changes[0].get("config_name")
        and changes[0].get("action") in ("create", "update")
    ):
        sentence = f"Keboola would {changes[0]['action']} {_cell(changes[0]['config_name'])}."
    if result.get("errors") or result.get("conflicts"):
        sentence = "This change needs attention before it can be applied."
    lines = (
        [PLAN_MARKER, sentence, ""]
        if pr_mode
        else [PLAN_MARKER, "### kbagent sync plan", "", f"**{plan_summary(result)}**", ""]
    )
    owner_files = result.get("ownership_files_changed") or []
    if owner_files:  # who must review changes: visible at the top (#1081 review NB-2)
        shown = ", ".join(_code(f) for f in owner_files)
        lines += [f"**{OWNERSHIP_LINE}:** {shown}", ""]
    visible = lines
    if pr_mode:
        lines = ["<details><summary>Plan and reviewers</summary>", "", plan_summary(result), ""]
    if changes:
        lines += ["| Config | Change | Risk |", "|---|---|---|"]
        for change in changes:
            name = change.get("config_name") or ""
            # The code span is already table-safe; escaping it again would show
            # literal backticks instead of inline code.
            label = _code(change_label(change)) + (f" {_cell(name)}" if name else "")
            lines.append(f"| {label} | {action_text(change)} | {_cell(risk_text(change))} |")
        lines.append("")
    else:
        lines += ["No changes for push to apply.", ""]
    details = []
    if pr_mode:
        lines += ownership_markdown(result, change_label, _cell, _code, section="owners")
        details = [*lines, "</details>"]
        lines = visible
        for change in changes:
            if change["action"] == "delete":
                lines += [
                    f"- Deleted: {_cell(change.get('config_name') or change_label(change))}",
                    "",
                ]
    impact = _impact_lines(result["impact"])
    if impact:
        lines += ["#### Impact", "", f"_{IMPACT_NOTE.capitalize()}._", ""]
        lines += [f"- {_cell(line)}" for line in impact] + [""]
    lines += ownership_markdown(
        result, change_label, _cell, _code, section="impact" if pr_mode else "all"
    )
    sections = (
        ("Creates push would refuse (see the errors)", result.get("refused_creates", [])),
        ("Deletions held back (need `sync push --force`)", result["skipped_deletions"]),
        (_conflicts_title(result, "`sync pull`"), result["conflicts"]),
        ("Remote changes (run `sync pull`)", result["remote_changes"]),
        ("New in Keboola, not in the tree (run `sync pull`)", _remote_only(result)),
    )
    for title, entries in sections:
        if entries:
            lines += [f"#### {title}", ""]
            lines += [
                f"- {c['change_type']}: {_code(change_label(c))}"
                + (f" -- {_cell(c['hint'])}" if c.get("hint") else "")
                for c in entries
            ]
            lines.append("")
    if result.get("errors"):
        lines += ["#### Errors", ""]
        lines += [
            f"- {_code(change_label(e))}: {_cell(e.get('message', ''))}" for e in result["errors"]
        ]
        lines.append("")
    if result.get("warnings"):
        lines += ["#### Warnings", ""]
        lines += [f"- {_cell(w.get('message', ''))}" for w in result["warnings"]]
        lines.append("")
    if result.get("skipped_checks"):
        lines += ["#### Not checked", ""]
        lines += [
            f"- {_code(s.get('check', ''))}: {_cell(s.get('reason', ''))}"
            for s in result["skipped_checks"]
        ]
        lines.append("")
    return "\n".join(lines + details).rstrip() + "\n"
