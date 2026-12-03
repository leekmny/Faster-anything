"""CLI entry point for static analysis module.

Usage: python -m fasteranything.static --request request.json --response response.json
       [--workspace DIR]

Exit codes (protocol 0.1.0):
- 0: Valid protocol response recorded (PASS/FAIL/INDETERMINATE/UNSUPPORTED/ERROR)
- 1: Internal crash or response write failure
- 2: CLI args, JSON schema, model validation error
- 3: Hash integrity violation (file digest, request digest, path escape)
- 4: Cancelled or timeout; response incomplete
"""

import argparse
import json
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from fasteranything.contracts import (
    IntegrityError, load_strict_json, validate_request, validate_response, verify_request_files,
)
from fasteranything.contracts.envelopes import StaticInput

from .integration import StaticAnalysisPipeline

MODULE_ID = "static"
MODULE_VERSION = "0.1.0"
_CONTEXT_FIELDS = (
    "protocol_version", "request_id", "job_id", "optimization_mode", "requested_scope",
    "candidate_id", "comparison_targets", "target_set_sha256", "source_manifest_sha256",
    "semantic_contract_sha256", "test_plan_sha256", "benchmark_plan_sha256", "request_sha256",
)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace | None:
    parser = argparse.ArgumentParser(prog="python -m fasteranything.static")
    parser.add_argument("--request", type=Path, required=True)
    parser.add_argument("--response", type=Path, required=True)
    parser.add_argument("--workspace", type=Path, default=None,
                        help="workspace root for relative paths (default: request file's folder)")
    try:
        return parser.parse_args(argv)
    except SystemExit:
        return None


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args is None:
        return 2
    workspace = (args.workspace or args.request.parent).resolve()
    start = time.perf_counter()

    try:
        request_data = load_strict_json(args.request.read_text(encoding="utf-8"))
        request = validate_request(MODULE_ID, request_data)
        static_input = StaticInput.model_validate(request.payload)
        verify_request_files(workspace, request)

        pipeline = StaticAnalysisPipeline(workspace)
        result = pipeline.run(static_input, request.optimization_mode)

        context = request.model_dump(mode="json")
        response_data = {
            **{key: context[key] for key in _CONTEXT_FIELDS},
            "module_id": MODULE_ID,
            "module_version": MODULE_VERSION,
            "fixture": False,
            "status": str(pipeline.get_status()),
            "diagnostics": pipeline.notes,
            "artifacts": [],
            "elapsed_ms": (time.perf_counter() - start) * 1000,
            "cache_info": {"reused": False, "original_evidence": [], "original_run_at": None},
            "payload": result.model_dump(mode="json"),
        }
        response = validate_response(MODULE_ID, request, response_data)
    except IntegrityError as exc:
        print(f"Integrity violation: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OSError) as exc:  # pydantic ValidationError is a ValueError
        print(f"Request error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - protocol requires exit 1 on internal crash
        print(f"Internal error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    try:
        temp_path = args.response.with_name(args.response.name + ".tmp")
        temp_path.write_text(
            json.dumps(response.model_dump(mode="json"), ensure_ascii=False,
                       separators=(",", ":")),
            encoding="utf-8",
        )
        temp_path.replace(args.response)
    except OSError as exc:
        print(f"Response write failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
