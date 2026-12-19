"""Read-only preflight of the single credential supplied to a workflow job."""

from typing import Any

from ..sync.ci_token_rights import SCHEDULE_RIGHTS
from ._doctor_github import FAIL, PASS, WARN, DoctorReport

READ = {"check", "digest", "drift"}
WRITE = {"apply", "apply-deletions", "drift-reject", "preview"}


def check_rights(
    report: DoctorReport, workflow: str, info: dict[str, Any], project_id: int
) -> None:
    """Check declared grants only. Never return the raw verification response."""
    owner = info.get("owner") or {}
    if not isinstance(owner, dict) or str(owner.get("id")) != str(project_id):
        report.add(
            "workflow_rights", FAIL, "Storage credential does not match the manifest project."
        )
        return
    if info.get("componentAccess"):
        report.add(
            "workflow_rights",
            FAIL,
            "componentAccess hides configurations from sync.",
            "Use a credential without a component filter.",
        )
        return
    if info.get("isCustomRoleToken"):
        report.add("workflow_rights", FAIL, "Cannot verify custom role grants for this workflow.")
        return
    admin = info.get("admin")
    role = admin.get("role") if isinstance(admin, dict) else None
    missing = []
    writes = workflow in WRITE
    if admin:
        if not isinstance(role, str) or not role:
            missing.append("a verifiable project role")
        elif writes and role not in {
            "admin",
            "share",
            "guest",
            "productionManager",
            "production-manager",
        }:
            missing.append("a project role with configuration write access")
    else:
        if info.get("canManageBuckets") is not True:
            if writes:
                missing.append("canManageBuckets")
            elif info.get("canCreateJobs") is not True:
                missing.append(
                    "configuration read access (read-only project role or canCreateJobs)"
                )
        if (
            workflow in {"apply", "apply-deletions", "preview"}
            and info.get("canManageDevBranches") is not True
        ):
            missing.append("canManageDevBranches")
        if workflow == "preview" and info.get("canCreateJobs") is not True:
            missing.append("canCreateJobs")
    if missing:
        report.add(
            "workflow_rights",
            FAIL,
            f"{workflow} needs " + ", ".join(missing) + ".",
            "Replace this workflow's credential with the documented grants.",
        )
        return
    report.add(
        "workflow_rights", PASS, f"{workflow}: project and declared configuration rights verified."
    )
    if workflow in READ and (not admin or role not in {"readOnly", "read-only", "read_only"}):
        report.add(
            "least_privilege",
            WARN,
            "This credential may write or run jobs. Prefer a read-only project member.",
        )
    if workflow in WRITE - {"preview"} and role not in {
        "admin",
        "share",
        "productionManager",
        "production-manager",
    }:
        report.add("schedules", WARN, "Configuration changes only: " + SCHEDULE_RIGHTS)
