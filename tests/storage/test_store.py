import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

from fasteranything.storage import Store


def test_concurrent_events_checkpoint_and_cancel(tmp_path):
    store = Store(tmp_path)
    job = store.create({"project_path": str(tmp_path / "private-project")})["job_id"]
    store.begin(job)
    store.transition(job, "PROFILING", checkpoint={"next": "profile"})
    other = Store(tmp_path)
    assert other.get(job)["state"] == "PROFILING"
    with pytest.raises(ValueError):
        other.begin(job)
    assert other.state(job) == "PROFILING"
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda i: other.event(job, "progress", {"i": i}), range(30)))
    seq = [row["sequence"] for row in store.events(job)]
    assert len(seq) >= 32 and seq == list(range(1, len(seq) + 1))
    other.cancel(job)
    assert store.state(job) == "CANCELLED"
    with pytest.raises(ValueError):
        store.transition(job, "COMPLETED", outcome="IMPROVED")
    store.end(job)
    assert store.get(job)["outcome"] == "CANCELLED"
    clone = store.clone(job, {})
    assert clone["job_id"] != job and clone["checkpoint"] == {}
    assert clone["spec"] == store.get(job)["spec"]


def test_dead_worker_requires_explicit_resume(tmp_path):
    store = Store(tmp_path)
    job = store.create({})["job_id"]
    code = (
        "import sys,os; from pathlib import Path; from fasteranything.storage import Store; "
        "s=Store(Path(sys.argv[1])); j=sys.argv[2]; s.begin(j); "
        "s.transition(j,'BUILDING',checkpoint={'attempt':2}); os._exit(17)"
    )
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path), job], check=False)
    assert result.returncode == 17
    observed = Store(tmp_path)
    assert observed.get(job)["outcome"] == "INTERRUPTED"
    with pytest.raises(ValueError):
        observed.begin(job)
    observed.begin(job, resume=True)
    assert observed.get(job)["checkpoint"] == {"attempt": 2}
    observed.end(job)


def test_db_and_public_export_never_include_operational_paths_or_raw_spec(tmp_path):
    store = Store(tmp_path)
    secret = "sk-" + "private123" * 5
    with pytest.raises(ValueError) as error:
        store.create({"env": {"OPENAI_API_KEY": secret}})
    assert secret not in str(error.value)
    private = "private-user-workstation"
    spec = {"project_path": str(tmp_path / private), "stdin": "company dataset"}
    job = store.create(spec)["job_id"]
    store.event(job, "diagnostic", {"message": str(tmp_path / private), "stderr": secret})
    report = store.export(job)["report"]
    assert private not in json.dumps(report) and "company dataset" not in json.dumps(report)
    assert Store(tmp_path).get(job)["spec"] == spec
    for file in tmp_path.glob("*.sqlite*"):
        assert private.encode() not in file.read_bytes()
    assert all(secret.encode() not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())


def test_disallows_traversal_as_job_and_evidence_ids(tmp_path):
    store = Store(tmp_path)
    with pytest.raises(ValueError):
        store.create({}, job_id="../elsewhere")
    job = store.create({})["job_id"]
    with pytest.raises(ValueError):
        store.record(job, "attempt", "../elsewhere", {})


def test_record_and_finish_advance_checkpoints_only_with_committed_evidence(tmp_path):
    store = Store(tmp_path)
    job = store.create({})["job_id"]
    store.begin(job)
    store.record(job, "attempt", "one", {"number": 1}, checkpoint={"next": 2})
    store.record(job, "attempt", "one", {"number": 1}, checkpoint={"next": 3})
    with pytest.raises(ValueError):
        store.record(job, "attempt", "one", {"number": 2}, checkpoint={"next": 4})
    assert store.get(job)["checkpoint"] == {"next": 3}
    store.finish(job, {"outcome": "BLOCKED", "reason": "OFFLINE"}, {"next": 3})
    store.end(job)
    assert not store.records(job, "decision")
    store.begin(job, resume=True)
    d = {"outcome": "NO_VALID_CANDIDATE", "candidate_id": None}
    finished = store.finish(job, d, {"next": 4})
    assert finished["state"] == "COMPLETED" and finished["outcome"] == d["outcome"]
    assert store.records(job, "decision") == [d]
    store.end(job)


def test_patch_rejects_traversal_and_case_aliases(tmp_path):
    import hashlib

    store = Store(tmp_path)
    job = store.create({})["job_id"]
    (store.workspace(job) / "replacement").write_bytes(b"new")
    entry = {
        "path": "main.py",
        "before_sha256": None,
        "replacement": "replacement",
        "after_sha256": hashlib.sha256(b"new").hexdigest(),
    }
    for patch in (
        [{**entry, "path": "../outside"}],
        [entry, {**entry, "path": "MAIN.PY"}],
        [{**entry, "replacement": "../private"}],
        [{**entry, "path": ".git/config"}],
    ):
        with pytest.raises(ValueError):
            store.prepare_patch(job, "candidate", patch)
