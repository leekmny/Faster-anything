"""CLI protocol, exit-code, prepare/run handshake, and CLIAdapter integration tests."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fasteranything.contracts.canonical import compute_request_sha256, load_strict_json
from fasteranything.contracts.envelopes import validate_response
from fasteranything.contracts.transitions import validate_dynamic_prepare_to_run
from fasteranything.core.adapters import CLIAdapter
from fasteranything.dynamic import BudgetConfig, evaluate_dynamic
from fasteranything.execution import LocalExecutionService

from ._helpers import (
    build_semantic_contract,
    compile_c_dll,
    make_candidate_artifact,
    make_dynamic_request,
    sha256_file,
    write_build_meta,
)

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "contracts"


def _setup_native_floor_workspace(tmp_path: Path) -> tuple[Path, dict]:
    (tmp_path / "baseline").mkdir(parents=True, exist_ok=True)
    (tmp_path / "candidate-a").mkdir(parents=True, exist_ok=True)
    (tmp_path / "baseline" / "main.py").write_text(
        "import json, pathlib, sys\n"
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list or len(xs) > 4096:\n"
        "        raise ValueError('bad list')\n"
        "    if any(type(x) is not int or not -100 <= x <= 100 for x in xs):\n"
        "        raise ValueError('bad item')\n"
        "    return sum(x // 2 for x in xs)\n"
        "if __name__ == '__main__':\n"
        "    xs = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding='utf-8'))\n"
        "    print(json.dumps({'value': sum_half_floor(xs)}))\n",
        encoding="utf-8",
    )
    dll_path = tmp_path / "candidate-a" / "floor_native.dll"
    if not compile_c_dll(
        "#include <stdint.h>\n"
        "int64_t sum_half_floor_c(const int32_t* xs, int32_t n) {\n"
        "    int64_t acc = 0;\n"
        "    for (int32_t i = 0; i < n; ++i) {\n"
        "        int32_t x = xs[i];\n"
        "        int32_t q = x / 2;\n"
        "        int32_t r = x % 2;\n"
        "        if (r != 0 && x < 0) q -= 1;\n"
        "        acc += q;\n"
        "    }\n"
        "    return acc;\n"
        "}\n",
        dll_path,
    ):
        pytest.skip("gcc unavailable for real native DLL test")

    (tmp_path / "candidate-a" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'floor_native.dll').resolve()))\n"
        "_FN = _LIB.sum_half_floor_c\n"
        "_FN.argtypes = [ctypes.POINTER(ctypes.c_int32), ctypes.c_int32]\n"
        "_FN.restype = ctypes.c_int64\n"
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list or len(xs) > 4096:\n"
        "        raise ValueError('bad list')\n"
        "    if any(type(x) is not int or not -100 <= x <= 100 for x in xs):\n"
        "        raise ValueError('bad item')\n"
        "    buf = (ctypes.c_int32 * len(xs))(*xs)\n"
        "    return int(_FN(buf, len(xs)))\n",
        encoding="utf-8",
    )
    src_sha = compute_request_sha256(
        {"files": [{"path": "baseline/main.py", "sha256": sha256_file(tmp_path / "baseline" / "main.py")}]}
    )
    write_build_meta(
        tmp_path / "candidate-a" / "build.json",
        candidate_id="candidate-a",
        wrapper_path=tmp_path / "candidate-a" / "wrapper.py",
        binary_path=dll_path,
        source_manifest_sha256=src_sha,
        entrypoint="sum_half_floor",
    )
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="candidate-a",
        wrapper_rel="candidate-a/wrapper.py",
        build_rel="candidate-a/build.json",
        binary_rel="candidate-a/floor_native.dll",
    )
    return tmp_path, artifact


def test_prepare_then_run_via_cli_adapter_and_real_native_dll(tmp_path):
    ws, artifact = _setup_native_floor_workspace(tmp_path)
    contract = build_semantic_contract()
    prepare_req = make_dynamic_request(
        ws,
        request_id="dyn-prepare-1",
        source_files=["baseline/main.py"],
        semantic_contract=contract,
        artifact=artifact,
        obligation_ids=["negative-floor"],
        phase="final_confirmation",
        operation="prepare",
    )
    (ws / "prepare.request.json").write_text(json.dumps(prepare_req), encoding="utf-8")

    adapter = CLIAdapter("dynamic", ws, LocalExecutionService(ws))
    assert adapter.capability() == "READY"
    prep_res = adapter.invoke("prepare.request.json", "prepare.response.json")
    assert prep_res.exit_code == 0 and prep_res.capability == "READY"
    assert prep_res.response is not None
    assert prep_res.response.status == "INDETERMINATE"
    assert not prep_res.response.fixture

    test_plan = prep_res.response.payload["test_plan"]
    run_req = make_dynamic_request(
        ws,
        request_id="dyn-run-1",
        source_files=["baseline/main.py"],
        semantic_contract=contract,
        artifact=artifact,
        obligation_ids=["negative-floor"],
        phase="final_confirmation",
        operation="run",
        test_plan=test_plan,  # type: ignore[arg-type]
    )
    # Cross-stage contract transition must accept live prepared plan without allow_fixture.
    validated_run = validate_dynamic_prepare_to_run(
        prepare_req, prep_res.response.model_dump(mode="json"), run_req, allow_fixture=False
    )
    assert validated_run.test_plan_sha256 == prep_res.response.payload["test_plan_sha256"]

    (ws / "run.request.json").write_text(json.dumps(run_req), encoding="utf-8")
    run_res = adapter.invoke("run.request.json", "run.response.json")
    assert run_res.exit_code == 0 and run_res.response is not None
    assert run_res.response.status == "PASS"
    assert run_res.response.is_live_success
    assert run_res.response.payload["function_cases_passed"] >= 1
    assert run_res.response.payload["integration_cases_passed"] >= 1


@pytest.mark.parametrize(
    ("bad_kind", "expected_code"),
    [
        ("duplicate_key", 2),
        ("bad_schema", 2),
        ("bad_request_sha", 3),
        ("tampered_binary", 3),
        ("path_escape", 3),
        ("timeout", 4),
    ],
)
def test_cli_exit_codes_and_atomic_preservation(tmp_path, bad_kind, expected_code):
    (tmp_path / "baseline").mkdir()
    (tmp_path / "candidate").mkdir()
    (tmp_path / "baseline" / "main.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "candidate" / "wrapper.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "candidate" / "build.txt").write_text("b", encoding="utf-8")
    (tmp_path / "candidate" / "bin.txt").write_text("bin", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="cand",
        wrapper_rel="candidate/wrapper.py",
        build_rel="candidate/build.txt",
        binary_rel="candidate/bin.txt",
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="f",
        source_files=["baseline/main.py"],
        semantic_contract=build_semantic_contract(input_domain={"x": "int"}),
        artifact=artifact,
        obligation_ids=[],
        operation="prepare",
    )
    (tmp_path / "out.json").write_bytes(b"keep-existing")
    extra_args: list[str] = []
    req_name = "req.json"
    resp_name = "out.json"

    if bad_kind == "duplicate_key":
        (tmp_path / req_name).write_bytes((FIXTURES / "negative" / "duplicate.json").read_bytes())
    elif bad_kind == "bad_schema":
        (tmp_path / req_name).write_text("{}", encoding="utf-8")
    elif bad_kind == "bad_request_sha":
        req["request_sha256"] = "0" * 64
        (tmp_path / req_name).write_text(json.dumps(req), encoding="utf-8")
    elif bad_kind == "tampered_binary":
        (tmp_path / req_name).write_text(json.dumps(req), encoding="utf-8")
        (tmp_path / "candidate" / "bin.txt").write_text("tampered", encoding="utf-8")
    elif bad_kind == "path_escape":
        (tmp_path / req_name).write_text(json.dumps(req), encoding="utf-8")
        resp_name = "../escape.json"
    elif bad_kind == "timeout":
        req["payload"]["operation"] = "run"
        plan = {"plan_id": "p", "scenarios": ["s1"]}
        req["payload"]["test_plan"] = plan
        req["test_plan_sha256"] = compute_request_sha256(plan)
        req["request_sha256"] = compute_request_sha256(req)
        (tmp_path / req_name).write_text(json.dumps(req), encoding="utf-8")
        extra_args = ["--timeout-ms", "0"]

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fasteranything.dynamic",
            "--request",
            req_name,
            "--response",
            resp_name,
            *extra_args,
        ],
        cwd=tmp_path,
        capture_output=True,
    )
    assert proc.returncode == expected_code
    assert (tmp_path / "out.json").read_bytes() == b"keep-existing"
    assert not list(tmp_path.glob(".fa-dyn-resp-*"))


@pytest.mark.parametrize("operation", ["prepare", "run"])
def test_whole_project_returns_unsupported(tmp_path, operation):
    (tmp_path / "main.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "w.py").write_text("def f(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "bin.txt").write_text("bin", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path, candidate_id="c1", wrapper_rel="w.py", build_rel="b.txt", binary_rel="bin.txt"
    )
    req = make_dynamic_request(
        tmp_path,
        optimization_mode="WHOLE_PROJECT",
        requested_scope="f",
        source_files=["main.py"],
        semantic_contract=build_semantic_contract(input_domain={"x": "int"}),
        artifact=artifact,
        obligation_ids=["ob-1"],
        operation=operation,
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=2))
    assert env.status == "UNSUPPORTED"
    assert not env.fixture
    validated = validate_response("dynamic", req, load_strict_json(env.model_dump_json()))
    assert validated.status == "UNSUPPORTED"


def test_external_resource_contract_returns_unsupported(tmp_path):
    (tmp_path / "main.py").write_text("def fetch(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "w.py").write_text("def fetch(x):\n    return x\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "bin.txt").write_text("bin", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path, candidate_id="c1", wrapper_rel="w.py", build_rel="b.txt", binary_rel="bin.txt"
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="fetch",
        source_files=["main.py"],
        semantic_contract=build_semantic_contract(
            input_domain={"x": "int", "requires_network": True}
        ),
        artifact=artifact,
        obligation_ids=[],
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req)
    assert env.status == "UNSUPPORTED"
    assert any("network" in d.lower() for d in env.diagnostics)
