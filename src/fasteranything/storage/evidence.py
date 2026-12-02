"""Rebind exported observations to their original requests, plans and native files."""

import os
import re
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from fasteranything.contracts import (
    BuildResult,
    CandidateArtifact,
    IntegrityError,
    SourceSnapshot,
    compute_request_sha256,
    load_strict_json,
    request_files,
    validate_request,
    validate_response,
)
from fasteranything.contracts.transitions import (
    validate_dynamic_prepare_to_run,
    validate_prepare_to_run,
    validate_static_to_dynamic,
)
from fasteranything.contracts.models import FileDigest, ProjectManifest
from ._files import digest, encode, identifier, local_file, read_object, write_atomic
from .store import KINDS, Store


def require(condition: Any, reason: str) -> None:
    if not condition:
        raise IntegrityError(reason)


def bind_files(root: Path, exchange: dict) -> dict:
    result = dict(exchange)
    for field in ("request", "response"):
        key = field + "_file"
        if key not in result:
            continue
        entry = result[key]
        path = entry if isinstance(entry, str) else FileDigest.model_validate(entry).path
        raw = local_file(root, path).read_bytes()
        sha = digest(raw)
        if isinstance(entry, dict):
            require(entry["sha256"] == sha, "module file digest mismatch")
        require(
            load_strict_json(raw) == result[field], "module file differs from recorded exchange"
        )
        result[key] = {"path": path, "sha256": sha}
    return result


class Evidence:
    def __init__(self, store: Store, con: sqlite3.Connection, job: str):
        self.job = job
        self.root = store.workspace(job)
        self.row = store._row(con, job)
        self.checkpoint = read_object(store.private(job), self.row["checkpoint"])
        self.records = {kind: store._records(con, job, kind) for kind in KINDS}
        self.files: dict[str, str] = {}
        self.candidates: dict[str, CandidateArtifact] = {}
        self.sources: set[str] = set()
        self.experiments: set[str] = set()
        self.checks: list[dict] = []
        self.fixture = read_object(store.private(job), self.row["spec"]).get("fixture") is True
        self.decision: dict = {}

    def file(self, f: FileDigest) -> None:
        if f.path in self.files:
            require(self.files[f.path] == f.sha256, "conflicting file digests")
            return
        path = local_file(self.root, f.path)
        require(
            path.is_file() and digest(path.read_bytes()) == f.sha256,
            "evidence file digest mismatch",
        )
        self.files[f.path] = f.sha256

    def verify(self) -> None:
        for data in self.records["source_snapshot"].values():
            snap = SourceSnapshot.model_validate(data)
            for f in snap.files:
                self.file(f)
            self.sources.add(compute_request_sha256(data))
        builds = {}
        for key, data in self.records["build"].items():
            build = BuildResult.model_validate(data)
            require(key == build.candidate_id, "build ID mismatch")
            for f in build.artifacts:
                self.file(f)
            builds[key] = build
        for key, data in self.records["candidate"].items():
            artifact = CandidateArtifact.model_validate(data)
            require(
                artifact.candidate_id == key and key in builds, "candidate lacks matching build"
            )
            build = builds[key]
            require(
                build.status == "BUILT"
                and build.exit_code == 0
                and build.provenance == artifact.provenance,
                "candidate build was unsuccessful or has different provenance",
            )
            for f in [
                *artifact.candidate_manifest.files,
                artifact.wrapper,
                artifact.build,
                artifact.binary,
            ]:
                self.file(f)
            contents = load_strict_json(local_file(self.root, artifact.build.path).read_bytes())
            require(
                BuildResult.model_validate(contents) == build,
                "build file differs from recorded build",
            )
            require(
                set((f.path, f.sha256) for f in artifact.candidate_manifest.files)
                == set((f.path, f.sha256) for f in [*build.artifacts, artifact.build])
                and artifact.binary in build.artifacts
                and artifact.wrapper in build.artifacts,
                "build artifacts differ from candidate",
            )
            if artifact.provenance:
                self.file(artifact.provenance.source)
                self.file(artifact.provenance.generated_source)
                self.file(artifact.provenance.lockfile)
                require(
                    any(
                        s["sha256"] == artifact.provenance.source.sha256
                        for snap in self.records["source_snapshot"].values()
                        for s in snap["files"]
                    ),
                    "built candidate source differs from the analyzed snapshot",
                )
                require(
                    artifact.provenance.generated_source in build.artifacts
                    and artifact.provenance.lockfile in build.artifacts,
                    "incomplete build provenance",
                )
                descriptor = Path(artifact.build.path).with_name("artifact.json").as_posix()
                self.file(FileDigest(path=descriptor, sha256=compute_request_sha256(data)))
                self.fixture |= artifact.provenance.fixture
            self.candidates[key] = artifact
        for row in self.records["patch"].values():
            if row.get("patch_file"):
                self.file(FileDigest.model_validate(row["patch_file"]))
            for e in row["entries"]:
                self.file(FileDigest(path=e["replacement"], sha256=e["after_sha256"]))
        for row in self.records["attempt"].values():
            if row.get("native_receipt"):
                f = FileDigest.model_validate(row["native_receipt"])
                self.file(f)
                raw = load_strict_json(local_file(self.root, f.path).read_bytes())
                require(
                    all(
                        raw.get(k) == row.get(k)
                        for k in ("native_calls", "fallback_calls", "loaded_binary_sha256")
                    ),
                    "native dispatch differs from recorded attempt",
                )
        self._verify_exchanges()
        self._verify_decision()

    def _experiment(self, reference: FileDigest, source_sha256: str) -> None:
        if reference.sha256 in self.experiments:
            return
        recipe = load_strict_json(local_file(self.root, reference.path).read_bytes())
        if isinstance(recipe, dict) and "project_manifest" in recipe:
            manifest = ProjectManifest.model_validate(recipe["project_manifest"])
            prefix = recipe["project_root"]
            snapshot = []
            for entry in manifest.snapshot.files:
                file = FileDigest(path=f"{prefix}/{entry.path}", sha256=entry.sha256)
                self.file(file)
                snapshot.append(file)
            permitted = {compute_request_sha256(manifest.staged_snapshot(prefix).model_dump(mode="json"))}
            if "snapshot_includes_resources" not in recipe:
                permitted.add(compute_request_sha256(SourceSnapshot(files=snapshot).model_dump(mode="json")))
            require(source_sha256 in permitted, "experiment source differs from verification input")
            for entry in [*manifest.resources, *manifest.representative_inputs]:
                self.file(FileDigest(path=f"{prefix}/{entry.path}", sha256=entry.sha256))
        self.experiments.add(reference.sha256)

    def _verify_exchanges(self) -> None:
        static: dict[str, list[tuple[Any, Any]]] = {}
        prepares: dict[tuple, list[tuple[Any, Any]]] = {}
        passed: dict[tuple, str] = {}
        ids: set[str] = set()
        context: tuple | None = None
        for kind, module in (
            ("static_result", "static"),
            ("dynamic_result", "dynamic"),
            ("benchmark", "benchmarks"),
        ):
            for key, data in self.records[kind].items():
                req = validate_request(module, data["request"])
                rep = validate_response(module, req, data["response"])
                require(
                    key == req.request_id and key not in ids and req.job_id == self.job,
                    "exchange belongs to another request or job",
                )
                ids.add(key)
                require(req.source_manifest_sha256 in self.sources, "unregistered source snapshot")
                for f in request_files(req):
                    self.file(f)
                if req.payload.get("experiment"):
                    self._experiment(
                        FileDigest.model_validate(req.payload["experiment"]),
                        req.source_manifest_sha256,
                    )
                identity = (
                    req.source_manifest_sha256,
                    req.optimization_mode,
                    req.requested_scope,
                    compute_request_sha256(req.payload.get("experiment")),
                )
                require(context is None or identity == context, "job verification context changed")
                context = identity
                phase = req.payload.get("phase")
                if module == "benchmarks":
                    phase = data.get("phase", phase or "selection")
                    require(
                        phase in {"selection", "final_confirmation"}
                        and req.payload.get("phase", phase) == phase,
                        "measurement phase mismatch",
                    )
                op = req.payload.get("operation", "run")
                cid = req.candidate_id
                if cid is not None:
                    require(
                        self.candidates.get(cid)
                        == CandidateArtifact.model_validate(req.payload["artifact"]),
                        "module checked a different candidate",
                    )
                    provenance = self.candidates[cid].provenance
                    if provenance is not None:
                        require(
                            provenance.semantic_contract_sha256 == req.semantic_contract_sha256,
                            "module used a different candidate contract",
                        )
                for target in req.comparison_targets or []:
                    if target.role == "candidate":
                        require(
                            self.candidates.get(target.target_id) == target.artifact,
                            "benchmark measured a different candidate",
                        )
                        required_phase = (
                            "final_confirmation"
                            if phase == "final_confirmation"
                            else "public_repair"
                        )
                        contracts = req.payload.get("target_contracts")
                        expected = (
                            compute_request_sha256(contracts[target.target_id])
                            if isinstance(contracts, dict)
                            else req.semantic_contract_sha256
                        )
                        require(
                            passed.get((target.target_id, required_phase)) == expected,
                            "benchmark lacks successful correctness checks",
                        )
                for f in [*rep.artifacts, *rep.cache_info.original_evidence]:
                    self.file(f)
                for field in ("request_file", "response_file"):
                    if field in data:
                        self.file(FileDigest.model_validate(data[field]))
                bind_files(self.root, data)
                self.fixture |= rep.fixture
                require(
                    not rep.cache_info.reused
                    or (module != "benchmarks" and phase != "final_confirmation"),
                    "cached independent verification or performance evidence",
                )
                if module == "static" and cid:
                    static.setdefault(cid, []).append((req, rep))
                if module == "dynamic" and cid:
                    self._bound(validate_static_to_dynamic, static.get(cid, []), req)
                    if rep.status == "PASS":
                        passed[cid, phase] = req.semantic_contract_sha256
                plan_key = (module, cid, phase, req.target_set_sha256)
                if op == "prepare":
                    prepares.setdefault(plan_key, []).append((req, rep))
                elif module == "benchmarks" or plan_key in prepares:
                    verifier = (
                        validate_prepare_to_run
                        if module == "benchmarks"
                        else validate_dynamic_prepare_to_run
                    )
                    self._bound(verifier, prepares.get(plan_key, []), req)
                plan_hash = (
                    req.test_plan_sha256
                    or req.benchmark_plan_sha256
                    or rep.payload.get("test_plan_sha256")
                    or rep.payload.get("benchmark_plan_sha256")
                )
                self.checks.append(
                    {
                        "module": module,
                        "request_id": key,
                        "candidate_id": cid,
                        "candidate_ids": [
                            t.target_id
                            for t in req.comparison_targets or []
                            if t.role == "candidate"
                        ],
                        "phase": phase,
                        "operation": op,
                        "fixture": rep.fixture,
                        "status": rep.status.value,
                        "request_sha256": req.request_sha256,
                        "plan_sha256": plan_hash
                        if isinstance(plan_hash, str) and re.fullmatch("[a-f0-9]{64}", plan_hash)
                        else None,
                    }
                )

    @staticmethod
    def _bound(verify, previous, following) -> None:
        for req, rep in previous:
            try:
                verify(req, rep, following, allow_fixture=True)
            except ValueError:
                continue
            return
        raise IntegrityError("missing matching earlier verification or prepared plan")

    def _verify_decision(self) -> None:
        decisions = [d for d in self.records["decision"].values() if d.get("outcome")]
        require(len(decisions) <= 1, "conflicting final decisions")
        if not decisions:
            require(self.row["state"] != "COMPLETED", "completed job lacks its decision")
            return
        self.decision = d = decisions[0]
        if self.row["state"] == "COMPLETED":
            require(d["outcome"] == self.row["outcome"], "decision outcome differs from job")
        cid = d.get("candidate_id")
        if not cid:
            require(
                d["outcome"] not in {"IMPROVED", "BASELINE_RETAINED"},
                "decision lacks frozen candidate",
            )
            return
        require(cid in self.candidates, "unknown frozen candidate")
        frozen = self.records["decision"].get("frozen")
        require(
            isinstance(frozen, dict) and frozen.get("candidate_id") == cid,
            "final decision lacks matching frozen selection",
        )
        selection = [
            c
            for c in self.checks
            if c["module"] == "benchmarks"
            and c["operation"] == "run"
            and c["phase"] == "selection"
            and c["status"] == "COMPLETED"
            and cid in c["candidate_ids"]
        ]
        independent = [c for c in self.checks if c["phase"] == "final_confirmation"]
        require(selection, "missing frozen candidate selection measurements")
        dynamic = [c for c in independent if c["module"] == "dynamic"]
        benchmark = [c for c in independent if c["module"] == "benchmarks"]
        require(
            all(c["candidate_id"] == cid for c in dynamic)
            and all(c["candidate_ids"] == [cid] for c in benchmark),
            "swapped final confirmation",
        )
        benchmark = [c for c in benchmark if c["operation"] == "run"]
        if (
            d["outcome"] in {"IMPROVED", "BASELINE_RETAINED"}
            or d.get("simulated_outcome")
            or "sufficient_samples" in d
        ):
            require(
                any(c["status"] == "PASS" and c["operation"] == "run" for c in dynamic)
                and any(c["status"] == "COMPLETED" for c in benchmark),
                "incomplete final confirmation",
            )
        require(
            d["outcome"] != "IMPROVED" or not (self.fixture or d.get("fixture")),
            "fixture adopted as live",
        )
        if d["outcome"] == "IMPROVED":
            require(
                any(
                    row.get("candidate_id") == cid
                    and row.get("valid") is True
                    and row.get("native_receipt")
                    and type(row.get("native_calls")) is int
                    and row["native_calls"] > 0
                    and row.get("loaded_binary_sha256") == self.candidates[cid].binary.sha256
                    for row in self.records["attempt"].values()
                ),
                "winner lacks native dispatch evidence",
            )
        if not selection or not isinstance(frozen, dict):
            return
        from fasteranything.core.decision import confirm, freeze

        select = self.records["benchmark"][selection[-1]["request_id"]]
        self._check_checkpoint("selection", select)
        if self.checkpoint.get("frozen"):
            require(self.checkpoint["frozen"] == frozen, "frozen record differs from checkpoint")
        if self.checkpoint.get("final_dynamic"):
            require(
                any(
                    self._matches_reference(
                        self.checkpoint["final_dynamic"],
                        self.records["dynamic_result"][c["request_id"]],
                    )
                    for c in dynamic
                ),
                "independent behavior checkpoint points to different evidence",
            )
        sampled = select["response"]["payload"]
        expected = freeze(
            sampled["metrics"],
            selection[-1]["candidate_ids"],
            sampled["environment_fingerprint"],
            sampled["ranking_uncertain"],
        )
        require(
            all(frozen.get(k) == v for k, v in expected.items()),
            "frozen selection does not match measurements",
        )
        final = [c for c in benchmark if c["status"] == "COMPLETED"]
        if final:
            require(len(final) == 1, "multiple independent confirmation measurements")
            result = self.records["benchmark"][final[0]["request_id"]]
            self._check_checkpoint("final_benchmark", result)
            old_plan = select["request"]["payload"]["plan"]
            new_plan = result["request"]["payload"]["plan"]
            require(
                not set(old_plan["workload_ids"]).intersection(new_plan["workload_ids"]),
                "independent workload was reused",
            )
            payload = result["response"]["payload"]
            expected = confirm(
                frozen,
                payload["metrics"],
                payload["environment_fingerprint"],
                threshold=d["threshold"],
                fixture=bool(self.fixture or d.get("fixture")),
            )
            require(
                all(d.get(k) == v for k, v in expected.items()),
                "decision differs from confirmed measurements",
            )

    @staticmethod
    def _matches_reference(ref: dict, exchange: dict) -> bool:
        return all(
            ref.get(k) and ref[k] == exchange.get(k) for k in ("request_file", "response_file")
        )

    def _check_checkpoint(self, key: str, exchange: dict) -> None:
        if key in self.checkpoint:
            require(
                self._matches_reference(self.checkpoint[key], exchange),
                "checkpoint points to a different measurement",
            )

    def report(self) -> dict:
        decision = self.decision
        public = {
            k: decision[k]
            for k in ("candidate_id", "outcome", "simulated_outcome")
            if decision.get(k) is not None and identifier(decision[k])
        }
        for k in (
            "fixture",
            "ranking_uncertain",
            "sufficient_samples",
            "partial_function_gain",
            "improvement_confirmed",
            "threshold",
        ):
            if isinstance(decision.get(k), (int, float, bool)):
                public[k] = decision[k]
        for k in ("workload_ci95", "function_ci95"):
            if isinstance(decision.get(k), list) and all(
                type(v) in (int, float) for v in decision[k]
            ):
                public[k] = decision[k]
        if isinstance(decision.get("reason"), str) and re.fullmatch(
            "[A-Z_]{1,80}", decision["reason"]
        ):
            public["reason"] = decision["reason"]
        candidates = [
            {
                "candidate_id": key,
                "wrapper_sha256": a.wrapper.sha256,
                "binary_sha256": a.binary.sha256,
                "build_sha256": a.build.sha256,
            }
            for key, a in self.candidates.items()
        ]
        return {
            "job_id": self.job,
            "state": self.row["state"],
            "outcome": self.row["outcome"],
            "fixture": bool(self.fixture or decision.get("fixture")),
            "decision": public,
            "candidates": candidates,
            "checks": self.checks,
            "source_sha256": sorted(self.sources),
        }


def export(store: Store, job: str, format: str) -> dict:
    if format not in {"json", "public", "internal"}:
        raise ValueError("unknown export format")
    with store.transaction() as con:
        evidence = Evidence(store, con, job)
        evidence.verify()
        report = evidence.report()
        home = store.private(job)
        folder = local_file(home, "exports")
        folder.mkdir(exist_ok=True)
        if format == "internal":
            path = local_file(home, "exports/evidence.zip")
            temp = folder / uuid4().hex
            try:
                with ZipFile(temp, "x", ZIP_DEFLATED) as archive:
                    archive.writestr("report.json", encode(report))
                    archive.writestr("records.json", encode(evidence.records))
                    rows = con.execute(
                        "SELECT * FROM event WHERE job_id=? ORDER BY sequence", (job,)
                    )
                    archive.writestr(
                        "events.json",
                        encode(
                            [{**dict(r), "payload": read_object(home, r["payload"])} for r in rows]
                        ),
                    )
                    for rel, expected in sorted(evidence.files.items()):
                        raw = local_file(evidence.root, rel).read_bytes()
                        require(digest(raw) == expected, "evidence changed during export")
                        archive.writestr("workspace/" + rel, raw)
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
        else:
            path = local_file(home, "exports/report.json")
            write_atomic(path, encode(report))
        return {
            "format": "internal" if format == "internal" else "public",
            "path": str(path),
            "report": report,
        }
