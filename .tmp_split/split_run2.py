"""Part 2: attempt-handler extraction + _poll_loop reassembly (issue #739)."""

from __future__ import annotations

import ast
import subprocess
import sys

sys.path.insert(0, ".tmp_split")
from engine import (
    ExtractionError,
    analyze_block,
    module_global_names,
    read_lines,
    rewrite_dedented,
    write_lines,
)

PATH = "src/coding_agent/worker/run.py"

HANDLERS: list[tuple[str, str, str]] = [
    ("_poll_attempt_credential_failure", "Run one claimed Attempt: credential failure.",
     "CredentialFailure"),
    ("_poll_attempt_transient_failure", "Run one claimed Attempt: transient host failure.",
     "Exception"),
    ("_poll_attempt_profile_unavailable", "Run one claimed Attempt: profile unavailable.",
     "ProfileUnavailable"),
    ("_poll_attempt_unexpected_error", "Run one claimed Attempt: unexpected error.",
     "Exception"),
]


def main() -> None:
    lines = read_lines(PATH)
    tree = ast.parse("".join(lines))
    g = module_global_names(tree)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_poll_loop"
    )
    attempt_try = next(
        st for st in ast.walk(fn)
        if isinstance(st, ast.Try) and st.lineno == 893
    )
    assert len(attempt_try.handlers) == 4, len(attempt_try.handlers)

    # Ranges: (body start, body end) per handler + orelse (already a branch).
    ranges = []
    for h in attempt_try.handlers:
        ranges.append((h.body[0].lineno, h.end_lineno))
    print("handler body ranges:", ranges)

    # Verify the four handlers correspond to the expected exceptions.
    clauses = []
    for h in attempt_try.handlers:
        clause_lines = lines[h.lineno - 1 : h.body[0].lineno - 1]
        clauses.append("".join(clause_lines))
        print(repr("".join(clause_lines))[:120])

    state_field_names = {
        "attempts_finished", "claimed", "code_host", "free_bytes", "halt",
        "halt_policy", "halt_reason", "idle_announced", "inputs", "ledger",
        "live_view", "loop_config", "max_attempts", "max_sweeps",
        "minimum_free_bytes", "poll_interval", "priority", "ready_signaled",
        "reason", "result", "sleep", "stored", "summary", "sweeps", "volume",
        "run_one_attempt",
    }

    emitted: list[str] = []
    for (helper, doc, exc_type), (s, e), clause in zip(HANDLERS, ranges, clauses):
        block = "".join(lines[s - 1 : e])
        a = analyze_block(block, g, {"print_line", "_sync_readiness", "exc"})
        if a.flow["yields"] or a.flow["breaks"] or a.flow["bare_returns"]:
            raise ExtractionError(f"{helper}: bad flow {a.flow}")
        unresolved = a.free - {"print_line", "_sync_readiness", "exc"}
        if not unresolved <= state_field_names:
            raise ExtractionError(f"{helper}: unresolved {sorted(unresolved - state_field_names)}")
        if "exc" in (a.assigned | a.free):
            pass
        print(f"{helper}: assigned={sorted(a.assigned)} free={sorted(a.free)} flow={a.flow}")
        emitted.append(f"def {helper}(state: _PollState, exc: {exc_type}) -> _PollSweepDecision | int:\n")
        emitted.append(f'    """{doc}"""\n')
        positions = {
            (ln, col)
            for (ln, col, _n) in a.load_pos + a.store_pos
            if _n in state_field_names
        }
        rewritten = rewrite_dedented(lines[s - 1 : e], positions)
        fixed = [
            l.replace("continue", "return _PollSweepDecision.NEXT")
            if l.strip() == "continue" else l
            for l in rewritten
        ]
        emitted.extend(fixed)
        emitted.append("    return _PollSweepDecision.NEXT\n")
        emitted.append("\n\n")

    # _poll_run_attempt skeleton with verbatim except clauses.
    emitted.append("def _poll_run_attempt(state: _PollState) -> _PollSweepDecision | int:\n")
    emitted.append('    """Run the claimed Attempt to its recorded Terminal Outcome."""\n')
    emitted.append("    try:\n")
    emitted.append("        state.result = state.run_one_attempt(state.claimed)\n")
    for clause, (helper, _doc, _exc) in zip(clauses, HANDLERS):
        for cl in clause.splitlines(keepends=True):
            emitted.append("    " + cl if cl.strip() else cl)
        emitted.append(f"        return {helper}(state, exc)\n")
    emitted.append("    _poll_finish_attempt(state)\n")
    emitted.append("    return _PollSweepDecision.NEXT\n")
    emitted.append("\n\n")

    # New _poll_loop: signature + docstring copied verbatim, fresh body.
    assert lines[598].strip() == ") -> int:", repr(lines[598])
    assert lines[621].strip() == '"""', repr(lines[621])
    new_loop: list[str] = []
    new_loop.extend(lines[586:622])
    new_loop.append("    state = _PollState(\n")
    for pname in ["inputs", "code_host", "ledger", "loop_config",
                  "run_one_attempt", "sleep", "max_sweeps", "max_attempts",
                  "free_bytes", "minimum_free_bytes"]:
        new_loop.append(f"        {pname}={pname},\n")
    new_loop.append("        halt_policy=HaltPolicy(),\n")
    new_loop.append("        attempts_finished=0,\n")
    new_loop.append("        sweeps=0,\n")
    new_loop.append("        poll_interval=loop_config.poll_interval_seconds,\n")
    new_loop.append("        commands_reconciled=False,\n")
    new_loop.append("        ready_signaled=False,\n")
    new_loop.append("        idle_announced=False,\n")
    new_loop.append("        live_view=None,\n")
    new_loop.append("    )\n")
    new_loop.append("    state.commands_reconciled = _poll_try_reconcile(state)\n")
    new_loop.append("    state.live_view = loop_config.live\n")
    new_loop.append("    state.ready_signaled = state.live_view is None or state.live_view.is_ready()\n")
    new_loop.append("    state.idle_announced = False\n")
    new_loop.append("    while True:\n")
    new_loop.append("        decision = _poll_iteration(state)\n")
    new_loop.append("        if decision is _PollSweepDecision.CONTINUE:\n")
    new_loop.append("            continue\n")
    new_loop.append("        return decision\n")

    # Assemble: lines[:586] + part1 + emitted + new_loop + lines[1205:].
    with open("/tmp/run_part1.py") as fh:
        part1 = fh.read()
    head = lines[:586]
    # Fix head imports: add Enum + Any.
    assert head[27].strip() == "from dataclasses import dataclass", head[27]
    head.insert(28, "from enum import Enum\n")
    for i, l in enumerate(head):
        if l.startswith("from typing import "):
            head[i] = "from typing import TYPE_CHECKING, Any, cast\n"
            break
    tail = lines[1205:]
    assert tail[0].strip() == "", repr(tail[0])
    new_lines = head + [part1] + emitted + new_loop + tail
    write_lines(PATH, new_lines)

    subprocess.run(["python3", "-m", "py_compile", PATH], check=True)
    mod = ast.parse("".join(new_lines))
    bad = []
    for node in ast.walk(mod):
        if isinstance(node, ast.FunctionDef) and (
            node.name == "_poll_loop"
            or node.name == "_poll_iteration"
            or node.name.startswith(("_poll_", "_Poll"))
            or node.name == "_PollState"
        ):
            length = node.end_lineno - node.lineno + 1
            print(f"  {node.name}: {length} lines")
            if length > 120 and not isinstance(node, ast.ClassDef):
                bad.append(node.name)
    if bad:
        raise ExtractionError(f"over 120 lines: {bad}")
    print("run split OK")


if __name__ == "__main__":
    main()
