"""Collect portable inputs and stage a disposable copy for the original command."""

import hashlib
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from fasteranything.contracts import IntegrityError, SourceSnapshot, compute_request_sha256
from fasteranything.contracts.canonical import check_relative
from fasteranything.contracts.models import FileDigest
from fasteranything.execution.paths import resolve_workspace_path
from fasteranything.execution.service import effective_environment


class ProfileSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    project_path: Path
    entrypoint: str | None = None
    interpreter: str | None = None
    argv: list[str] | None = Field(default=None, min_length=2)
    cwd: str = "."
    env: dict[str, str] = Field(default_factory=dict)
    stdin: str = ""
    representative_inputs: list[str] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    language_overrides: dict[str, str] = Field(default_factory=dict)
    timeout_ms: int = Field(default=30_000, gt=0)
    job_id: str = "profile"
    optimization_mode: Literal["HYBRID_FUNCTION"] = "HYBRID_FUNCTION"
    expected_source_manifest_sha256: str | None = None


@dataclass
class Command:
    interpreter: str
    flags: list[str]
    mode: str
    entry: str
    args: list[str]
    file: str
    argv: list[str]
    absolute_indices: list[int]
    entry_index: int
    original_executable: str


def _path_argument(argument: str) -> tuple[str, str]:
    if argument.startswith("--") and "=" in argument:
        option, _, value = argument.partition("=")
        return option + "=", value
    return "", argument


def _portable_argument(root: Path, cwd: Path, argument: str) -> tuple[str, bool]:
    prefix, value = _path_argument(argument)
    path = Path(value)
    if not path.is_absolute():
        if ".." in path.parts and not (cwd / path).resolve().is_relative_to(root):
            raise IntegrityError("relative workload arguments must stay inside the project")
        return argument, False
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise IntegrityError("absolute workload arguments must refer to the project")
    return prefix + os.path.relpath(resolved, cwd).replace(os.sep, "/"), True


def relocate_argv(
    argv: list[str], absolute_indices: list[int], tree: Path, relative_cwd: str
) -> list[str]:
    """Materialize registered absolute project paths on a newly staged tree."""
    out = list(argv)
    cwd = resolve_workspace_path(tree, relative_cwd)
    for index in absolute_indices:
        if not 0 < index < len(argv):
            raise IntegrityError("invalid registered path argument")
        prefix, value = _path_argument(argv[index])
        path = (cwd / value).resolve()
        if not path.is_relative_to(tree.resolve()):
            raise IntegrityError("path argument leaves the staged project")
        out[index] = prefix + str(path)
    return out


def _find_interpreter(name: str, cwd: Path, search_path: list[str]) -> Path:
    # Retain the venv executable path: resolving its symlink can select the base Python.
    directories = [cwd] if os.path.dirname(name) else [cwd / folder for folder in search_path]
    for directory in directories:
        candidate = directory / name
        if not candidate.is_absolute():
            raise ValueError("interpreter location must be relative to cwd or absolute")
        located = shutil.which(os.path.abspath(candidate))
        if located:
            return Path(located)
    raise ValueError("registered Python interpreter was not found")


def command_for(spec: ProfileSpec, root: Path) -> Command:
    cwd = resolve_workspace_path(root, spec.cwd)
    if not cwd.is_dir():
        raise ValueError("workload cwd is not a project directory")
    if spec.argv is None:
        filename = resolve_workspace_path(root, spec.entrypoint or "main.py")
        argv = [
            spec.interpreter or sys.executable,
            os.path.relpath(filename, cwd).replace(os.sep, "/"),
        ]
    else:
        argv = list(spec.argv)
    search_path = os.get_exec_path(effective_environment(spec.env))
    located = _find_interpreter(spec.interpreter or argv[0], cwd, search_path)
    generic = {"python", "python3", "python.exe", "python3.exe"}
    if (
        spec.interpreter
        and argv[0] != spec.interpreter
        and os.path.normcase(argv[0]) not in generic
    ):
        from_argv = _find_interpreter(argv[0], cwd, search_path)
        if from_argv.parent.resolve() != located.parent.resolve() or not from_argv.samefile(
            located
        ):
            raise ValueError("argv interpreter conflicts with registered interpreter")
    flags: list[str] = []
    index = 1
    while index < len(argv) and argv[index].startswith("-") and argv[index] != "-m":
        flag = argv[index]
        index += 1
        if flag == "--":
            break
        if flag in {"-W", "-X"} and index < len(argv):
            flags.extend([flag, argv[index]])
            index += 1
        elif flag in {"-B", "-E", "-I", "-O", "-OO", "-P", "-s", "-S", "-u", "-b", "-bb"} or (
            len(flag) > 2 and flag.startswith(("-W", "-X"))
        ):
            flags.append(flag)
        else:
            raise ValueError(f"unsupported Python workload flag: {flag}")
    if index >= len(argv):
        raise ValueError("expected a Python script or -m module")
    mode = "module" if argv[index] == "-m" else "script"
    if mode == "module":
        index += 1
        if index >= len(argv) or not all(p.isidentifier() for p in argv[index].split(".")):
            raise ValueError("invalid Python module entrypoint")
        entry = argv[index]
        module = cwd.joinpath(*entry.split("."))
        file = module / "__main__.py" if module.is_dir() else module.with_suffix(".py")
    else:
        entry, _ = _portable_argument(root, cwd, argv[index])
        file = cwd / entry
    file = file.resolve(strict=True)
    if not file.is_relative_to(root) or file.suffix != ".py" or not file.is_file():
        raise IntegrityError("entrypoint must be a Python file inside the project")
    relative = file.relative_to(root).as_posix()
    if spec.entrypoint and resolve_workspace_path(root, spec.entrypoint) != file:
        raise ValueError("entrypoint conflicts with the Python workload argv")
    entries = [_portable_argument(root, cwd, arg) for arg in argv[index:]]
    portable_argv = [Path(argv[0]).name, *argv[1:index], *(value for value, absolute in entries)]
    absolute_indices = [i for i, (_, absolute) in enumerate(entries, index) if absolute]
    return Command(
        str(located),
        flags,
        mode,
        entry,
        portable_argv[index + 1 :],
        relative,
        portable_argv,
        absolute_indices,
        index,
        argv[0],
    )


_IGNORED = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".codex",
    ".ssh",
    ".aws",
    ".azure",
    ".gnupg",
}
_PRIVATE = {
    ".env",
    ".netrc",
    "_netrc",
    ".git-credentials",
    ".pypirc",
    "credentials.json",
    "auth.json",
}


def _private_file(name: str) -> bool:
    lower = name.lower()
    return (
        lower in _PRIVATE
        or lower.endswith((".pfx", ".p12", ".key"))
        or lower.startswith(".env.")
        and lower not in {".env.example", ".env.sample", ".env.template"}
    )


def inventory(root: Path, destination: Path | None = None) -> dict[str, str]:
    """Hash the same ordinary files we copy, including resources used indirectly by the entrypoint."""
    digests = {}

    def read_error(exc: OSError) -> None:
        raise IntegrityError("project inventory could not read a directory") from exc

    for directory, dirs, files in os.walk(root, followlinks=False, onerror=read_error):
        parent = Path(directory)
        dirs[:] = sorted(name for name in dirs if name.lower() not in _IGNORED)
        for name in list(dirs):
            folder = parent / name
            if folder.is_symlink() or folder.is_junction():
                raise IntegrityError("project directory links require an explicit standalone copy")
            if (folder / "pyvenv.cfg").is_file():
                dirs.remove(name)
        if destination:
            (destination / parent.relative_to(root)).mkdir(parents=True, exist_ok=True)
        for name in sorted(files):
            if name == ".git" or name.endswith((".pyc", ".pyo")) or _private_file(name):
                continue
            path = parent / name
            if path.is_symlink() or not path.is_file():
                raise IntegrityError("project file links and special files are unsupported")
            rel = check_relative(path.relative_to(root).as_posix())
            hashed_file = path
            if destination:
                hashed_file = destination / rel
                shutil.copy2(path, hashed_file)
            with hashed_file.open("rb") as stream:
                digests[rel] = hashlib.file_digest(stream, "sha256").hexdigest()
    return dict(sorted(digests.items()))


def snapshot_of(digests: dict[str, str]) -> SourceSnapshot:
    return SourceSnapshot(
        files=[
            FileDigest(path=name, sha256=digest)
            for name, digest in digests.items()
            if name.endswith(".py")
        ]
    )


def verify_analysis(project_path: str | Path, analysis: dict) -> None:
    from fasteranything.contracts import ProjectManifest

    manifest = ProjectManifest.model_validate(analysis["project_manifest"])
    digests = inventory(Path(project_path).resolve(strict=True))
    if not any(path.endswith(".py") for path in digests):
        raise IntegrityError("original source removed; invalidate analysis and validation")
    snapshot = snapshot_of(digests)
    expected = analysis["source_manifest_sha256"]
    if (
        compute_request_sha256(snapshot.model_dump(mode="json")) != expected
        or snapshot != manifest.snapshot
    ):
        raise IntegrityError("original source changed; invalidate analysis and validation")
    resources = {f.path: f.sha256 for f in manifest.resources}
    if resources != {name: digest for name, digest in digests.items() if not name.endswith(".py")}:
        raise IntegrityError("workload resources changed; invalidate analysis and validation")
