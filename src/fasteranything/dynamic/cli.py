"""CLI entrypoint for `python -m fasteranything.dynamic`."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import NamedTemporaryFile

from fasteranything.contracts.canonical import IntegrityError, load_strict_json
from fasteranything.execution.paths import resolve_workspace_path

from .engine import DynamicCancelledOrTimeout, evaluate_dynamic


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, prefix=".fa-dyn-resp-", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
        except BaseException:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def run_cli_files(
    *,
    workspace: Path,
    request_rel: str,
    response_rel: str,
    timeout_ms: int | None = None,
) -> int:
    """Execute dynamic request file and atomically write validated response file."""
    try:
        ws = workspace.resolve(strict=True)
        req_path = resolve_workspace_path(ws, request_rel)
        resp_path = resolve_workspace_path(ws, response_rel)
        if req_path == resp_path or (resp_path.exists() and req_path.samefile(resp_path)):
            raise IntegrityError("request and response must be distinct files")
        raw_bytes = req_path.read_bytes()
    except IntegrityError as exc:
        print(f"Integrity error: {exc}", file=sys.stderr)
        return 3
    except ValueError as exc:
        print(f"Invalid path or argument: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"I/O error: {exc}", file=sys.stderr)
        return 1

    try:
        request_obj = load_strict_json(raw_bytes)
        response_env = evaluate_dynamic(ws, request_obj, overall_timeout_ms=timeout_ms)
    except DynamicCancelledOrTimeout as exc:
        print(f"Cancelled or timed out: {exc}", file=sys.stderr)
        return 4
    except IntegrityError as exc:
        print(f"Integrity error: {exc}", file=sys.stderr)
        return 3
    except (ValueError, UnicodeDecodeError) as exc:
        print(f"Protocol validation error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"Internal dynamic engine error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    try:
        payload_bytes = response_env.model_dump_json(indent=2).encode("utf-8") + b"\n"
        _write_atomic(resp_path, payload_bytes)
    except OSError as exc:
        print(f"Failed to write response: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m fasteranything.dynamic")
    parser.add_argument("--request", required=True, help="Workspace-relative POSIX request JSON path")
    parser.add_argument("--response", required=True, help="Workspace-relative POSIX response JSON path")
    parser.add_argument("--workspace", default=".", help="Workspace root directory (defaults to CWD)")
    parser.add_argument("--timeout-ms", type=int, default=None, help="Overall deadline in milliseconds")
    args = parser.parse_args(argv)
    return run_cli_files(
        workspace=Path(args.workspace),
        request_rel=args.request,
        response_rel=args.response,
        timeout_ms=args.timeout_ms,
    )
