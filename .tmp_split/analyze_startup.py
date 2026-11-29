"""Analyze startup.py try-body phases: assigned + free names per phase."""

from __future__ import annotations

import ast
import sys

sys.path.insert(0, ".tmp_split")
from engine import analyze_block, module_global_names, read_lines

PATH = "src/coding_agent/worker/startup.py"
PHASES = [
    ("configuration", 644, 685),
    ("redaction_registry", 686, 701),
    ("volume_lock", 702, 717),
    ("operator_store", 718, 761),
    ("toolchain_matrix", 762, 786),
    ("project_profile", 787, 840),
    ("skill_bundle", 841, 876),
    ("credentials", 877, 909),
    ("github_checks", 910, 954),
    ("project_profile_deferred", 955, 972),
    ("provider_capability", 973, 1051),
    ("run_ledger", 1052, 1138),
    ("archive_repair", 1139, 1158),
    ("startup_recovery", 1159, 1183),
    ("finalize_ready", 1184, 1318),
]

lines = read_lines(PATH)
src = "".join(lines)
tree = ast.parse(src)
g = module_global_names(tree)
print(f"global count: {len(g)}")

fn = next(
    n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "start"
)
try_body = fn.body[-1].body  # type: ignore[union-attr]
# Validate ranges align to statement boundaries.
for name, s, e in PHASES:
    for st in try_body:
        if st.lineno < s and st.end_lineno is not None and st.end_lineno >= s:
            print(f"BAD START {name}: stmt {st.lineno}-{st.end_lineno} crosses {s}")
        if st.lineno <= e and st.end_lineno is not None and st.end_lineno > e:
            print(f"BAD END {name}: stmt {st.lineno}-{st.end_lineno} crosses {e}")

all_assigned: dict[str, list[str]] = {}
for name, s, e in PHASES:
    block = "".join(lines[s - 1 : e])
    a = analyze_block(block, g, set())
    print(f"--- {name} [{s}-{e}]")
    print(f"  assigned: {sorted(a.assigned)}")
    print(f"  free:     {sorted(a.free)}")
    print(f"  bound:    {sorted(a.bound)}")
    print(f"  flow:     {a.flow}")
    for v in a.assigned:
        all_assigned.setdefault(v, []).append(name)
print("=== assigned in >1 phase (must be state) ===")
for v, ph in sorted(all_assigned.items()):
    if len(ph) > 1:
        print(f"  {v}: {ph}")
