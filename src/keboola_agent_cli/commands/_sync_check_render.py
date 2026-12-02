"""Human and Markdown output of ``sync validate`` and ``sync plan`` (#1065)."""

from __future__ import annotations

import re
from typing import Any

from rich.markup import escape

# The first line of `sync plan --format markdown`: CI finds its own earlier
# comment by it and updates that comment instead of adding a new one.
PLAN_MARKER = "<!-- kbagent-sync-plan -->"
# Impact is read from the local tree; a flow or schedule only in Keboola is not seen.
IMPACT_NOTE = "flows and schedules of the local tree only"
_SYMBOLS = {"create": "+", "update": "~", "delete": "-"}
# Characters with a meaning in GitHub Markdown; escaped in text from the PR.
_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+!~|])")


def change_label(change: dict[str, Any]) -> str:
    """``component/path`` (or the name / ID when there is no path) of one change."""
    component = change.get("component_id", "")
    where = change.get("path") or change.get("config_name") or change.get("config_id") or ""
    if change.get("is_row") and change.get("parent_config_id"):
        where = f"{where} (row of {change['parent_config_id']})"
    return f"{component}/{where}" if where else component


def risk_text(change: dict[str, Any]) -> str:
    """``write`` / ``destructive``, plus ``changes what runs`` for a flow or schedule."""
    risk = str(change.get("risk", ""))
    return f"{risk}, changes what runs" if change.get("changes_what_runs") else risk


# ---------------------------------------------------------------------------
# sync validate
# ---------------------------------------------------------------------------


def print_validate(formatter: Any, result: dict[str, Any]) -> None:
    """One ``Error:`` line per error on stdout; warnings and skipped checks on stderr."""
    for skipped in result.get("skipped_checks", []):
        formatter.err_console.print(
            f"Not checked ({skipped['reason']}): {skipped['check']}", style="dim", markup=False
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
    return text + "."


# ---------------------------------------------------------------------------
# sync plan
# ---------------------------------------------------------------------------


def plan_summary(result: dict[str, Any]) -> str:
    """One sentence: what push would do and what it holds back."""
    s = result["summary"]
    # A plain push deletes nothing: deletions are held back (counted below).
    total = s["create"] + s["update"]
    text = f"{total} change(s) planned: {s['create']} create, {s['update']} update"
    if s.get("refused_creates"):
        text += f", {s['refused_creates']} create(s) refused"
    if s["skipped_deletions"]:
        text += f", {s['skipped_deletions']} deletion(s) held back (need --force)"
    if s["conflicts"]:
        text += f", {s['conflicts']} conflict(s)"
    if s["remote_changes"]:
        text += f", {s['remote_changes']} remote change(s) to pull"
    if s["changes_what_runs"]:
        text += f"; {s['changes_what_runs']} change(s) what runs"
    return text + "."


def _impact_lines(impact: dict[str, Any]) -> list[str]:
    lines = []
    for flow in impact.get("flows", []):
        runs = ", ".join(flow["runs_changed"])
        lines.append(
            f"Flow '{flow['name']}' ({flow['component_id']}/{flow['config_id']}) runs changed {runs}"
        )
    for schedule in impact.get("schedules", []):
        lines.append(
            f"Schedule '{schedule['name']}' ({schedule['component_id']}/{schedule['config_id']}) "
            f"starts {schedule['target']} ({schedule['target_is']})"
        )
    return lines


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
                f"[{risk_text(change)}]",
                markup=False,
            )
    sections = (
        ("Creates push would refuse (see the errors)", result.get("refused_creates", [])),
        ("Deletions held back (need 'sync push --force')", result["skipped_deletions"]),
        ("Conflicts (both sides changed; run 'sync pull')", result["conflicts"]),
        ("Remote changes (run 'sync pull')", result["remote_changes"]),
    )
    for title, entries in sections:
        if entries:
            out.print(f"\n{title}:", markup=False)
            for change in entries:
                out.print(f"  {change['change_type']}: {change_label(change)}", markup=False)
    impact = _impact_lines(result["impact"])
    if impact:
        out.print(f"\nImpact ({IMPACT_NOTE}):", markup=False)
        for line in impact:
            out.print(f"  {line}", markup=False)
    for warning in result.get("warnings", []):
        formatter.warning(escape(warning["message"]), code=warning.get("code", "WARNING"))
    for error in result.get("errors", []):
        formatter.item_error(change_label(error), error.get("message", ""))


def _cell(text: Any) -> str:
    """Text for one Markdown line or table cell, safe to post as a PR comment.

    Config names come from the pull request itself, so they are shown as
    text, never as markup: HTML is entity-escaped (no tag, and no hidden
    ``<!-- kbagent-sync-plan -->`` marker), every Markdown character is
    backslash-escaped (no link, image, emphasis or heading), a pipe or a line
    break cannot end a table cell, and ``@`` cannot mention a GitHub user or
    team (a zero-width space follows it).
    """
    text = str(text).replace("\r", " ").replace("\n", " ")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    text = _MARKDOWN_SPECIAL.sub(r"\\\1", text)
    return text.replace("@", "@\u200b")


def _code(text: Any) -> str:
    """Inline code; a backtick inside would end it, so it is dropped."""
    return f"`{str(text).replace('`', '')}`"


def plan_markdown(result: dict[str, Any]) -> str:
    """The plan as a PR comment: marker line, summary, change table, impact, held-back items."""
    lines = [PLAN_MARKER, "### kbagent sync plan", "", f"**{plan_summary(result)}**", ""]
    changes = result["changes"]
    if changes:
        lines += ["| Config | Change | Risk |", "|---|---|---|"]
        for change in changes:
            name = change.get("config_name") or ""
            # Each part is escaped once: escaping the joined label again would
            # turn `\|` into `\\|`, a literal backslash and a cell break.
            label = _cell(_code(change_label(change))) + (f" {_cell(name)}" if name else "")
            lines.append(f"| {label} | {change['action']} | {_cell(risk_text(change))} |")
        lines.append("")
    else:
        lines += ["No changes for push to apply.", ""]
    impact = _impact_lines(result["impact"])
    if impact:
        lines += ["#### Impact", "", f"_{IMPACT_NOTE.capitalize()}._", ""]
        lines += [f"- {_cell(line)}" for line in impact] + [""]
    sections = (
        ("Creates push would refuse (see the errors)", result.get("refused_creates", [])),
        ("Deletions held back (need `sync push --force`)", result["skipped_deletions"]),
        ("Conflicts (both sides changed; run `sync pull`)", result["conflicts"]),
        ("Remote changes (run `sync pull`)", result["remote_changes"]),
    )
    for title, entries in sections:
        if entries:
            lines += [f"#### {title}", ""]
            lines += [f"- {c['change_type']}: {_code(change_label(c))}" for c in entries]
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
    return "\n".join(lines).rstrip() + "\n"
