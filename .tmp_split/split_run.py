"""Split worker/run.py _poll_loop into an iteration dispatcher + handlers."""

from __future__ import annotations

import ast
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

ENUM_SRC = '''class _PollSweepDecision(Enum):
    """How one poll-loop branch ends: sweep over, or keep dispatching."""

    CONTINUE = "continue"
    NEXT = "next"


'''

STATE_REQUIRED: list[tuple[str, str]] = [
    ("inputs", "InputPort"),
    ("code_host", "CodeHostPort"),
    ("ledger", "RunLedger"),
    ("loop_config", "WorkerLoopConfig"),
    ("run_one_attempt", "Callable[[ConfirmedClaim], WorkflowResult]"),
    ("sleep", "Callable[[float], None]"),
    ("max_sweeps", "int | None"),
    ("max_attempts", "int | None"),
    ("free_bytes", "Callable[[Path], int]"),
    ("minimum_free_bytes", "int"),
    ("halt_policy", "HaltPolicy"),
    ("attempts_finished", "int"),
    ("sweeps", "int"),
    ("poll_interval", "float"),
    ("commands_reconciled", "bool"),
    ("ready_signaled", "bool"),
    ("idle_announced", "bool"),
    ("live_view", "LiveView | None"),
]


def _state_src(extra_any: list[str]) -> str:
    parts = ["@dataclass\n", "class _PollState:\n",
             '    """Mutable poll-loop state shared by the iteration handlers.\n',
             "\n",
             "    Inputs mirror :func:`_poll_loop` parameters; the rest is the sweep\n",
             "    bookkeeping the loop body used to hold as locals.\n",
             '    """\n', "\n"]
    for fname, ftype in STATE_REQUIRED:
        parts.append(f"    {fname}: {ftype}\n")
    for fname in extra_any:
        parts.append(f"    {fname}: Any = None\n")
    parts.append("\n\n")
    return "".join(parts)

DISPATCHER_SRC = '''def _poll_iteration(state: _PollState) -> _PollSweepDecision | int:
    """Run one poll sweep; ``NEXT``-style fallthrough keeps dispatching.

    Each branch handler returns either an exit code (the loop halts) or
    :attr:`_PollSweepDecision.NEXT` (keep dispatching); a sweep that ends
    reports :attr:`_PollSweepDecision.CONTINUE`.
    """
    from coding_agent.runtime.shutdown import is_shutdown_requested

    if is_shutdown_requested():
        return 0
    if not state.commands_reconciled:
        state.commands_reconciled = _poll_try_reconcile(state)
    if state.max_sweeps is not None and state.sweeps >= state.max_sweeps:
        return 0
    _poll_sync_readiness(state)
    state.volume = state.ledger.path.parent
    decision = _poll_handle_low_volume(state)
    if decision is not _PollSweepDecision.NEXT:
        return decision
    decision = _poll_handle_unfinished_attempts(state)
    if decision is not _PollSweepDecision.NEXT:
        return decision
    decision = _poll_select_and_claim(state)
    if decision is not _PollSweepDecision.NEXT:
        return decision
    state.sweeps += 1
    decision = _poll_handle_idle(state)
    if decision is not _PollSweepDecision.NEXT:
        return decision
    _poll_note_selection(state)
    decision = _poll_run_attempt(state)
    if decision is not _PollSweepDecision.NEXT:
        return decision
    decision = _poll_handle_attempt_outcome(state)
    if decision is not _PollSweepDecision.NEXT:
        return decision
    return _PollSweepDecision.CONTINUE


'''

# (helper name, start line, end line, docstring, mode, return annotation,
#  prologues, renames)
BRANCHES: list[tuple[str, int, int, str, str, str, list[str], dict[str, str]]] = [
    ("_poll_handle_low_volume", 686, 701,
     "Idle the sweep where free space is below threshold.", "sweep",
     "_PollSweepDecision | int", [], {}),
    ("_poll_handle_unfinished_attempts", 702, 805,
     "Settle unfinished Attempts before any selection.", "sweep",
     "_PollSweepDecision | int", [],
     {"_sync_readiness()": "_poll_sync_readiness(state)"}),
    ("_poll_select_and_claim", 806, 869,
     "Select the next input and open a Claim on it.", "sweep",
     "_PollSweepDecision | int", [], {}),
    ("_poll_handle_idle", 871, 882,
     "Sleep through an idle sweep with nothing claimed.", "sweep",
     "_PollSweepDecision | int",
     ["    from coding_agent.operator.runlog import print_line\n"], {}),
    ("_poll_note_selection", 883, 892,
     "Record a fresh selection before the Attempt runs.", "plain",
     "None",
     ["    from coding_agent.operator.runlog import print_line\n"], {}),
    ("_poll_finish_attempt", 1130, 1134,
     "Finalise a run Attempt and read back its recorded outcome.", "plain",
     "None", [], {}),
    ("_poll_handle_attempt_outcome", 1135, 1205,
     "Apply halt policy to a finished Attempt's outcome.", "sweep",
     "_PollSweepDecision | int", [], {}),
]


def _stmt_cover(tree: ast.Module, s: int, e: int) -> None:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "_poll_loop":
            for st in ast.walk(node):
                if isinstance(st, ast.stmt) and not isinstance(st, ast.ExceptHandler):
                    lo, hi = st.lineno, st.end_lineno
                    if lo < s < hi or lo < e < hi:
                        if not (s <= lo and hi <= e) and (lo < e and hi > s) and not (s <= lo and hi <= e):
                            pass
    # Boundary validation is done by the caller against parent bodies.


def _parent_stmts(fn: ast.FunctionDef, kind: str) -> list[ast.stmt]:
    if kind == "while":
        for st in fn.body:
            if isinstance(st, ast.While):
                return list(st.body)
    raise AssertionError(kind)


def main() -> None:
    lines = read_lines(PATH)
    tree = ast.parse("".join(lines))
    g = module_global_names(tree)
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_poll_loop"
    )
    while_body = _parent_stmts(fn, "while")

    # Validate branch ranges against while-body statement boundaries
    # (finish lives in the attempt Try's orelse: exact by construction).
    for name, s, e, _d, _m, _r, _p, _rn in BRANCHES:
        if name == "_poll_finish_attempt":
            continue
        for st in while_body:
            lo, hi = st.lineno, st.end_lineno
            if (lo < s < hi) or (lo < e < hi):
                if not (s <= lo and hi <= e):
                    raise ExtractionError(f"{name}: range {s}-{e} splits stmt {lo}-{hi}")

    # Hoists: nested closures -> module level.
    hoist_try = (633, 643, "_poll_try_reconcile",
                 "Resolve leftover ``accepted`` commands; False where it failed.",
                 "(state: _PollState) -> bool", [])
    hoist_sync = (650, 675, "_poll_sync_readiness",
                  "Report ``recovering`` or mark readiness on the live view (§4.1).",
                  "(state: _PollState) -> None",
                  ["    nonlocal ready_signaled  --DROP--"])
    hoists = []
    for s, e, new_name, doc, sig, _drop in (hoist_try, hoist_sync):
        body_lines = [
            l for l in lines[s : e]  # skip the def line at s
            if l.strip() != "nonlocal ready_signaled"
        ]
        a = analyze_block("".join(body_lines), g, set())
        hoists.append((body_lines, new_name, doc, sig, a))

    # Analyze branches (two passes: first collect the state vocabulary).
    first_pass = []
    for name, s, e, _d, _m, _r, _p, _rn in BRANCHES:
        block = "".join(lines[s - 1 : e])
        a = analyze_block(block, g, {"print_line", "_sync_readiness"})
        first_pass.append(a)
    hoist_names: set[str] = set()
    for _body_lines, _new_name, _doc, _sig, a in hoists:
        first_pass.append(a)
    state_field_names: set[str] = set()
    for a in first_pass:
        state_field_names |= a.assigned | a.free
    state_field_names -= {"print_line", "_sync_readiness"}
    print("state fields:", len(state_field_names))
    print(" ", sorted(state_field_names))
    required_names = {n for n, _t in STATE_REQUIRED}
    missing_required = required_names - state_field_names
    # Required names always present (they seed construction); scratch is
    # everything else the analysis found.
    scratch = sorted(state_field_names - required_names)
    print("scratch:", scratch)
    analyses = []
    for (name, s, e, _d, _m, _r, _p, _rn), a in zip(BRANCHES, first_pass):
        if a.flow["yields"] or a.flow["breaks"] or a.flow["bare_returns"]:
            raise ExtractionError(f"{name}: bad flow {a.flow}")
        if _m == "plain" and (a.flow["returns"] or a.flow["external_continues"]):
            raise ExtractionError(f"{name}: plain branch has returns {a.flow}")
        unresolved = a.free - {"print_line", "_sync_readiness"}
        if not unresolved <= state_field_names:
            raise ExtractionError(f"{name}: unresolved {sorted(unresolved - state_field_names)}")
        analyses.append(a)

    print("analysis ok")

    out: list[str] = [ENUM_SRC, _state_src(scratch)]
    # Emit hoists.
    for body_lines, new_name, doc, sig, a in hoists:
        positions = {
            (ln, col)
            for (ln, col, _n) in a.load_pos + a.store_pos
            if _n in state_field_names
        }
        rewritten = rewrite_dedented(body_lines, positions)
        # Docstring check: hoist bodies keep their docstrings.
        out.append(f"def {new_name}{sig}:\n")
        out.extend(rewritten)
        out.append("\n\n")

    # Emit branches.
    for (name, s, e, doc, mode, ret, prologue, renames), a in zip(BRANCHES, analyses):
        out.append(f"def {name}(state: _PollState) -> {ret}:\n")
        out.append(f'    """{doc}"""\n')
        for pl in prologue:
            out.append(pl)
        positions = {
            (ln, col)
            for (ln, col, _n) in a.load_pos + a.store_pos
            if _n in state_field_names
        }
        rewritten = rewrite_dedented(lines[s - 1 : e], positions)
        for old, new in renames.items():
            rewritten = [l.replace(old, new) for l in rewritten]
        if mode == "sweep":
            # External continues target the old while loop: return NEXT.
            fixed: list[str] = []
            for l in rewritten:
                if l.strip() == "continue":
                    fixed.append(l.replace("continue", "return _PollSweepDecision.NEXT"))
                else:
                    fixed.append(l)
            rewritten = fixed
            last_top = None
            for l in reversed(rewritten):
                if l.strip() and not l.startswith("        ") and not l.startswith("    #"):
                    last_top = l
                    break
            out.extend(rewritten)
            out.append("    return _PollSweepDecision.NEXT\n")
        else:
            out.extend(rewritten)
        out.append("\n\n")

    # Handled separately: attempt skeleton + new _poll_loop (driver part 2).
    write_lines("/tmp/run_part1.py", out)
    print("part1 written:", len(out), "lines")


if __name__ == "__main__":
    main()
