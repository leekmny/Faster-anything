import hashlib
import sys

import pytest

from fasteranything.contracts import CandidateArtifact, IntegrityError, ProjectManifest, SourceSnapshot
from fasteranything.contracts.models import FileDigest
from fasteranything.execution import LocalExecutionService
from fasteranything.porting.evaluation import evaluate_entrypoint, prepare_install
from fasteranything.porting.workload import Workload


def setup_workload(root, wrong=False):
    project, workspace = root / "project", root / "work"
    project.mkdir()
    native = workspace / "artifact"
    native.mkdir(parents=True)
    src = project / "main.py"
    src.write_text("def half(xs):\n    return sum(x // 2 for x in xs)\nprint(half([-3, 2]))\n", encoding="utf-8")
    library = native / "fake.dll"
    library.write_bytes(b"synthetic test bytes")
    expected = hashlib.sha256(library.read_bytes()).hexdigest()
    wrapper = native / "wrapper.py"
    wrapper.write_text(
        "def bind(original, *, evidence=None, all_fallback=False):\n"
        "    def call(xs):\n"
        "        if evidence is not None:\n"
        "            evidence.update(target_calls=1, native_calls=int(not all_fallback),\n"
        f"                            fallback_calls=int(all_fallback), loaded_binary_sha256={expected!r})\n"
        "        return " + ("0" if wrong else "original(xs)") + "\n    return call\n", encoding="utf-8")

    def file(path, base):
        return FileDigest(path=path.relative_to(base).as_posix(), sha256=hashlib.sha256(path.read_bytes()).hexdigest())

    original = file(src, project)
    manifest = ProjectManifest(project_id="test", entrypoint="main.py", snapshot=SourceSnapshot(files=[original]),
                               argv=[sys.executable, "main.py"])
    wrapper_file, binary_file = file(wrapper, workspace), file(library, workspace)
    artifact = CandidateArtifact(candidate_id="test-a", candidate_manifest=SourceSnapshot(
        files=[wrapper_file, binary_file]), wrapper=wrapper_file, binary=binary_file, build=wrapper_file)
    return Workload(project, workspace, manifest, "main.py", "half", {}), artifact


@pytest.mark.parametrize(("wrong", "fallback", "error"), [
    (False, False, None), (True, False, "PUBLIC_ENTRYPOINT_OUTPUT_OR_FILES_DIFFER"),
    (False, True, "NO_NATIVE_CALLS"),
])
def test_synthetic_registered_wrapper_enters_representative_project(tmp_path, wrong, fallback, error):
    workload, artifact = setup_workload(tmp_path, wrong)
    evidence, failure, feedback = evaluate_entrypoint(workload, LocalExecutionService(workload.workspace),
                                                     artifact, all_fallback=fallback)
    assert evidence.native_calls == int(not fallback)
    assert failure == ("dynamic_mismatch" if error else None) and feedback.get("reason") == error


def test_patch_is_relocatable_replayable_and_bound_to_original(tmp_path):
    from fasteranything.storage.patch import validate_entries

    workload, artifact = setup_workload(tmp_path)
    entries = prepare_install(workload, artifact)
    assert prepare_install(workload, artifact) == entries
    validate_entries(workload.workspace, entries)
    assert {e["path"] for e in entries} == {"main.py", ".fasteranything/test-a/wrapper.py",
                                             ".fasteranything/test-a/fake.dll"}
    patched = (workload.workspace / entries[0]["replacement"]).read_bytes()
    assert b".fasteranything/test-a/wrapper.py" in patched
    assert str(workload.workspace).encode() not in patched
    assert b"def _fa_bind_candidate" in (workload.workspace / "patches/test-a/changes.patch").read_bytes()
    source = workload.project / "main.py"
    assert source.read_bytes() != patched
    source.write_bytes(b"edited")
    with pytest.raises(IntegrityError):
        prepare_install(workload, artifact)
