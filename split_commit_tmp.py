"""Split step_operations.run_commit_and_push into stages (issue #739)."""

from __future__ import annotations

import ast
import re
import sys

sys.path.insert(0, ".tmp_split")
from engine import ExtractionError, analyze_block, module_global_names, read_lines, rewrite_dedented, write_lines

PATH = "src/coding_agent/runtime/step_operations.py"

PARAMS: list[tuple[str, str]] = [
    ("git", "AttemptWorkspaceGit"),
    ("attempt_id", "str"),
    ("input_type", "str"),
    ("branch", "str"),
    ("expected_head", "str | None"),
    ("start_commit", "str"),
    ("with_requires", "tuple[tuple[str, str], ...]"),
    ("validation_registry", "ValidationRegistry | None"),
    ("tree_id", "str | None"),
    ("gate", "GateChecker | None"),
    ("ledger", "LocalOperationLedger | None"),
    ("step_id", "str"),
    ("seq", "int"),
    ("commit_summary", "str | None"),
    ("report_inherited_work", "bool"),
    ("claimed_work_commit", "str | None"),
    ("claimed_ref", "str | None"),
    ("claimed_base_revision", "str | None"),
]
CROSS: list[tuple[str, str]] = [
    ("tree", "str"),
    ("registry", "ValidationRegistry"),
    ("clean", "bool"),
    ("pending", "MergePending | None"),
    ("current", "str"),
    ("remote", "str | None"),
    ("wanted", "str | None"),
    ("head_before", "str"),
    ("remote_before", "str | None"),
    ("parents", "list[str]"),
    ("revision", "str"),
]
STATE_NAMES = {n for n, _ in PARAMS} | {n for n, _ in CROSS}
LOCAL_OK = {"verdict", "head", "verification", "marked", "staged_tree", "allowed",
            "changed", "extra", "new_tree", "violating", "moved"}
EXTRA = {"exc", "_intent", "_receipt", "_not_performed", "_clean_no_changes"}
RENAMES = {
    "_intent(": "_commit_push_intent(state, ",
    "_receipt(": "_commit_push_receipt(state, ",
    "_not_performed(": "_commit_push_not_performed(state, ",
    "_clean_no_changes(": "_commit_push_clean_no_changes(state, ",
}


def check(cond: bool, msg: str) -> None:
    if not cond:
        raise ExtractionError(msg)


def main() -> None:
    lines = read_lines(PATH)
    tree = ast.parse("".join(lines))
    g = module_global_names(tree)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_commit_and_push")

    check(lines[792].startswith("def run_commit_and_push("), repr(lines[792]))
    check(lines[812].strip() == ") -> CommitPushOutcome:", repr(lines[812]))
    check(lines[813].strip().startswith('"""Persist the workspace'), repr(lines[813]))
    check(lines[872].strip() == "def _intent(payload: str, target: Mapping[str, object]) -> None:", repr(lines[872]))
    check(lines[883].strip() == "def _receipt(remote_id: str | None) -> None:", repr(lines[883]))
    check(lines[889].strip() == "def _not_performed(reason: str) -> None:", repr(lines[889]))
    cd = next(n for n in ast.walk(fn) if isinstance(n, ast.FunctionDef) and n.name == "_clean_no_changes")
    doc_end = cd.body[0].end_lineno
    check(lines[doc_end - 1].strip() == '"""', repr(lines[doc_end - 1]))
    cleanno_doc = (cd.body[0].lineno, doc_end)
    cleanno_body = (doc_end + 1, cd.end_lineno)

    blocks = {
        "snapshot": (859, 871),
        "intent_body": (874, 882),
        "receipt_body": (885, 888),
        "notperf_body": (891, 894),
        "cleanno_body": cleanno_body,
        "prepare": (957, 997),
        "clean_cur": (1000, 1008),
        "clean_rem": (1009, 1017),
        "cleanissue": (1019, 1056),
        "cleanpr": (1057, 1113),
        "precommit": (1114, 1172),
        "create": (1173, 1225),
        "verify": (1226, 1271),
        "push": (1272, 1336),
        "receiptfin": (1337, 1348),
    }
    analyses = {}
    import builtins as _b, keyword as _k
    GLOBS = g | set(dir(_b)) | set(_k.kwlist)
    BLOCK_EXTRA = {
        "intent_body": {"payload", "target"},
        "receipt_body": {"remote_id"},
        "notperf_body": {"reason"},
        "cleanno_body": {"current", "plain_detail"},
    }
    for name, (s, e) in blocks.items():
        try:
            a = analyze_block("".join(lines[s - 1 : e]), g, EXTRA | BLOCK_EXTRA.get(name, set()))
        except ExtractionError as ex:
            raise ExtractionError(f"{name} [{s}-{e}]: {ex}")
        analyses[name] = a
        bad = [n for n in a.free if n not in STATE_NAMES and n not in BLOCK_EXTRA.get(name, set())]
        check(set(bad) <= LOCAL_OK, f"{name}: non-state free {bad} (free={sorted(a.free)})")
        stores: dict[str, list[tuple[int, int]]] = {}
        for ln, col, n in a.store_pos:
            if n in STATE_NAMES or n in EXTRA:
                continue
            stores.setdefault(n, []).append((ln, col))
        for ln, col, n in a.load_pos:
            if n in STATE_NAMES or n in EXTRA or n in GLOBS or n in BLOCK_EXTRA.get(name, set()):
                continue
            check(n in stores, f"{name}: load of {n}@{ln} with no same-block store")
            check(any((r, c) < (ln, col) for r, c in stores[n]),
                  f"{name}: load of {n}@{ln}:{col} precedes stores {stores[n]}")

    # continue/break check: none expected in moved regions
    for name, (s, e) in blocks.items():
        bt = ast.parse(__import__("textwrap").dedent("".join(lines[s - 1 : e])))
        ncont = sum(isinstance(n, ast.Continue) for n in ast.walk(bt))
        nbrk = sum(isinstance(n, ast.Break) for n in ast.walk(bt))
        check(ncont == 0 and nbrk == 0, f"{name}: cont={ncont} brk={nbrk}")

    # comprehension element check
    for name, (s, e) in blocks.items():
        bt = ast.parse(__import__("textwrap").dedent("".join(lines[s - 1 : e])))
        for node in ast.walk(bt):
            if isinstance(node, ast.comprehension):
                targets = {n.id for n in ast.walk(node.target) if isinstance(n, ast.Name)}
                bad = targets & STATE_NAMES
                check(not bad, f"{name}: comprehension target collides {bad}")

    def positions(a, skip: set[str] = frozenset()) -> set[tuple[int, int]]:
        return {(ln, col) for (ln, col, _n) in a.load_pos + a.store_pos if _n in STATE_NAMES and _n not in skip}

    def moved(name: str, s: int, e: int) -> list[str]:
        return rewrite_dedented(lines[s - 1 : e], positions(analyses[name], BLOCK_EXTRA.get(name, set())))

    def renamed(chunk: list[str]) -> list[str]:
        out = []
        for ln in chunk:
            for old, new in RENAMES.items():
                ln = ln.replace(old, new)
            out.append(ln)
        return out

    out: list[str] = []
    out.append("@dataclass\n")
    out.append("class _CommitPushState:\n")
    out.append('    """Mutable cross-stage state for the commit-and-push pipeline.\n')
    out.append("\n")
    out.append("    Inputs mirror :func:`run_commit_and_push` parameters; the rest is\n")
    out.append("    the snapshot/commit/push bookkeeping the body held as locals.\n")
    out.append('    """\n')
    out.append("\n")
    for fname, ftype in PARAMS:
        out.append(f"    {fname}: {ftype}\n")
    for fname, ftype in CROSS:
        if ftype == "bool":
            out.append(f"    {fname}: {ftype} = False\n")
        elif ftype.endswith("| None"):
            out.append(f"    {fname}: {ftype} = None\n")
        else:
            out.append(f"    {fname}: {ftype} = None  # type: ignore[assignment]\n")
    out.append("\n\n")

    out.append("def _commit_push_intent(state: _CommitPushState, payload: str, target: Mapping[str, object]) -> None:\n")
    out.append('    """Record the effect intent on the operation ledger, where present."""\n')
    out.extend(moved("intent_body", 874, 882))
    out.append("\n\n")
    out.append("def _commit_push_receipt(state: _CommitPushState, remote_id: str | None) -> None:\n")
    out.append('    """Record the effect receipt on the operation ledger, where present."""\n')
    out.extend(moved("receipt_body", 885, 888))
    out.append("\n\n")
    out.append("def _commit_push_not_performed(state: _CommitPushState, reason: str) -> None:\n")
    out.append('    """Record the effect as not performed on the operation ledger, where present."""\n')
    out.extend(moved("notperf_body", 891, 894))
    out.append("\n\n")
    out.append("def _commit_push_clean_no_changes(state: _CommitPushState, current: str, plain_detail: str) -> CommitPushOutcome:\n")
    for dl in lines[cleanno_doc[0] - 1 : cleanno_doc[1]]:
        check(dl.startswith("        ") or not dl.strip(), repr(dl))
        out.append(dl[4:] if dl.strip() else dl)
    out.extend(renamed(moved("cleanno_body", *cleanno_body)))
    out.append("\n\n")

    def stage_opt(name: str, doc: str, s: int, e: int) -> None:
        out.append(f"def {name}(state: _CommitPushState) -> CommitPushOutcome | None:\n")
        out.append(f'    """{doc}"""\n')
        out.extend(renamed(moved(blocks_key[(s, e)], s, e)))
        out.append("    return None\n")
        out.append("\n\n")

    blocks_key = {(859, 871): "snapshot", (957, 997): "prepare", (1114, 1172): "precommit",
                  (1173, 1225): "create", (1226, 1271): "verify", (1272, 1336): "push"}
    stage_opt("_commit_push_snapshot", "Resolve the tree and registry; refuse unmet requirements.", 859, 871)
    stage_opt("_commit_push_prepare", "Clear merge state, read the pending parent and the worktree state.", 957, 997)

    out.append("def _commit_push_handle_clean(state: _CommitPushState) -> CommitPushOutcome | None:\n")
    out.append('    """Serve a clean tree directly, without creating a commit."""\n')
    out.append("    if not state.clean:\n")
    out.append("        return None\n")
    out.extend(renamed(rewrite_dedented(lines[999:1008], positions(analyses["clean_cur"]))))
    out.extend(renamed(rewrite_dedented(lines[1008:1017], positions(analyses["clean_rem"]))))
    out.append('    if state.input_type == "issue":\n')
    out.append("        return _commit_push_clean_issue(state)\n")
    out.append("    return _commit_push_clean_pull_request(state)\n")
    out.append("\n\n")

    out.append("def _commit_push_clean_issue(state: _CommitPushState) -> CommitPushOutcome:\n")
    out.append('    """Serve a clean issue tree: fast-forward the branch or report no changes."""\n')
    out.extend(renamed(moved("cleanissue", 1019, 1056)))
    out.append("\n\n")
    out.append("def _commit_push_clean_pull_request(state: _CommitPushState) -> CommitPushOutcome:\n")
    out.append('    """Serve a clean pull-request tree: advance the Input Head or report no changes."""\n')
    out.extend(renamed(moved("cleanpr", 1057, 1113)))
    out.append("\n\n")

    stage_opt("_commit_push_pre_commit_checks", "Refuse moved remotes and stage the pre-commit tree.", 1114, 1172)
    stage_opt("_commit_push_create_commit", "Create the Attempt commit and consume the pending parent.", 1173, 1225)
    stage_opt("_commit_push_verify_commit", "Verify the commit carries only expected content.", 1226, 1271)
    stage_opt("_commit_push_push", "Push the new revision to the branch.", 1272, 1336)

    out.append("def _commit_push_finish(state: _CommitPushState) -> CommitPushOutcome:\n")
    out.append('    """Record the push receipt and report the pushed outcome."""\n')
    out.extend(renamed(moved("receiptfin", 1337, 1348)))
    out.append("\n\n")

    # driver
    new_fn: list[str] = []
    new_fn.extend(lines[792:858])
    new_fn.append("    state = _CommitPushState(\n")
    for pname, _ in PARAMS:
        new_fn.append(f"        {pname}={pname},\n")
    new_fn.append("    )\n")
    new_fn.append("    for stage in (\n")
    for h in ["_commit_push_snapshot", "_commit_push_prepare", "_commit_push_handle_clean",
              "_commit_push_pre_commit_checks", "_commit_push_create_commit",
              "_commit_push_verify_commit", "_commit_push_push", "_commit_push_finish"]:
        new_fn.append(f"        {h},\n")
    new_fn.append("    ):\n")
    new_fn.append("        outcome = stage(state)\n")
    new_fn.append("        if outcome is not None:\n")
    new_fn.append("            return outcome\n")
    new_fn.append('    raise AssertionError("commit-and-push pipeline fell through")\n')
    new_fn.append("\n")

    head = lines[:792]
    idx = next(i for i, l in enumerate(head) if l.startswith("from coding_agent.ledger.protocols import "))
    check("MergePending" not in "".join(head[max(0, idx - 2):idx + 3]), "MergePending already imported")
    head.insert(idx + 1, "from coding_agent.ledger.records import MergePending\n")

    tail = lines[1348:]
    new_lines = head + out + new_fn + tail
    text = "".join(new_lines)
    for bare in ["_intent(", "_receipt(", "_not_performed(", "_clean_no_changes("]:
        check(re.search(r"(?<![A-Za-z0-9_])" + re.escape(bare), text) is None, f"leftover {bare}")
    check("    def _intent(" not in text and "    def _receipt(" not in text, "leftover nested def")

    write_lines("/tmp/commit_new.py", new_lines)
    print("written /tmp/commit_new.py")


if __name__ == "__main__":
    main()
