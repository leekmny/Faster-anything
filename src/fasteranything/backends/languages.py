"""Render just the trusted ABI around a function body."""
import re
from pathlib import Path

from .signature import RustSignature

GO = {"int": "int64", "float": "float64", "bool": "bool", "bytes": "[]byte",
      "list[int]": "[]int64", "list[float]": "[]float64"}
CPP = {"int": "std::int64_t", "float": "double", "bool": "bool",
       "bytes": "std::vector<std::uint8_t>", "list[int]": "std::vector<std::int64_t>",
       "list[float]": "std::vector<double>"}

_TEMPLATES = Path(__file__).parent


def native_declaration(language: str, signature: RustSignature) -> str:
    if language == "Rust":
        return signature.declaration
    if language == "Go":
        args = ", ".join(f"{p.name} {GO[p.kind]}" for p in signature.parameters)
        return f"func candidate({args}) {GO[signature.returns]}"
    if language == "C++":
        args = ", ".join(f"{CPP[p.kind]} {p.name}" for p in signature.parameters)
        return f"{CPP[signature.returns]} candidate({args})"
    raise ValueError(f"UNSUPPORTED backend: {language}")


def validate_numeric_body(body: str, language: str) -> None:
    if not body.strip() or len(body.encode()) > 131072:
        raise ValueError("empty or oversized function body")
    # Compiler/line directives and escaped newlines must never alter the template.
    if re.search(r"(?m)^\s*//\s*(?:go:|line\b|export\b)|[\\#]", body):
        raise ValueError("compiler directives are outside the kernel")
    code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", body, flags=re.S)
    if not re.fullmatch(r"[A-Za-z0-9_\s.,:;(){}\[\]+*/%!=&|<>^?~-]+", code, re.ASCII):
        raise ValueError("unsupported token in numeric function")
    if (any(token in code for token in ("/*", "*/", "__", "%:", "??=")) or
            re.search(r"\b(?:import|package|unsafe|asm|extern|namespace|class|goto|"
                      r"system|fopen|popen|fork|exec|exit|abort|reinterpret_cast)\b", code)):
        raise ValueError(f"unsupported item in a pure {language} function")
    close = {"}": "{", "]": "[", ")": "("}
    stack: list[str] = []
    for char in code:
        if char in "{[(":
            stack.append(char)
        elif char in close and (not stack or stack.pop() != close[char]):
            raise ValueError("body escapes its declaration")
    if stack:
        raise ValueError("unclosed delimiter in function body")


def templates(language: str) -> dict[str, str]:
    subdir = "go" if language == "Go" else "cpp"
    names = ("go.mod", "bridge.go.in", "loader.py.in") if language == "Go" else (
        "CMakeLists.txt", "build.lock", "binding.cpp.in")
    data = {n: (_TEMPLATES / subdir / n).read_text(encoding="utf-8") for n in names}
    data["wrapper.py.in"] = (_TEMPLATES / "template/wrapper.py.in").read_text(encoding="utf-8")
    return data


def render_go(signature: RustSignature, body: str, data: dict[str, str]) -> dict[str, str]:
    params, args = [], []
    scalars = {"int": "int64_t", "float": "double", "bool": "uint8_t"}
    elements = {"bytes": ("uint8_t", "byte"), "list[int]": ("int64_t", "int64"),
                "list[float]": ("double", "float64")}
    for i, p in enumerate(signature.parameters):
        if p.kind in scalars:
            params.append(f"a{i} C.{scalars[p.kind]}")
            args.append(f"a{i} != 0" if p.kind == "bool" else f"{GO[p.kind]}(a{i})")
        else:
            c_type, go_type = elements[p.kind]
            params.extend([f"a{i} *C.{c_type}", f"n{i} C.size_t"])
            args.append(f"unsafe.Slice((*{go_type})(unsafe.Pointer(a{i})), int(n{i}))")
    bridge = data["bridge.go.in"].replace("FA_PARAMS", "".join(p + ", " for p in params))
    wrapper = data["wrapper.py.in"]
    wrapper = (wrapper[:wrapper.index("def _load_native(")] + data["loader.py.in"].rstrip()
               + "\n\n\n" + wrapper[wrapper.index("def bind("):])
    return {"go.mod": data["go.mod"], "bridge.go": bridge.replace("FA_ARGS", ", ".join(args)),
            "kernel.go": "package main\n\n" + native_declaration("Go", signature) + " {\n" + body + "\n}\n",
            "wrapper.py.in": wrapper}


def render_cpp(signature: RustSignature, body: str, data: dict[str, str], module: str) -> dict[str, str]:
    decl = native_declaration("C++", signature)
    params, args = [], []
    for i, p in enumerate(signature.parameters):
        if p.kind == "bytes":
            params.append(f"nb::bytes a{i}")
            args.append(f"std::vector<std::uint8_t>(a{i}.c_str(), a{i}.c_str() + a{i}.size())")
        else:
            params.append(f"{CPP[p.kind]} a{i}")
            args.append(f"std::move(a{i})")
    call = f"candidate({', '.join(args)})"
    invoke = ("auto result = " + call + "; return nb::bytes(result.data(), result.size());"
              if signature.returns == "bytes" else "return " + call + ";")
    binding = (data["binding.cpp.in"].replace("FA_MODULE", module).replace("FA_PARAMS", ", ".join(params))
               .replace("FA_CALL", invoke))
    return {"build.lock": data["build.lock"], "wrapper.py.in": data["wrapper.py.in"],
            "CMakeLists.txt": data["CMakeLists.txt"].replace("FA_MODULE", module),
            "kernel.hpp": "#include <cstdint>\n#include <vector>\n" + decl + ";\n",
            "kernel.cpp": '#include "kernel.hpp"\n#include <algorithm>\n#include <cmath>\n#include <numeric>\n'
                          + decl + " {\n" + body + "\n}\n", "binding.cpp": binding}
