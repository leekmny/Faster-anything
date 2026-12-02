"""Tie supervised work and provider cancellation to the durable job deadline."""

from contextlib import AbstractContextManager
from pathlib import Path
from threading import Event, Thread
from time import time

from fasteranything.contracts.execution_models import ExecutionRequest, ExecutionResult
from fasteranything.execution import LocalExecutionService
from fasteranything.execution._slot import slot
from fasteranything.storage import Store


class StopJob(Exception):
    def __init__(self, outcome: str, reason: str):
        self.outcome, self.reason = outcome, reason
        super().__init__(reason)


class JobControl:
    def __init__(self, store: Store, job: str, deadline: float):
        self.store, self.job, self.deadline = store, job, deadline
        self.cancel = Event()
        self._closed = Event()
        self._thread = Thread(target=self._watch, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._closed.set()
        self._thread.join()

    def _watch(self) -> None:
        while not self._closed.wait(0.15):
            if time() >= self.deadline or self.store.state(self.job) == "CANCELLED":
                self.cancel.set()
                return

    def check(self) -> None:
        if time() >= self.deadline:
            self.cancel.set()
            raise StopJob("INTERRUPTED", "WALL_TIME_LIMIT")
        if self.cancel.is_set():
            raise StopJob("CANCELLED", "CANCELLED")


class JobExecution(LocalExecutionService):
    def __init__(self, workspace: Path, control: JobControl, python: str):
        super().__init__(workspace, worker_python=python)
        self.control = control

    def acquire_exclusive_benchmark_slot(self, job_id: str) -> AbstractContextManager[None]:
        return slot(self.control.check)

    def is_cancelled(self, token: str | None) -> bool:
        return self.control.cancel.is_set() or super().is_cancelled(token)

    def run_process(self, request: ExecutionRequest) -> ExecutionResult:
        self.control.check()
        remaining = max(1, int((self.control.deadline - time()) * 1000))
        bounded = request.model_copy(update={"timeout_ms": min(request.timeout_ms, remaining),
                                              "cancel_token": self.control.job})
        result = super().run_process(bounded)
        self.control.check()
        return result
