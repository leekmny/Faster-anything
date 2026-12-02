"""Map the annotated, pure Python subset to the dependency-free candidate crate."""

import ast
import re
from dataclasses import dataclass
from typing import Self

from fasteranything.contracts.canonical import compute_request_sha256
from fasteranything.contracts.models import SemanticContract

_RUST = {
    "int": "i64", "float": "f64", "bool": "bool", "bytes": "&[u8]",
    "list[int]": "Vec<i64>", "list[float]": "Vec<f64>",
}
_KEYWORDS = frozenset(
    "as async await break const continue crate dyn else enum extern false fn for if impl in let "
    "loop match mod move mut pub ref return self Self static struct super trait true type unsafe "
    "use where while abstract become box do final macro override priv typeof unsized virtual yield "
    "try".split()
)
_I64_MIN, _I64_MAX = -(2**63), 2**63 - 1


def _annotation(node: ast.expr | None) -> str:
    value = node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None
    kind = value if value is not None else ast.unparse(node) if node else "<missing>"
    if kind not in _RUST:
        raise ValueError(f"unsupported Rust boundary annotation: {kind}")
    return kind


@dataclass(frozen=True)
class Parameter:
    name: str
    kind: str
    minimum: int = _I64_MIN
    maximum: int = _I64_MAX
    min_length: int = 0
    max_length: int | None = None


def _parameter(arg: ast.arg, contract: SemanticContract) -> Parameter:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", arg.arg) or arg.arg in _KEYWORDS:
        raise ValueError(f"unsupported Rust parameter name: {arg.arg}")
    kind = _annotation(arg.annotation)
    domain = contract.input_domain.get(arg.arg, {})
    if isinstance(domain, str):
        domain = {"type": domain}
    if not isinstance(domain, dict) or domain.get("type", kind) != kind:
        raise ValueError(f"input domain disagrees with annotation for {arg.arg}")
    unknown = domain.keys() - {"type", "integer_range", "element_type", "min_length", "max_length"}
    if unknown:
        raise ValueError(f"unsupported input-domain constraint for {arg.arg}")
    if "element_type" in domain and kind != f"list[{domain['element_type']}]":
        raise ValueError(f"element domain disagrees with annotation for {arg.arg}")
    bounds = domain.get("integer_range", list(contract.integer_range))
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise ValueError("expected lower and upper integer bounds")
    lo, hi = bounds
    if any(v is not None and type(v) is not int for v in (lo, hi)):
        raise ValueError("invalid integer domain")
    if type(lo) is int and type(hi) is int and lo > hi:
        raise ValueError("reversed integer domain")
    # The Stage 1 fixture stores the length limit beside its list parameter.
    min_len = domain.get("min_length", 0)
    max_len = domain.get("max_length", contract.input_domain.get("max_length"))
    if type(min_len) is not int or min_len < 0:
        raise ValueError("invalid minimum length")
    if max_len is not None and (type(max_len) is not int or max_len < min_len):
        raise ValueError("invalid maximum length")
    return Parameter(arg.arg, kind, max(_I64_MIN, lo) if type(lo) is int else _I64_MIN,
                     min(_I64_MAX, hi) if type(hi) is int else _I64_MAX, min_len, max_len)


@dataclass(frozen=True)
class RustSignature:
    target: str
    parameters: tuple[Parameter, ...]
    returns: str
    contract_sha256: str

    @classmethod
    def from_source(cls, python_source: str, target: str, semantic_contract: SemanticContract) -> Self:
        name = target.rsplit(":", 1)[-1]
        nodes = [node for node in ast.parse(python_source).body
                 if isinstance(node, ast.FunctionDef) and node.name == name]
        if len(nodes) != 1:
            raise ValueError("a single annotated, top-level target function is required")
        function = nodes[0]
        args = function.args
        if function.decorator_list or args.vararg or args.kwarg:
            raise ValueError("decorated and variadic targets require a separate binding")
        params = tuple(_parameter(arg, semantic_contract)
                       for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs])
        returns = _annotation(function.returns)
        if returns == "bytes" and any(p.kind == "bytes" for p in params):
            raise ValueError("a bytes result may alias the caller's input")
        if returns.startswith("list[") and any(p.kind.startswith("list[") for p in params):
            if any(isinstance(n, ast.Return) and not isinstance(n.value, (ast.List, ast.ListComp))
                   for n in ast.walk(function)):
                raise ValueError("list result must be fresh to preserve input aliases")
        return cls(name, params, returns,
                   compute_request_sha256(semantic_contract.model_dump(mode="json")))

    @property
    def declaration(self) -> str:
        params = ", ".join(f"{p.name}: {_RUST[p.kind]}" for p in self.parameters)
        result = "Vec<u8>" if self.returns == "bytes" else _RUST[self.returns]
        return f"fn candidate({params}) -> {result}"

    def render_binding(self, template: str) -> str:
        args = [f"arg{i}" for i in range(len(self.parameters))]
        params = [f"{name}: {_RUST[p.kind]}" for name, p in zip(args, self.parameters)]
        call = f"fasteranything_kernel::candidate({', '.join(args)})"
        returns = _RUST[self.returns]
        if self.returns == "bytes":
            params.insert(0, "py: Python<'_>")
            returns = "Py<pyo3::types::PyBytes>"
            call = f"pyo3::types::PyBytes::new(py, &{call}).unbind()"
        return (template.replace("FA_PARAMETERS", ", ".join(params))
                .replace("FA_RETURN_TYPE", returns).replace("FA_CALL", call))


# Pure computation is compiled in its own no_std crate, without dependencies or unsafe code.
# Keep source-file inclusion, namespacing and compiler directives in the trusted template.
_TOKEN = re.compile(r"//[^\n]*|/\*|\*/|[a-zA-Z_][a-zA-Z_0-9]*|[ \t\n]+|.", re.DOTALL)
_COMMENT = re.compile(r"/\*|\*/")
_FORBIDDEN = {"std", "extern", "unsafe", "mod", "use", "macro_rules", "macro"}
_MACROS = {"vec", "matches", "assert", "debug_assert", "unreachable", "panic"}


def validate_body(source: str) -> None:
    if not source.strip() or len(source.encode()) > 131_072:
        raise ValueError("empty or oversized Rust body")
    code = source.replace("\r\n", "\n")
    position = 0
    previous = ""
    brackets: list[str] = []
    closing = {")": "(", "}": "{", "]": "["}
    while position < len(code):
        match = _TOKEN.match(code, position)
        assert match
        token, position = match.group(), match.end()
        if token.isspace() and token.isascii() or token.startswith("//"):
            continue
        if token == "/*":
            depth = 1
            for end in _COMMENT.finditer(code, position):
                depth += 1 if end.group() == "/*" else -1
                if depth == 0:
                    position = end.end()
                    break
            else:
                raise ValueError("unterminated Rust comment")
            continue
        if token in _FORBIDDEN or token == "*/":
            raise ValueError("unsupported item in a pure Rust function")
        if not (token.isascii() and (token[0].isalnum() or token[0] in "_(){}[],.:;+-=*/%!&|<>^?")):
            raise ValueError("unsupported token in a numeric Rust function")
        if token == "!" and previous.isidentifier() and previous not in _MACROS | _KEYWORDS:
            raise ValueError("unsupported macro in a pure Rust function")
        if token in {"{", "[", "("}:
            brackets.append(token)
        elif token in closing and (not brackets or brackets.pop() != closing[token]):
            raise ValueError("Rust body escapes its expression")
        previous = token
    if brackets:
        raise ValueError("unclosed delimiter in Rust body")
