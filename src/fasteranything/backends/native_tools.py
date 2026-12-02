"""Probe the interpreter and compilers selected for a Go or C++ build."""
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from fasteranything.contracts.execution_models import ExecutionRequest
from fasteranything.execution.paths import resolve_workspace_path
from fasteranything.execution.service import ExecutionService

from .registry import BackendCapability

NANOBIND = "2.9.2"


@dataclass
class NativeTools:
    language: str
    paths: dict[str, str] = field(default_factory=dict)
    versions: dict[str, str] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    reasons: list[str] = field(default_factory=list)
    generator: str = ""
    suffix: str = ""

    def capability(self) -> BackendCapability:
        status = "BLOCKED" if self.reasons else "READY"
        return BackendCapability(self.language, status, tuple(self.reasons),
                                 {"HYBRID_FUNCTION": status, "WHOLE_PROJECT": "UNSUPPORTED"},
                                 dict(self.versions))


def probe(language: str, workspace: Path, execution: ExecutionService, python: str) -> NativeTools:
    tools = NativeTools(language)
    def find(name: str, *choices: str) -> str:
        for entry in choices:
            if path := shutil.which(entry):
                tools.paths[name] = os.path.abspath(path)
                return path
        tools.reasons.append(f"{name} executable unavailable ({', '.join(Path(x).name for x in choices)})")
        return ""

    def output(key: str, *args: str, nonzero=False) -> str:
        if key not in tools.paths:
            return ""
        result = execution.run_process(ExecutionRequest(
            argv=[tools.paths[key], *args], env=tools.env, timeout_ms=15000,
            output_limit_bytes=16384,
        ))
        if result.status == "COMPLETED" and (nonzero or result.returncode == 0):
            return (result.stdout + b"\n" + result.stderr).decode(errors="replace").strip()
        tools.reasons.append(f"{key} probe failed ({result.status}, exit {result.returncode})")
        return ""

    def version(key: str, value: str, pattern=r"\b(\d+\.\d+(?:\.\d+){0,3})") -> None:
        if match := re.search(pattern, value):
            tools.versions[key] = match[1]
        elif value:
            tools.reasons.append(f"{key} did not report a version")

    find("python", python)
    if language == "Go":
        find("go", "go")
        cc = find("CGO C compiler", "gcc", "x86_64-w64-mingw32-gcc")
        cache = resolve_workspace_path(workspace, ".fa-go-cache")
        gopath = resolve_workspace_path(workspace, ".fa-go-path")
        if cache != workspace / ".fa-go-cache" or gopath != workspace / ".fa-go-path":
            raise ValueError("unexpected Go tool directory")
        tools.env = {
            "CC": Path(cc).name, "CGO_ENABLED": "1", "GOENV": "off", "GOTOOLCHAIN": "local",
            "GOPROXY": "off", "GOWORK": "off", "GOCACHE": str(cache),
            "GOPATH": str(gopath),
        }
        version("go", output("go", "version"), r"\bgo(\d+\.\d+(?:\.\d+)?)")
        if "go" in tools.versions and tuple(map(int, tools.versions["go"].split(".")[:2])) < (1, 21):
            tools.reasons.append("Go 1.21 or newer required by go.mod")
        target = output("go", "env", "GOOS", "GOARCH").splitlines()
        if len(target) == 2:
            tools.versions["target"] = "/".join(target)
        version("CGO C compiler", output("CGO C compiler", "--version"))
        c_target = output("CGO C compiler", "-dumpmachine")
        if re.fullmatch(r"[A-Za-z0-9_.-]+", c_target):
            tools.versions["CGO compiler target"] = c_target
        if cc:
            tools.versions["CC"] = Path(cc).name
        tools.versions.update(abi="fasteranything-go-c-abi/1", CGO_ENABLED="1")
    else:
        find("cmake", "cmake")
        compiler = find("C++ compiler", *(("cl.exe", "g++", "clang++") if os.name == "nt"
                                          else ("c++", "g++", "clang++")))
        msvc = Path(compiler).name.lower() == "cl.exe"
        tools.generator = "NMake Makefiles" if msvc and not shutil.which("ninja") else "Ninja"
        driver = "nmake" if tools.generator == "NMake Makefiles" else "ninja"
        find("build driver", driver)
        version("cmake", output("cmake", "--version"))
        if "cmake" in tools.versions and tuple(map(int, tools.versions["cmake"].split(".")[:2])) < (3, 18):
            tools.reasons.append("CMake 3.18 or newer required")
        version("build driver", output("build driver", "/?" if driver == "nmake" else "--version",
                                      nonzero=driver == "nmake"))
        banner = output("C++ compiler", "/?" if msvc else "--version", nonzero=msvc)
        version("C++ compiler", banner)
        if os.name == "nt" and "tdm64-1) 9.2.0" in banner:
            tools.reasons.append("TDM-GCC 9.2.0 extension failed to load in CPython 3.12 x64; use UCRT MinGW or MSVC")
        nb = output("python", "-I", "-c", "import json,nanobind as n;print(json.dumps([n.__version__,n.cmake_dir()]))")
        if nb:
            nb_version, directory = json.loads(nb)
            tools.versions["nanobind"] = nb_version
            tools.paths["nanobind"] = directory
        if tools.versions.get("nanobind") != NANOBIND:
            tools.reasons.append(f"nanobind {NANOBIND} required in selected Python")
    py = output("python", "-I", "-c",
                "import json,platform,sysconfig;print(json.dumps([platform.python_implementation(),"
                "platform.python_version(),platform.system(),platform.machine(),"
                "sysconfig.get_config_var('EXT_SUFFIX')]))")
    if py:
        implementation, ver, system, machine, suffix = json.loads(py)
        tools.versions.update(python=f"{implementation} {ver}", host=f"{system}/{machine}")
        tools.suffix = suffix
        if implementation != "CPython" or not ver.startswith("3.12."):
            tools.reasons.append("CPython 3.12 required")
        if language == "Go":
            tools.suffix = ".dll" if system == "Windows" else ".dylib" if system == "Darwin" else ".so"
    return tools
