"""File-backed Python and CLI adapters publish only validated module replies."""

from dataclasses import dataclass
from importlib import import_module
from importlib.util import find_spec
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic
from typing import Literal, Protocol

from fasteranything.contracts import (
    IntegrityError, RequestEnvelope, ResponseEnvelope, load_strict_json, request_files,
    validate_request, validate_response, verify_request_files,
)
from fasteranything.contracts.envelopes import verify_response_files
from fasteranything.contracts.execution_models import ExecutionRequest
from fasteranything.execution import ExecutionService, resolve_workspace_path

type ModuleID = Literal["static", "dynamic", "benchmarks"]
type Readiness = Literal["READY", "FIXTURE_ONLY", "NOT_CONFIGURED", "BLOCKED"]
type ExitCode = Literal[0, 1, 2, 3, 4]


@dataclass(frozen=True)
class AdapterResult:
    capability: Readiness
    exit_code: ExitCode
    response: ResponseEnvelope | None = None
    diagnostic: str = ""


class ModuleAdapter(Protocol):
    module_id: ModuleID

    def capability(self) -> Readiness: ...
    def deterministic_version(self) -> str | None: ...

    def invoke(self, request_path: str, response_path: str, *, timeout_ms: int = 30_000,
               cancel_token: str | None = None) -> AdapterResult: ...


class PythonHandler(Protocol):
    def __call__(self, request: RequestEnvelope, *, workspace: Path, execution: ExecutionService,
                 timeout_ms: int, cancel_token: str | None) -> object: ...


def _workspace_path(workspace: Path, name: str) -> Path:
    try:
        return resolve_workspace_path(workspace, name)
    except (ValueError, RuntimeError) as exc:
        raise IntegrityError("path is outside the allowed workspace") from exc


def _publish(path: Path, data: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".fa-response-", delete=False) as out:
        temp_path = Path(out.name)
        try:
            out.write(data)
        except BaseException:
            out.close()
            temp_path.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def _protect_output(output: Path, protected_paths: list[Path]) -> None:
    for existing in protected_paths:
        if output == existing or (output.exists() and existing.samefile(output)):
            raise IntegrityError("response must not replace a request, input or evidence file")


class _FileAdapter:
    def __init__(self, module_id: ModuleID, workspace: Path, execution: ExecutionService,
                 *, expected_fixture: bool = False):
        if module_id not in ("static", "dynamic", "benchmarks"):
            raise ValueError("unknown fasteranything module")
        self.module_id = module_id
        self.workspace = workspace.resolve(strict=True)
        self.execution = execution
        self.expected_fixture = expected_fixture

    def capability(self) -> Readiness:
        raise NotImplementedError

    def deterministic_version(self) -> str | None:
        try:
            version = getattr(import_module(f"fasteranything.{self.module_id}"), "DETERMINISTIC_VERSION", None)
        except Exception:
            return None
        return version if isinstance(version, str) and version else None

    def _call(self, source: Path, output: Path, timeout_ms: int, cancel_token: str | None) -> ExitCode:
        raise NotImplementedError

    def invoke(self, request_path: str, response_path: str, *, timeout_ms: int = 30_000,
               cancel_token: str | None = None) -> AdapterResult:
        readiness = self.capability()
        if readiness not in ("READY", "FIXTURE_ONLY"):
            return AdapterResult(readiness, 1, diagnostic="module entrypoint unavailable")
        try:
            if timeout_ms <= 0:
                raise ValueError("timeout must be positive")
            source = _workspace_path(self.workspace, request_path)
            output = _workspace_path(self.workspace, response_path)
            raw_request = source.read_bytes()
            request = validate_request(self.module_id, load_strict_json(raw_request))
            verify_request_files(self.workspace, request)
            inputs = [source, *(_workspace_path(self.workspace, f.path) for f in request_files(request))]
            _protect_output(output, inputs)
            with TemporaryDirectory(prefix=".fa-call-", dir=self.workspace) as directory:
                stage = Path(directory)
                private_request = stage / "request.json"
                private_request.write_bytes(raw_request)
                private_response = stage / "response.json"
                code = self._call(private_request, private_response, timeout_ms, cancel_token)
                if code:
                    return AdapterResult(readiness, code, diagnostic={
                        1: "module execution or output failed", 2: "module rejected protocol or inputs",
                        3: "module integrity check failed", 4: "module cancelled or timed out",
                    }[code])
                staged = _workspace_path(self.workspace, private_response.relative_to(self.workspace).as_posix())
                raw_response = staged.read_bytes()
                response = validate_response(self.module_id, request, load_strict_json(raw_response))
                if response.fixture != self.expected_fixture or response.cache_info.reused:
                    raise IntegrityError("unexpected fixture or externally cached response")
                if source.read_bytes() != raw_request:
                    raise IntegrityError("module request changed during execution")
                verify_request_files(self.workspace, request)
                verify_response_files(self.workspace, request, response)
                evidence_paths = [_workspace_path(self.workspace, f.path) for f in response.artifacts]
                if any(path.is_relative_to(stage) for path in evidence_paths):
                    raise IntegrityError("evidence must survive the invocation")
                output = _workspace_path(self.workspace, response_path)
                _protect_output(output, [*inputs, *evidence_paths])
                _publish(output, raw_response)
            return AdapterResult("FIXTURE_ONLY" if response.fixture else readiness, 0, response)
        except IntegrityError:
            return AdapterResult(readiness, 3, diagnostic="workspace or integrity check failed")
        except ValueError:
            return AdapterResult(readiness, 2, diagnostic="invalid protocol document or argument")
        except OSError:
            return AdapterResult(readiness, 1, diagnostic="module input/output unavailable")
        except Exception:
            return AdapterResult(readiness, 1, diagnostic="module execution failed")


class CLIAdapter(_FileAdapter):
    def capability(self) -> Readiness:
        try:
            spec = find_spec(f"fasteranything.{self.module_id}.__main__")
        except ModuleNotFoundError as exc:
            return "NOT_CONFIGURED" if exc.name == f"fasteranything.{self.module_id}" else "BLOCKED"
        except (ImportError, ValueError):
            return "BLOCKED"
        if spec and spec.loader:
            return "FIXTURE_ONLY" if self.expected_fixture else "READY"
        return "NOT_CONFIGURED"

    def _call(self, source: Path, output: Path, timeout_ms: int, cancel_token: str | None) -> ExitCode:
        result = self.execution.run_process(ExecutionRequest(
            argv=[sys.executable, "-I", "-m", f"fasteranything.{self.module_id}",
                  "--request", source.relative_to(self.workspace).as_posix(),
                  "--response", output.relative_to(self.workspace).as_posix()],
            delegates_execution=True, timeout_ms=timeout_ms, cancel_token=cancel_token,
        ))
        if result.status in ("CANCELLED", "TIMEOUT"):
            return 4
        if result.status != "COMPLETED":
            return 1
        if result.returncode in (0, 2, 3, 4):
            return result.returncode  # type: ignore[return-value]
        return 1


class PythonAdapter(_FileAdapter):
    """A team package may export handle_request or inject a cooperative handler."""

    def __init__(self, module_id: ModuleID, workspace: Path, execution: ExecutionService,
                 *, handler: PythonHandler | None = None, expected_fixture: bool = False):
        super().__init__(module_id, workspace, execution, expected_fixture=expected_fixture)
        self.handler = handler

    def deterministic_version(self) -> str | None:
        version = getattr(self.handler, "deterministic_version", None)
        if isinstance(version, str) and version:
            return version
        return super().deterministic_version()

    def capability(self) -> Readiness:
        if self.handler is None:
            name = f"fasteranything.{self.module_id}"
            try:
                self.handler = getattr(import_module(name), "handle_request", None)
            except ModuleNotFoundError as exc:
                return "NOT_CONFIGURED" if exc.name == name else "BLOCKED"
            except Exception:
                return "BLOCKED"
        if not callable(self.handler):
            return "NOT_CONFIGURED"
        return "FIXTURE_ONLY" if self.expected_fixture else "READY"

    def _call(self, source: Path, output: Path, timeout_ms: int, cancel_token: str | None) -> ExitCode:
        assert self.handler is not None
        request = validate_request(self.module_id, load_strict_json(source.read_bytes()))
        started = monotonic()
        try:
            result = self.handler(request, workspace=self.workspace, execution=self.execution,
                                  timeout_ms=timeout_ms, cancel_token=cancel_token)
        except (TimeoutError, InterruptedError):
            return 4
        except IntegrityError:
            return 3
        except ValueError:
            return 2
        except Exception:
            return 1
        if (monotonic() - started) * 1000 >= timeout_ms:
            return 4
        if isinstance(result, ResponseEnvelope):
            result = result.model_dump(mode="json")
        try:
            raw = json.dumps(result, allow_nan=False, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError):
            return 2
        output.write_bytes(raw)
        return 0
