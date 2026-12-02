import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from .contracts.canonical import IntegrityError, load_strict_json


def _profile(argv: Sequence[str]) -> int:
    from .core.local import LocalApplicationService

    parser = argparse.ArgumentParser(prog="fasteranything profile")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("project", type=Path, nargs="?")
    source.add_argument("--spec", type=Path, help="JSON project and workload specification")
    parser.add_argument("--entrypoint")
    parser.add_argument("--target", action="append", help="file.py:qualname or unique function name")
    parser.add_argument("--input", action="append", help="project-relative representative input")
    cli_args = list(argv)
    separator = cli_args.index("--") if "--" in cli_args else len(cli_args)
    args = parser.parse_args(cli_args[:separator])
    workload = cli_args[separator + 1:]
    try:
        if args.spec:
            if any([args.entrypoint, args.target, args.input, workload]):
                parser.error("supply workload options in the spec when using --spec")
            spec = load_strict_json(args.spec.read_bytes())
            if not isinstance(spec, dict):
                raise ValueError("expected a JSON object")
        else:
            spec = {"project_path": str(args.project)}
            if args.entrypoint:
                spec["entrypoint"] = args.entrypoint
            if args.target:
                spec["targets"] = args.target
            if args.input:
                spec["representative_inputs"] = args.input
            if workload:
                spec["argv"] = workload
        reply = LocalApplicationService().profile_project(spec)
        print(json.dumps(reply, ensure_ascii=True, allow_nan=False, indent=2))
        execution = cast(dict[str, Any], reply["data"]["profile"])["execution"]
        if execution["status"] in ("TIMEOUT", "CANCELLED"):
            return 4
        return 0 if execution["evidence_complete"] else 1
    except IntegrityError as exc:
        print(f"profile: {exc}", file=sys.stderr)
        return 3
    except ValidationError as exc:
        problems = ", ".join(error["type"] for error in exc.errors(include_input=False))
        print(f"profile: invalid project specification ({problems})", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"profile: project or workload path unavailable ({type(exc).__name__})", file=sys.stderr)
        return 2
    except (ValueError, RuntimeError) as exc:
        print(f"profile: {exc}", file=sys.stderr)
        return 2


def _job(command: str, argv: list[str]) -> int:
    from .ai import CodexProvider
    from .core.local import LocalApplicationService

    parser = argparse.ArgumentParser(prog=f"fasteranything {command}")
    parser.add_argument("--state-dir", type=Path, help="persistent job and evidence directory")
    if command == "optimize":
        source = parser.add_mutually_exclusive_group(required=True)
        source.add_argument("project", type=Path, nargs="?")
        source.add_argument("--spec", type=Path)
        parser.add_argument("--target", action="append")
        parser.add_argument("--language", choices=["Rust", "Go", "C++"], action="append")
        parser.add_argument("--fixture", action="store_true", help="offline generation and synthetic team modules")
        parser.add_argument("--codex-home", type=Path, help="separately authenticated application profile")
        parser.add_argument("--model")
    else:
        parser.add_argument("job_id")
        if command == "export":
            parser.add_argument("--format", choices=["public", "json", "internal"], default="public")
        else:
            parser.add_argument("--events", action="store_true")
    args = parser.parse_args(argv)
    provider = None
    try:
        if command == "optimize":
            spec = load_strict_json(args.spec.read_bytes()) if args.spec else {"project_path": str(args.project)}
            if not isinstance(spec, dict):
                raise ValueError("expected a JSON job specification")
            for key, value in (("fixture", args.fixture), ("model", args.model),
                               ("languages", args.language), ("targets", args.target)):
                if value:
                    spec[key] = value
            if spec.get("fixture") and args.codex_home:
                raise ValueError("fixture mode uses the offline provider")
            if not spec.get("fixture"):
                provider = CodexProvider(codex_home=args.codex_home)
            service = LocalApplicationService(provider, state_dir=args.state_dir)
            job_id = str(service.create_job(spec)["data"]["job_id"])
            reply = service.start_job(job_id)
        else:
            service = LocalApplicationService(state_dir=args.state_dir)
            if command == "export":
                reply = service.export_bundle(args.job_id, args.format)
            elif args.events:
                reply = service.subscribe_events(args.job_id)
            else:
                reply = service.get_comparison(args.job_id)
        print(json.dumps(reply, ensure_ascii=True, allow_nan=False, indent=2))
        if command == "optimize":
            state = reply["data"]["state"]
            if state in ("CANCELLED", "INTERRUPTED"):
                return 4
            if state == "ERROR":
                decision = reply["data"].get("decision")
                return 3 if isinstance(decision, dict) and decision.get("reason") == "EVIDENCE_INTEGRITY_ERROR" else 1
            if state == "BLOCKED":
                return 2
        return 0
    except KeyError:
        print(f"{command}: unknown job or missing input", file=sys.stderr)
        return 2
    except IntegrityError as exc:
        print(f"{command}: {exc}", file=sys.stderr)
        return 3
    except (ValueError, OSError) as exc:
        print(f"{command}: invalid or unavailable input ({type(exc).__name__})", file=sys.stderr)
        return 2
    finally:
        if provider is not None:
            provider.close()


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["profile"]:
        return _profile(argv[1:])
    if argv and argv[0] in {"optimize", "inspect", "export"}:
        return _job(argv[0], argv[1:])
    parser = argparse.ArgumentParser(prog="fasteranything")
    parser.add_argument(
        "command",
        choices=["doctor", "profile", "optimize", "inspect", "export", "selftest", "gui"],
    )
    args = parser.parse_args(argv)
    if args.command == "doctor":
        from .doctor import display

        display()
        return 0
    if args.command == "selftest":
        from .selftest import run

        try:
            run()
        except Exception as exc:
            print(f"SELFTEST FAILED ({type(exc).__name__})", file=sys.stderr)
            return 1
        print("SELFTEST OK (contracts, tagged codec, local process, isolated worker)")
        return 0
    print(f"{args.command}: NOT_CONFIGURED", file=sys.stderr)
    return 2
