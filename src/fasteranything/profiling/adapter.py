"""Profiler extension boundary and the standard-library implementation."""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from fasteranything.contracts import ExecutionRequest, load_strict_json
from fasteranything.execution.service import LocalExecutionService
from .project import Command, ProfileSpec, relocate_argv


def amdahl_bound(active_ns: int, wall_ns: int) -> float | None:
    """Infinite acceleration of a measured, non-overlapping sequential interval."""
    if wall_ns <= 0 or active_ns < 0 or active_ns >= wall_ns:
        return None
    return wall_ns / (wall_ns - active_ns)


@dataclass
class ProfileWorkload:
    root: Path
    control: Path
    spec: ProfileSpec
    command: Command
    targets: list[str]
    line_ends: dict[str, int]
    workload_sha256: str
    unknown_native_packages: list[str]


class ProfilerAdapter(Protocol):
    def profile(self, workload: ProfileWorkload) -> dict[str, Any]: ...


class CProfileAdapter:
    def __init__(self, execution_factory: Callable[[Path], LocalExecutionService] = LocalExecutionService):
        self.execution_factory = execution_factory

    def profile(self, workload: ProfileWorkload) -> dict[str, Any]:
        spec, command = workload.spec, workload.command
        config_path = workload.control / "profile-input.json"
        output = workload.control / "profile-result.json"
        argv = relocate_argv(command.argv, command.absolute_indices, workload.root, spec.cwd)
        argv[0] = command.original_executable
        config_path.write_text(
            json.dumps(
                {
                    "root": str(workload.root),
                    "targets": workload.targets,
                    "ends": workload.line_ends,
                    "mode": command.mode,
                    "entry": argv[command.entry_index],
                    "args": argv[command.entry_index + 1 :],
                    "orig_argv": argv,
                }
            ),
            encoding="utf-8",
        )
        run = self.execution_factory(workload.root).run_process(
            ExecutionRequest(
                argv=[
                    command.interpreter,
                    *command.flags,
                    str(Path(__file__).with_name("_runner.py")),
                    str(config_path),
                    str(output),
                ],
                cwd=spec.cwd,
                env=spec.env,
                stdin=spec.stdin.encode(),
                timeout_ms=spec.timeout_ms,
            )
        )
        success = run.status == "COMPLETED" and run.returncode == 0 and output.is_file()
        raw = load_strict_json(output.read_bytes()) if output.is_file() else {}
        reasons = list(raw.get("interval_limitations", []))
        if not success:
            reasons.append("workload did not complete successfully with profiling evidence")
        if workload.unknown_native_packages:
            reasons.append("external packages may execute unobserved native or parallel work")
        wall = raw.get("entry_wall_ns", 0)
        active = raw.get("target_union_ns", 0)
        if not reasons and not (0 <= active < wall):
            reasons.append("a finite sequential bound could not be estimated")
        fraction = None if reasons else active / wall
        evidence = raw.get("native_io", [])
        warnings = []
        if wall and sum(row["self_seconds"] for row in evidence) * 1e9 >= wall * 0.10:
            warnings.append(
                "Native code or I/O accounted for at least 10% of profiled entrypoint wall time."
            )
        elif any(row.get("project_calls", 0) for row in evidence):
            warnings.append("Direct project calls to native code or I/O were observed.")
        if fraction is not None and fraction < 0.05:
            warnings.append("The selected intervals occupied less than 5% of this workload.")
        return {
            "adapter": "cProfile/pstats",
            "workload_sha256": workload.workload_sha256,
            "functions": raw.get("functions", []),
            "native_io": evidence,
            "warnings": warnings,
            "python_version": raw.get("python_version"),
            "entry_wall_ns": wall or None,
            "amdahl": {
                "method": "union of active selected Python frames / profiled entrypoint wall time",
                "target_union_ns": active if raw else None,
                "fraction": fraction,
                "max_speedup": None if reasons else amdahl_bound(active, wall),
                "reason": "; ".join(reasons) if reasons else None,
            },
            "execution": {
                "status": run.status,
                "returncode": run.returncode,
                "evidence_complete": success,
                "stdout_sha256": None
                if run.stdout_truncated
                else hashlib.sha256(run.stdout).hexdigest(),
                "stderr_sha256": None
                if run.stderr_truncated
                else hashlib.sha256(run.stderr).hexdigest(),
                "stdout_truncated": run.stdout_truncated,
                "stderr_truncated": run.stderr_truncated,
                "diagnostic": run.diagnostic,
            },
        }
