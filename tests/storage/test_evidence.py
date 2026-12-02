import hashlib
import json
import sqlite3
from pathlib import Path
from zipfile import ZipFile

import pytest

from fasteranything.contracts import CandidateArtifact, SemanticContract, SourceSnapshot
from fasteranything.core.checks import ModuleChecks
from fasteranything.core.decision import confirm, freeze
from fasteranything.execution import LocalExecutionService
from fasteranything.storage import Store


@pytest.fixture(autouse=True)
def private_synthetic_benchmark_slot(tmp_path, monkeypatch):
    # These checks generate signed synthetic samples. Keep their interprocess lock local to
    # the test so simultaneous real toolchain builds and measurements retain the shared slot.
    from fasteranything.execution._slot import DELEGATED_SLOT

    monkeypatch.setenv(DELEGATED_SLOT, str(tmp_path / "synthetic-benchmark.lock"))


def proof(tmp_path, *, fixture=True):
    """Synthetic protocol receipts. fixture=False exercises installation policy in a temp project."""
    project = tmp_path / "project"
    project.mkdir()
    store = Store(tmp_path / "state")
    job = store.create({"project_path": str(project)})["job_id"]
    root = store.workspace(job)

    def save(path, raw):
        file = root / path
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(raw)
        return {"path": path, "sha256": hashlib.sha256(raw).hexdigest()}

    source = save("baseline/main.py", b"print(1)\n")
    (project / "main.py").write_bytes(b"print(1)\n")
    snap = SourceSnapshot(files=[source])
    store.record(job, "source_snapshot", "source", snap.model_dump(mode="json"))
    wrapper = save("candidate/wrapper.py", b"# test wrapper")
    binary = save("candidate/library.bin", b"test binary")
    build = {
        "candidate_id": "candidate",
        "status": "BUILT",
        "exit_code": 0,
        "artifacts": [wrapper, binary],
        "diagnostics": [],
    }
    build_file = save("candidate/build.json", json.dumps(build).encode())
    wire = {
        "candidate_id": "candidate",
        "candidate_manifest": {"files": [wrapper, binary, build_file]},
        "wrapper": wrapper,
        "binary": binary,
        "build": build_file,
    }
    art = CandidateArtifact.model_validate(wire)
    store.record(job, "candidate", "candidate", wire)
    store.record(job, "build", "candidate", build)
    receipt = {"native_calls": 3, "fallback_calls": 0, "loaded_binary_sha256": binary["sha256"]}
    native = save("calls.json", json.dumps(receipt).encode())
    store.record(
        job,
        "attempt",
        "try1",
        {"candidate_id": "candidate", "valid": True, "native_receipt": native, **receipt},
    )
    corpus = Path(__file__).resolve().parents[2] / "fixtures" / "contracts" / "static.request.json"
    contract = SemanticContract.model_validate(
        json.loads(corpus.read_bytes())["payload"]["semantic_contract"]
    )
    resource = save("baseline/input.txt", b"registered input")
    recipe = {
        "project_root": "baseline",
        "project_manifest": {
            "project_id": "test",
            "entrypoint": "main.py",
            "snapshot": {"files": [{"path": "main.py", "sha256": source["sha256"]}]},
            "resources": [{"path": "input.txt", "sha256": resource["sha256"]}],
        },
    }
    experiment = save("experiment.json", json.dumps(recipe).encode())
    from fasteranything.contracts.models import FileDigest

    api = ModuleChecks(
        root,
        LocalExecutionService(root),
        job_id=job,
        scope="main",
        source=snap,
        contract=contract,
        fixture=True,
        experiment=FileDigest.model_validate(experiment),
    )
    static = api.static(art)
    public = api.dynamic(art, static)
    selection = api.benchmark([art], phase="selection")
    api.register_selection(selection)
    independent = api.dynamic(art, static, phase="final_confirmation")
    final = api.benchmark([art], phase="final_confirmation")
    for result in [static, public, selection, independent, final]:
        for ex in [result.prepared, result]:
            if not ex:
                continue
            module = ex.response.module_id
            kind = {
                "static": "static_result",
                "dynamic": "dynamic_result",
                "benchmarks": "benchmark",
            }[module]
            req = ex.request.model_dump(mode="json")
            rep = ex.response.model_dump(mode="json")
            if not fixture:
                rep["fixture"] = False
            rep_file = save(ex.response_file.path, json.dumps(rep).encode())
            store.record(
                job,
                kind,
                ex.request.request_id,
                {
                    "request": req,
                    "response": rep,
                    "request_file": ex.request_file.path,
                    "response_file": rep_file,
                },
            )
    data = final.response.payload
    frozen = freeze(
        selection.response.payload["metrics"], ["candidate"], data["environment_fingerprint"], False
    )
    store.record(job, "decision", "frozen", frozen)
    verdict = confirm(
        frozen, data["metrics"], data["environment_fingerprint"], threshold=1.1, fixture=fixture
    )
    store.record(job, "decision", "final", verdict)
    modified = save("patch/main.py", b"print(2)\n")
    entries = [
        {"path": p, "replacement": f["path"], "after_sha256": f["sha256"], "before_sha256": before}
        for p, f, before in [
            ("main.py", modified, source["sha256"]),
            ("native/wrapper.py", wrapper, None),
            ("native/library.bin", binary, None),
        ]
    ]
    store.prepare_patch(job, "candidate", entries)
    store.transition(job, "COMPLETED", outcome=verdict["outcome"])
    return store, job, project, final.response_file.path


def test_export_revalidates_receipts_and_source_files(tmp_path):
    store, job, project, last = proof(tmp_path)
    with sqlite3.connect(store.db) as db:
        observed = db.execute(
            "SELECT phase,plan_sha256 FROM benchmark WHERE job_id=? AND operation='run'", (job,)
        ).fetchall()
        assert {row[0] for row in observed} == {"selection", "final_confirmation"}
        assert len({row[1] for row in observed}) == 2
    bundle = store.export(job, "internal")
    with ZipFile(bundle["path"]) as archive:
        assert archive.read("workspace/baseline/main.py") == b"print(1)\n"
        assert "project_path" not in archive.read("report.json").decode()
    assert bundle["report"]["outcome"] == "INCONCLUSIVE" and bundle["report"]["fixture"]
    with pytest.raises(ValueError, match="live winner"):
        store.apply(job, "candidate", project)
    for rel in (
        "experiment.json",
        "baseline/input.txt",
        "candidate/wrapper.py",
        "candidate/library.bin",
        "candidate/build.json",
        "baseline/main.py",
        "patch/main.py",
        last,
    ):
        file = store.workspace(job) / rel
        original = file.read_bytes()
        file.write_bytes(original + b" ")
        with pytest.raises(ValueError):
            store.export(job)
        file.write_bytes(original)


def test_apply_dry_run_rollback_and_post_edit_conflict(tmp_path):
    store, job, project, _ = proof(tmp_path, fixture=False)
    assert store.apply(job, "candidate", project, dry_run=True)["apply_record_id"] is None
    assert (project / "main.py").read_bytes() == b"print(1)\n"
    rid = store.apply(job, "candidate", project)["apply_record_id"]
    assert (project / "main.py").read_bytes() == b"print(2)\n"
    assert (project / "native/library.bin").read_bytes() == b"test binary"
    (project / "native/library.bin").write_bytes(b"user edit")
    with pytest.raises(ValueError, match="conflict"):
        Store(store.root).rollback(job, rid, project)
    assert (project / "main.py").read_bytes() == b"print(2)\n"
    assert (project / "native/library.bin").read_bytes() == b"user edit"
    (project / "native/library.bin").write_bytes(b"test binary")
    Store(store.root).rollback(job, rid, project)
    assert (project / "main.py").read_bytes() == b"print(1)\n"
    assert not (project / "native/library.bin").exists()
    with pytest.raises(ValueError):
        store.rollback(job, rid, project)


def test_failed_second_write_restores_first_file(tmp_path, monkeypatch):
    store, job, project, _ = proof(tmp_path, fixture=False)
    from fasteranything.storage import patch

    write = patch.write_atomic

    def fail(path, data, mode=None):
        if path == project / "main.py" and data == b"print(2)\n":
            raise OSError("simulated write failure")
        write(path, data, mode)

    monkeypatch.setattr(patch, "write_atomic", fail)
    with pytest.raises(OSError):
        store.apply(job, "candidate", project)
    assert (project / "main.py").read_bytes() == b"print(1)\n"
    assert not (project / "native/wrapper.py").exists()
    assert not (project / "native").exists()


def test_missing_freeze_or_substituted_final_plan_refused(tmp_path):
    store, job, _, _ = proof(tmp_path)
    with sqlite3.connect(store.db) as db:
        db.execute("DELETE FROM decision WHERE job_id=? AND record_id='frozen'", (job,))
    with pytest.raises(ValueError, match="frozen"):
        store.export(job)


def test_cannot_install_a_live_candidate_without_native_calls(tmp_path):
    store, job, project, _ = proof(tmp_path, fixture=False)
    with sqlite3.connect(store.db) as db:
        db.execute("DELETE FROM attempt WHERE job_id=?", (job,))
    with pytest.raises(ValueError, match="native"):
        store.apply(job, "candidate", project)


def test_crash_during_installation_recovers_preimages_without_model_calls(tmp_path):
    import subprocess
    import sys

    store, job, project, _ = proof(tmp_path, fixture=False)
    script = """
import os, sys
from pathlib import Path
from fasteranything.storage import Store, patch
store = Store(Path(sys.argv[1]))
project = Path(sys.argv[3])
original = patch.write_atomic
def interrupted(path, data, mode=None):
    original(path, data, mode)
    if path == project / 'main.py':
        os._exit(23)
patch.write_atomic = interrupted
store.apply(sys.argv[2], 'candidate', project)
"""
    result = subprocess.run([sys.executable, "-c", script, str(store.root), job, str(project)])
    assert result.returncode == 23 and (project / "main.py").read_bytes() == b"print(2)\n"
    Store(store.root)
    assert (project / "main.py").read_bytes() == b"print(1)\n"
    assert not (project / "native/library.bin").exists()
