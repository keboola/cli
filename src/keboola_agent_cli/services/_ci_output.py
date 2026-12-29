"""Private workflow helper. Record a scoped assertion before CI commits the receipt."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..models import OutputContract
from ..sync import apply_receipt
from ..sync.manifest import load_manifest
from ._verify_output import preview_contracts


def _check(
    contract: OutputContract, expected: Path, alias: str, branch: int, version: int
) -> dict[str, Any]:
    expected.write_text(contract.model_dump_json(), encoding="utf-8")
    args = [
        "kbagent",
        "--json",
        "job",
        "run",
        "--project",
        alias,
        "--component-id",
        str(contract.component_id),
        "--config-id",
        str(contract.config_id),
        "--wait",
        "--timeout",
        "1800",
        "--verify-output",
        str(expected),
    ]
    result = subprocess.run(args, capture_output=True, check=False)
    payload = json.loads(result.stdout)
    data = payload.get("data") or {}
    error = (payload.get("error") or {}).get("details") or {}
    proof = data.get("verification") or {}
    job = str(data.get("id") or error.get("job_id") or "")
    actual = (data.get("result") or {}).get("configVersion") or error.get("config_version")
    target = data.get("branchId") or error.get("branch_id")
    status = "unverified"
    if job.isdecimal() and str(actual) == str(version) and str(target) == str(branch):
        if (
            result.returncode == 0
            and payload.get("status") == "ok"
            and data.get("status") == "success"
            and str(data.get("config")) == contract.config_id
            and str(proof.get("job_id")) == job
            and proof.get("table_id") == contract.table_id
            and proof.get("status") == "passed"
        ):
            status = "passed"
        elif result.returncode and error.get("verification") == "failed":
            status = "failed"
    return {
        "job_id": job if job.isdecimal() else None,
        "status": status,
        "config_version": version,
        "job_version": actual,
        "branch_id": target,
        "table_id": contract.table_id,
        "checked_at": apply_receipt.utc_now().isoformat(),
    }


def verify_apply(root: Path, temp: Path, alias: str) -> int:
    """No contract match is a no-op. Never repeat a job from an existing receipt."""
    push = json.loads((temp / "push.json").read_text(encoding="utf-8"))
    info = (push.get("data") or {}).get("receipt") or {}
    if push.get("status") != "ok" or info.get("status") != "ok":
        return 1
    if not info.get("file_written") and not info.get("path"):
        return 0
    name = Path(info["path"]).name
    found = apply_receipt.by_name(root, name)
    if not found:
        return 1
    _, receipt = found
    manifest = load_manifest(root)
    if (
        receipt.get("status") != "ok"
        or receipt.get("receipt") != name
        or not receipt.get("source_sha")
        or receipt["source_sha"] != info.get("source_sha")
        or receipt.get("project_id") != manifest.project.id
    ):
        return 1
    branch = manifest.branches[0].id
    checks = preview_contracts(temp / "checks.json")
    if not checks.targeted:
        return 1
    failed = False
    for contract in checks.contracts:
        matches = [
            item
            for item in receipt["configs"]
            if item.get("component_id") == contract.component_id
            and item.get("config_id") == contract.config_id
            and item.get("change_type") == "modified"
            and not item.get("is_row")
        ]
        if not matches:
            continue
        if len(matches) != 1:
            return 1
        item = matches[0]
        version = item.get("written_version")
        if type(version) is not int or item.get("error") or version != item.get("version"):
            print("Output unverified. Missing or superseded configuration version.")
            failed = True
            continue
        if "verification" not in item:
            item["verification"] = {
                "status": "unverified",
                "started_at": apply_receipt.utc_now().isoformat(),
            }
            apply_receipt.write_receipt(root, receipt, name)
            item["verification"] = _check(contract, temp / "contract.json", alias, branch, version)
            apply_receipt.write_receipt(root, receipt, name)
        evidence = item["verification"]
        failed |= evidence["status"] != "passed"
        print(
            f"Output {evidence['status']} · config {contract.config_id} v{version} · job {evidence.get('job_id') or 'unknown'}"
        )
    return int(failed)


if __name__ == "__main__":
    sys.exit(verify_apply(Path(sys.argv[1]), Path(sys.argv[2]), "__env__"))
