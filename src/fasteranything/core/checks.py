"""Signed exchanges and immutable eligibility evidence for the Stage 3 state machine."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from fasteranything.contracts import (
    BenchmarkStatus, CandidateArtifact, CheckStatus, IntegrityError, RequestEnvelope, ResponseEnvelope,
    SemanticContract, SourceSnapshot, compute_request_sha256, load_strict_json, validate_request,
    validate_response, verify_request_files,
)
from fasteranything.contracts.envelopes import PreparedPlan, PreparedTestPlan, verify_response_files
from fasteranything.contracts.models import FileDigest, StaticAnalysisResult
from fasteranything.contracts.transitions import (
    validate_dynamic_prepare_to_run, validate_prepare_to_run, validate_static_to_dynamic,
)
from fasteranything.execution import ExecutionService
from .adapters import (
    CLIAdapter, ExitCode, ModuleAdapter, ModuleID, PythonAdapter, Readiness, _publish, _workspace_path,
)
from .check_fixtures import FIXTURE_VERSION, FixtureModule

type CorrectnessPhase = Literal["public_repair", "final_confirmation"]
type BenchmarkPhase = Literal["selection", "final_confirmation"]


@dataclass(frozen=True)
class Exchange:
    request: RequestEnvelope
    response: ResponseEnvelope
    request_file: FileDigest
    response_file: FileDigest
    prepared: Exchange | None = None


class CheckError(RuntimeError):
    def __init__(self, capability: Readiness, exit_code: ExitCode, diagnostic: str):
        super().__init__(diagnostic)
        self.capability, self.exit_code, self.diagnostic = capability, exit_code, diagnostic


def _wire(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _file(relative: str, raw: bytes) -> FileDigest:
    return FileDigest(path=relative, sha256=hashlib.sha256(raw).hexdigest())


class ModuleChecks:
    def __init__(self, workspace: Path, execution: ExecutionService, *, job_id: str, scope: str,
                 source: SourceSnapshot, contract: SemanticContract, fixture: bool = False,
                 fixture_case: str = "improved", transport: Literal["cli", "python"] = "cli",
                 cancel_token: str | None = None, timeout_ms: int = 30_000,
                 experiment: FileDigest | None = None,
                 deterministic_versions: dict[ModuleID, str] | None = None):
        self.workspace = workspace.resolve(strict=True)
        self.execution = execution
        self.job_id, self.scope = job_id, scope
        self.source, self.contract, self.experiment = source, contract, experiment
        self.fixture, self.fixture_case = fixture, fixture_case
        self.cancel_token, self.timeout_ms = cancel_token, timeout_ms
        self.adapters: dict[ModuleID, ModuleAdapter] = {}
        self._passed: dict[tuple[str, str], tuple[Exchange, Exchange]] = {}
        self._selection: Exchange | None = None
        self._versions = dict(deterministic_versions or {})
        modules: tuple[ModuleID, ...] = ("static", "dynamic", "benchmarks")
        for module in modules:
            if fixture:
                self.adapters[module] = PythonAdapter(module, self.workspace, execution,
                    handler=FixtureModule(module, fixture_case), expected_fixture=True)
                self._versions[module] = FIXTURE_VERSION
            elif transport == "cli":
                self.adapters[module] = CLIAdapter(module, self.workspace, execution)
            elif transport == "python":
                self.adapters[module] = PythonAdapter(module, self.workspace, execution)
            else:
                raise ValueError("unknown module transport")

    def _request(self, module: ModuleID, fields: dict[str, Any], *,
                 artifact: CandidateArtifact | None = None, targets: list[dict[str, Any]] | None = None,
                 test_hash: str | None = None, benchmark_hash: str | None = None) -> RequestEnvelope:
        source = self.source.model_dump(mode="json")
        contract = self.contract.model_dump(mode="json")
        payload = {"source_manifest": source, "semantic_contract": contract, **fields}
        if self.experiment is not None:
            payload["experiment"] = self.experiment.model_dump(mode="json")
        if artifact is not None:
            payload["artifact"] = artifact.model_dump(mode="json")
        data = {"protocol_version": "0.1.0", "request_id": uuid4().hex, "job_id": self.job_id,
                "optimization_mode": "HYBRID_FUNCTION", "requested_scope": self.scope,
                "source_manifest_sha256": compute_request_sha256(source),
                "semantic_contract_sha256": compute_request_sha256(contract),
                "candidate_id": artifact.candidate_id if artifact else None,
                "comparison_targets": targets, "target_set_sha256":
                    compute_request_sha256(targets) if targets is not None else None,
                "test_plan_sha256": test_hash, "benchmark_plan_sha256": benchmark_hash, "payload": payload}
        return validate_request(module, {**data, "request_sha256": compute_request_sha256(data)})

    def _cache_key(self, module: ModuleID, request: RequestEnvelope) -> str | None:
        if module == "benchmarks" or (
            module == "dynamic" and (request.payload.get("phase") != "public_repair"
                                     or request.payload.get("operation") != "run")
        ):
            return None
        version = self.adapters[module].deterministic_version()
        if not version or version != self._versions.get(module, version):
            return None
        artifact = CandidateArtifact.model_validate(request.payload["artifact"])
        if not self.fixture and (artifact.provenance is None or not artifact.provenance.toolchain):
            return None
        content = request.model_dump(mode="json", exclude={"request_id", "request_sha256"})
        return compute_request_sha256({"request": content, "module": module, "version": version,
                                      "fixture": self.fixture, "case": self.fixture_case if self.fixture else None})

    def _load(self, file: FileDigest) -> dict[str, Any]:
        raw = _workspace_path(self.workspace, file.path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != file.sha256:
            raise IntegrityError("stored exchange bytes changed")
        data = load_strict_json(raw)
        if not isinstance(data, dict):
            raise ValueError("expected a stored JSON object")
        return data

    def _read_pair(self, request_file: FileDigest, response_file: FileDigest) -> Exchange:
        raw = self._load(response_file)
        module = raw.get("module_id")
        if module not in self.adapters:
            raise ValueError("unknown stored module")
        req = validate_request(module, self._load(request_file))
        reply = validate_response(module, req, raw)
        if (req.job_id != self.job_id or req.requested_scope != self.scope
                or req.optimization_mode != "HYBRID_FUNCTION" or reply.fixture != self.fixture
                or req.payload["source_manifest"] != self.source.model_dump(mode="json")
                or req.payload.get("experiment") != (
                    self.experiment.model_dump(mode="json") if self.experiment else None)):
            raise IntegrityError("stored exchange belongs to different job inputs")
        verify_request_files(self.workspace, req)
        verify_response_files(self.workspace, req, reply)
        return Exchange(req, reply, request_file, response_file)

    def restore(self, request_file: FileDigest, response_file: FileDigest, *,
                prepared: Exchange | None = None) -> Exchange:
        exchange = self._read_pair(request_file, response_file)
        req, reply = exchange.request, exchange.response
        if reply.cache_info.reused:
            evidence = reply.cache_info.original_evidence
            if len(evidence) != 2:
                raise IntegrityError("cached check requires its original signed exchange")
            origin = self._read_pair(*evidence)
            key = self._cache_key(reply.module_id, req)
            if (origin.response.cache_info.reused or not key
                    or self._cache_key(reply.module_id, origin.request) != key
                    or origin.response.module_version != self.adapters[reply.module_id].deterministic_version()
                    or self._rebind(req, origin, reply.cache_info.original_run_at) != reply):
                raise IntegrityError("cached check differs from its original evidence")
        if prepared is not None:
            previous = self._read_pair(prepared.request_file, prepared.response_file)
            if reply.module_id == "dynamic":
                validate_dynamic_prepare_to_run(previous.request, previous.response, req,
                                                allow_fixture=self.fixture)
            elif reply.module_id == "benchmarks":
                validate_prepare_to_run(previous.request, previous.response, req, allow_fixture=self.fixture)
            else:
                raise ValueError("unexpected preparation")
            return Exchange(req, reply, request_file, response_file, previous)
        return exchange

    def _rebind(self, request: RequestEnvelope, origin: Exchange, when: datetime | None) -> ResponseEnvelope:
        data = origin.response.model_dump(mode="json")
        data.update(request.model_dump(mode="json", exclude={"payload"}))
        data["cache_info"] = {"reused": True, "original_run_at": when,
                              "original_evidence": [origin.request_file, origin.response_file]}
        return validate_response(origin.response.module_id, request, data)

    def _call(self, module: ModuleID, req: RequestEnvelope, prepared: Exchange | None = None) -> Exchange:
        version = self.adapters[module].deterministic_version() if module != "benchmarks" else None
        verify_request_files(self.workspace, req)
        folder = f"exchanges/{req.request_id}"
        _workspace_path(self.workspace, folder).mkdir(parents=True, exist_ok=False)
        request_path, response_path = f"{folder}/request.json", f"{folder}/response.json"
        raw = _wire(req.model_dump(mode="json"))
        _publish(_workspace_path(self.workspace, request_path), raw)
        request_file = _file(request_path, raw)
        key = self._cache_key(module, req)
        index = _workspace_path(self.workspace, f"exchanges/cache/{key}.json") if key else None
        if index is not None and index.is_file():
            entry = load_strict_json(index.read_bytes())
            origin = self._read_pair(FileDigest.model_validate(entry["request"]),
                                     FileDigest.model_validate(entry["response"]))
            if (origin.response.cache_info.reused or origin.response.module_id != module
                    or origin.response.module_version != version
                    or self._cache_key(module, origin.request) != key):
                raise IntegrityError("cache entry does not match module, plan and inputs")
            reply = self._rebind(req, origin, datetime.fromisoformat(entry["at"]))
            data = _wire(reply.model_dump(mode="json"))
            _publish(_workspace_path(self.workspace, response_path), data)
        else:
            result = self.adapters[module].invoke(request_path, response_path,
                timeout_ms=self.timeout_ms, cancel_token=self.cancel_token)
            if result.exit_code or result.response is None:
                raise CheckError(result.capability, result.exit_code, result.diagnostic)
            reply = result.response
            data = _workspace_path(self.workspace, response_path).read_bytes()
            if validate_response(module, req, load_strict_json(data)) != reply:
                raise IntegrityError("published response differs from validated response")
            if reply.fixture != self.fixture or reply.cache_info.reused:
                raise IntegrityError("unexpected fixture or cached execution")
            if index is not None and reply.module_version == version and (
                reply.status in (CheckStatus.PASS, CheckStatus.FAIL)
                or (module == "static" and reply.status == CheckStatus.INDETERMINATE
                    and reply.payload.get("required_checks_complete") is True)
            ):
                index.parent.mkdir(exist_ok=True, parents=True)
                _publish(index, _wire({"request": request_file.model_dump(),
                                       "response": _file(response_path, data).model_dump(),
                                       "at": datetime.now(UTC).isoformat()}))
        return Exchange(req, reply, request_file, _file(response_path, data), prepared)

    def static(self, artifact: CandidateArtifact) -> Exchange:
        return self._call("static", self._request("static", {}, artifact=artifact))

    def dynamic(self, artifact: CandidateArtifact, static_exchange: Exchange, *,
                phase: CorrectnessPhase = "public_repair") -> Exchange:
        static = self.restore(static_exchange.request_file, static_exchange.response_file)
        result = StaticAnalysisResult.model_validate(static.response.payload)
        fields: dict[str, Any] = {"phase": phase, "obligation_ids": [o.obligation_id for o in result.obligations]}
        req = self._request("dynamic", {**fields, "operation": "prepare"}, artifact=artifact)
        validate_static_to_dynamic(static.request, static.response, req, allow_fixture=self.fixture)
        prepared = self._call("dynamic", req)
        if prepared.response.status != CheckStatus.INDETERMINATE:
            return prepared
        plan = PreparedTestPlan.model_validate(prepared.response.payload)
        run = self._request("dynamic", {
            **fields, "operation": "run", "test_plan": plan.test_plan.model_dump(mode="json"),
            "plan_evidence": [f.model_dump(mode="json") for f in prepared.response.artifacts],
        }, artifact=artifact, test_hash=plan.test_plan_sha256)
        validate_dynamic_prepare_to_run(req, prepared.response, run, allow_fixture=self.fixture)
        exchange = self._call("dynamic", run, prepared)
        if exchange.response.status == CheckStatus.PASS:
            self.register_correctness(static, exchange)
        return exchange

    def register_correctness(self, static: Exchange, dynamic: Exchange) -> None:
        static = self.restore(static.request_file, static.response_file)
        dynamic = self.restore(dynamic.request_file, dynamic.response_file, prepared=dynamic.prepared)
        if dynamic.prepared is None or dynamic.response.status != CheckStatus.PASS:
            raise IntegrityError("benchmark eligibility needs complete passing dynamic evidence")
        validate_static_to_dynamic(static.request, static.response, dynamic.request, allow_fixture=self.fixture)
        candidate = dynamic.request.candidate_id
        assert candidate is not None
        phase = str(dynamic.request.payload["phase"])
        if phase == "final_confirmation":
            public = self._passed.get((candidate, "public_repair"))
            if public is None or dynamic.request.test_plan_sha256 == public[1].request.test_plan_sha256:
                raise IntegrityError("confirmation needs an independently prepared dynamic plan")
        self._passed[candidate, phase] = (static, dynamic)

    def register_selection(self, exchange: Exchange) -> None:
        selection = self.restore(exchange.request_file, exchange.response_file, prepared=exchange.prepared)
        if (selection.prepared is None or selection.response.module_id != "benchmarks"
                or selection.request.payload.get("phase") != "selection"
                or selection.response.status != BenchmarkStatus.COMPLETED):
            raise IntegrityError("confirmation needs a completed selection exchange")
        self._selection = selection

    def benchmark(self, artifacts: list[CandidateArtifact], *, phase: BenchmarkPhase) -> Exchange:
        if not artifacts:
            raise ValueError("benchmark needs a correctness-checked candidate")
        targets: list[dict[str, Any]] = [{"target_id": "baseline", "role": "baseline",
            "correctness_passed": True, "snapshot": self.source.model_dump(mode="json"), "artifact": None}]
        contracts = {}
        for artifact in artifacts:
            check_phase = "final_confirmation" if phase == "final_confirmation" else "public_repair"
            pair = self._passed.get((artifact.candidate_id, check_phase))
            if pair is None:
                raise IntegrityError("target lacks passing correctness evidence")
            self.register_correctness(*pair)
            dynamic = pair[1].request
            wire = artifact.model_dump(mode="json")
            if dynamic.payload["artifact"] != wire:
                raise IntegrityError("candidate changed since correctness checks")
            contracts[artifact.candidate_id] = dynamic.payload["semantic_contract"]
            targets.append({"target_id": artifact.candidate_id, "role": "candidate", "correctness_passed": True,
                            "snapshot": artifact.candidate_manifest.model_dump(mode="json"), "artifact": wire})
        targets.sort(key=lambda target: target["target_id"])
        fields = {"phase": phase, "target_contracts": contracts}
        req = self._request("benchmarks", {**fields, "operation": "prepare"}, targets=targets)
        prepared = self._call("benchmarks", req)
        if prepared.response.status != BenchmarkStatus.COMPLETED:
            return prepared
        plan = PreparedPlan.model_validate(prepared.response.payload)
        if phase == "final_confirmation":
            if self._selection is None or self._selection.prepared is None:
                raise IntegrityError("confirmation needs recorded selection evidence")
            previous = PreparedPlan.model_validate(self._selection.prepared.response.payload)
            whole = {k for k, v in (plan.plan.workload_roles or {}).items() if v == "full_workload"}
            prior = {k for k, v in (previous.plan.workload_roles or {}).items() if v == "full_workload"}
            if whole & prior:
                raise IntegrityError("confirmation must use independent workload IDs")
            eligible = {t.target_id: t.artifact for t in self._selection.request.comparison_targets or []}
            if any(eligible.get(artifact.candidate_id) != artifact for artifact in artifacts):
                raise IntegrityError("confirmation candidate differs from the selection set")
        run = self._request("benchmarks", {
            **fields, "operation": "run", "plan": plan.plan.model_dump(mode="json"),
            "plan_evidence": [f.model_dump(mode="json") for f in prepared.response.artifacts],
        }, targets=targets, benchmark_hash=plan.benchmark_plan_sha256)
        validate_prepare_to_run(req, prepared.response, run, allow_fixture=self.fixture)
        with self.execution.acquire_exclusive_benchmark_slot(self.job_id):
            exchange = self._call("benchmarks", run, prepared)
        if phase == "selection" and exchange.response.status == BenchmarkStatus.COMPLETED:
            self.register_selection(exchange)
        return exchange
