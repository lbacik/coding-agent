"""Verify extracted helpers: every free name resolves (issue #739)."""

from __future__ import annotations

import ast
import sys

sys.path.insert(0, ".tmp_split")
from engine import analyze_block, module_global_names

PATH = sys.argv[1]
TARGETS = sys.argv[2].split(",")

with open(PATH) as fh:
    src = fh.read()
tree = ast.parse(src)
g = module_global_names(tree)

ok = True
for node in ast.walk(tree):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in TARGETS:
        args = {a.arg for a in node.args.args + node.args.kwonlyargs}
        if node.args.vararg is not None:
            args.add(node.args.vararg.arg)
        if node.args.kwarg is not None:
            args.add(node.args.kwarg.arg)
        body_text = "\n".join(src.splitlines()[node.lineno : node.end_lineno])
        # Strip the def/signature lines: find first body statement.
        first = min(
            (s.lineno for s in node.body),
            default=node.end_lineno + 1,
        )
        rel = "\n".join(src.splitlines()[first - 1 : node.end_lineno])
        import textwrap

        a = analyze_block(textwrap.dedent(rel), g, args)
        unbound = sorted(a.free - args)
        # attribute roots like state.* are plain names: state must be a param.
        if unbound:
            print(f"{node.name}: UNBOUND {unbound}")
            ok = False
        else:
            print(f"{node.name}: ok")
print("ALL OK" if ok else "FAILURES PRESENT")
