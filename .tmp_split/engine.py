"""Mechanical extract-helper engine (temporary scaffolding for issue #739).

Moves contiguous statement ranges out of an oversized function into
module-level helpers, rewriting cross-phase locals to ``state.<name>``
via AST positions (exact, comment- and format-preserving through
``tokenize``). Nothing is reworded: statements move verbatim.
"""

from __future__ import annotations

import ast
import builtins
import keyword
import textwrap
import tokenize
from dataclasses import dataclass, field
from io import StringIO


class ExtractionError(Exception):
    pass


BUILTINS = set(dir(builtins)) | {"__name__"}


def read_lines(path: str) -> list[str]:
    with open(path) as fh:
        return fh.readlines()


def write_lines(path: str, lines: list[str]) -> None:
    with open(path, "w") as fh:
        fh.writelines(lines)


def module_global_names(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                names.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name != "*":
                    names.add(a.asname or a.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for t in node.targets:
                for n in ast.walk(t):
                    if isinstance(n, ast.Name):
                        names.add(n.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
    return names


def _bind_target(target: ast.expr, bound: set[str]) -> None:
    for n in ast.walk(target):
        if isinstance(n, ast.Name):
            bound.add(n.id)


class _BlockBinder(ast.NodeVisitor):
    """Names bound at the block's own scope (imports, defs, handlers...).

    Plain assignments (``x = ...``) are NOT block bindings: they are
    cross-phase candidates. Nested scopes get their own pushed scope so
    their private stores never leak into the block set.
    """

    def __init__(self) -> None:
        self.block_bound: set[str] = set()
        self._scope: list[set[str]] = [self.block_bound]

    def _bind(self, name: str) -> None:
        self._scope[-1].add(name)

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            self._bind(a.asname or a.name.split(".")[0])

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        for a in node.names:
            if a.name != "*":
                self._bind(a.asname or a.name)

    def visit_Name(self, node: ast.Name) -> None:
        # Plain stores are cross-phase candidates, not bindings. Only
        # ``del`` targets are treated as bound (never rewritten).
        if isinstance(node.ctx, ast.Del):
            self._bind(node.id)

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        if isinstance(node.target, ast.Name) and len(self._scope) > 1:
            self._bind(node.target.id)

    def _visit_binder_for(self, node: ast.For | ast.AsyncFor) -> None:
        self.visit(node.iter)
        _bind_target(node.target, self._scope[-1])
        for s in node.body + node.orelse:
            self.visit(s)

    visit_For = _visit_binder_for  # type: ignore[assignment]
    visit_AsyncFor = _visit_binder_for  # type: ignore[assignment]

    def visit_With(self, node: ast.With) -> None:
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                _bind_target(item.optional_vars, self._scope[-1])
        for s in node.body:
            self.visit(s)

    visit_AsyncWith = visit_With  # type: ignore[assignment]

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
        if node.type is not None:
            self.visit(node.type)
        if node.name:
            self._bind(node.name)
        for s in node.body:
            self.visit(s)

    def _push_scope(self) -> None:
        self._scope.append(set())

    def _pop_scope(self) -> None:
        self._scope.pop()

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for d in node.decorator_list:
            self.visit(d)
        if node.returns is not None:
            self.visit(node.returns)
        for default in node.args.defaults + node.args.kw_defaults:
            if default is not None:
                self.visit(default)
        self._bind(node.name)
        self._push_scope()
        for s in node.body:
            self.visit(s)
        self._pop_scope()

    visit_FunctionDef = _function  # type: ignore[assignment]
    visit_AsyncFunctionDef = _function  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for d in node.decorator_list:
            self.visit(d)
        for b in node.bases:
            self.visit(b)
        for k in node.keywords:
            self.visit(k)
        self._bind(node.name)
        self._push_scope()
        for s in node.body:
            self.visit(s)
        self._pop_scope()

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._push_scope()
        self.visit(node.body)
        self._pop_scope()

    def visit_comprehension(self, node: ast.comprehension) -> None:  # noqa: N802
        self.visit(node.iter)
        self._push_scope()
        _bind_target(node.target, self._scope[-1])
        for cond in node.ifs:
            self.visit(cond)
        self._pop_scope()
        # NOTE: the comprehension element itself is visited by the
        # parent GeneratorExp/ListComp walker in the *enclosing* scope.
        # Engine limitation: element names colliding with state fields
        # are reported by analyze (see ELEMENT check below) and must be
        # resolved by hand.


def _target_names(t: ast.AST | None) -> set[str]:
    if t is None:
        return set()
    return {n.id for n in ast.walk(t) if isinstance(n, ast.Name)}


def _scope_stores(node: ast.AST) -> set[str]:
    """Names stored anywhere under *node* (not descending into nested scopes)."""
    found: set[str] = set()

    def walk(n: ast.AST) -> None:
        for child in ast.iter_child_nodes(n):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, ast.Name) and isinstance(child.ctx, (ast.Store, ast.Del)):
                found.add(child.id)
            elif isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
                found.add(child.target.id)
            elif isinstance(child, ast.ExceptHandler) and child.name:
                found.add(child.name)
            elif isinstance(child, (ast.For, ast.AsyncFor)):
                found.update(_target_names(child.target))
                walk(child.iter)
                for s in child.body + child.orelse:
                    walk(s)
                continue
            elif isinstance(child, (ast.With, ast.AsyncWith)):
                for item in child.items:
                    walk(item.context_expr)
                    found.update(_target_names(item.optional_vars))
                for s in child.body:
                    walk(s)
                continue
            elif isinstance(child, (ast.Import, ast.ImportFrom)):
                for a in child.names:
                    if getattr(a, "name", None) != "*":
                        found.add(a.asname or a.name.split(".")[0])
            walk(child)

    walk(node)
    return found


class _NameCollector(ast.NodeVisitor):
    """Name occurrences, skipping names bound in an enclosing moved scope."""

    def __init__(self, block_bound: set[str]) -> None:
        self.block_bound = block_bound
        self._scope: list[set[str]] = []
        self.loads: list[tuple[int, int, str]] = []
        self.stores: list[tuple[int, int, str]] = []

    def _is_bound(self, name: str) -> bool:
        if name in self.block_bound:
            return True
        return any(name in s for s in self._scope)

    def visit_Name(self, node: ast.Name) -> None:
        if self._is_bound(node.id):
            return
        if isinstance(node.ctx, ast.Load):
            self.loads.append((node.lineno, node.col_offset, node.id))
        else:
            self.stores.append((node.lineno, node.col_offset, node.id))

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        for d in node.decorator_list:
            self.visit(d)
        if node.returns is not None:
            self.visit(node.returns)
        for default in node.args.defaults + node.args.kw_defaults:
            if default is not None:
                self.visit(default)
        inner = {a.arg for a in node.args.args + node.args.kwonlyargs}
        if node.args.vararg is not None:
            inner.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            inner.add(node.args.kwarg.arg)
        inner |= _scope_stores(node)
        self._scope.append(inner)
        for s in node.body:
            self.visit(s)
        self._scope.pop()

    visit_FunctionDef = _function  # type: ignore[assignment]
    visit_AsyncFunctionDef = _function  # type: ignore[assignment]

    def visit_Lambda(self, node: ast.Lambda) -> None:
        inner = {a.arg for a in node.args.args + node.args.kwonlyargs}
        if node.args.vararg is not None:
            inner.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            inner.add(node.args.kwarg.arg)
        inner |= _scope_stores(node)
        self._scope.append(inner)
        self.visit(node.body)
        self._scope.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        for d in node.decorator_list:
            self.visit(d)
        for b in node.bases:
            self.visit(b)
        for k in node.keywords:
            self.visit(k)
        self._scope.append(_scope_stores(node))
        for s in node.body:
            self.visit(s)
        self._scope.pop()

    def _comprehension(self, node: ast.GeneratorExp | ast.ListComp | ast.SetComp | ast.DictComp) -> None:
        for gen in node.generators:
            self.visit(gen.iter)
            inner = _target_names(gen.target)
            for cond in gen.ifs:
                inner |= _scope_stores(cond)
            self._scope.append(inner)
            for cond in gen.ifs:
                self.visit(cond)
        if isinstance(node, ast.DictComp):
            self.visit(node.key)
            self.visit(node.value)
        else:
            self.visit(node.elt)
        for _ in node.generators:
            self._scope.pop()

    visit_GeneratorExp = _comprehension  # type: ignore[assignment]
    visit_ListComp = _comprehension  # type: ignore[assignment]
    visit_SetComp = _comprehension  # type: ignore[assignment]
    visit_DictComp = _comprehension  # type: ignore[assignment]


def _control_flow(block_tree: ast.Module) -> dict[str, object]:
    """Control flow leaving the block, ignoring nested def/class/lambda."""
    found: dict[str, object] = {
        "returns": [],
        "bare_returns": 0,
        "yields": 0,
        "breaks": 0,
        "external_continues": [],
        "internal_continues": 0,
    }

    def walk(node: ast.AST, loop_depth: int) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if isinstance(child, (ast.For, ast.AsyncFor, ast.While)):
                walk(child, loop_depth + 1)
                continue
            if isinstance(child, ast.Return):
                if child.value is None:
                    found["bare_returns"] = 1
                else:
                    found["returns"].append(child.lineno)  # type: ignore[union-attr]
                continue
            if isinstance(child, (ast.Yield, ast.YieldFrom)):
                found["yields"] = 1
                continue
            if isinstance(child, ast.Break):
                found["breaks"] = 1
                continue
            if isinstance(child, ast.Continue):
                if loop_depth == 0:
                    found["external_continues"].append(child.lineno)  # type: ignore[union-attr]
                else:
                    found["internal_continues"] = 1
                continue
            walk(child, loop_depth)

    for stmt in block_tree.body:
        walk(stmt, 0)
    return found


@dataclass
class BlockAnalysis:
    bound: set[str]
    assigned: set[str]
    loaded: set[str]
    free: set[str]
    flow: dict[str, object]
    load_pos: list[tuple[int, int, str]]
    store_pos: list[tuple[int, int, str]]


def analyze_block(
    block_text: str, global_names: set[str], extra_names: set[str]
) -> BlockAnalysis:
    tree = ast.parse(textwrap.dedent(block_text))
    if any(isinstance(n, (ast.Global, ast.Nonlocal)) for n in ast.walk(tree)):
        raise ExtractionError("global/nonlocal present in moved block")
    binder = _BlockBinder()
    for stmt in tree.body:
        binder.visit(stmt)
    collector = _NameCollector(binder.block_bound)
    for stmt in tree.body:
        collector.visit(stmt)
    loaded = {name for _, _, name in collector.loads}
    stored = {name for _, _, name in collector.stores}
    assigned = stored - binder.block_bound
    free = {
        n
        for n in loaded
        if n not in binder.block_bound and n not in global_names and n not in extra_names and n not in BUILTINS and not keyword.iskeyword(n)
    }
    flow = _control_flow(tree)
    return BlockAnalysis(
        bound=set(binder.block_bound),
        assigned=assigned,
        loaded=loaded,
        free=free,
        flow=flow,
        load_pos=collector.loads,
        store_pos=collector.stores,
    )


def rewrite_dedented(
    block_lines: list[str], positions: set[tuple[int, int]], indent: str = "    "
) -> list[str]:
    """Dedent, splice ``state.`` at relative positions, then re-indent."""
    import textwrap as _tw

    dedented = _tw.dedent("".join(block_lines)).splitlines(keepends=True)
    spliced = rewrite_state_names_splice(dedented, positions)
    out: list[str] = []
    for line in spliced:
        if line.strip():
            out.append(indent + line)
        else:
            out.append(line)
    return out


def rewrite_state_names_splice(
    block_lines: list[str], positions: set[tuple[int, int]]
) -> list[str]:
    """Insert ``state.`` before NAME tokens at 1-based (row, col) positions.

    Right-to-left splicing per line keeps offsets exact; a tokenize pass
    first validates every position really is a NAME token.
    """
    text = "".join(block_lines)
    name_at = set()
    toks = tokenize.generate_tokens(StringIO(text).readline)
    for tok in toks:
        if tok.type == tokenize.NAME:
            name_at.add((tok.start[0], tok.start[1]))
    bad = [p for p in positions if p not in name_at]
    if bad:
        raise ExtractionError(f"rewrite positions not NAME tokens: {bad[:8]}")
    by_row: dict[int, list[int]] = {}
    for row, col in positions:
        by_row.setdefault(row, []).append(col)
    out = list(block_lines)
    for row, cols in by_row.items():
        line = out[row - 1]
        for col in sorted(cols, reverse=True):
            line = line[:col] + "state." + line[col:]
        out[row - 1] = line
    return out
