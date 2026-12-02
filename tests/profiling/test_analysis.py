import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from fasteranything.contracts import IntegrityError, ProjectManifest, SemanticContract


GOLDEN = Path(__file__).resolve().parents[2] / "examples" / "golden"
READY = {"Rust tools (Windows)": "READY", "Go tools (Windows)": "READY"}


def test_profiler_matches_files_through_a_temp_directory_alias(tmp_path, monkeypatch):
    physical = tmp_path / "physical"
    alias = tmp_path / "alias"
    physical.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(physical)],
                       check=True, capture_output=True)
    else:
        alias.symlink_to(physical, target_is_directory=True)
    monkeypatch.setattr(tempfile, "tempdir", str(alias))
    result = analyze(GOLDEN / "01_floor_div_trap", "sum_half_floor")
    row, = [f for f in result["profile"]["functions"] if f["target"] == "main.py:sum_half_floor"]
    assert row["calls"] == 1 and row["active_ns"] > 0


def analyze(project, target, **options):
    from fasteranything.profiling import analyze_project

    return analyze_project(
        {"project_path": str(project), "targets": [target], **options},
        tool_capabilities=READY,
    )


@pytest.mark.parametrize(
    ("folder", "name", "count"),
    [
        ("01_floor_div_trap", "sum_half_floor", 1),
        ("02_compute_kernel", "checksum", 3),
        ("03_io_or_builtin_control", "display_id", 1),
    ],
)
def test_profiles_original_golden_entrypoint(folder, name, count):
    result = analyze(GOLDEN / folder, name, representative_inputs=["input.json"])
    manifest = ProjectManifest.model_validate(result["project_manifest"])
    target = f"main.py:{name}"
    assert manifest.selected_targets == [target]
    assert target not in manifest.retained_python and "main.py:<module>" in manifest.retained_python
    assert manifest.representative_inputs[0].path == "input.json"
    row = next(f for f in result["profile"]["functions"] if f["target"] == target)
    assert row["calls"] == count and row["line_end"] >= row["line_start"] > 0
    assert row["self_seconds"] >= 0 and row["cumulative_seconds"] >= row["self_seconds"]
    assert row["callers"] and result["profile"]["workload_sha256"]
    (selection,) = result["selections"]
    if name == "sum_half_floor":
        assert selection["supported"] and "MAX_ITEMS = 4096" in selection["source"]
        contract = SemanticContract.model_validate(selection["semantic_contract"])
        assert contract.input_domain["xs"] == {
            "type": "list[int]",
            "element_type": "int",
            "max_length": 4096,
            "integer_range": [-100, 100],
        }
        assert contract.integer_range == (-100, 100)
    elif name == "checksum":
        assert selection["supported"] and row["argument_shapes"]["data"]["max_length"] == 4096
        assert result["language_recommendation_report"]["recommendations"][target][0] == "rust"
    else:
        assert not selection["supported"]  # str result is outside the first porting domain
        assert any("native" in message.lower() for message in result["profile"]["warnings"])
        assert result["profile"]["amdahl"]["max_speedup"] < 1.05


def test_cheap_direct_native_call_is_reported_with_measured_share(tmp_path):
    (tmp_path / "main.py").write_text(
        "import zlib\n"
        "def work():\n"
        "    return sum(x * x for x in range(100_000)) + zlib.crc32(b'x')\n"
        "print(work())\n"
    )
    profile = analyze(tmp_path, "work")["profile"]
    evidence = profile["native_io"]
    crc, = [row for row in evidence if "zlib.crc32" in row["name"]]
    assert crc["calls"] == crc["project_calls"] == 1
    assert any("native" in warning.lower() for warning in profile["warnings"])
    measured_ns = sum(row["self_seconds"] for row in evidence) * 1e9
    claims_ten_percent = any("at least 10%" in warning for warning in profile["warnings"])
    assert claims_ten_percent == (measured_ns >= profile["entry_wall_ns"] * 0.10)


def test_nested_intervals_do_not_double_count_and_concurrent_work_has_no_bound(tmp_path):
    from fasteranything.profiling import amdahl_bound

    assert amdahl_bound(4, 100) == pytest.approx(1.0416666667)
    assert amdahl_bound(100, 100) is None
    (tmp_path / "main.py").write_text(
        "import time\ndef inner(x: int) -> int:\n    time.sleep(0.04)\n    return x\n"
        "def outer(x: int) -> int:\n    return inner(x)\nouter(1)\ntime.sleep(0.08)\n"
    )
    profile = analyze(tmp_path, "outer", targets=["outer", "inner"])["profile"]
    times = {row["qualname"]: row["active_ns"] for row in profile["functions"]}
    assert 0 < times["inner"] <= times["outer"]
    assert profile["amdahl"]["target_union_ns"] == times["outer"]
    assert 0 < profile["amdahl"]["fraction"] < 1
    with (tmp_path / "main.py").open("a") as f:
        f.write(
            "import threading\nt=threading.Thread(target=outer,args=(2,))\nt.start()\nt.join()\n"
        )
    concurrent = analyze(tmp_path, "outer")["profile"]["amdahl"]
    assert concurrent["max_speedup"] is None and concurrent["reason"]


def test_snapshot_invalidates_source_and_input_changes(tmp_path):
    from fasteranything.profiling import verify_analysis

    project = tmp_path / "project"
    shutil.copytree(GOLDEN / "01_floor_div_trap", project)
    first = analyze(project, "sum_half_floor", representative_inputs=["input.json"])
    verify_analysis(project, first)
    (project / "input.json").write_text("[]")
    with pytest.raises(IntegrityError):
        verify_analysis(project, first)
    second = analyze(project, "sum_half_floor", representative_inputs=["input.json"])
    assert second["analysis_key"] != first["analysis_key"]
    with (project / "main.py").open("a") as f:
        f.write("\n# source edited\n")
    with pytest.raises(IntegrityError):
        analyze(
            project,
            "sum_half_floor",
            expected_source_manifest_sha256=first["source_manifest_sha256"],
        )


def test_module_cwd_argv_stdin_env_and_project_writes_are_isolated(tmp_path):
    directory = tmp_path / "app"
    pkg = directory / "pkg"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").touch()
    (pkg / "helper.py").write_text("def twice(x: int) -> int:\n    return x * 2\n")
    (pkg / "job.py").write_text(
        "from .helper import twice\nimport json, os, sys\nfrom pathlib import Path\n"
        "Path('output.txt').write_text('changed')\n"
        "print(json.dumps([sys.argv[1:], Path.cwd().name, os.environ['LANG'], "
        "sys.stdin.readline().strip(), twice(3), __package__, sys.flags.optimize]))\n"
    )
    result = analyze(
        tmp_path,
        "twice",
        entrypoint="app/pkg/job.py",
        cwd="app",
        argv=[sys.executable, "-O", "-m", "pkg.job", "a b", "--"],
        stdin="hello\n",
        env={"LANG": "C"},
    )
    output = json.dumps([["a b", "--"], "app", "C", "hello", 6, "pkg", 1]) + os.linesep
    assert (
        result["profile"]["execution"]["stdout_sha256"]
        == hashlib.sha256(output.encode()).hexdigest()
    )
    assert not (directory / "output.txt").exists()
    assert "app/output.txt" in result["profile"]["changed_resources"]
    assert "LANG" in result["project_manifest"]["environment_keys"]
    assert "app/pkg/helper.py" in result["project_manifest"]["modules"]
    assert "twice" in result["project_manifest"]["calls"]["app/pkg/job.py:<module>"]


def test_transitive_helpers_are_extracted_without_executing_unselected_modules(tmp_path):
    (tmp_path / "main.py").write_text(
        "from math import floor\nDIVISOR = 2\ndef helper(x: int) -> int:\n"
        "    return floor(x / DIVISOR)\ndef calc(x: int) -> int:\n    return helper(x)\n"
        "print(calc(12))\n"
    )
    (tmp_path / "other.py").write_text("raise RuntimeError('must not import for analysis')\n")
    (selection,) = analyze(tmp_path, "calc")["selections"]
    assert selection["supported"]
    assert "from math import floor" in selection["source"] and "DIVISOR = 2" in selection["source"]
    assert "def helper" in selection["source"] and "print(calc" not in selection["source"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("global state\n    state = x", "global"),
        ("def nested():\n        return x\n    return nested()", "closure"),
        ("return __import__('math').floor(x)", "dynamic"),
        ("return open('sample').read()", "i/o"),
        ("return __import__('random').random()", "dynamic"),
        ("from time import time\n    return int(time())", "time"),
        ("from random import randint\n    return randint(1, x)", "random"),
        ("return list(x)", "type"),
    ],
)
def test_unsupported_semantics_report_reasons(tmp_path, body, reason):
    annotation = "str" if body == "return list(x)" else "int"
    (tmp_path / "main.py").write_text(f"def risky(x: {annotation}) -> int:\n    {body}\n")
    result = analyze(tmp_path, "risky", language_overrides={"risky": "rust"})
    (selection,) = result["selections"]
    assert not selection["supported"]
    assert reason in " ".join(selection["reasons"]).lower()
    assert result["language_recommendation_report"]["recommendations"][selection["target"]] == [
        "python"
    ]


def test_recommendations_keep_overrides_and_block_unavailable_backends():
    from fasteranything.profiling import analyze_project

    spec = {
        "project_path": str(GOLDEN / "02_compute_kernel"),
        "targets": ["checksum"],
        "language_overrides": {"checksum": "python"},
    }
    target = "main.py:checksum"
    report = analyze_project(spec, tool_capabilities=READY)["language_recommendation_report"]
    assert (
        report["recommendations"][target][0] == "python" and report["overrides"][target] == "python"
    )
    spec["language_overrides"] = {"checksum": "rust"}
    blocked = analyze_project(spec, tool_capabilities={"Rust tools (Windows)": "BLOCKED"})
    report = blocked["language_recommendation_report"]
    assert report["recommendations"][target] == ["python"]
    assert "rust" in report["excluded"][target] and "go" in report["excluded"][target]
    assert report["overrides"][target] == "rust" and report["policy_version"]


def test_failed_or_timed_out_workload_gives_no_estimate(tmp_path):
    (tmp_path / "main.py").write_text(
        "def hot(x: int) -> int: return x + 1\nhot(1)\nraise ValueError('private argument')\n"
    )
    result = analyze(tmp_path, "hot")
    assert result["profile"]["execution"]["returncode"] != 0
    assert result["profile"]["amdahl"]["max_speedup"] is None
    assert result["language_recommendation_report"]["recommendations"]["main.py:hot"] == ["python"]
    assert "private argument" not in json.dumps(result)
    (tmp_path / "main.py").write_text(
        "import time\ndef hot(x: int) -> int: return x\ntime.sleep(10)\n"
    )
    result = analyze(tmp_path, "hot", timeout_ms=100)
    assert result["profile"]["execution"]["status"] == "TIMEOUT"
    assert result["profile"]["amdahl"]["fraction"] is None


def test_relative_escape_and_private_files_are_excluded(tmp_path):
    source = tmp_path / "project"
    source.mkdir()
    (source / "main.py").write_text("def hot(x: int) -> int: return x\nhot(1)\n")
    (source / ".codex").mkdir()
    (source / ".codex" / "auth.json").write_text("private-auth-marker")
    (source / ".env").write_text("private-env-marker")
    data = analyze(source, "hot")
    assert not data["project_manifest"]["resources"]
    with pytest.raises(IntegrityError):
        analyze(source, "hot", argv=[sys.executable, "main.py", "--output=../outside.txt"])


def test_absolute_path_arguments_and_original_python_cli_are_relocated(tmp_path):
    script = tmp_path / "main.py"
    data = tmp_path / "input.txt"
    data.touch()
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        "def hot(x: int) -> int: return x\n"
        "p=Path(sys.argv[1].split('=', 1)[1])\n"
        "print(hot(1), Path(sys.argv[0]).is_absolute(), p.is_absolute(), "
        "p.parent == Path(__file__).parent, p.is_file(), sys.orig_argv[1] == '-B')\n"
    )
    result = analyze(tmp_path, "hot", argv=[sys.executable, "-B", str(script), f"--input={data}"])
    expected = ("1 True True True True True" + os.linesep).encode()
    assert result["profile"]["execution"]["stdout_sha256"] == hashlib.sha256(expected).hexdigest()
    assert str(tmp_path) not in json.dumps(result)


def test_instrumentation_does_not_change_local_module_resolution(tmp_path):
    (tmp_path / "json.py").write_text("def workload_id() -> int: return 27\n")
    (tmp_path / "main.py").write_text("import json\nprint(json.workload_id())\n")
    result = analyze(tmp_path, "workload_id")
    assert result["profile"]["execution"]["returncode"] == 0
    assert (
        result["profile"]["execution"]["stdout_sha256"]
        == hashlib.sha256(("27" + os.linesep).encode()).hexdigest()
    )


def test_module_side_effects_input_mutation_and_aliased_types(tmp_path):
    (tmp_path / "main.py").write_text(
        "from typing import List as Numbers\n"
        "def size(xs: Numbers[int]) -> int:\n    return len(xs)\n"
        "def mutate(xs: list[int]) -> int:\n    alias = xs\n    alias += [1]\n    return len(xs)\n"
        "def side(x: int) -> int:\n    import external_side_effect\n    return x\n"
        "print(size([1]))\n"
    )
    result = analyze(tmp_path, "size", targets=["size", "mutate", "side"])
    first, second, third = result["selections"]
    assert first["supported"] and "from typing import List as Numbers" in first["source"]
    assert not second["supported"] and any("mutation" in r for r in second["reasons"])
    assert not third["supported"] and any("import" in r for r in third["reasons"])


def test_inherited_allowed_environment_changes_the_workload_hash(tmp_path, monkeypatch):
    (tmp_path / "main.py").write_text("def hot(x: int) -> int: return x\nhot(1)\n")
    monkeypatch.setenv("LANG", "C")
    old = analyze(tmp_path, "hot")
    monkeypatch.setenv("LANG", "C.UTF-8")
    assert analyze(tmp_path, "hot")["analysis_key"] != old["analysis_key"]


def test_identity_alias_and_unbounded_second_integer_are_explicit(tmp_path):
    (tmp_path / "main.py").write_text(
        "def same(a: bytes, b: bytes) -> bool: return a is b\n"
        "def echo(xs: list[int]) -> list[int]:\n    alias = xs\n    return alias\n"
        "def blend(small: int, wide: int) -> int:\n    if not 0 <= small <= 3: raise ValueError()\n"
        "    return small + wide\nprint(blend(2, 12))\n"
    )
    same, echo, blend = analyze(tmp_path, "same", targets=["same", "echo", "blend"])["selections"]
    assert not same["supported"] and any("identity" in reason for reason in same["reasons"])
    assert not echo["supported"] and any("alias" in reason for reason in echo["reasons"])
    assert blend["semantic_contract"]["input_domain"]["small"]["integer_range"] == [0, 3]
    assert blend["semantic_contract"]["integer_range"] == [None, None]


def test_verification_of_removed_last_source_is_an_integrity_error(tmp_path):
    from fasteranything.profiling import verify_analysis

    script = tmp_path / "main.py"
    script.write_text("def hot(x: int) -> int: return x\nhot(1)\n")
    before = analyze(tmp_path, "hot")
    script.unlink()
    with pytest.raises(IntegrityError):
        verify_analysis(tmp_path, before)


@pytest.mark.parametrize("annotation", ["numpy.typing.NDArray[numpy.float64]", "typing.List[int]"])
def test_recommender_excludes_boundary_rejected_by_actual_rust_signature(tmp_path, annotation):
    (tmp_path / "main.py").write_text(
        "from __future__ import annotations\n"
        f"def count(values: {annotation}) -> int: return len(values)\n"
        "print(count([1, 2]))\n"
    )
    result = analyze(tmp_path, "count", language_overrides={"count": "rust"})
    (selection,) = result["selections"]
    assert selection["supported"]
    report = result["language_recommendation_report"]
    assert report["recommendations"][selection["target"]] == ["python"]
    assert "annotation" in report["excluded"][selection["target"]]["rust"]


def test_registered_interpreter_paths_use_the_workload_cwd(tmp_path, monkeypatch):
    from fasteranything.profiling.project import ProfileSpec, command_for

    project = tmp_path / "project"
    workload = project / "workload"
    app = tmp_path / "application"
    python = Path(sys.executable)
    relative = Path(".venv") / python.parent.name / python.name
    for folder in (workload, app):
        (folder / relative).parent.mkdir(parents=True)
        shutil.copy2(python, folder / relative)
    (workload / "main.py").touch()
    monkeypatch.chdir(app)
    options = {"project_path": project, "cwd": "workload"}
    expected = workload / relative
    for argv0, registered in (
        (str(relative), None),
        ("python", str(relative)),
        (str(expected), str(relative)),
    ):
        spec = ProfileSpec(**options, argv=[argv0, "main.py"], interpreter=registered)
        assert Path(command_for(spec, project).interpreter) == expected
    conflict = ProfileSpec(
        **options, interpreter=str(expected), argv=[str(app / relative), "main.py"]
    )
    with pytest.raises(ValueError, match="conflicts"):
        command_for(conflict, project)
    conflict = ProfileSpec(
        **options, interpreter=str(app / relative), argv=[str(relative), "main.py"]
    )
    with pytest.raises(ValueError, match="conflicts"):
        command_for(conflict, project)


def test_named_interpreter_uses_the_registered_path(tmp_path):
    from fasteranything.profiling.project import ProfileSpec, command_for

    workload = tmp_path / "app"
    bin_dir = workload / "tools"
    bin_dir.mkdir(parents=True)
    (workload / "main.py").touch()
    exe = bin_dir / ("project-python" + Path(sys.executable).suffix)
    shutil.copy2(sys.executable, exe)
    spec = ProfileSpec(
        project_path=tmp_path, cwd="app", argv=[exe.name, "main.py"], env={"PATH": "tools"}
    )
    assert Path(command_for(spec, tmp_path).interpreter) == exe


@pytest.mark.parametrize("calls", ["a.f([1]); b.f([2, 3])", "b.f([2, 3]); a.f([1])"])
def test_distinct_files_with_equal_function_bodies_have_separate_intervals(tmp_path, calls):
    for module in ("a", "b"):
        (tmp_path / f"{module}.py").write_text("def f(xs: list[int]) -> int: return sum(xs)\n")
    (tmp_path / "main.py").write_text(f"import a, b\n{calls}\n")
    profile = analyze(tmp_path, "a.py:f")["profile"]
    functions = {row["target"]: row for row in profile["functions"]}
    a, b = functions["a.py:f"], functions["b.py:f"]
    assert a["calls"] == a["sampled_calls"] == 1
    assert a["argument_shapes"]["xs"]["max_length"] == 1
    assert b["calls"] == 1 and b["sampled_calls"] == 0 and b["active_ns"] is None
    assert 0 < profile["amdahl"]["target_union_ns"] == a["active_ns"]
