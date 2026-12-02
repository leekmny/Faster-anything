import hashlib
import shutil
from pathlib import Path

import pytest

from fasteranything.backends import RustSignature, native_registry, prepare_native
from fasteranything.contracts.execution_models import WorkerBatchRequest, WorkerItem
from fasteranything.contracts.models import FileDigest
from fasteranything.execution.service import LocalExecutionService

from .test_native import prepare
from .test_rust import floor_project


@pytest.mark.parametrize(("language", "body"), [
    ("Go", "b := []byte{0,0,0}; if len(values)>0 {b[0]=1}; if factor<0 {b[1]=1}; "
           "if enabled {b[2]=1}; return b"),
    ("C++", "return {std::uint8_t(!values.empty()), std::uint8_t(factor < 0), std::uint8_t(enabled)};"),
])
def test_scalar_and_list_boundaries(tmp_path, language, body):
    service = LocalExecutionService(tmp_path)
    backend = native_registry(tmp_path, service).get(language)
    cap = backend.capabilities()
    if cap.status == "BLOCKED":
        pytest.skip("BLOCKED: " + "; ".join(cap.reasons))
    _, _, contract = floor_project(tmp_path)
    contract.input_domain = {}
    text = ("def pack(values:list[float], /, *, enabled:bool=True, factor:float=1.) -> bytes:\n"
            "    return b'x'\n")
    source = FileDigest(path="pack.py", sha256=hashlib.sha256(text.encode()).hexdigest())
    (tmp_path / "pack.py").write_bytes(text.encode())
    signature = RustSignature.from_source(text, "pack", contract)
    candidate = prepare_native(backend, signature=signature, body=body, source=source,
                               semantic_contract=contract, fixture=True, model="types", prompt_version="1.2")
    build = backend.build(candidate)
    assert build.status == "BUILT", build.diagnostics
    wrapper = backend.create_invocation(backend.describe_artifact(candidate))
    shutil.copyfile(Path(__file__).with_name("dispatch_probe.py"), tmp_path / "probe.py")
    result = service.run_worker_batch(WorkerBatchRequest(module_path="probe.py",
                function="scalar_and_list_paths", items=[WorkerItem(args=[wrapper])]))
    assert result.status == "COMPLETED" and result.items[0].status == "RETURNED", result
    detail = result.items[0].value
    assert detail["outputs"] == ["010001", "000100", "78", "78", "78", "78"]
    assert detail["counts"]["native_calls"] == 2 and detail["counts"]["fallback_calls"] == 4


def test_go_panic_is_native_error_and_next_call_survives(tmp_path):
    service, backend, candidate = prepare(tmp_path, "Go", body="return xs[0]")
    cap = backend.capabilities()
    if cap.status == "BLOCKED":
        pytest.skip("BLOCKED: " + "; ".join(cap.reasons))
    assert backend.build(candidate).status == "BUILT"
    wrapper = backend.create_invocation(backend.describe_artifact(candidate))
    shutil.copyfile(Path(__file__).with_name("dispatch_probe.py"), tmp_path / "probe.py")
    result = service.run_worker_batch(WorkerBatchRequest(module_path="probe.py",
                function="exercise_go_error", items=[WorkerItem(args=[wrapper])]))
    assert result.status == "COMPLETED" and result.items[0].status == "RETURNED"
    from fasteranything.contracts.tagged_codec import decode
    errors, counts = decode(result.items[0].value)
    assert errors == ["candidate panic", "candidate panic", 12, "candidate panic"]
    assert counts["native_calls"] == 4 and counts["fallback_calls"] == 0
