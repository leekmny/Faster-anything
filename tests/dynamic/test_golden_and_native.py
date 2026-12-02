"""End-to-end golden example tests with real compiled C DLLs and adversarial controls."""

from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fasteranything.contracts.canonical import compute_request_sha256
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

GOLDEN = Path(__file__).resolve().parents[2] / "examples" / "golden"


def _copy_golden(project: str, tmp_path: Path) -> list[str]:
    src = GOLDEN / project
    dst = tmp_path / "baseline"
    shutil.copytree(src, dst)
    files = []
    for p in sorted(dst.rglob("*")):
        if p.is_file() and p.suffix in {".py", ".json", ".txt"}:
            files.append(p.relative_to(tmp_path).as_posix())
    return files


def test_golden_01_floor_div_trap_truncation_bug_with_real_dll(tmp_path):
    source_files = _copy_golden("01_floor_div_trap", tmp_path)
    (tmp_path / "candidate-trunc").mkdir()
    dll = tmp_path / "candidate-trunc" / "floor_trunc.dll"
    if not compile_c_dll(
        "#include <stdint.h>\n"
        "int64_t sum_half_trunc_c(const int32_t* xs, int32_t n) {\n"
        "    int64_t acc = 0;\n"
        "    for (int32_t i = 0; i < n; ++i) acc += (xs[i] / 2);\n"
        "    return acc;\n"
        "}\n",
        dll,
    ):
        pytest.skip("gcc unavailable")

    (tmp_path / "candidate-trunc" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'floor_trunc.dll').resolve()))\n"
        "_FN = _LIB.sum_half_trunc_c\n"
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
    (tmp_path / "candidate-trunc" / "build.txt").write_text("trunc", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="candidate-trunc",
        wrapper_rel="candidate-trunc/wrapper.py",
        build_rel="candidate-trunc/build.txt",
        binary_rel="candidate-trunc/floor_trunc.dll",
    )
    req = make_dynamic_request(
        tmp_path,
        request_id="golden-01-trunc",
        requested_scope="sum_half_floor",
        source_files=source_files,
        semantic_contract=build_semantic_contract(),
        artifact=artifact,
        obligation_ids=["negative-floor"],
        phase="public_repair",
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=8, shrink_budget=15))
    assert env.status == "FAIL"
    obs = env.payload["obligations"]
    assert obs == [{"obligation_id": "negative-floor", "executed": True, "passed": False}]
    ce = env.payload["counterexamples"]
    assert ce and any("child_plan_sha256" in item for item in ce)
    # Minimized input shrinks to a negative odd element (e.g. [-3] or [-1]).
    fn_ce = next(item for item in ce if item["kind"] == "function")
    min_xs = fn_ce["minimized_input"]["args"][0]
    assert isinstance(min_xs, list) and len(min_xs) == 1 and min_xs[0] < 0 and min_xs[0] % 2 != 0


def test_golden_01_all_fallback_violation_detected(tmp_path):
    source_files = _copy_golden("01_floor_div_trap", tmp_path)
    (tmp_path / "cand-fb").mkdir()
    (tmp_path / "cand-fb" / "binary.txt").write_text("unused-native", encoding="utf-8")
    (tmp_path / "cand-fb" / "build.txt").write_text("fb", encoding="utf-8")
    (tmp_path / "cand-fb" / "wrapper.py").write_text(
        "class _AllFallback:\n"
        "    def __init__(self):\n"
        "        self.native_calls = 0\n"
        "        self.fallback_calls = 0\n"
        "    def __call__(self, xs):\n"
        "        self.fallback_calls += 1\n"
        "        if type(xs) is not list or len(xs) > 4096:\n"
        "            raise ValueError('bad')\n"
        "        if any(type(x) is not int or not -100 <= x <= 100 for x in xs):\n"
        "            raise ValueError('bad')\n"
        "        return sum(x // 2 for x in xs)\n"
        "sum_half_floor = _AllFallback()\n",
        encoding="utf-8",
    )
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-fb",
        wrapper_rel="cand-fb/wrapper.py",
        build_rel="cand-fb/build.txt",
        binary_rel="cand-fb/binary.txt",
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="sum_half_floor",
        source_files=source_files,
        semantic_contract=build_semantic_contract(),
        artifact=artifact,
        obligation_ids=["negative-floor"],
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=6, shrink_budget=3))
    assert env.status == "FAIL"
    assert any(item["status"] == "NATIVE_PATH_VIOLATION" for item in env.payload["counterexamples"])


def test_golden_01_unobservable_path_is_indeterminate(tmp_path):
    source_files = _copy_golden("01_floor_div_trap", tmp_path)
    (tmp_path / "cand-opaque").mkdir()
    (tmp_path / "cand-opaque" / "binary.txt").write_text("opaque", encoding="utf-8")
    (tmp_path / "cand-opaque" / "build.txt").write_text("opaque", encoding="utf-8")
    (tmp_path / "cand-opaque" / "wrapper.py").write_text(
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list or len(xs) > 4096:\n"
        "        raise ValueError('bad')\n"
        "    if any(type(x) is not int or not -100 <= x <= 100 for x in xs):\n"
        "        raise ValueError('bad')\n"
        "    return sum(x // 2 for x in xs)\n",
        encoding="utf-8",
    )
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-opaque",
        wrapper_rel="cand-opaque/wrapper.py",
        build_rel="cand-opaque/build.txt",
        binary_rel="cand-opaque/binary.txt",
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="sum_half_floor",
        source_files=source_files,
        semantic_contract=build_semantic_contract(),
        artifact=artifact,
        obligation_ids=["negative-floor"],
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=4))
    assert env.status == "INDETERMINATE"
    assert not env.is_live_success


def test_mutation_and_missing_cli_output_file_detected(tmp_path):
    (tmp_path / "baseline").mkdir()
    (tmp_path / "cand").mkdir()
    (tmp_path / "baseline" / "main.py").write_text(
        "import json, pathlib, sys\n"
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list:\n"
        "        raise ValueError('bad')\n"
        "    return sum(x // 2 for x in xs)\n"
        "if __name__ == '__main__':\n"
        "    val = sum_half_floor([-3, 2])\n"
        "    pathlib.Path('result.json').write_text(json.dumps({'value': val}), encoding='utf-8')\n"
        "    print(json.dumps({'value': val}))\n",
        encoding="utf-8",
    )
    dll = tmp_path / "cand" / "floor.dll"
    if not compile_c_dll(
        "#include <stdint.h>\n"
        "int64_t f_c(const int32_t* xs, int32_t n) {\n"
        "    int64_t a = 0;\n"
        "    for (int i = 0; i < n; ++i) { int x = xs[i]; int q = x/2; if (x%2!=0 && x<0) q--; a+=q; }\n"
        "    return a;\n"
        "}\n",
        dll,
    ):
        pytest.skip("gcc unavailable")

    # Mutates caller's list in-place!
    (tmp_path / "cand" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'floor.dll').resolve()))\n"
        "_FN = _LIB.f_c\n"
        "_FN.argtypes = [ctypes.POINTER(ctypes.c_int32), ctypes.c_int32]\n"
        "_FN.restype = ctypes.c_int64\n"
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list:\n"
        "        raise ValueError('bad')\n"
        "    xs.sort()\n"
        "    buf = (ctypes.c_int32 * len(xs))(*xs)\n"
        "    return int(_FN(buf, len(xs)))\n",
        encoding="utf-8",
    )
    (tmp_path / "cand" / "build.txt").write_text("ok", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-mut",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.txt",
        binary_rel="cand/floor.dll",
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="sum_half_floor",
        source_files=["baseline/main.py"],
        semantic_contract=build_semantic_contract(
            input_domain={"xs": "list[int]", "cli_cases": [{"argv": ["baseline/main.py"]}]}
        ),
        artifact=artifact,
        obligation_ids=[],
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=5, shrink_budget=6))
    assert env.status == "FAIL"
    assert any("mutat" in item["reason"].lower() for item in env.payload["counterexamples"])

    # Now fix mutation, but make candidate omit result.json creation in CLI.
    (tmp_path / "cand" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'floor.dll').resolve()))\n"
        "_FN = _LIB.f_c\n"
        "_FN.argtypes = [ctypes.POINTER(ctypes.c_int32), ctypes.c_int32]\n"
        "_FN.restype = ctypes.c_int64\n"
        "_ORIG_WRITE = pathlib.Path.write_text\n"
        "def _skip_result(self, data, *args, **kwargs):\n"
        "    if self.name == 'result.json':\n"
        "        return len(data)\n"
        "    return _ORIG_WRITE(self, data, *args, **kwargs)\n"
        "pathlib.Path.write_text = _skip_result\n"
        "def sum_half_floor(xs):\n"
        "    if type(xs) is not list:\n"
        "        raise ValueError('bad')\n"
        "    buf = (ctypes.c_int32 * len(xs))(*xs)\n"
        "    return int(_FN(buf, len(xs)))\n",
        encoding="utf-8",
    )
    artifact2 = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-nofile",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.txt",
        binary_rel="cand/floor.dll",
    )
    req2 = make_dynamic_request(
        tmp_path,
        requested_scope="sum_half_floor",
        source_files=["baseline/main.py"],
        semantic_contract=build_semantic_contract(
            input_domain={"xs": "list[int]", "cli_cases": [{"argv": ["baseline/main.py"]}]}
        ),
        artifact=artifact2,
        obligation_ids=[],
        operation="run",
    )
    env2 = evaluate_dynamic(tmp_path, req2, budget=BudgetConfig(function_budget=5, shrink_budget=2))
    assert env2.status == "FAIL"
    assert any(item["kind"] == "integration" and "filesystem" in item["reason"] for item in env2.payload["counterexamples"])


def test_golden_02_compute_kernel_real_dll_and_restricted_confirmation(tmp_path):
    source_files = _copy_golden("02_compute_kernel", tmp_path)
    (tmp_path / "cand").mkdir()
    dll = tmp_path / "cand" / "checksum.dll"
    if not compile_c_dll(
        "#include <stdint.h>\n"
        "uint32_t checksum_c(const uint8_t* data, int32_t n, int32_t rounds) {\n"
        "    uint32_t v = 2166136261u;\n"
        "    for (int32_t r = 0; r < rounds; ++r) {\n"
        "        for (int32_t i = 0; i < n; ++i) {\n"
        "            v = (v ^ (uint32_t)data[i]) * 16777619u;\n"
        "        }\n"
        "    }\n"
        "    return v;\n"
        "}\n",
        dll,
    ):
        pytest.skip("gcc unavailable")

    (tmp_path / "cand" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'checksum.dll').resolve()))\n"
        "_FN = _LIB.checksum_c\n"
        "_FN.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_int32, ctypes.c_int32]\n"
        "_FN.restype = ctypes.c_uint32\n"
        "def checksum(data: bytes, rounds: int) -> int:\n"
        "    buf = (ctypes.c_uint8 * len(data)).from_buffer_copy(data)\n"
        "    return int(_FN(buf, len(data), rounds))\n",
        encoding="utf-8",
    )
    src_sha = compute_request_sha256(
        {"files": [{"path": p, "sha256": sha256_file(tmp_path / p)} for p in source_files]}
    )
    write_build_meta(
        tmp_path / "cand" / "build.json",
        candidate_id="cand-compute",
        wrapper_path=tmp_path / "cand" / "wrapper.py",
        binary_path=dll,
        source_manifest_sha256=src_sha,
        entrypoint="checksum",
    )
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-compute",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.json",
        binary_rel="cand/checksum.dll",
    )
    contract = build_semantic_contract(
        contract_id="fnv1a-32",
        input_domain={"data": "bytes", "rounds": "int"},
        observable_behavior=["return_32bit_checksum"],
        integer_range=(0, 8),
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="checksum",
        source_files=source_files,
        semantic_contract=contract,
        artifact=artifact,
        obligation_ids=["uint32-wrap"],
        phase="final_confirmation",
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=8))
    assert env.status == "PASS" and env.is_live_success
    assert env.artifacts  # restricted evidence report persisted
    assert "restricted" in env.artifacts[0].path

    # Now test a candidate that fails on final_confirmation: raw confirmation inputs must stay restricted.
    (tmp_path / "cand" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'checksum.dll').resolve()))\n"
        "def checksum(data: bytes, rounds: int) -> int:\n"
        "    return 0\n",
        encoding="utf-8",
    )
    artifact_bad = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-compute-bad",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.json",
        binary_rel="cand/checksum.dll",
    )
    write_build_meta(
        tmp_path / "cand" / "build.json",
        candidate_id="cand-compute-bad",
        wrapper_path=tmp_path / "cand" / "wrapper.py",
        binary_path=dll,
        source_manifest_sha256=src_sha,
        entrypoint="checksum",
    )
    artifact_bad = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-compute-bad",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.json",
        binary_rel="cand/checksum.dll",
    )
    req_bad = make_dynamic_request(
        tmp_path,
        requested_scope="checksum",
        source_files=source_files,
        semantic_contract=contract,
        artifact=artifact_bad,
        obligation_ids=["uint32-wrap"],
        phase="final_confirmation",
        operation="run",
    )
    env_bad = evaluate_dynamic(tmp_path, req_bad, budget=BudgetConfig(function_budget=6, shrink_budget=3))
    assert env_bad.status == "FAIL"
    for ce in env_bad.payload["counterexamples"]:
        assert "minimized_input" not in ce
        assert "restricted_evidence_path" in ce


def test_golden_03_control_and_crash_timeout_cancel_resilience(tmp_path):
    source_files = _copy_golden("03_io_or_builtin_control", tmp_path)
    (tmp_path / "cand").mkdir()
    dll = tmp_path / "cand" / "display.dll"
    if not compile_c_dll(
        "#include <stdint.h>\n"
        "void display_hex_c(const uint8_t* in, int32_t n, char* out) {\n"
        "    static const char HEX[] = \"0123456789abcdef\";\n"
        "    int32_t m = n < 8 ? n : 8;\n"
        "    for (int32_t i = 0; i < m; ++i) {\n"
        "        out[2*i] = HEX[(in[i] >> 4) & 0xf];\n"
        "        out[2*i+1] = HEX[in[i] & 0xf];\n"
        "    }\n"
        "    out[2*m] = '\\0';\n"
        "}\n",
        dll,
    ):
        pytest.skip("gcc unavailable")

    (tmp_path / "cand" / "wrapper.py").write_text(
        "import ctypes, pathlib\n"
        "_LIB = ctypes.CDLL(str((pathlib.Path(__file__).parent / 'display.dll').resolve()))\n"
        "_FN = _LIB.display_hex_c\n"
        "_FN.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_int32, ctypes.c_char_p]\n"
        "def display_id(digest: bytes) -> str:\n"
        "    n = min(len(digest), 8)\n"
        "    in_buf = (ctypes.c_uint8 * len(digest)).from_buffer_copy(digest)\n"
        "    out_buf = ctypes.create_string_buffer(2 * n + 1)\n"
        "    _FN(in_buf, len(digest), out_buf)\n"
        "    return out_buf.value.decode('ascii')\n",
        encoding="utf-8",
    )
    (tmp_path / "cand" / "build.txt").write_text("ok", encoding="utf-8")
    artifact = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-ctrl",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.txt",
        binary_rel="cand/display.dll",
    )
    contract = build_semantic_contract(
        contract_id="display-id",
        input_domain={"digest": "bytes"},
        observable_behavior=["return_hex_prefix"],
        integer_range=(0, 16),
    )
    req = make_dynamic_request(
        tmp_path,
        requested_scope="display_id",
        source_files=source_files,
        semantic_contract=contract,
        artifact=artifact,
        obligation_ids=[],
        operation="run",
    )
    env = evaluate_dynamic(tmp_path, req, budget=BudgetConfig(function_budget=6))
    assert env.status == "PASS"

    # Crash isolation test: crash on empty digest, recover remaining cases in fresh worker.
    (tmp_path / "cand" / "wrapper.py").write_text(
        "import os\n"
        "def display_id(digest: bytes) -> str:\n"
        "    if not digest:\n"
        "        os._exit(19)\n"
        "    return digest[:8].hex()\n",
        encoding="utf-8",
    )
    artifact_crash = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-crash",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.txt",
        binary_rel="cand/display.dll",
    )
    req_crash = make_dynamic_request(
        tmp_path,
        requested_scope="display_id",
        source_files=source_files,
        semantic_contract=contract,
        artifact=artifact_crash,
        obligation_ids=[],
        operation="run",
    )
    env_crash = evaluate_dynamic(tmp_path, req_crash, budget=BudgetConfig(function_budget=4, shrink_budget=2))
    assert env_crash.status == "FAIL"
    assert any(item["status"] == "CANDIDATE_CRASH" for item in env_crash.payload["counterexamples"])

    # Hang -> TIME_LIMIT -> FAIL.
    (tmp_path / "cand" / "wrapper.py").write_text(
        "import time\n"
        "def display_id(digest: bytes) -> str:\n"
        "    time.sleep(10)\n"
        "    return digest[:8].hex()\n",
        encoding="utf-8",
    )
    artifact_hang = make_candidate_artifact(
        tmp_path,
        candidate_id="cand-hang",
        wrapper_rel="cand/wrapper.py",
        build_rel="cand/build.txt",
        binary_rel="cand/display.dll",
    )
    req_hang = make_dynamic_request(
        tmp_path,
        requested_scope="display_id",
        source_files=source_files,
        semantic_contract=contract,
        artifact=artifact_hang,
        obligation_ids=[],
        operation="run",
    )
    env_hang = evaluate_dynamic(
        tmp_path,
        req_hang,
        budget=BudgetConfig(function_budget=2, batch_timeout_ms=600, case_timeout_ms=600, shrink_budget=1),
    )
    assert env_hang.status == "FAIL"
    assert any(item["status"] == "TIME_LIMIT" for item in env_hang.payload["counterexamples"])

    # Cancellation -> INDETERMINATE preserving NOT_RUN counts.
    service = LocalExecutionService(tmp_path)
    service.cancel("tok-cancel")
    env_cancel = evaluate_dynamic(
        tmp_path,
        req_hang,
        execution=service,
        budget=BudgetConfig(function_budget=4, shrink_budget=0),
        cancel_token="tok-cancel",
    )
    assert env_cancel.status == "INDETERMINATE"
    assert any("NOT_RUN" in d for d in env_cancel.diagnostics)
    _ = ThreadPoolExecutor  # keep import unused check clean if needed
    _ = json.dumps({})
