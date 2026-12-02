"""Probe the exact tools used by the supervised release build."""

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from fasteranything.contracts.execution_models import ExecutionRequest
from fasteranything.execution.service import ExecutionService

from .registry import BackendCapability


MATURIN_VERSION = "1.10.2"


@dataclass
class RustTools:
    paths: dict[str, str] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    suffixes: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def capability(self) -> BackendCapability:
        status = "BLOCKED" if self.reasons else "READY"
        return BackendCapability("Rust", status, tuple(self.reasons),
                                 {"HYBRID_FUNCTION": status, "WHOLE_PROJECT": "UNSUPPORTED"})


def probe(workspace: Path, execution: ExecutionService, python: str) -> RustTools:
    tools = RustTools()
    for name, value in {"rustc": "rustc", "cargo": "cargo",
                        "maturin": "maturin", "python": python}.items():
        found = shutil.which(value)
        if not found:
            tools.reasons.append(f"{name} executable unavailable")
        else:
            # Preserve the basename of rustup proxies, which dispatch on argv[0].
            tools.paths[name] = os.path.abspath(found)
    if tools.reasons:
        return tools

    cargo_home = Path(os.environ.get("CARGO_HOME") or workspace / ".fa-cargo")
    rustup_home = Path(os.environ.get("RUSTUP_HOME") or Path.home() / ".rustup")
    if not cargo_home.is_absolute() or not rustup_home.is_absolute():
        tools.reasons.append("Rust tool homes must be absolute paths")
        return tools
    tools.env = {"CARGO_HOME": str(cargo_home), "RUSTC": tools.paths["rustc"]}
    if rustup_home.is_dir():
        tools.env["RUSTUP_HOME"] = str(rustup_home)
    if selected := os.environ.get("RUSTUP_TOOLCHAIN"):
        tools.env["RUSTUP_TOOLCHAIN"] = selected

    checks = {
        "rustc": ["-vV"], "cargo": ["--version"], "maturin": ["--version"],
        "python": ["-I", "-S", "-c", "import importlib.machinery as m,json,platform;"
                   "print(json.dumps([platform.python_implementation(),platform.python_version(),"
                   "m.EXTENSION_SUFFIXES]))"],
    }
    for name, args in checks.items():
        reply = execution.run_process(ExecutionRequest(
            argv=[tools.paths[name], *args], timeout_ms=10_000, env=tools.env,
            output_limit_bytes=8192,
        ))
        if reply.status != "COMPLETED" or reply.returncode != 0 or reply.stdout_truncated:
            tools.reasons.append(f"{name} probe {reply.status} (exit {reply.returncode})")
            continue
        out = reply.stdout.decode("utf-8", errors="replace").strip()
        if name == "python":
            try:
                impl, version, suffixes = json.loads(out)
                if impl != "CPython" or not re.fullmatch(r"3\.12\.\d+", version):
                    raise ValueError
                if not isinstance(suffixes, list) or not all(
                    isinstance(s, str) and re.fullmatch(r"\.[\w.-]+", s) for s in suffixes
                ):
                    raise ValueError
                tools.versions[name] = f"{impl} {version}"
                tools.suffixes = suffixes
            except (TypeError, ValueError):
                tools.reasons.append("CPython 3.12 with a native extension suffix is required")
            continue
        version_match = re.match(rf"{name} (\d+\.\d+\.\d+)(?:\s|$)", out)
        if not version_match:
            tools.reasons.append(f"could not identify {name} release")
            continue
        tools.versions[name] = version_match.group(1)
        if name == "rustc":
            host_match = re.search(r"(?m)^host: ([a-zA-Z0-9_.-]+)$", out.replace("\r\n", "\n"))
            commit = re.search(r"(?m)^commit-hash: ([a-f0-9]{40})", out)
            if host_match:
                tools.versions["target"] = host_match.group(1)
            else:
                tools.reasons.append("rustc did not report its host triple")
            if commit:
                tools.versions["rustc_commit"] = commit.group(1)
        elif name == "maturin" and tools.versions[name] != MATURIN_VERSION:
            tools.reasons.append(f"maturin {MATURIN_VERSION} required, found {tools.versions[name]}")
    target = tools.versions.get("target", "")
    linkers: tuple[str, ...]
    if "windows-msvc" in target:
        linkers = ("link.exe",)
    elif "windows-gnu" in target:
        linkers = (f"{target.split('-')[0]}-w64-mingw32-gcc", "gcc")
    else:
        linkers = ("cc",)
    linker = next((name for name in linkers if shutil.which(name)), None)
    if linker:
        executable = shutil.which(linker)
        assert executable
        info = execution.run_process(ExecutionRequest(
            argv=[executable, "/?" if linker == "link.exe" else "--version"],
            env=tools.env, timeout_ms=10_000, output_limit_bytes=8192,
        ))
        version = re.search(rb"\b\d+\.\d+(?:\.\d+){0,3}", info.stdout + info.stderr)
        if info.status == "COMPLETED" and info.returncode == 0 and version:
            tools.versions["linker"] = f"{linker} {version.group().decode('ascii')}"
        else:
            tools.reasons.append(f"could not identify native linker {linker}")
    elif target:
        tools.reasons.append(f"native linker unavailable for {target}")
    if "windows-gnu" in target and not any(
        shutil.which(name) for name in (f"{target.split('-')[0]}-w64-mingw32-dlltool", "dlltool")
    ):
        tools.reasons.append("MinGW dlltool unavailable")
    return tools
