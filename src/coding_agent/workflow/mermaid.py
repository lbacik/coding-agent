"""Render a Workflow Configuration as Mermaid flowcharts (Route view).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2 (the
``version: 4`` configuration file) and §8 (Routes, Workflow Ends, Round
Handoff, CI Resume entry).

The Route view is built from :meth:`Workflow.effective_routes`, the single
implementation the static validator and the workflow-graph builder share:
every effective Route appears, and every result name is visible. The
compiled LangGraph topology (``--source langgraph``) is rendered directly
from :func:`build_workflow_graph` by the CLI, not here, so this module
stays free of the ``langchain`` import the ``workflow`` package must avoid.
"""

from __future__ import annotations

import re
from collections import defaultdict

from coding_agent.workflow.schema import Workflow

END_NODE_STYLES: dict[str, str] = {
    "completed": "fill:#d4edda,stroke:#28a745,color:#1f2328",
    "blocked": "fill:#fff3cd,stroke:#d39e00,color:#1f2328",
    "unfinished": "fill:#d1ecf1,stroke:#17a2b8,color:#1f2328",
    "failed": "fill:#f8d7da,stroke:#dc3545,color:#1f2328",
    "internal-failure": "fill:#f8d7da,stroke:#dc3545,color:#1f2328",
}
"""Fill/stroke per Workflow End category; unknown categories get no style."""


def _sanitize(name: str) -> str:
    """Make ``name`` safe as a Mermaid node id fragment."""
    return re.sub(r"[^a-zA-Z0-9_]", "_", name.replace("-", "_").replace(".", "_"))


def step_node_id(step_id: str) -> str:
    """The Mermaid node id for one step.

    Step ids match ``[a-z0-9]+(-[a-z0-9]+)*``, and a step id may be ``end``,
    a Mermaid keyword: the ``s_`` prefix (plus ``-`` mapping) keeps every
    step node safe and distinct from the end nodes.
    """
    return f"s_{_sanitize(step_id)}"


def end_node_id(category: str) -> str:
    """The Mermaid node id for one Workflow End category."""
    return f"end_{_sanitize(category)}"


def escape_edge_label(text: str) -> str:
    """Escape ``\"`` inside a quoted Mermaid edge label."""
    return text.replace('"', "#quot;")


def render_workflow_routes_mermaid(workflow: Workflow, *, hide_defaults: bool = False) -> str:
    """Render one Workflow's Route view as Mermaid ``flowchart`` text.

    Every pair returned by :meth:`Workflow.effective_routes` for every step
    appears in exactly one edge label. Results that share the same target
    and edge style are merged into one label (``opened / already-open``).
    Edge styles: ``-->`` a step's own Route, ``-.->`` a Route inherited
    from ``defaults.routes``, ``==>`` a Route with ``inherit-conversation``
    set. A Round Handoff annotation is appended to its result name
    (``pushed ⇢ handoff:ai-assisted``). ``hide_defaults`` drops the
    inherited Routes.
    """
    lines = ["flowchart TD"]
    lines.append(f"  START(((start))) --> {step_node_id(workflow.start)}")
    entry = workflow.ci_resume.entry if workflow.ci_resume is not None else None
    if entry is not None and entry != workflow.start:
        lines.append(f'  RESUME((resume)) -.->|"ci-resume"| {step_node_id(entry)}')
    for sid, step in workflow.steps.items():
        kind = step.operation or "agent"
        label = f"{sid}<br/><small>{kind}</small>".replace('"', "'")
        if step.agent is not None:
            lines.append(f'  {step_node_id(sid)}[["{label}"]]')
        else:
            lines.append(f'  {step_node_id(sid)}["{label}"]')

    ends: set[str] = set()
    for sid in workflow.steps:
        own = set(workflow.steps[sid].routes)
        groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        order: list[tuple[str, str]] = []
        for result, target in workflow.effective_routes(sid).items():
            if hide_defaults and result not in own:
                continue
            if target.step is not None:
                dst = step_node_id(target.step)
            else:
                assert target.end is not None
                dst = end_node_id(target.end)
                ends.add(target.end)
            text = result
            if target.round_handoff is not None:
                text += f" \u21e2 handoff:{target.round_handoff.kind}"
            if result not in own:
                arrow = "-.->"
            elif target.inherit_conversation:
                arrow = "==>"
            else:
                arrow = "-->"
            key = (dst, arrow)
            if key not in groups:
                order.append(key)
            groups[key].append(text)
        for dst, arrow in order:
            lab = escape_edge_label(" / ".join(groups[(dst, arrow)]))
            lines.append(f'  {step_node_id(sid)} {arrow}|"{lab}"| {dst}')

    for category in sorted(ends):
        lines.append(f"  {end_node_id(category)}([{category}])")
        style = END_NODE_STYLES.get(category)
        if style is not None:
            lines.append(f"  style {end_node_id(category)} {style}")
    return "\n".join(lines)
