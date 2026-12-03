"""The leadership report of the code-first team view (#1065, D9), as Markdown.

Rendered from the same payload the web UI shows (``TeamViewService.overview``):
no number exists only here. Every count names the pull requests behind it,
as links. People are listed by name in alphabetical order; there is no rank,
no score and no effort measure (owner decision D9). A source or control that
could not be read is written as *unknown*.

Every text that comes from people (PR titles, names, logins, break-glass
reasons, messages) goes through :func:`md` first: a PR title like
``![x](https://tracker/pixel)`` must render as text, never as a remote image
or a link that loads when the report is opened. Only the links this module
builds itself (PR, run and job URLs read from ``gh`` and the stack) are live.
"""

from __future__ import annotations

import re
from typing import Any

_STATUS_WORD = {"ok": "OK", "warn": "WARN", "fail": "FAIL", "unknown": "UNKNOWN"}
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()<>#!|~])")
# An apply that is confirmed to have reached Keboola (or confirmed to need
# nothing: a successful apply run that pushed no change).
APPLIED = frozenset({"ok", "recovered", "no_receipt"})


def md(text: Any) -> str:
    """User-provided text as inert Markdown: every special character escaped, one line."""
    flat = " ".join(str(text if text is not None else "").split())
    return _MD_SPECIAL.sub(r"\\\1", flat)


def _cell(text: Any) -> str:
    return md(text)


def _url(url: Any) -> str | None:
    """Only an http(s) URL without spaces or parentheses becomes a link target."""
    text = str(url or "")
    if text.startswith(("https://", "http://")) and not any(c in text for c in ' ()<>"'):
        return text
    return None


def _pr(ref: dict[str, Any]) -> str:
    number = md(ref.get("number") or ref.get("pr"))
    url = _url(ref.get("url"))
    return f"[#{number}]({url})" if url else f"#{number}"


def _prs(refs: list[dict[str, Any]]) -> str:
    return ", ".join(_pr(r) for r in refs) if refs else "none"


def _people_lines(person: dict[str, Any]) -> list[str]:
    name = md(person.get("name") or person["login"])
    title = f"### {name} (@{md(person['login'])})" + (" (automation)" if person.get("bot") else "")
    teams = md(", ".join(person.get("teams") or [])) or "no team in OWNERS.yml"
    lines = [title, "", f"- Teams: {teams}"]
    lines.append(f"- Working on now: {_prs(person.get('open') or [])}")
    shipped = person.get("shipped") or []
    lines.append(f"- Shipped in the period: {_prs(shipped)}")
    if shipped:
        areas = md(", ".join(person.get("services") or person.get("areas") or [])) or "unknown"
        lines.append(f"  - Areas / services: {areas}")
        outcomes = ", ".join(f"{md(k)}: {v}" for k, v in sorted(person["outcomes"].items()))
        lines.append(f"  - How the applies ended: {outcomes}")
    jobs = person.get("job_failures") or []
    if jobs:
        refs = ", ".join(f"job {md(j['job_id'])} after PR #{md(j['pr'])}" for j in jobs)
        lines.append(f"- Failed jobs after their changes (possible link, not blame): {refs}")
    reviews = person.get("reviews") or []
    lines.append(f"- Reviews done: {_prs(reviews)}")
    merged_for = person.get("merged_for_others") or []
    if merged_for:
        lines.append(f"- Merged for others: {_prs(merged_for)}")
    drift = person.get("drift") or []
    if drift:
        lines.append(
            "- Drift: " + ", ".join(f"{_pr(d)} ({md(', '.join(d['roles']))})" for d in drift)
        )
    glass = person.get("break_glass") or []
    if glass:
        lines.append(
            "- Break-glass writes: "
            + ", ".join(f"{md(g.get('command'))} at {md(g.get('time'))}" for g in glass)
        )
    return [*lines, ""]


def render_report(data: dict[str, Any]) -> str:
    """The Markdown report of one team view payload."""
    window = data["window"]
    repo = md(data.get("repository") or data.get("directory"))
    changes = data.get("changes") or []
    merged = [c for c in changes if c.get("state") == "MERGED" and c.get("kind") == "change"]
    applied = [c for c in merged if (c.get("apply") or {}).get("status") in APPLIED]
    drift = [c for c in changes if c.get("kind") == "drift"]
    lines = [
        f"# Code-first team report: {repo}",
        "",
        (
            f"Period: {window['from'][:10]} to {window['to'][:10]} ({window['days']} days). "
            f"Data as of {data['as_of']}."
        ),
        "",
        (
            "Who works on what and how it turned out. No effort is measured and nobody is "
            "ranked; a failed job after a change is a possible link, not blame."
        ),
        "",
    ]
    unknown = [s for s in data.get("sources") or [] if s["status"] != "ok"]
    if unknown:
        lines += ["**Sources not read (their sections are incomplete):**", ""]
        lines += [f"- {md(s['label'])}: {md(s['detail'])}" for s in unknown]
        lines.append("")
    lines += [
        "## Summary",
        "",
        f"- Changes merged: {len(merged)} ({_prs(merged)})",
        f"- Of those, confirmed applied to Keboola: {len(applied)} ({_prs(applied)})",
        f"- Changes open now: {_prs([c for c in changes if c.get('state') == 'OPEN' and c.get('kind') != 'drift'])}",
        f"- Drift PRs in the period: {len(drift)} ({_prs(drift)})",
        f"- Items needing attention: {len(data.get('attention') or [])}",
        "",
        "## Control health",
        "",
        "| Control | Status | Note |",
        "|---|---|---|",
    ]  # fmt: skip
    for control in data.get("controls") or []:
        status = _STATUS_WORD.get(control["status"], control["status"].upper())
        lines.append(f"| {_cell(control['label'])} | {status} | {_cell(control.get('message'))} |")
    lines += ["", "## Needs attention", ""]
    attention = data.get("attention") or []
    lines += [
        f"- [{a['severity']}] {md(a['title'])}"
        + "".join(
            f" [{md(lk['label'])}]({_url(lk['url'])})"
            for lk in a.get("links") or []
            if _url(lk.get("url"))
        )
        for a in attention
    ] or ["- Nothing."]
    lines += ["", "## Teams", ""]
    teams: dict[str, list[dict[str, Any]]] = {}
    for change in merged:
        for team in change.get("teams") or ["(no owner)"]:
            teams.setdefault(team, []).append(change)
    lines += [
        f"- {md(team)}: {len(items)} change(s) merged ({_prs(items)}), "
        f"{len(done)} confirmed applied ({_prs(done)})"
        for team, items in sorted(teams.items())
        for done in [[c for c in items if c in applied]]
    ] or ["- No change was merged in the period."]
    lines += ["", "## People", ""]
    for person in data.get("people") or []:
        lines += _people_lines(person)
    lines += ["## Drift", ""]
    lines += [f"- {_pr(c)} {md(c['state'].lower())}: {md(c['title'])}" for c in drift] or [
        "- No Drift PR in the period."
    ]
    lines += ["", "## Incidents", ""]
    incidents = [
        a
        for a in attention
        if a["kind"] in ("apply_failed", "apply_recovery_required", "job_failed_after_change")
    ]
    lines += [f"- {md(a['title'])}" for a in incidents] or [
        "- No failed apply or job in the period."
    ]
    glass = data.get("break_glass") or []
    lines += [
        f"- Break-glass: {md(g.get('command'))} by {md(g.get('login') or g.get('user'))} at "
        f"{md(g.get('time'))} ({md(g.get('reason'))}); follow-up: "
        + (
            _pr({"number": g["follow_up_pr"], "url": g.get("follow_up_url")})
            if g.get("follow_up_pr")
            else "none"
        )
        for g in glass
    ]
    lines += ["", "## Coverage", "", md(data.get("coverage")), ""]
    return "\n".join(lines)
