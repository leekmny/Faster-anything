"""Shared acceptance paths use hand-written candidate input and actual native bits."""
import hashlib
import runpy
import shutil
from pathlib import Path

import pytest

from fasteranything.backends import RustSignature, native_registry, prepare_native
from fasteranything.contracts import IntegrityError
from fasteranything.contracts.execution_models import WorkerBatchRequest, WorkerItem
from fasteranything.execution.service import LocalExecutionService
from fasteranything.porting.workload import read_evidence

from .test_rust import FLOOR_BODY, floor_project

BODIES = {
    "Rust": (FLOOR_BODY, "xs.iter().map(|x| x / 2).sum()"),
    "Go": ("var s int64\nfor _, x := range xs { s += x >> 1 }; return s",
           "var s int64\nfor _, x := range xs { s += x / 2 }; return s"),
    "C++": ("std::int64_t s = 0; for (auto x : xs) s += x/2 - (x%2 < 0); return s;",
            "std::int64_t s = 0; for (auto x : xs) s += x/2; return s;"),
}


def prepare(root, language, index=0, body=None):
    service = LocalExecutionService(root)
    backend = native_registry(root, service).get(language)
    text, source, contract = floor_project(root)
    signature = RustSignature.from_source(text, "floor", contract)
    candidate = prepare_native(backend, signature=signature, body=body or BODIES[language][index],
                               source=source, semantic_contract=contract, fixture=True,
                               model="handwritten-fixture", prompt_version="1.2")
    return service, backend, candidate


@pytest.mark.parametrize("language,missing", [("Go", "CGO C compiler"), ("C++", "cmake"), ("Rust", "rustc")])
def test_missing_toolchain_is_blocked(tmp_path, monkeypatch, language, missing):
    _, backend, candidate = prepare(tmp_path, language)
    monkeypatch.setenv("PATH", str(tmp_path / "missing"))
    capability = backend.capabilities()
    assert capability.status == "BLOCKED" and missing in " ".join(capability.reasons)
    assert backend.build(candidate).status == "BLOCKED"
    with pytest.raises(FileNotFoundError):
        backend.describe_artifact(candidate)


@pytest.mark.parametrize("language", BODIES)
def test_shared_backend_acceptance(tmp_path, language):
    import json
    service, backend, first = prepare(tmp_path, language)
    cap = backend.capabilities()
    if cap.status == "BLOCKED":
        pytest.skip("BLOCKED: " + "; ".join(cap.reasons))
    _, _, wrong = prepare(tmp_path, language, 1)
    assert first.candidate_id != wrong.candidate_id and first.module_name != wrong.module_name
    shutil.copyfile(Path(__file__).with_name("dispatch_probe.py"), tmp_path / "dispatch_probe.py")

    def check(fn, *args):
        return service.run_worker_batch(WorkerBatchRequest(module_path="dispatch_probe.py",
                                            function=fn, items=[WorkerItem(args=args)]))

    for candidate, expected in ((first, -1), (wrong, 0)):
        result = backend.build(candidate)
        assert result.status == "BUILT", result.diagnostics
        artifact = backend.describe_artifact(candidate)
        assert result == backend.build(candidate)
        assert result.provenance == artifact.provenance and result.provenance.target_language == language
        assert result.provenance.fixture and set(cap.toolchain.items()) <= set(result.provenance.toolchain.items())
        assert hashlib.sha256((tmp_path / artifact.binary.path).read_bytes()).hexdigest() == artifact.binary.sha256
        path = backend.create_invocation(artifact)
        batch = check("floor_paths", path)
        assert batch.status == "COMPLETED" and batch.items[0].status == "RETURNED", batch
        detail = batch.items[0].value
        assert detail["checked"] == detail["timed"] == expected
        assert (detail["checked"] == detail["control"]) == (candidate is first)
        assert detail["checked_counts"] == dict(loaded_binary_sha256=artifact.binary.sha256,
                                                target_calls=5, native_calls=1, fallback_calls=4)
        receipts = tmp_path / candidate.candidate_id
        receipts.mkdir()
        (receipts / "calls.json").write_text(json.dumps(detail["control_counts"]))
        assert read_evidence(receipts, artifact.binary.sha256).reason == "NO_NATIVE_CALLS"
        crash = service.run_worker_batch(WorkerBatchRequest(
            module_path="dispatch_probe.py", function="crash_after_dispatch",
            items=[WorkerItem(args=[path, crash]) for crash in (False, True, False)]))
        assert crash.status == "ERROR" and [x.status for x in crash.items] == [
            "RETURNED", "INTERRUPTED", "NOT_RUN"]
        assert check("crash_after_dispatch", path, False).items[0].value == expected
        if language == "Go":
            bind = runpy.run_path(str(tmp_path / path))["bind"]
            original = runpy.run_path(str(tmp_path / "floor.py"))["floor"]
            with pytest.raises(RuntimeError, match="isolated"):
                bind(original)
            evidence = {}
            assert bind(original, applied=True, evidence=evidence)([-3, 2]) == expected
            assert evidence["native_calls"] == 1
            assert evidence["loaded_binary_sha256"] == artifact.binary.sha256
            control = {}
            assert bind(original, applied=True, evidence=control, all_fallback=True)([-3, 2]) == -1
            assert control["loaded_binary_sha256"] is None and control["native_calls"] == 0
        backend.cleanup(candidate)
        (tmp_path / artifact.wrapper.path).write_bytes(b"# altered")
        with pytest.raises(IntegrityError):
            backend.create_invocation(artifact)


@pytest.mark.parametrize("language", ["Go", "C++"])
def test_extra_source_is_rejected_before_build(tmp_path, language):
    _, backend, candidate = prepare(tmp_path, language)
    path = tmp_path / "candidates" / candidate.candidate_id / "src" / "extra.go"
    path.write_text("package main")
    with pytest.raises(IntegrityError, match="manifest"):
        backend.build(candidate)
