import hashlib
import shutil
import sys
from pathlib import Path

import pytest

from fasteranything.contracts.canonical import IntegrityError
from fasteranything.contracts.execution_models import WorkerBatchRequest, WorkerItem
from fasteranything.contracts.models import FileDigest, SemanticContract
from fasteranything.execution.service import LocalExecutionService


def floor_project(workspace):
    source = workspace / "floor.py"
    source.write_text(
        "def floor(xs: list[int]) -> int:\n"
        "    if type(xs) is not list or len(xs) > 4096:\n"
        "        raise ValueError('list required')\n"
        "    if any(type(x) is not int or not -100 <= x <= 100 for x in xs):\n"
        "        raise ValueError('outside range')\n"
        "    return sum(x // 2 for x in xs)\n",
        encoding="utf-8",
    )
    contract = SemanticContract(
        contract_id="floor",
        input_domain={"xs": {"type": "list[int]", "max_length": 4096}},
        observable_behavior=["sum of floors"],
        integer_range=(-100, 100),
        intermediate_overflow="Python integers",
        float_abs_tol=0,
        float_rel_tol=0,
        nonfinite_policy="outside domain",
        bool_int_policy="distinct",
        bytes_str_policy="distinct",
        exception_policy="preserve type",
        mutation_policy="none",
        alias_policy="preserve",
    )
    digest = FileDigest(path="floor.py", sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    return source.read_text(encoding="utf-8"), digest, contract


FLOOR_BODY = "xs.into_iter().map(|x| x.div_euclid(2)).sum()"


def prepare(workspace, *, body=FLOOR_BODY):
    from fasteranything.backends import RustBackend, RustSignature

    source, digest, contract = floor_project(workspace)
    signature = RustSignature.from_source(source, "floor", contract)
    execution = LocalExecutionService(workspace)
    backend = RustBackend(workspace, execution)
    candidate = backend.prepare(
        signature=signature, rust_body=body, source=digest, semantic_contract=contract,
        model="fixture-floor", prompt_version="test-v1", fixture=True,
    )
    return backend, candidate


def test_registry_reports_future_languages_and_whole_project(tmp_path):
    from fasteranything.backends import BackendRegistry, RustBackend

    registry = BackendRegistry(RustBackend(tmp_path, LocalExecutionService(tmp_path)))
    assert registry.get("RUST").language == "Rust"
    capabilities = registry.capabilities()
    for name in ("Go", "C++"):
        assert capabilities[name].status == "NOT_CONFIGURED"
    for name in ("Zig", "Nim", "Mojo", "Julia"):
        assert capabilities[name].status == "UNSUPPORTED"
    assert capabilities["Rust"].modes["WHOLE_PROJECT"] == "UNSUPPORTED"


def test_prepare_binds_a_unique_module_and_detects_changed_source(tmp_path):
    backend, first = prepare(tmp_path)
    _, second = prepare(tmp_path, body="xs.into_iter().map(|x| x / 2).sum()")
    assert first.candidate_id != second.candidate_id
    assert first.module_name != second.module_name
    (tmp_path / "floor.py").write_text("# changed", encoding="utf-8")
    with pytest.raises(IntegrityError):
        backend.build(first)


@pytest.mark.parametrize(
    "body",
    ["0 } fn surprise() -> i64 { 0", "std::process::exit(0)", 'include!("extra.rs")',
     "extern crate std as x; 0", "unsafe { 0 }", "#[path=\"extra.rs\"] mod extra; 0",
     "use core::include as matches; matches!(123)"],
)
def test_rejects_bodies_outside_the_pure_kernel(tmp_path, body):
    with pytest.raises(ValueError):
        prepare(tmp_path, body=body)


def test_unsupported_python_annotation_has_no_implicit_conversion(tmp_path):
    from fasteranything.backends import RustSignature

    _, _, contract = floor_project(tmp_path)
    with pytest.raises(ValueError, match="dict"):
        RustSignature.from_source("def floor(xs: dict) -> int: return 0", "floor", contract)


def test_missing_compiler_returns_blocked_without_publishing(tmp_path, monkeypatch):
    backend, candidate = prepare(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path / "no-tools"))
    result = backend.build(candidate)
    assert result.status == "BLOCKED" and result.exit_code != 0
    assert "rustc" in " ".join(result.diagnostics)
    with pytest.raises(FileNotFoundError):
        backend.describe_artifact(candidate)


@pytest.mark.parametrize(("msvc", "expected"), [(True, "READY"), (False, "BLOCKED")])
def test_msvc_linker_identity_with_a_shadowing_coreutils_link(tmp_path, monkeypatch, msvc, expected):
    from fasteranything.backends import _toolchain
    from fasteranything.contracts.execution_models import ExecutionResult

    compiler_dir = tmp_path / "VC tools"
    compiler_dir.mkdir()
    if msvc:
        (compiler_dir / "link.exe").touch()
    paths = {"cl.exe": compiler_dir / "cl.exe", "link.exe": tmp_path / "coreutils" / "link.exe"}
    monkeypatch.setattr(shutil, "which", lambda name: str(paths.get(name, tmp_path / name)))
    outputs = {
        "rustc": b"rustc 1.90.0\nhost: x86_64-pc-windows-msvc",
        "cargo": b"cargo 1.90.0", "maturin": b"maturin 1.10.2",
        "python": b'["CPython","3.12.10",[".pyd"]]',
    }

    def run(request):
        exe = Path(request.argv[0])
        if exe == compiler_dir / "link.exe":
            # A version banner can accompany a missing-input diagnostic.
            return ExecutionResult(status="COMPLETED", returncode=1221, elapsed_ms=1,
                                   stderr=b"Microsoft (R) Incremental Linker Version 14.44.35221.0\n")
        output = outputs.get(exe.name, b"link (GNU coreutils) 9.7")
        return ExecutionResult(status="COMPLETED", returncode=0, stdout=output, elapsed_ms=1)

    execution = LocalExecutionService(tmp_path)
    monkeypatch.setattr(execution, "run_process", run)
    tools = _toolchain.probe(tmp_path, execution, "python")
    assert tools.capability().status == expected
    if msvc:
        assert tools.versions["linker"] == "link.exe 14.44.35221.0"


def test_cleanup_recovers_a_partial_build_after_supervisor_exit(tmp_path):
    backend, candidate = prepare(tmp_path)
    work = tmp_path / "candidates" / candidate.candidate_id / ".building"
    work.mkdir()
    (work / "partial.whl").write_bytes(b"incomplete")
    backend.cleanup(candidate)
    assert not work.exists()
    assert (tmp_path / "floor.py").is_file()


def test_returning_the_input_list_requires_alias_preservation(tmp_path):
    from fasteranything.backends import RustSignature

    _, _, contract = floor_project(tmp_path)
    with pytest.raises(ValueError, match="alias"):
        RustSignature.from_source("def floor(xs: list[int]) -> list[int]:\n"
                                  "    result = xs\n    return result", "floor", contract)


def test_rejects_conflicting_element_domain(tmp_path):
    from fasteranything.backends import RustSignature

    source, _, contract = floor_project(tmp_path)
    contract.input_domain = {"xs": {"type": "list[int]", "element_type": "float"}}
    with pytest.raises(ValueError):
        RustSignature.from_source(source, "floor", contract)


def test_live_release_build_is_immutable_and_dispatch_counts_real_calls(tmp_path):
    backend, candidate = prepare(tmp_path)
    capability = backend.capabilities()
    if capability.status == "BLOCKED":
        pytest.skip("BLOCKED: " + "; ".join(capability.reasons))

    # A killed host may leave an unpublished wheel even though its OS locks were released.
    interrupted = tmp_path / "candidates" / candidate.candidate_id / ".building"
    interrupted.mkdir()
    (interrupted / "partial.whl").write_bytes(b"incomplete")
    result = backend.build(candidate)
    assert result.status == "BUILT", result.diagnostics
    artifact = backend.describe_artifact(candidate)
    assert result.candidate_id == artifact.candidate_id == candidate.candidate_id
    assert result.provenance == artifact.provenance
    assert artifact.provenance.fixture and artifact.provenance.toolchain["rustc"]
    assert "--release" in artifact.provenance.build_options
    assert "--locked" in artifact.provenance.build_options
    binary = tmp_path / artifact.binary.path
    assert binary.suffix == (".pyd" if sys.platform == "win32" else ".so")
    assert hashlib.sha256(binary.read_bytes()).hexdigest() == artifact.binary.sha256
    assert backend.build(candidate) == result
    backend.cleanup(candidate)
    assert backend.describe_artifact(candidate) == artifact

    worker = LocalExecutionService(tmp_path).run_worker_batch(WorkerBatchRequest(
        module_path=artifact.binary.path, function="invoke", items=[WorkerItem(args=[[-3, 2]])],
    ))
    assert worker.status == "COMPLETED" and worker.items[0].value == -1, worker.process
    wrapper_path = backend.create_invocation(artifact)
    probe = Path(__file__).with_name("dispatch_probe.py")
    shutil.copyfile(probe, tmp_path / probe.name)
    dispatched = LocalExecutionService(tmp_path).run_worker_batch(WorkerBatchRequest(
        module_path=probe.name, function="floor_paths", items=[WorkerItem(args=[wrapper_path])],
    ))
    assert dispatched.status == "COMPLETED" and dispatched.items[0].status == "RETURNED"
    values = dispatched.items[0].value
    assert values["checked"] == values["timed"] == values["control"] == -1
    assert values["errors"] == ["ValueError"] * 4
    assert values["checked_counts"] == {"loaded_binary_sha256": artifact.binary.sha256,
                                       "target_calls": 5, "native_calls": 1, "fallback_calls": 4}
    assert values["control_counts"]["native_calls"] == 0
    assert values["control_counts"]["fallback_calls"] == 1
    bad = tmp_path / "substituted"
    bad.mkdir()
    shutil.copyfile(tmp_path / wrapper_path, bad / "wrapper.py")
    (bad / binary.name).write_bytes(binary.read_bytes() + b"substitution")
    refusal = LocalExecutionService(tmp_path).run_worker_batch(WorkerBatchRequest(
        module_path=probe.name, function="floor_paths",
        items=[WorkerItem(args=["substituted/wrapper.py"])],
    ))
    assert refusal.items[0].status == "RAISED" and refusal.items[0].exception_type == "ValueError"
    (tmp_path / artifact.wrapper.path).write_bytes(b"# modified")
    with pytest.raises(IntegrityError):
        backend.create_invocation(artifact)


def test_wheel_rejects_substituted_extension_before_install(tmp_path):
    import csv
    import io
    import zipfile

    from fasteranything.backends.rust import _wheel_binary

    path = tmp_path / "candidate.whl"
    member = "fa_unique/fa_unique.pyd"
    record = io.StringIO()
    csv.writer(record).writerow([member, "sha256=incorrect", "6"])
    with zipfile.ZipFile(path, "w") as wheel:
        wheel.writestr(member, b"native")
        wheel.writestr("package.dist-info/RECORD", record.getvalue())
    with pytest.raises(IntegrityError):
        _wheel_binary(path, "fa_unique", [".pyd"])


def test_live_float_list_bool_and_bytes_preserve_types_and_python_calling_convention(tmp_path):
    from fasteranything.backends import RustBackend, RustSignature

    service = LocalExecutionService(tmp_path)
    backend = RustBackend(tmp_path, service)
    capability = backend.capabilities()
    if capability.status == "BLOCKED":
        pytest.skip("BLOCKED: " + "; ".join(capability.reasons))
    _, _, contract = floor_project(tmp_path)
    contract.input_domain = {
        "values": {"type": "list[float]"}, "enabled": {"type": "bool"}, "factor": {"type": "float"},
    }
    kernel = (
        "import math\n"
        "def pack(values: list[float], /, *, enabled: bool = True, factor: float = 1.0) -> bytes:\n"
        "    if not all(type(x) is float and math.isfinite(x) for x in values): return b'x'\n"
        "    if type(enabled) is not bool or not math.isfinite(factor): return b'x'\n"
        "    return bytes([bool(values), factor < 0, enabled])\n"
    )
    path = tmp_path / "pack.py"
    path.write_bytes(kernel.encode())
    signature = RustSignature.from_source(kernel, "pack", contract)
    prepared = backend.prepare(
        signature=signature,
        rust_body="vec![u8::from(!values.is_empty()), u8::from(factor < 0.0), u8::from(enabled)]",
        source=FileDigest(path="pack.py", sha256=hashlib.sha256(path.read_bytes()).hexdigest()),
        semantic_contract=contract, model="fixture-types", prompt_version="v1", fixture=True,
    )
    try:
        build = backend.build(prepared)
        assert build.status == "BUILT", build.diagnostics
        artifact = backend.describe_artifact(prepared)
        probe = Path(__file__).with_name("dispatch_probe.py")
        shutil.copyfile(probe, tmp_path / probe.name)
        checked = service.run_worker_batch(WorkerBatchRequest(
            module_path=probe.name, function="scalar_and_list_paths",
            items=[WorkerItem(args=[backend.create_invocation(artifact)])],
        ))
        assert checked.status == "COMPLETED" and checked.items[0].status == "RETURNED"
        result = checked.items[0].value
        assert result["outputs"] == ["010001", "000100", "78", "78", "78", "78"]
        assert result["counts"]["native_calls"] == 2
        assert result["counts"]["fallback_calls"] == 4
    finally:
        backend.cleanup(prepared)
