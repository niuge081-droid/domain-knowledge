from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from app.db import Database, DatabaseError


class RetryableJobError(RuntimeError):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


class NonRetryableJobError(RuntimeError):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


class LeaseHeartbeat:
    def __init__(
        self,
        *,
        database: Database,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
    ):
        self.database = database
        self.job_id = job_id
        self.worker_id = worker_id
        self.lease_seconds = lease_seconds
        self.error: Exception | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run,
            name=f"lease-heartbeat-{job_id}",
            daemon=True,
        )

    def _run(self) -> None:
        interval = max(1.0, self.lease_seconds / 3)
        while not self._stop.wait(interval):
            try:
                self.database.renew_lease(
                    job_id=self.job_id,
                    worker_id=self.worker_id,
                    lease_seconds=self.lease_seconds,
                )
            except Exception as exc:  # the owner must decide whether work is safe
                self.error = exc
                self._stop.set()

    def __enter__(self) -> "LeaseHeartbeat":
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join(timeout=max(2.0, self.lease_seconds / 2))


JobHandler = Callable[[dict[str, Any]], Mapping[str, Any] | None]


@dataclass
class SingleWorker:
    database: Database
    worker_id: str
    lease_seconds: int = 90

    def run_once(self, handler: JobHandler) -> str | None:
        job = self.database.claim_next(
            worker_id=self.worker_id,
            lease_seconds=self.lease_seconds,
        )
        if job is None:
            return None
        job_id = str(job["job_id"])
        try:
            with LeaseHeartbeat(
                database=self.database,
                job_id=job_id,
                worker_id=self.worker_id,
                lease_seconds=self.lease_seconds,
            ) as heartbeat:
                changes = handler(job)
            if heartbeat.error is not None:
                raise RetryableJobError(
                    "lease",
                    f"租约续期失败：{heartbeat.error}",
                )
            if changes:
                self.database.update_job_state(
                    job_id=job_id,
                    event_type="worker_result",
                    **dict(changes),
                )
            self.database.complete_job(job_id=job_id)
        except NonRetryableJobError as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage=exc.stage,
                error_message=str(exc),
                retryable=False,
            )
        except RetryableJobError as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage=exc.stage,
                error_message=str(exc),
                retryable=True,
            )
        except DatabaseError:
            raise
        except Exception as exc:
            self.database.schedule_retry(
                job_id=job_id,
                error_stage="worker",
                error_message=f"{type(exc).__name__}: {exc}",
                retryable=True,
            )
        return job_id
