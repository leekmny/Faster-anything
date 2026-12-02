import hashlib
import json
from pathlib import Path
import shutil

import pytest

from fasteranything.contracts import IntegrityError, compute_request_sha256, validate_request, verify_request_files

CORPUS = Path(__file__).resolve().parents[2] / "fixtures/contracts"


def receipt_request(workspace, change=None):
    shutil.copytree(CORPUS / "workspace", workspace, dirs_exist_ok=True)
    req = json.loads((CORPUS / "static.request.json").read_bytes())
    artifact = req["payload"]["artifact"]
    source, = req["payload"]["source_manifest"]["files"]

    def write(path, data):
        (workspace / path).write_bytes(data)
        return {"path": path, "sha256": hashlib.sha256(data).hexdigest()}

    generated = write("candidate-a/body.rs", b"value")
    lockfile = write("candidate-a/Cargo.lock", b"pinned")
    provenance = {"source": source, "target": req["requested_scope"], "target_language": "Rust",
                  "model": "test", "prompt_version": "v1", "fixture": False, "module_name": "m",
                  "generated_source": generated, "lockfile": lockfile, "template_sha256": "1" * 64,
                  "semantic_contract_sha256": req["semantic_contract_sha256"],
                  "toolchain": {"rustc": "test"}, "build_options": ["--release"]}
    files = [generated, lockfile, artifact["wrapper"], artifact["binary"]]
    receipt = {"status": "BUILT", "exit_code": 0, "candidate_id": artifact["candidate_id"],
               "provenance": provenance.copy(), "artifacts": files, "diagnostics": []}
    if change == "other-candidate":
        receipt["candidate_id"] = "other"
    if change == "changed-compiler":
        receipt["provenance"]["toolchain"] = {"rustc": "different"}
    if change == "wrong-contract":
        provenance["semantic_contract_sha256"] = "a" * 64
    if change == "wrong-source":
        provenance["source"] = generated
    if change == "missing-wrapper":
        receipt["artifacts"] = [generated, lockfile, artifact["binary"]]
    build = write("candidate-a/build.json", json.dumps(receipt).encode())
    artifact.update(build=build, provenance=provenance, candidate_manifest={"files": [*files, build]})
    req["request_sha256"] = compute_request_sha256(req)
    return validate_request("static", req)


def test_valid_build_receipt_matches_existing_input_bytes(tmp_path):
    verify_request_files(tmp_path, receipt_request(tmp_path))


@pytest.mark.parametrize("change", ["other-candidate", "changed-compiler", "wrong-contract",
                                    "wrong-source", "missing-wrapper"])
def test_resigned_outer_request_cannot_change_build_receipt(tmp_path, change):
    req = receipt_request(tmp_path, change)
    with pytest.raises(IntegrityError):
        verify_request_files(tmp_path, req)
