"""Check an explicitly selected job output without printing row values."""

from __future__ import annotations

import csv
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from ..errors import ErrorCode, KeboolaApiError
from ..models import OutputContract

if TYPE_CHECKING:
    from .storage_service import StorageService


def failure(message: str) -> KeboolaApiError:
    return KeboolaApiError(message=message, status_code=400, error_code=ErrorCode.VALIDATION_ERROR)


def load_contract(path: Path, *, wait: bool = True) -> OutputContract:
    if not wait:
        raise failure("--verify-output requires --wait.")
    try:
        with path.open("rb") as stream:
            raw = stream.read(1_000_001)
        if len(raw) <= 1_000_000:
            contract = OutputContract.model_validate_json(raw)
            width = len(contract.columns)
            if (
                (contract.config_id is None) == (contract.component_id is None)
                and all(contract.columns)
                and len(set(contract.columns)) == width
                and all(len(row) == width for row in contract.rows)
            ):
                return contract
    except (OSError, ValueError):
        pass
    raise failure(
        "Cannot read output contract. Expected table_id, unique columns and up to 1000 rows of strings."
    )


def verify_output(
    storage: StorageService,
    contract: OutputContract,
    *,
    alias: str,
    branch_id: int | None,
    job_id: str,
    status: str,
    tables: list[str],
) -> dict[str, object]:
    if not job_id or status != "success" or tables.count(contract.table_id) != 1:
        raise failure(f"Job {job_id} did not confirm the requested output exactly once.")
    with TemporaryDirectory(prefix="kbagent-check-") as directory:
        path = Path(directory) / "result.csv"
        try:
            storage.download_table(
                alias,
                contract.table_id,
                output_path=str(path),
                branch_id=branch_id,
                limit=len(contract.rows) + 1,
            )
        except KeboolaApiError as exc:
            # The export may be retryable, but replaying job run would create another job.
            raise KeboolaApiError(
                message=f"Job {job_id} succeeded. Output download failed. Check the existing job before rerunning. {exc.message}",
                status_code=exc.status_code,
                error_code=exc.error_code,
                retryable=False,
                project=exc.project or alias,
                details={**exc.details, "job_id": job_id, "verification": "unverified"},
            ) from exc
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.reader(stream, strict=True)
                header = next(reader, None)
                if header == contract.columns and Counter(map(tuple, reader)) == Counter(
                    map(tuple, contract.rows)
                ):
                    return {
                        "status": "passed",
                        "table_id": contract.table_id,
                        "rows": len(contract.rows),
                        "job_id": job_id,
                    }
        except (OSError, ValueError, csv.Error):
            raise failure(f"Job {job_id} output could not be read.") from None
    raise failure(f"Job {job_id} succeeded but output columns or rows differ from the contract.")
