"""Split worker/startup.py start() into named phase helpers (issue #739)."""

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

PATH = "src/coding_agent/worker/startup.py"

EXTRAS: dict[str, str] = {
    "config": "Path",
    "workflow": "str | None",
    "state_dir": "Path",
    "skill_deployment": "SkillDeploymentCheck",
    "toolchain_matrix_path": "Path | None",
    "ports": "WorkerPorts",
    "stack": "ExitStack",
}
EXTRA_ORDER = [
    "config",
    "workflow",
    "state_dir",
    "skill_deployment",
    "toolchain_matrix_path",
    "ports",
    "stack",
]

# (helper suffix, start line, end line, docstring, return annotation)
PHASES: list[tuple[str, int, int, str, str]] = [
    ("configuration", 644, 685, "Validate the Workflow Configuration (step 1).", "None"),
    ("redaction_registry", 686, 701, "Build the secret redaction registry from credential names.", "None"),
    ("volume_lock", 702, 717, "Take the exclusive volume lock (step 2).", "None"),
    ("operator_store", 718, 761, "Open the operator store and start the control listener (step 2b).", "None"),
    ("toolchain_matrix", 762, 786, "Load the Supported Toolchain Matrix.", "None"),
    ("project_profile", 787, 840, "Check the instance-supplied Project Profile, unless deferred.", "None"),
    ("skill_bundle", 841, 876, "Verify the Skill Bundle deployment (step 3).", "None"),
    ("credentials", 877, 909, "Check the selected secrets' presence.", "None"),
    ("github_checks", 910, 954, "Run the non-mutating GitHub checks (step 4).", "None"),
    ("project_profile_deferred", 955, 972, "Read the deferred Project Profile from the target repository.", "None"),
    ("provider_capability", 973, 1051, "Assert the Provider Capability for every distinct pin (step 5).", "None"),
    ("run_ledger", 1052, 1138, "Open the Run Ledger and build the effective configuration (step 6).", "None"),
    ("archive_repair", 1139, 1158, "Sweep sealed-archive repairs, best-effort.", "None"),
    ("startup_recovery", 1159, 1183, "Report recovery state and mark readiness.", "None"),
    ("finalize_ready_assemble", 1184, 1258, "Assemble mirrors, runners and intake configs.", "None"),
    ("finalize_ready", 1259, 1318, "Configure intake, announce readiness and hand over Ready.", "Ready"),
]

# Phase-local event imports: these names are imported inside the original
# function body and used across phases, so each helper imports its own.
PROLOGUES: dict[str, list[str]] = {
    "toolchain_matrix": ["    from coding_agent.operator.events import EVENT_STARTUP_CHECK\n"],
    "project_profile": ["    from coding_agent.operator.events import EVENT_STARTUP_CHECK\n"],
    "skill_bundle": ["    from coding_agent.operator.events import EVENT_STARTUP_CHECK\n"],
    "credentials": ["    from coding_agent.operator.events import EVENT_STARTUP_CHECK\n"],
    "github_checks": ["    from coding_agent.operator.events import EVENT_STARTUP_CHECK\n"],
    "provider_capability": ["    from coding_agent.operator.events import EVENT_STARTUP_CHECK\n"],
    "startup_recovery": ["    from coding_agent.operator.events import EVENT_READY\n"],
}
PROLOGUE_NAMES = {"EVENT_STARTUP_CHECK", "EVENT_READY", "EVENT_PROCESS_STARTED"}
# Precise state field types; everything else defaults to Any.
FIELD_TYPES: dict[str, str] = {
    "available": "str",
    "cfg": "WorkflowConfiguration",
    "detail": "str",
    "owner": "str",
    "repo": "str",
    "selected": "Workflow",
    "separator": "str",
    "early_registry": "SecretRegistry | None",
    "registry": "SecretRegistry",
    "model_decl": "ModelDecl",
    "referenced_decls": "Any",
    "volume_lock": "Any",
    "ledger_path": "Path",
    "live": "LiveView | None",
    "operator_listener": "Any",
    "operator_started_at": "Any",
    "store": "OperatorStore | None",
    "matrix": "Any",
    "resolved_matrix_path": "Path",
    "profile_deferred": "bool",
    "parsed_profile": "Any",
    "run_inputs": "VerifiedRunInputs",
    "token_env": "str",
    "api_key_env": "str",
    "token": "str",
    "identity": "Any",
    "identity_mode": "Any",
    "tracker": "Any",
    "startup": "Any",
    "pins": "dict[str, PinnedModel]",
    "pin_prices": "dict[str, TokenPrices]",
    "pin_models": "dict[str, Any]",
    "price_table": "PriceTable",
    "pin": "Any",
    "price": "Any",
    "policy": "Any",
    "output_cap": "Any",
    "context_window": "Any",
    "model": "Any",
    "assertion": "Any",
    "pin_api_key": "str",
    "pin_model": "Any",
    "pin_policy": "Any",
    "ceilings": "LoopCeilings",
    "ledger": "Any",
    "unfinished": "Any",
    "prompt_texts": "Any",
    "activation_registry": "Any",
    "static_names": "Any",
    "unknown_static": "Any",
    "advisor_ids": "Any",
    "pinned_configuration": "Any",
    "repair_summary": "Any",
    "canonical_remote": "str",
    "mirror_dir": "Path",
    "workspace_dir": "Path",
    "command_runner": "Any",
    "uninstall_streams": "Any",
    "claim_config": "ClaimConfig",
    "pickup_config": "PickupConfig | None",
    "relay_config": "RelayConfig | None",
    "enablement": "Any",
    "startup_elapsed": "float",
    "startup_started": "float",
    "faults": "Any",
    "loaded": "Any",
    "failed": "Any",
    "result": "Any",
    "ids": "str",
    "legacy": "Any",
    "malformed": "Any",
}


def main() -> None:
    lines = read_lines(PATH)
    tree = ast.parse("".join(lines))
    g = module_global_names(tree)

    analyses = []
    assigned_all: set[str] = set()
    free_all: set[str] = set()
    for suffix, s, e, _doc, ret in PHASES:
        block = "".join(lines[s - 1 : e])
        a = analyze_block(block, g, PROLOGUE_NAMES)
        bad_flow = (
            a.flow["bare_returns"]
            or a.flow["yields"]
            or a.flow["breaks"]
            or a.flow["external_continues"]
        )
        if ret == "None" and a.flow["returns"]:
            bad_flow = True
        if bad_flow:
            raise ExtractionError(f"{suffix}: unexpected control flow {a.flow}")
        analyses.append(a)
        assigned_all |= a.assigned
        free_all |= a.free

    state_names = (assigned_all | free_all | {"startup_started"}) - set(EXTRAS)
    problems = (free_all - set(EXTRAS)) - state_names
    if problems:
        raise ExtractionError(f"unresolved free names: {sorted(problems)}")
    unknown_types = sorted(n for n in state_names if n not in FIELD_TYPES)
    if unknown_types:
        raise ExtractionError(f"state fields without types: {unknown_types}")

    # --- Emit the state dataclass + helpers. ---
    out: list[str] = []
    out.append("@dataclass\n")
    out.append("class _StartupState:\n")
    out.append('    """Mutable cross-phase startup state for the named phases below.\n')
    out.append("\n")
    out.append("    Each field is written by exactly one phase and read by the ones\n")
    out.append("    after it; phases take it as their single explicit input so the\n")
    out.append("    contract order stays a call order in :func:`start`.\n")
    out.append('    """\n')
    out.append("\n")
    out.append("    config: Path\n")
    out.append("    workflow: str | None\n")
    out.append("    state_dir: Path\n")
    out.append("    skill_deployment: SkillDeploymentCheck\n")
    out.append("    toolchain_matrix_path: Path | None\n")
    out.append("    ports: WorkerPorts\n")
    out.append("    stack: ExitStack\n")
    for name in sorted(state_names):
        out.append(f"    {name}: {FIELD_TYPES[name]} = None  # type: ignore[assignment]\n")
    out.append("\n")
    out.append("\n")

    call_lines: list[str] = []
    for (suffix, s, e, doc, ret), a in zip(PHASES, analyses):
        used_extras = [x for x in EXTRA_ORDER if x in a.free]
        params = "".join(f", {x}: {EXTRAS[x]}" for x in used_extras)
        out.append(f"def _startup_phase_{suffix}(state: _StartupState{params}) -> {ret}:\n")
        out.append(f'    """{doc}\n')
        out.append("\n")
        out.append("    One named phase of :func:`start`; raises :class:`StartupRefused`\n")
        out.append("    to refuse startup exactly as the inline phase did.\n")
        out.append('    """\n')
        for pl in PROLOGUES.get(suffix, []):
            out.append(pl)
        positions = {(ln, col) for (ln, col, _name) in a.load_pos + a.store_pos if _name in state_names}
        rewritten = rewrite_dedented(lines[s - 1 : e], positions)
        out.extend(rewritten)
        out.append("\n")
        out.append("\n")
        call_args = "".join(f", {x}={x}" for x in used_extras)
        prefix = "return " if ret != "None" else ""
        call_lines.append(f"        {prefix}_startup_phase_{suffix}(state{call_args})\n")

    # --- Rewrite start(): setup + orchestrating try + handler. ---
    # Anchor lines (1-based): def start( at 613; try: at 643; handlers at 1319/1335; end 1337.
    new_start: list[str] = []
    new_start.extend(lines[612:643])  # def + docstring + setup through early_registry
    # Replace setup tail (639-642) with state construction: find them.
    # lines[638] = "    stack = ExitStack()\n", [639..641] store/live/early_registry.
    assert lines[638].strip() == "stack = ExitStack()", lines[638]
    new_start = lines[612:638]
    new_start.append("    state = _StartupState(\n")
    new_start.append("        config=config,\n")
    new_start.append("        workflow=workflow,\n")
    new_start.append("        state_dir=state_dir,\n")
    new_start.append("        skill_deployment=skill_deployment,\n")
    new_start.append("        toolchain_matrix_path=toolchain_matrix_path,\n")
    new_start.append("        ports=ports,\n")
    new_start.append("        stack=ExitStack(),\n")
    new_start.append("    )\n")
    new_start.append("    state.startup_started = time.monotonic()\n")
    new_start.append("    try:\n")
    new_start.extend(call_lines)
    # Handler range 1319-1337 (1-based) -> indices 1318:1337.
    handler_names = {"store", "live", "early_registry", "stack"}
    hpos = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and 1319 <= node.lineno <= 1337:
            for n in ast.walk(node):
                if (
                    isinstance(n, ast.Name)
                    and n.id in handler_names
                    and 1319 <= n.lineno <= 1337
                ):
                    # Handler text dedents by its 4-space base; adjust cols.
                    hpos.add((n.lineno - 1318, n.col_offset - 4))
    new_start.extend(rewrite_dedented(lines[1318:1337], hpos))

    # --- Splice into file: insert helpers before `def start(` (index 612). ---
    anchor = 612
    new_lines = lines[:anchor] + out + ["\n"] + new_start + lines[1337:]
    write_lines(PATH, new_lines)

    # --- Verify: compiles + helper lengths. ---
    import subprocess

    subprocess.run(["python3", "-m", "py_compile", PATH], check=True)
    mod = ast.parse("".join(new_lines))
    bad = []
    for node in ast.walk(mod):
        if isinstance(node, ast.FunctionDef) and (
            node.name == "start" or node.name.startswith("_startup_phase_")
        ):
            length = node.end_lineno - node.lineno + 1
            print(f"  {node.name}: {length} lines")
            if length > 120:
                bad.append(node.name)
    if bad:
        raise ExtractionError(f"helpers over 120 lines: {bad}")
    print("startup split OK")


if __name__ == "__main__":
    main()
