"""Split worker/run.py _poll_loop into dispatch handlers (issue #739).

Mechanical verbatim-move extraction. Fails loudly on any unexpected shape.
"""

from __future__ import annotations

import ast
import re
import sys

sys.path.insert(0, ".tmp_split")
from engine import ExtractionError, analyze_block, module_global_names, read_lines, rewrite_dedented, write_lines

PATH = "src/coding_agent/worker/run.py"

STATE_FIELDS_ORDERED: list[tuple[str, str]] = [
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
    ("volume", "Path"),
    ("claimed", "ConfirmedClaim | ReleasedClaim | None"),
    ("halt", "HaltVerdict | None"),
    ("result", "WorkflowResult"),
    ("reason", "str"),
]
STATE_DEFAULTED = {"volume", "claimed", "halt", "result", "reason"}
STATE_NAMES = {n for n, _ in STATE_FIELDS_ORDERED}

EXTRA = {"exc", "_try_reconcile", "_sync_readiness", "print_line", "is_shutdown_requested"}


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise ExtractionError(msg)


def analyze(name: str, s: int, e: int, lines: list[str], g: set[str]):
    block = "".join(lines[s - 1 : e])
    try:
        a = analyze_block(block, g, EXTRA)
    except ExtractionError as ex:
        raise ExtractionError(f"{name} [{s}-{e}]: {ex}")
    return a


def main() -> None:
    lines = read_lines(PATH)
    tree = ast.parse("".join(lines))
    g = module_global_names(tree)

    # --- landmark asserts ---
    check(lines[586].startswith("def _poll_loop("), f"s596? {lines[586]!r}")
    check(lines[598].strip() == ") -> int:", repr(lines[598]))
    check(lines[599].strip().startswith('"""Run Selection'), repr(lines[599]))
    check(lines[621].strip() == '"""', repr(lines[621]))
    check(lines[622].strip() == "from coding_agent.operator.runlog import print_line", repr(lines[622]))
    check(lines[623].strip() == "from coding_agent.runtime.shutdown import is_shutdown_requested", repr(lines[623]))
    check(lines[632].strip() == "def _try_reconcile() -> bool:", repr(lines[632]))
    check(lines[649].strip() == "def _sync_readiness() -> None:", repr(lines[649]))
    check(lines[659].strip() == "nonlocal ready_signaled", repr(lines[659]))

    # attempt sub-handlers (leading comments stay with their handler body)
    blocks = {
        "shutdown": (678, 679),
        "reconcile": (680, 681),
        "bound": (682, 683),
        "begin": (684, 685),
        "lowvol": (686, 701),
        "unfinished": (702, 805),
        "select": (806, 869),
        "idle": (870, 882),
        "note": (883, 892),
        "trybody": (894, 894),
        "h1": (896, 924),
        "h2": (934, 996),
        "h3": (998, 1066),
        "h4": (1068, 1128),
        "orelse": (1130, 1134),
        "attline": (1135, 1135),
        "outcome": (1136, 1205),
        "reconcile_def": (635, 643),
        "readiness_body": (661, 675),
    }
    analyses = {}
    for name, (s, e) in blocks.items():
        analyses[name] = analyze(name, s, e, lines, g)

    # every free name must be state / global / builtin / extra, except for a
    # fixed set of block-local temporaries (stored and loaded in one block).
    LOCAL_OK = {"summary", "priority", "stored", "halt_reason", "infra_reason"}
    for name, a in analyses.items():
        bad = [n for n in a.free if n not in STATE_NAMES]
        check(set(bad) <= LOCAL_OK, f"{name}: non-state free names {bad} (free={sorted(a.free)})")
        # each block-local temporary must be stored in this same block, with
        # every load preceded (by position) by a store
        stores: dict[str, list[tuple[int, int]]] = {}
        for ln, col, n in a.store_pos:
            if n in STATE_NAMES or n in EXTRA:
                continue
            stores.setdefault(n, []).append((ln, col))
        import builtins as _b, keyword as _k

        GLOBS = g | set(dir(_b)) | set(_k.kwlist)
        for ln, col, n in a.load_pos:
            if n in STATE_NAMES or n in EXTRA or n in GLOBS:
                continue
            check(n in stores, f"{name}: load of {n}@{ln} with no same-block store")
            check(any((r, c) < (ln, col) for r, c in stores[n]),
                  f"{name}: load of {n}@{ln}:{col} precedes all same-block stores {stores[n]}")

    # continue-target check: bare `continue` lines only where expected
    cont_blocks = {"lowvol": [701], "unfinished": [792], "select": [869], "idle": [882]}
    for name, ls in cont_blocks.items():
        s, e = blocks[name]
        found = [i for i in range(s, e + 1) if lines[i - 1].strip() == "continue"]
        check(found == ls, f"{name}: continue lines {found} != {ls}")

    # no comprehension element collisions with state names
    import textwrap as _tw

    for name, (s, e) in blocks.items():
        bt = ast.parse(_tw.dedent("".join(lines[s - 1 : e])))
        for node in ast.walk(bt):
            if isinstance(node, ast.comprehension):
                targets = {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
                bad = targets & STATE_NAMES
                check(not bad, f"{name}: comprehension target collides {bad}")

    def positions(a) -> set[tuple[int, int]]:
        return {(ln, col) for (ln, col, _n) in a.load_pos + a.store_pos if _n in STATE_NAMES}

    def moved(name: str, s: int, e: int) -> list[str]:
        return rewrite_dedented(lines[s - 1 : e], positions(analyses[name]))

    out: list[str] = []
    out.append("class _PollSweepDecision(Enum):\n")
    out.append('    """How one poll-loop branch handler ends its sweep."""\n')
    out.append("\n")
    out.append('    NEXT = "next"\n')
    out.append('    CONTINUE = "continue"\n')
    out.append("\n\n")

    out.append("@dataclass\n")
    out.append("class _PollState:\n")
    out.append('    """Mutable poll-loop state shared by the iteration handlers.\n')
    out.append("\n")
    out.append("    Inputs mirror :func:`_poll_loop` parameters; the rest is the\n")
    out.append("    sweep bookkeeping the loop body used to hold as locals.\n")
    out.append('    """\n')
    out.append("\n")
    for fname, ftype in STATE_FIELDS_ORDERED:
        if fname in STATE_DEFAULTED:
            if ftype.endswith("| None"):
                out.append(f"    {fname}: {ftype} = None\n")
            else:
                out.append(f"    {fname}: {ftype} = None  # type: ignore[assignment]\n")
        else:
            out.append(f"    {fname}: {ftype}\n")
    out.append("\n\n")

    # _poll_try_reconcile (docstring verbatim line 634, dedented by one level)
    out.append("def _poll_try_reconcile(state: _PollState) -> bool:\n")
    check(lines[633].startswith("        "), repr(lines[633]))
    out.append(lines[633][4:])
    out.extend(moved("reconcile_def", 635, 643))
    out.append("\n\n")

    # _poll_sync_readiness (docstring 651-660 verbatim, body minus nonlocal)
    out.append("def _poll_sync_readiness(state: _PollState) -> None:\n")
    for dl in lines[650:659]:
        check(dl.startswith("        ") or not dl.strip(), repr(dl))
        out.append(dl[4:] if dl.strip() else dl)
    out.extend(moved("readiness_body", 661, 675))
    out.append("\n\n")

    def sweep_helper(name: str, doc: str, s: int, e: int, prologue: list[str] | None = None,
                     renames: dict[str, str] | None = None) -> None:
        key = [k for k, v in blocks.items() if v == (s, e)]
        akey = key[0] if key else None
        out.append(f"def {name}(state: _PollState) -> _PollSweepDecision | int:\n")
        out.append(f'    """{doc}"""\n')
        if prologue:
            out.extend(prologue)
        chunk = moved(akey, s, e) if akey else rewrite_dedented(lines[s - 1 : e], set())
        for old, new in (renames or {}).items():
            chunk = [ln.replace(old, new) for ln in chunk]
        fixed = []
        for ln in chunk:
            if ln.strip() == "continue":
                fixed.append(ln.replace("continue", "return _PollSweepDecision.CONTINUE"))
            else:
                fixed.append(ln)
        out.extend(fixed)
        out.append("    return _PollSweepDecision.NEXT\n")
        out.append("\n\n")

    SHUTDOWN_IMPORT = ["    from coding_agent.runtime.shutdown import is_shutdown_requested\n"]
    PRINT_IMPORT = ["    from coding_agent.operator.runlog import print_line\n"]

    sweep_helper("_poll_check_shutdown", "Halt at once where a shutdown was requested.", 678, 679, SHUTDOWN_IMPORT)
    sweep_helper("_poll_reconcile_commands", "Resolve leftover ``accepted`` commands before the first Claim boundary.",
                 680, 681, None, {"_try_reconcile()": "_poll_try_reconcile(state)"})
    sweep_helper("_poll_check_sweep_bound", "Stop the loop where the test sweep bound was reached.", 682, 683)
    sweep_helper("_poll_begin_sweep", "Sync readiness, then resolve the volume this sweep measures.", 684, 685,
                 None, {"_sync_readiness()": "_poll_sync_readiness(state)"})
    sweep_helper("_poll_handle_low_volume", "Idle the sweep where free space is below threshold.", 686, 701)
    sweep_helper("_poll_handle_unfinished_attempts", "Settle unfinished Attempts before any selection.", 702, 805,
                 None, {"_sync_readiness()": "_poll_sync_readiness(state)"})
    sweep_helper("_poll_select_and_claim", "Select the next input and open a Claim on it.", 806, 869)
    sweep_helper("_poll_handle_idle", "Sleep through an idle sweep with nothing claimed.", 870, 882, PRINT_IMPORT)
    sweep_helper("_poll_note_selection", "Record a fresh selection before the Attempt runs.", 883, 892, PRINT_IMPORT)

    # attempt sub-handlers (leading comments stay with their handler body)
    HANDLERS = [
        ("_poll_attempt_credential_failure", "End the claimed Attempt on a credential failure; always halts.",
         "CredentialFailure", "h1", 896, 924),
        ("_poll_attempt_transient_failure", "End the claimed Attempt on a transient host failure.", "Exception",
         "h2", 934, 996),
        ("_poll_attempt_profile_unavailable", "End the claimed Attempt where the contract cannot be pinned; always halts.",
         "ProfileUnavailable", "h3", 998, 1066),
        ("_poll_attempt_unexpected_error", "End the claimed Attempt on an unexpected error.", "Exception",
         "h4", 1068, 1128),
    ]
    for helper, doc, exc_type, akey, s, e in HANDLERS:
        out.append(f"def {helper}(state: _PollState, exc: {exc_type}) -> int | None:\n")
        out.append(f'    """{doc}"""\n')
        out.extend(moved(akey, s, e))
        out.append("\n\n")

    # _poll_run_attempt: try + delegating excepts + verbatim else + attempts_finished
    out.append("def _poll_run_attempt(state: _PollState) -> _PollSweepDecision | int:\n")
    out.append('    """Run the claimed Attempt to its recorded Terminal Outcome."""\n')
    out.append("    try:\n")
    for ln in moved("trybody", 894, 894):
        out.append("    " + ln if ln.strip() else ln)
    clauses = [
        (895, 895, "_poll_attempt_credential_failure"),
        (925, 933, "_poll_attempt_transient_failure"),
        (997, 997, "_poll_attempt_profile_unavailable"),
        (1067, 1067, "_poll_attempt_unexpected_error"),
    ]
    for cs, ce, helper in clauses:
        out.extend(rewrite_dedented(lines[cs - 1 : ce], set()))
        out.append(f"        if (handled := {helper}(state, exc)) is not None:\n")
        out.append("            return handled\n")
    out.append("    else:\n")
    for ln in rewrite_dedented(lines[1129:1134], positions(analyses["orelse"])):
        out.append("    " + ln if ln.strip() else ln)
    out.extend(moved("attline", 1135, 1135))
    out.append("    return _PollSweepDecision.NEXT\n")
    out.append("\n\n")

    sweep_helper("_poll_handle_attempt_outcome", "Apply halt policy to a finished Attempt's outcome.", 1136, 1205)

    out.append("def _poll_iteration(state: _PollState) -> _PollSweepDecision | int:\n")
    out.append('    """Run one poll sweep, dispatching each branch handler in order."""\n')
    out.append("    for handler in (\n")
    for h in ["_poll_check_shutdown", "_poll_reconcile_commands", "_poll_check_sweep_bound",
              "_poll_begin_sweep", "_poll_handle_low_volume", "_poll_handle_unfinished_attempts",
              "_poll_select_and_claim", "_poll_handle_idle", "_poll_note_selection",
              "_poll_run_attempt", "_poll_handle_attempt_outcome"]:
        out.append(f"        {h},\n")
    out.append("    ):\n")
    out.append("        outcome = handler(state)\n")
    out.append("        if outcome is not _PollSweepDecision.NEXT:\n")
    out.append("            return outcome\n")
    out.append("    return _PollSweepDecision.CONTINUE\n")
    out.append("\n\n")

    # --- new _poll_loop: sig + docstring verbatim, fresh body ---
    new_loop: list[str] = []
    new_loop.extend(lines[586:622])
    new_loop.append("    state = _PollState(\n")
    for pname in ["inputs", "code_host", "ledger", "loop_config", "run_one_attempt",
                  "sleep", "max_sweeps", "max_attempts", "free_bytes", "minimum_free_bytes"]:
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
    new_loop.append("    while True:\n")
    new_loop.append("        outcome = _poll_iteration(state)\n")
    new_loop.append("        if isinstance(outcome, int):\n")
    new_loop.append("            return outcome\n")
    new_loop.append("\n")

    # --- head with import fixes ---
    head = lines[:586]
    idx = next(i for i, l in enumerate(head) if l.startswith("from dataclasses import dataclass"))
    head.insert(idx + 1, "from enum import Enum\n")
    idx2 = next(i for i, l in enumerate(head) if l.startswith("from coding_agent.worker.halt_policy import ("))
    j = idx2 + 1
    while head[j].strip() != ")":
        j += 1
    entries = [head[k].strip().rstrip(",") for k in range(idx2 + 1, j)]
    check("HaltVerdict" not in entries, "HaltVerdict already imported")
    entries.append("HaltVerdict")
    entries_sorted = sorted(entries, key=str.lower)
    new_block = ["from coding_agent.worker.halt_policy import (\n"] + [f"    {e},\n" for e in entries_sorted] + [")\n"]
    head[idx2 : j + 1] = new_block

    tail = lines[1205:]
    check(tail[0].strip().startswith("#") or tail[0].strip() == "", repr(tail[0]))

    new_lines = head + out + new_loop + tail

    # global sanity: no leftover bare refs
    text = "".join(new_lines)
    check(re.search(r"(?<!_poll)_try_reconcile\(\)", text) is None, "leftover _try_reconcile")
    check(re.search(r"(?<!_poll)_sync_readiness\(\)", text) is None, "leftover _sync_readiness")
    check("def _try_reconcile" not in text and "def _sync_readiness" not in text, "leftover nested def")

    write_lines("/tmp/run_new.py", new_lines)
    print("written /tmp/run_new.py")


if __name__ == "__main__":
    main()
