"""현재 셸에서 사용할 수 있는 도구를 읽기 전용으로 확인한다."""

import importlib.metadata
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence


def _probe(argv: Sequence[str], pattern: str) -> str | None:
    executable = shutil.which(argv[0])
    if not executable:
        return None
    try:
        proc = subprocess.run(
            [executable, *argv[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = re.search(pattern, proc.stdout, re.IGNORECASE | re.MULTILINE)
    return match.group(0).strip() if match and proc.returncode == 0 else None


def inspect_tools(*, include_provider: bool = True) -> tuple[dict[str, str], dict[str, str]]:
    version = r"\b\d+\.\d+(?:\.\d+)?\b"
    probes: dict[str, tuple[list[str], str]] = {
        "pip": ([sys.executable, "-m", "pip", "--version"], version),
        "uv": (["uv", "--version"], version),
        "rustc": (["rustc", "--version"], version),
        "cargo": (["cargo", "--version"], version),
        "maturin": (["maturin", "--version"], version),
        "go": (["go", "version"], r"go\d+\.\d+(?:\.\d+)?"),
        "CGO_ENABLED": (["go", "env", "CGO_ENABLED"], r"^[01]$"),
        "gcc": (["gcc", "--version"], version),
        "MinGW gcc": (["x86_64-w64-mingw32-gcc", "--version"], version),
        "g++": (["g++", "--version"], version),
        "clang++": (["clang++", "--version"], version),
        "nmake": (["nmake", "/?"], version),
        "cmake": (["cmake", "--version"], version),
        "ninja": (["ninja", "--version"], version),
        "cl": (["cl", "/?"], r"(?:Microsoft|마이크로소프트)"),
        "MSVC linker": (["link", "/?"], r"(?:Microsoft|마이크로소프트)"),
    }
    if include_provider:
        probes.update({
            "codex": (["codex", "--version"], version),
            "codex app-server": (["codex", "app-server", "--help"], r"^Usage:[ \t]+codex app-server\b"),
            "codex login": (["codex", "login", "status"], r"^Logged in(?=$|[ \t]+(?:using|with)\b)"),
        })
    available = {name: _probe(argv, pattern) for name, (argv, pattern) in probes.items()}
    for name in ("PySide6", "nanobind"):
        try:
            available[name] = importlib.metadata.version(name) if importlib.util.find_spec(name) else None
        except importlib.metadata.PackageNotFoundError:
            available[name] = None
    is_win64 = os.name == "nt" and platform.machine().lower() in {"x86_64", "amd64"}
    py312 = sys.version_info[:2] == (3, 12)
    core_ready = py312 and bool(available["pip"] or available["uv"])
    rust_host = _probe(["rustc", "-vV"], r"(?<=^host: )[^\s]+") if available["rustc"] else None
    gnu_linker = None
    if rust_host == "x86_64-pc-windows-gnu":
        gnu_linker = _probe(["x86_64-w64-mingw32-gcc", "--version"], version)
        available["MinGW linker driver"] = gnu_linker
    from .backends.native_tools import NANOBIND

    tdm_cpp = available["g++"] == "9.2.0" and _probe(["g++", "--version"], r"tdm64-1\) 9\.2\.0")
    usable_cpp = available["g++"] and not tdm_cpp if available["g++"] else available["clang++"]
    checks = {
        "Windows x64": is_win64,
        "Core tools": core_ready,
        "UI tools": core_ready and bool(available["PySide6"]),
        "Codex CLI/auth": all(available.get(k) for k in ("codex", "codex app-server", "codex login")),
        "Rust tools (Windows)": is_win64
        and all(available[k] for k in ("rustc", "cargo", "maturin"))
        and bool(gnu_linker if rust_host == "x86_64-pc-windows-gnu" else available["MSVC linker"]),
        "Go tools (Windows)": is_win64
        and bool(available["go"] and (available["gcc"] or available["MinGW gcc"])),
        "C++ tools (Windows)": is_win64
        and bool(
            available["cmake"]
            and available["nanobind"] == NANOBIND
            and (
                (available["cl"] and (available["ninja"] or available["nmake"]))
                or (available["ninja"] and usable_cpp)
            )
        ),
    }
    tools = {
        "python": platform.python_version(),
        "host": f"{platform.system()} {platform.machine()}",
    }
    tools.update({name: value or "unavailable" for name, value in available.items()})
    capabilities = {name: "READY" if ok else "BLOCKED" for name, ok in checks.items()}
    if not include_provider:
        capabilities["Codex CLI/auth"] = "NOT_CONFIGURED"
    for name in ("Zig", "Nim", "Mojo", "Julia", "WHOLE_PROJECT"):
        capabilities[name] = "UNSUPPORTED"
    return tools, capabilities


def display() -> None:
    tools, capabilities = inspect_tools()
    for name, value in {**tools, **capabilities}.items():
        # MSVC help can return a localized vendor name even in redirected CI logs.
        label = "Microsoft" if name in {"cl", "MSVC linker"} and value != "unavailable" else value
        print(f"{name:24s} {label}")
    print("Tool availability reflects the current shell. Builds are verified per artifact.")
