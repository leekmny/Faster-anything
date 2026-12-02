import hashlib
import json
import sys

import pytest

from fasteranything.contracts import IntegrityError
from fasteranything.contracts.models import FileDigest, ProjectManifest, SourceSnapshot
from fasteranything.execution.service import LocalExecutionService


def test_original_entrypoint_ignores_stdout_claims_and_counts_only_precheck(tmp_path):
    from fasteranything.porting.workload import Workload

    source = tmp_path / "project"
    source.mkdir()
    body = ("def f(x: int) -> int:\n    return x + 2\n"
            "if __name__ == '__main__':\n    print(f(3), 'native_calls=999')\n")
    (source / "main.py").write_text(body, encoding="utf-8")
    digest = hashlib.sha256((source / "main.py").read_bytes()).hexdigest()
    snap = SourceSnapshot(files=[FileDigest(path="main.py", sha256=digest)])
    manifest = ProjectManifest(project_id="p", entrypoint="main.py", snapshot=snap,
                               argv=[sys.executable, "main.py"], interpreter=sys.executable)
    work = tmp_path / "work"
    work.mkdir()
    wrapper = work / "dispatch.py"
    wrapper.write_text(
        "def bind(original, *, evidence=None, all_fallback=False):\n"
        "    def call(x):\n"
        "        if evidence is not None:\n"
        "            evidence.update(target_calls=1, native_calls=0, fallback_calls=1, "
        "loaded_binary_sha256=None)\n"
        "        return original(x)\n"
        "    return call\n", encoding="utf-8")
    workload = Workload(source, work, manifest, "main.py", "f", {})
    baseline = workload.copy("original")
    checked = workload.copy("precheck", wrapper=wrapper, record=True)
    timed = workload.copy("timed", wrapper=wrapper)
    execution = LocalExecutionService(work)
    assert [workload.run(execution, tree).stdout.strip() for tree in (baseline, checked, timed)] == [
        b"5 native_calls=999"] * 3
    receipt = workload.evidence(checked, "f" * 64)
    assert receipt.reason == "NO_NATIVE_CALLS" and receipt.native_calls == 0
    assert not workload.receipt_dir(timed).exists()
    assert (source / "main.py").read_text(encoding="utf-8") == body
    assert (baseline / "main.py").read_bytes() == (source / "main.py").read_bytes()
    (source / "main.py").write_text("def f(x): return 0", encoding="utf-8")
    with pytest.raises(IntegrityError):
        workload.copy("after-edit")


@pytest.mark.parametrize("record,reason", [
    ({"target_calls": 3, "native_calls": 2, "fallback_calls": 1, "loaded_binary_sha256": "b" * 64},
     "BINARY_HASH_MISMATCH"),
    ({"target_calls": 3, "native_calls": 1, "fallback_calls": 1, "loaded_binary_sha256": "a" * 64},
     "INVALID_COUNTS"),
    ({"target_calls": 1, "native_calls": True, "fallback_calls": 0, "loaded_binary_sha256": "a" * 64},
     "INVALID_COUNTS"),
    ({"target_calls": 3, "native_calls": 2, "fallback_calls": 1, "loaded_binary_sha256": "a" * 64},
     None),
])
def test_precheck_requires_consistent_counts_and_loaded_hash(tmp_path, record, reason):
    from fasteranything.porting.workload import read_evidence

    (tmp_path / "receipt.json").write_text(json.dumps(record))
    assert read_evidence(tmp_path, "a" * 64).reason == reason


def test_comparison_checks_files_outside_command_cwd(tmp_path):
    from fasteranything.porting.pipeline import _same_output
    from fasteranything.porting.workload import Workload

    project = tmp_path / "project"
    app = project / "app"
    app.mkdir(parents=True)
    main = app / "main.py"
    main.write_text("from pathlib import Path\n"
                    "def f(): return -1\nPath('../result.txt').write_text(str(f()))\n")
    file = FileDigest(path="app/main.py", sha256=hashlib.sha256(main.read_bytes()).hexdigest())
    spec = ProjectManifest(project_id="p", entrypoint=file.path, snapshot=SourceSnapshot(files=[file]),
                           argv=[sys.executable, "main.py"], cwd="app", interpreter=sys.executable)
    out = tmp_path / "work"
    out.mkdir()
    wrapper = out / "wrong.py"
    wrapper.write_text("def bind(original): return lambda: 0\n")
    wl = Workload(project, out, spec, file.path, "f", {})
    execution = LocalExecutionService(out)
    base = wl.run(execution, wl.copy("baseline"), capture_files=True)
    wrong = wl.run(execution, wl.copy("candidate", wrapper=wrapper), capture_files=True)
    assert base.returncode == wrong.returncode == 0 and base.stdout == wrong.stdout
    assert not _same_output(base, wrong)
