"""Exercise the two golden Rust paths and deliberately incorrect controls on this host."""

import argparse
import hashlib
import json
import os
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from fasteranything.ai import CodexProvider, FixtureModelProvider
from fasteranything.contracts.execution_models import WorkerItem
from fasteranything.contracts.tagged_codec import encode
from fasteranything.porting.pipeline import run_rust_candidate

GOLDEN = Path(__file__).resolve().parents[1] / "examples" / "golden"


class TruncatingFixture(FixtureModelProvider):
    def generate(self, request, **kwargs):
        candidate = super().generate(request, **kwargs)
        return replace(candidate, model="fixture-truncating-floor",
                       rust_body="xs.into_iter().map(|x| x / 2).sum()")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True, help="new artifact directory")
    parser.add_argument("--provider", choices=("codex", "fixture"), required=True)
    parser.add_argument("--codex-home", type=Path, help="dedicated, separately authenticated CLI home")
    parser.add_argument("--model", help="model offered by the connected account")
    args = parser.parse_args()
    if args.provider != "codex" and (args.codex_home or args.model):
        parser.error("--codex-home and --model require --provider codex")
    args.workspace.mkdir(parents=True, exist_ok=False)
    cases = [
        ("floor", "01_floor_div_trap", "sum_half_floor", [WorkerItem(args=[[-3, 2]]),
                                                         WorkerItem(args=[[]]), WorkerItem(args=[[True]])]),
        ("kernel", "02_compute_kernel", "checksum", [WorkerItem(args=[encode(b"abc"), 3]),
                                                    WorkerItem(args=[encode(b""), 0])]),
        ("truncation-control", "01_floor_div_trap", "sum_half_floor", [WorkerItem(args=[[-3, 2]])]),
    ]
    passed = True
    with ExitStack() as stack:
        if args.provider == "codex":
            provider = CodexProvider(codex_home=args.codex_home)
            stack.callback(provider.close)
        else:
            provider = FixtureModelProvider()
        for case, folder, target, items in cases:
            is_negative = case == "truncation-control"
            report = run_rust_candidate(
                {"project_path": str(GOLDEN / folder), "targets": [target],
                 "representative_inputs": ["input.json"]},
                workspace=args.workspace / case, provider=TruncatingFixture() if is_negative else provider,
                model=None if is_negative else args.model, worker_items=items, check_all_fallback=case == "floor",
            )
            if is_negative:
                valid = (report["status"] == "REJECTED" and report.get("stage") == "comparison"
                         and report["worker"]["baseline"][0]["value"] == -1
                         and report["worker"]["candidate"][0]["value"] == 0 and "timed" not in report)
            else:
                expected = ({"value": -1} if case == "floor" else
                            json.loads((GOLDEN / folder / "expected.json").read_bytes())["input.json"])
                digest = hashlib.sha256((json.dumps(expected) + os.linesep).encode()).hexdigest()
                valid = (report["status"] == "COMPLETED" and report["timed"]["stdout_sha256"] == digest)
            passed &= valid
            (args.workspace / case / "smoke.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
            summary = {k: report[k] for k in ("status", "stage", "fixture", "reasons", "precheck",
                                              "all_fallback", "timed", "worker") if k in report}
            print(json.dumps({"case": case, "expected_observed": valid, **summary}, ensure_ascii=True))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
