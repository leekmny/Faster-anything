"""Supervise local tools. Workspace checks constrain service paths, not arbitrary child code."""

import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from time import monotonic, sleep
from typing import BinaryIO, Protocol

from fasteranything.contracts.canonical import load_strict_json
from fasteranything.contracts.execution_models import (
    ExecutionRequest,
    ExecutionResult,
    ExecutionStatus,
    WorkerBatchRequest,
    WorkerBatchResult,
    WorkerItemResult,
)
from ._slot import DELEGATED_SLOT, slot
from .paths import manifest, resolve_workspace_path

_ENVIRONMENT = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "PATHEXT",
        "INCLUDE",
        "LIB",
        "LIBPATH",
    }
)
# Build tools may need an explicit, isolated cache or toolchain. Do not inherit
# these variables in workloads or workers that did not request them.
_BUILD_ENVIRONMENT = {
    "CARGO_HOME", "RUSTUP_HOME", "RUSTUP_TOOLCHAIN", "RUSTC", "CARGO_TARGET_DIR",
    "GOCACHE", "GOPATH", "CGO_ENABLED", "CC", "GOENV", "GOTOOLCHAIN", "GOPROXY", "GOWORK",
}


def effective_environment(overrides: dict[str, str]) -> dict[str, str]:
    """Return the allowlisted environment used by a supervised process."""
    allowed = {key: value for key, value in os.environ.items() if key.upper() in _ENVIRONMENT}
    for key, value in overrides.items():
        if key.upper() not in _ENVIRONMENT and key.upper() not in _BUILD_ENVIRONMENT:
            raise ValueError("environment variable is not allowlisted")
        allowed[key.upper() if os.name == "nt" else key] = value
    return allowed


class ExecutionService(Protocol):
    def run_process(self, request: ExecutionRequest) -> ExecutionResult: ...
    def run_worker_batch(self, request: WorkerBatchRequest) -> WorkerBatchResult: ...
    def cancel(self, token: str) -> None: ...
    def acquire_exclusive_benchmark_slot(self, job_id: str) -> AbstractContextManager[None]: ...
    def get_capabilities(self) -> dict[str, str | bool]: ...


class _Stopped(Exception):
    def __init__(self, status: ExecutionStatus) -> None:
        self.status = status


class _Capture:
    def __init__(self, limit: int) -> None:
        self.data = bytearray()
        self.truncated = False
        self.limit = limit

    def drain(self, stream: BinaryIO) -> None:
        with stream:
            while chunk := stream.read(64 * 1024):
                available = self.limit - len(self.data)
                self.data.extend(chunk[:available])
                self.truncated |= len(chunk) > available


def _write_stdin(stream: BinaryIO, data: bytes) -> None:
    try:
        with stream:
            stream.write(data)
    except (BrokenPipeError, OSError):
        # The program may exit without consuming stdin.
        pass


def _supervise(
    request: ExecutionRequest, cwd: Path, env: dict[str, str], check: Callable[[], None]
) -> ExecutionResult:
    argv = request.argv
    data = request.stdin
    job = None
    control = None
    launch_error = None
    proc = None
    threads: list[threading.Thread] = []
    stdout = _Capture(request.output_limit_bytes)
    stderr = _Capture(request.output_limit_bytes)
    status: ExecutionStatus = "COMPLETED"
    diagnostic = None
    lifetime: tuple[int, int] | None = None
    pass_fds: tuple[int, ...] = ()
    started = monotonic()
    try:
        inherited_slot = os.environ.get(DELEGATED_SLOT)
        if sys.platform == "win32" or request.delegates_execution or inherited_slot:
            control = tempfile.TemporaryDirectory(
                prefix="fa-launch-", dir=Path(inherited_slot).parent if inherited_slot else None
            )
            launch_error = Path(control.name) / "spawn-failed"
            if request.delegates_execution:
                env[DELEGATED_SLOT] = str(Path(control.name) / "execution.lock")
        if sys.platform == "win32":
            from ._windows import Job, LAUNCHER

            job = Job()
            # The venv redirector can spawn Python before it joins the job. Launch
            # the trusted gate with the underlying interpreter directly.
            argv = [
                getattr(sys, "_base_executable", sys.executable),
                "-I",
                "-S",
                "-c",
                LAUNCHER,
                str(launch_error),
                *argv,
            ]
            data = b"G" + data
        elif control is not None:
            # A module may be terminated while it is supervising a separate process
            # group. Its private pipe closes even on a crash, waking that group's guard.
            lifetime = os.pipe()
            receipt = os.environ.get("FA_INTERNAL_TREE_RECEIPT")
            pass_fds = (lifetime[0],) if receipt is None else (lifetime[0], int(receipt))
            argv = [
                sys.executable,
                "-I",
                "-S",
                str(Path(__file__).with_name("_posix.py")),
                str(lifetime[0]),
                str(launch_error),
                "delegate" if request.delegates_execution else "run",
                *argv,
            ]
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name != "nt",
            pass_fds=pass_fds,
            shell=False,
        )
        if job is not None:
            job.attach(proc.pid)
        assert proc.stdin and proc.stdout and proc.stderr
        for thread in (
            threading.Thread(target=stdout.drain, args=(proc.stdout,)),
            threading.Thread(target=stderr.drain, args=(proc.stderr,)),
            threading.Thread(target=_write_stdin, args=(proc.stdin, data)),
        ):
            thread.start()
            threads.append(thread)
        while proc.poll() is None:
            check()
            sleep(0.01)
    except _Stopped as exc:
        status = exc.status
    finally:
        if job is not None:
            job.close()
        if lifetime:
            os.close(lifetime[0])
            os.close(lifetime[1])
        if proc is not None:
            # Clean up descendants even if their parent exited normally or crashed.
            if sys.platform != "win32" and lifetime is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            if lifetime is None and proc.poll() is None:
                proc.kill()
            proc.wait()
            for thread in threads:
                thread.join()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream and not stream.closed:
                    stream.close()
        if control is not None:
            if status == "COMPLETED" and launch_error is not None and launch_error.exists():
                status = "ERROR"
                diagnostic = "SpawnError"
            control.cleanup()
    return ExecutionResult(
        status=status,
        returncode=proc.returncode if proc and not diagnostic else None,
        diagnostic=diagnostic,
        stdout=bytes(stdout.data),
        stderr=bytes(stderr.data),
        stdout_truncated=stdout.truncated,
        stderr_truncated=stderr.truncated,
        elapsed_ms=(monotonic() - started) * 1000,
    )


class LocalExecutionService:
    def __init__(self, workspace: Path, *, worker_python: str = sys.executable) -> None:
        self.workspace = workspace.resolve(strict=True)
        if not self.workspace.is_dir():
            raise ValueError("workspace must be a directory")
        self._cancelled: set[str] = set()
        self._mutex = threading.Lock()
        self.worker_python = worker_python

    def cancel(self, token: str) -> None:
        with self._mutex:
            self._cancelled.add(token)

    def is_cancelled(self, token: str | None) -> bool:
        with self._mutex:
            return token is not None and token in self._cancelled

    def get_capabilities(self) -> dict[str, str | bool]:
        return {
            "process_tree": "windows-job-object" if os.name == "nt" else "posix-process-group",
            "wall_timeout": True,
            "bounded_output": True,
            "filesystem_sandbox": False,
            "network_sandbox": False,
            "memory_limit": False,
            "cpu_quota": False,
            "benchmark_slot": "user-tempdir; shared by cooperating local processes",
        }

    def acquire_exclusive_benchmark_slot(self, job_id: str) -> AbstractContextManager[None]:
        if not job_id:
            raise ValueError("job_id is required")
        return slot(lambda: None)

    def run_process(self, request: ExecutionRequest) -> ExecutionResult:
        started = monotonic()
        deadline = started + request.timeout_ms / 1000
        cwd = resolve_workspace_path(self.workspace, request.cwd)
        allowed = effective_environment(request.env)

        def check() -> None:
            if self.is_cancelled(request.cancel_token):
                raise _Stopped("CANCELLED")
            if monotonic() >= deadline:
                raise _Stopped("TIMEOUT")

        try:
            with slot(check):
                before = manifest(cwd) if request.capture_manifest else None
                check()
                result = _supervise(request, cwd, allowed, check)
                result.before_manifest = before
                if request.capture_manifest:
                    result.after_manifest = manifest(cwd)
        except _Stopped as exc:
            result = ExecutionResult(status=exc.status, elapsed_ms=0)
        except OSError as exc:
            result = ExecutionResult(status="ERROR", diagnostic=type(exc).__name__, elapsed_ms=0)
        result.elapsed_ms = (monotonic() - started) * 1000
        return result

    def run_worker_batch(self, request: WorkerBatchRequest) -> WorkerBatchResult:
        cwd = resolve_workspace_path(self.workspace, request.cwd)
        module = resolve_workspace_path(cwd, request.module_path)
        process = self.run_process(
            ExecutionRequest(
                argv=[self.worker_python, "-I", str(Path(__file__).with_name("_worker.py").resolve()),
                      str(module)],
                cwd=request.cwd,
                timeout_ms=request.timeout_ms,
                output_limit_bytes=request.output_limit_bytes,
                cancel_token=request.cancel_token,
                env=request.env,
                stdin=request.model_dump_json().encode(),
            )
        )
        items = [WorkerItemResult(status="NOT_RUN") for _ in request.items]
        index = 0
        active = finished = False
        status = process.status
        try:
            for line in process.stdout.splitlines():
                event = load_strict_json(line)
                if not active and not finished and event == {"start": index} and index < len(items):
                    active = True
                    items[index] = WorkerItemResult(status="INTERRUPTED")
                elif active and set(event) == {"index", "result"} and event["index"] == index:
                    item = WorkerItemResult.model_validate(event["result"])
                    if item.status not in ("RETURNED", "RAISED") or item.elapsed_ns is None:
                        raise ValueError("invalid worker result")
                    items[index] = item
                    active = False
                    index += 1
                elif not finished and index == len(items) and event == {"done": index}:
                    finished = True
                else:
                    raise ValueError("unexpected worker progress record")
        except (ValueError, KeyError, TypeError):
            finished = False
        if status == "COMPLETED" and (
            process.returncode != 0 or not finished or process.stdout_truncated
        ):
            status = "ERROR"
        return WorkerBatchResult(status=status, items=items, process=process)
