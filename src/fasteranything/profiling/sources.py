"""Static source selection. No project module is imported while building contracts."""

import ast
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fasteranything.contracts import SemanticContract

type Function = ast.FunctionDef | ast.AsyncFunctionDef


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_name(node.value)}.{node.attr}"
    return "<expression>"


def _imports(node: ast.Import | ast.ImportFrom) -> dict[str, str]:
    if isinstance(node, ast.Import):
        return {
            alias.asname or alias.name.split(".")[0]: alias.name
            if alias.asname
            else alias.name.split(".")[0]
            for alias in node.names
        }
    prefix = "." * node.level + (node.module or "")
    return {alias.asname or alias.name: f"{prefix}.{alias.name}" for alias in node.names}


@dataclass
class Module:
    path: str
    text: str
    tree: ast.Module
    bindings: dict[str, ast.stmt]
    aliases: dict[str, str]
    rebound: set[str]


@dataclass
class Selection:
    target: str
    file: str
    qualname: str
    line_start: int
    line_end: int
    source: str
    supported: bool
    reasons: list[str]
    semantic_contract: SemanticContract


class SourceIndex:
    def __init__(self, root: Path, paths: list[str]):
        self.modules: dict[str, Module] = {}
        self.functions: dict[str, Function] = {}
        self.imports: dict[str, list[str]] = {}
        self.calls: dict[str, list[str]] = {}
        self.module_names: dict[str, str] = {}
        self.diagnostics: list[str] = []
        self.external_packages: list[str] = []
        packages: set[str] = set()
        local_names: set[str] = set()
        for path in paths:
            module_name = path.removesuffix(".py").replace("/", ".").removesuffix(".__init__")
            self.module_names[path] = module_name
            local_names.update(module_name.split("."))
            try:
                with tokenize.open(root / path) as stream:
                    text = stream.read()
                tree = ast.parse(text, filename=path)
            except (SyntaxError, UnicodeError) as exc:
                self.diagnostics.append(f"{path}: {type(exc).__name__}; source could not be parsed")
                continue
            bindings: dict[str, ast.stmt] = {}
            aliases: dict[str, str] = {}
            rebound: set[str] = set()
            for stmt in tree.body:
                names: list[str] = []
                if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                    imported = _imports(stmt)
                    names.extend(imported)
                    aliases.update(imported)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.append(stmt.name)
                elif isinstance(stmt, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                    targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                    names.extend(t.id for t in targets if isinstance(t, ast.Name))
                rebound.update(n for n in names if n in bindings)
                bindings.update((n, stmt) for n in names)
                if isinstance(
                    stmt, (ast.If, ast.For, ast.While, ast.Try, ast.TryStar, ast.With, ast.Match)
                ):
                    rebound.update(
                        n.id
                        for n in ast.walk(stmt)
                        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
                    )
            for node in ast.walk(tree):
                if isinstance(node, ast.Global):
                    rebound.update(node.names)
            self.modules[path] = Module(path, text, tree, bindings, aliases, rebound)
            imports: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    imports.add("." * node.level + (node.module or ""))
            self.imports[path] = sorted(imports)
            packages.update(name.split(".")[0] for name in imports if not name.startswith("."))
            self._index_body(path, tree, "", "<module>")
        self.external_packages = sorted(packages - local_names - sys.stdlib_module_names)

    def _index_body(self, path: str, node: ast.AST, prefix: str, owner: str) -> None:
        calls: set[str] = set()

        def visit(child: ast.AST) -> None:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + child.name
                if isinstance(child, ast.ClassDef):
                    self._index_body(path, child, name + ".", name)
                else:
                    self.functions[f"{path}:{name}"] = child
                    self._index_body(path, child, name + ".<locals>.", name)
            else:
                if isinstance(child, ast.Call):
                    calls.add(_name(child.func))
                for item in ast.iter_child_nodes(child):
                    visit(item)

        for child in ast.iter_child_nodes(node):
            visit(child)
        self.calls[f"{path}:{owner}"] = sorted(calls)

    def resolve(self, name: str) -> str:
        if name in self.functions:
            return name
        matches = [target for target in self.functions if target.split(":", 1)[1] == name]
        if len(matches) != 1:
            raise ValueError(f"unknown or ambiguous target {name!r}; use file.py:qualname")
        return matches[0]

    def select(self, target: str) -> Selection:
        path, qualname = target.split(":", 1)
        module, node = self.modules[path], self.functions[target]
        nodes: set[ast.stmt] = set()
        reasons: set[str] = set()
        if "." in qualname:
            reasons.add("method or closure requires Python object state")
        _dependencies(module, node, nodes, reasons)
        domain, integer_range = _domain(module, node, reasons)
        statements = [
            ast.get_source_segment(module.text, stmt) or ast.unparse(stmt)
            for stmt in sorted(nodes, key=lambda s: s.lineno)
        ]
        contract = SemanticContract(
            contract_id=target,
            input_domain=domain,
            observable_behavior=[
                f"return value and Python type {_annotation(node.returns, module.aliases)}",
                "exception type",
                "input contents and aliases",
            ],
            integer_range=integer_range,
            intermediate_overflow="Python arbitrary precision; preserve each operation or fall back",
            float_abs_tol=0,
            float_rel_tol=0,
            nonfinite_policy="finite input only; otherwise fall back",
            bool_int_policy="distinguish bool from int, including list elements",
            bytes_str_policy="bytes and str are distinct; never coerce between them",
            exception_policy="preserve Python exceptions, including out-of-domain fallback",
            mutation_policy="preserve input values and observable mutations",
            alias_policy="preserve observable object aliases; fall back if unproven",
        )
        return Selection(
            target,
            path,
            qualname,
            node.lineno,
            node.end_lineno or node.lineno,
            "\n\n".join(statements) + "\n",
            not reasons,
            sorted(reasons),
            contract,
        )


_BUILTINS = set(
    "abs all any bool bytes enumerate float int len list max min range reversed "
    "round sum tuple type zip ValueError TypeError OverflowError ZeroDivisionError".split()
)
_MATH = set(
    "acos asin atan atan2 ceil copysign cos e exp fabs floor fmod hypot isfinite "
    "isinf isnan log log2 log10 pi pow sin sqrt tan tau trunc".split()
)
_IO = {
    "open",
    "input",
    "print",
    "read",
    "read_text",
    "write",
    "write_text",
    "read_bytes",
    "write_bytes",
    "send",
    "recv",
    "connect",
    "urlopen",
}
_DEPENDENCIES = {
    "io": "I/O",
    "pathlib": "I/O",
    "os": "environment or I/O",
    "sys": "environment",
    "socket": "network",
    "requests": "network",
    "urllib": "network",
    "http": "network",
    "random": "random",
    "secrets": "random",
    "time": "time",
    "datetime": "time",
    "importlib": "dynamic import",
    "subprocess": "subprocess",
    "threading": "concurrency",
}


def _ordinary_identity(left: ast.expr, right: ast.expr) -> bool:
    for first, second in ((left, right), (right, left)):
        if isinstance(first, ast.Constant) and (first.value is None or type(first.value) is bool):
            return False
        if (
            isinstance(first, ast.Call)
            and _name(first.func) == "type"
            and isinstance(second, ast.Name)
            and second.id in {"list", "int", "bool", "bytes", "float"}
        ):
            return False
    return True


def _immutable(value: ast.expr | None) -> bool:
    if isinstance(value, ast.Constant):
        return type(value.value) in (int, float, bool, bytes, type(None))
    if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.UAdd, ast.USub)):
        return _immutable(value.operand)
    return isinstance(value, ast.Tuple) and all(_immutable(item) for item in value.elts)


def _dependencies(module: Module, fn: Function, nodes: set[ast.stmt], reasons: set[str]) -> None:
    if fn in nodes:
        return
    nodes.add(fn)
    if fn.name in module.rebound:
        reasons.add(f"reassigned module binding: {fn.name}")
    if fn.decorator_list or isinstance(fn, ast.AsyncFunctionDef):
        reasons.add("decorated or asynchronous function needs review")
    if fn.args.vararg or fn.args.kwarg:
        reasons.add("variadic arguments need a concrete input contract")
    if any(
        value is not None and not _immutable(value)
        for value in [*fn.args.defaults, *fn.args.kw_defaults]
    ):
        reasons.add("nonliteral default argument may depend on state")
    body = [child for statement in fn.body for child in ast.walk(statement)]
    args = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]
    for annotation in [*(arg.annotation for arg in args), fn.returns]:
        if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
            try:
                annotation = ast.parse(annotation.value, mode="eval").body
            except SyntaxError:
                reasons.add("unrecognized forward type annotation")
        if annotation is not None:
            for part in ast.walk(annotation):
                if isinstance(part, ast.Name):
                    binding = module.bindings.get(part.id)
                    if isinstance(binding, (ast.Import, ast.ImportFrom)):
                        nodes.add(binding)
    nodes.update(
        stmt
        for stmt in module.tree.body
        if isinstance(stmt, ast.ImportFrom) and stmt.module == "__future__"
    )
    local = {arg.arg for arg in args}
    mutable = {
        arg.arg
        for arg in args
        if _annotation(arg.annotation, module.aliases).startswith(
            ("list[", "numpy.typing.NDArray[")
        )
    }
    aliases_of_input = mutable | {
        arg.arg for arg in args if _annotation(arg.annotation, module.aliases) == "bytes"
    }
    local.update(n.id for n in body if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store))
    aliases = dict(module.aliases)
    for n in body:
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            imports = _imports(n)
            aliases.update(imports)
            local.update(imports)
            for name in imports.values():
                package = name.split(".")[0]
                if package != "math":
                    reasons.add(
                        f"{_DEPENDENCIES.get(package, 'unverified import')} dependency: {name}"
                    )
        if isinstance(n, (ast.Assign, ast.AnnAssign)) and isinstance(n.value, ast.Name):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target]
            if n.value.id in mutable:
                mutable.update(t.id for t in targets if isinstance(t, ast.Name))
            if n.value.id in aliases_of_input:
                aliases_of_input.update(t.id for t in targets if isinstance(t, ast.Name))
    for n in body:
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            reasons.add("closure or nested function needs review")
        elif isinstance(n, (ast.Global, ast.Nonlocal)):
            reasons.add("global or nonlocal state mutation")
        elif isinstance(n, (ast.Yield, ast.YieldFrom, ast.Await, ast.With, ast.AsyncWith)):
            reasons.add("suspended execution or external context needs review")
        elif isinstance(n, (ast.Attribute, ast.Subscript)) and isinstance(
            n.ctx, (ast.Store, ast.Del)
        ):
            reasons.add("object or subscript mutation and aliases need review")
        elif (
            isinstance(n, ast.AugAssign)
            and isinstance(n.target, ast.Name)
            and n.target.id in mutable
        ):
            reasons.add("in-place mutation of a possible input alias")
        elif (
            isinstance(n, ast.Return)
            and isinstance(n.value, ast.Name)
            and n.value.id in aliases_of_input
        ):
            reasons.add("returned object may alias an input")
        elif isinstance(n, ast.Compare):
            left = n.left
            for op, right in zip(n.ops, n.comparators):
                if isinstance(op, (ast.Is, ast.IsNot)) and _ordinary_identity(left, right):
                    reasons.add("observable Python object identity needs review")
                left = right
        elif isinstance(n, ast.Call):
            name = _name(n.func)
            first, dot, tail = name.partition(".")
            qualified = aliases.get(first, first) + dot + tail
            package, _, member = qualified.partition(".")
            if package in _DEPENDENCIES:
                reasons.add(f"{_DEPENDENCIES[package]} dependency: {qualified}")
            elif name in {"__import__", "eval", "exec", "globals", "locals", "getattr", "setattr"}:
                reasons.add(f"dynamic execution or import: {name}")
            elif name.split(".")[-1] in _IO:
                reasons.add(f"I/O dependency: {name}")
            elif package == "math" and member in _MATH:
                pass
            elif name not in _BUILTINS and not isinstance(
                module.bindings.get(name), ast.FunctionDef
            ):
                reasons.add(f"unverified Python object or external call: {name}")
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load) and n.id not in local:
            name = n.id
            binding = module.bindings.get(name)
            if name in module.rebound:
                reasons.add(f"reassigned module binding: {name}")
            if isinstance(binding, ast.FunctionDef):
                _dependencies(module, binding, nodes, reasons)
            elif isinstance(binding, (ast.Assign, ast.AnnAssign)) and _immutable(binding.value):
                nodes.add(binding)
            elif isinstance(binding, (ast.Import, ast.ImportFrom)):
                nodes.add(binding)
                imported = aliases[name].split(".")[0]
                if imported != "math":
                    reasons.add(
                        f"{_DEPENDENCIES.get(imported, 'unverified import')} dependency: {aliases[name]}"
                    )
            elif name not in _BUILTINS and name not in {"__import__", "exec", "eval"}:
                reasons.add(f"unresolved or mutable global: {name}")


def _annotation(node: ast.expr | None, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            node = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return "unknown"
    if isinstance(node, ast.Subscript):
        outer = _annotation(node.value, aliases)
        inner = _annotation(node.slice, aliases)
        return f"{outer}[{inner}]"
    if node is None:
        return "unknown"
    first, dot, tail = _name(node).partition(".")
    name = aliases.get(first, first) + dot + tail
    return {"typing.List": "list"}.get(name, name)


def _int_value(module: Module, node: ast.AST, *, constants: bool = True) -> int | None:
    if isinstance(node, ast.Name) and constants and node.id not in module.rebound:
        bound = module.bindings.get(node.id)
        if isinstance(bound, (ast.Assign, ast.AnnAssign)) and bound.value is not None:
            return _int_value(module, bound.value, constants=False)
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
        value = _int_value(module, node.operand, constants=constants)
        if value is not None:
            return -value if isinstance(node.op, ast.USub) else value
    return None


def _guard(
    module: Module, condition: ast.expr, domain: dict[str, Any], names: dict[str, str]
) -> None:
    if isinstance(condition, ast.BoolOp) and isinstance(condition.op, ast.Or):
        for item in condition.values:
            _guard(module, item, domain, names)
    elif (
        isinstance(condition, ast.Call)
        and _name(condition.func) == "any"
        and len(condition.args) == 1
        and isinstance((gen := condition.args[0]), ast.GeneratorExp)
        and len(gen.generators) == 1
    ):
        comp = gen.generators[0]
        if (
            not comp.ifs
            and isinstance(comp.target, ast.Name)
            and isinstance(comp.iter, ast.Name)
            and comp.iter.id in domain
        ):
            _guard(module, gen.elt, domain, {comp.target.id: comp.iter.id})
    elif (
        isinstance(condition, ast.UnaryOp)
        and isinstance(condition.op, ast.Not)
        and isinstance((test := condition.operand), ast.Compare)
        and len(test.ops) == 2
        and all(isinstance(op, ast.LtE) for op in test.ops)
        and isinstance(test.comparators[0], ast.Name)
    ):
        name = names.get(test.comparators[0].id)
        lo, hi = _int_value(module, test.left), _int_value(module, test.comparators[1])
        if name in domain and lo is not None and hi is not None:
            domain[name]["integer_range"] = [lo, hi]
    elif (
        isinstance(condition, ast.Compare)
        and len(condition.ops) == 1
        and isinstance(condition.ops[0], (ast.Gt, ast.GtE))
        and isinstance(condition.left, ast.Call)
        and _name(condition.left.func) == "len"
        and len(condition.left.args) == 1
        and isinstance(condition.left.args[0], ast.Name)
    ):
        name = names.get(condition.left.args[0].id)
        bound = _int_value(module, condition.comparators[0])
        if name in domain and bound is not None:
            domain[name]["max_length"] = bound - int(isinstance(condition.ops[0], ast.GtE))


_SCALARS = {"int", "float", "bool", "bytes"}
_DTYPES = {
    f"numpy.{kind}{bits}"
    for kind, sizes in (("int", [8, 16, 32, 64]), ("uint", [8, 16, 32, 64]), ("float", [32, 64]))
    for bits in sizes
}


def _known_type(annotation: str) -> bool:
    return (
        annotation in _SCALARS
        or annotation in {"list[int]", "list[float]"}
        or any(annotation == f"numpy.typing.NDArray[{dtype}]" for dtype in _DTYPES)
    )


def _domain(
    module: Module, fn: Function, reasons: set[str]
) -> tuple[dict[str, Any], tuple[int | None, int | None]]:
    domain: dict[str, Any] = {}
    for arg in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
        annotation = _annotation(arg.annotation, module.aliases)
        info = {"type": annotation}
        if annotation.startswith("list["):
            info["element_type"] = annotation[5:-1]
        domain[arg.arg] = info
        if not _known_type(annotation):
            reasons.add(f"unsupported parameter type {arg.arg}: {annotation}")
    returns = _annotation(fn.returns, module.aliases)
    if not _known_type(returns):
        reasons.add(f"unsupported return type: {returns}")
    for stmt in fn.body:
        if isinstance(stmt, ast.If) and stmt.body and isinstance(stmt.body[0], ast.Raise):
            _guard(module, stmt.test, domain, {name: name for name in domain})
    integer_inputs = [info for info in domain.values() if info["type"] in {"int", "list[int]"}]
    bounds = {tuple(info["integer_range"]) for info in integer_inputs if "integer_range" in info}
    if len(bounds) == 1 and all("integer_range" in info for info in integer_inputs):
        lo, hi = next(iter(bounds))
        return domain, (lo, hi)
    return domain, (None, None)
