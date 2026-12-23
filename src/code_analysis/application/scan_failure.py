"""Best-effort failure persistence and a scan-ID-keyed operator event."""

import json
import logging
import os

from code_analysis.domain.entities.task_failure import TaskFailure
from code_analysis.domain.ports.task_repository import ITaskRepository

LOGGER = logging.getLogger(__name__)


class ScanFailure:
    def __init__(
        self,
        scan_id: str | None,
        code: TaskFailure,
        repository: ITaskRepository | None = None,
    ) -> None:
        self.scan_id = scan_id
        self.code = code
        self.repository = repository

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        if isinstance(exc, Exception):
            if self.code is TaskFailure.RAG_INDEX_FAILED and isinstance(
                exc, TimeoutError
            ):
                self.code = TaskFailure.RAG_INDEX_TIMEOUT
            self.record()

    def record(self) -> dict[str, str]:
        result = self.code.result()
        persistence = "unavailable"
        if self.scan_id and self.repository is not None:
            try:
                written = self.repository.record_failure(self.scan_id, self.code)
                persistence = "persisted" if written else "skipped"
            except Exception:
                persistence = "failed"
                LOGGER.exception(
                    "Could not record a scan failure for scan_id=%s", self.scan_id
                )
        LOGGER.error(
            json.dumps({
                "event": "scan_failure",
                "scan_id": self.scan_id,
                "stage": result["failure_stage"],
                "code": result["failure_code"],
                "persistence": persistence,
                "batch_job_id": os.getenv("AWS_BATCH_JOB_ID"),
                "batch_attempt": os.getenv("AWS_BATCH_JOB_ATTEMPT"),
            })
        )
        return result
