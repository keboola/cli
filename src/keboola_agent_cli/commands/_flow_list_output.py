"""Human output for flow listings."""

from typing import Any

from rich.markup import escape
from rich.table import Table


def format_flows_table(
    formatter: Any, result: dict[str, Any], *, with_schedules: bool = False
) -> None:
    flows = result.get("flows", [])

    if not flows:
        formatter.console.print("[dim]No flows found.[/dim]")
    else:
        columns = ["Project", "Config ID", "Name", "Disabled"]
        if with_schedules:
            columns.append("Schedules")
        tbl = Table(
            *columns,
            show_header=True,
            header_style="bold cyan",
        )
        for f in flows:
            disabled = "[red]yes[/red]" if f.get("is_disabled") else "[dim]no[/dim]"
            row = [
                escape(f.get("project_alias", "")),
                escape(f.get("config_id", "")),
                escape(f.get("name", "")),
                disabled,
            ]
            if with_schedules:
                schedules = f.get("schedules") or []
                if not schedules:
                    row.append("[dim]-[/dim]")
                else:
                    lines = []
                    for s in schedules:
                        config = "enabled" if s.get("enabled") else "disabled"
                        state = escape(s.get("scheduler_state", "unknown").replace("_", " "))
                        lines.append(
                            f"{escape(s.get('cron', ''))} ({escape(s.get('timezone', ''))}) "
                            f"config: {config} / scheduler: {state}"
                        )
                    row.append("\n".join(lines))
            tbl.add_row(*row)
        formatter.console.print(tbl)

    legacy = result.get("legacy_orchestrator_count", 0)
    if legacy:
        formatter.warning(
            f"{legacy} legacy flow(s) are not shown "
            f"(Legacy Flows were dropped in 0.57.0; migrate them to Conditional Flows)."
        )
