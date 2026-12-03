"""``agent config graph`` renders Workflow Configurations as Mermaid flowcharts.

Both views are static and offline: the Route view is built from
``Workflow.effective_routes`` and the LangGraph view from
``build_workflow_graph(workflow).get_graph().draw_mermaid()``. Neither
opens an Attempt, reads a secret or makes a network call.
"""

from __future__ import annotations

import re
from pathlib import Path

from _pytest.capture import CaptureFixture
from _pytest.monkeypatch import MonkeyPatch

from coding_agent import cli
from coding_agent.runtime.graph.workflow_graph import build_workflow_graph
from coding_agent.workflow.configuration import load_workflow_configuration
from coding_agent.workflow.mermaid import (
    END_NODE_STYLES,
    escape_edge_label,
    render_workflow_routes_mermaid,
)
from coding_agent.workflow.schema import Workflow

LANGGRAPH_NODE_COLORS = {
    "default": "fill:#f2f0ff,stroke:#7c6fd6,color:#1f2328,line-height:1.2",
    "first": "fill:#ffffff,stroke:#7c6fd6,color:#1f2328",
    "last": "fill:#bfb6fc,stroke:#7c6fd6,color:#1f2328",
}
"""Expected ``classDef`` bodies for the ``--source langgraph`` view.

Every light fill carries an explicit dark text colour so the nodes stay
readable in both the light and dark Mermaid themes.
"""

BASE = """\
version: 4
target:
  kind: github
  repository: OWNER/REPO
  base-branch: main
  token-env: GITHUB_TOKEN
models:
  sonnet:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000
"""

GOLDEN_BODY = """\
workflows:
  demo:
    model: sonnet
    input: {type: issue, label: agent:demo}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: first
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      first:
        agent:
          tools: [workspace-read]
          results: {done: {}}
        routes: {done: second}
      second:
        agent:
          tools: [workspace-read]
          results: {done: {}}
        routes: {done: {end: completed}}
"""

GOLDEN_CHART = """\
flowchart TD
  START(((start))) --> s_first
  s_first[["first<br/><small>agent</small>"]]
  s_second[["second<br/><small>agent</small>"]]
  s_first -.->|"error / limit-exceeded"| end_failed
  s_first -->|"done"| s_second
  s_second -.->|"error / limit-exceeded"| end_failed
  s_second -->|"done"| end_completed
  end_completed([completed])
  style end_completed fill:#d4edda,stroke:#28a745,color:#1f2328
  end_failed([failed])
  style end_failed fill:#f8d7da,stroke:#dc3545,color:#1f2328"""

RICH_BODY = """\
workflows:
  issue-demo:
    model: sonnet
    input: {type: issue, label: agent:issue-demo}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      unfinished: {labels: [needs-followup]}
    round-handoff: {max-automatic-pickups: 2}
    start: preflight
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      preflight:
        operation: check-readiness
        routes: {ready: work, not-ready: {end: blocked}}
      work:
        agent:
          tools: [workspace-read]
          inputs: [{optional: round-handoff.note}]
          results:
            done: {summary: document}
        routes: {done: {step: helper, inherit-conversation: true}}
      helper:
        agent:
          tools: [workspace-read]
          inputs: [work.facts]
          results:
            handoff: {note: document}
        routes: {handoff: push}
      push:
        operation: commit-and-push
        routes:
          pushed: {end: unfinished,
            round-handoff: {kind: ai-assisted, note: helper.handoff.note}}
          no-changes: {end: unfinished, round-handoff: {kind: hard}}
  pr-demo:
    model: sonnet
    input: {type: pull-request, label: agent:pr-demo}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    outcomes:
      unfinished: {labels: [needs-followup]}
      completed: {labels: []}
      failed: {labels: [needs-followup]}
    ci-resume: {max-resumes: 2, label: resume:pr-demo, entry: ci}
    start: main
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      main:
        agent:
          tools: [workspace-read]
          results: {done: {}}
        routes: {done: ci}
      ci:
        operation: read-ci-status
        routes:
          red: {end: failed}
          green: {end: completed}
          pending: {end: unfinished}
          none: {end: unfinished}
"""

_EDGE_RE = re.compile(r'^  (\S+) (-\.->|-->|==>)\|\"(.+)\"\| (\S+)$')


def _write(path: Path, body: str) -> Path:
    path.write_text(BASE + body, encoding="utf-8")
    return path


def _load_workflows(path: Path) -> dict[str, Workflow]:
    loaded, faults = load_workflow_configuration(path)
    assert faults == []
    assert loaded is not None
    return loaded.config.workflows


def _edge_lines(chart: str) -> list[tuple[str, str, str, str]]:
    edges: list[tuple[str, str, str, str]] = []
    for line in chart.splitlines():
        match = _EDGE_RE.match(line)
        if match is not None:
            edges.append((match.group(1), match.group(2), match.group(3), match.group(4)))
    return edges


def _label_results(label: str) -> list[str]:
    return [token.split(" \u21e2 ")[0] for token in label.split(" / ")]


def _assert_full_coverage(workflow: Workflow, chart: str) -> None:
    seen: dict[tuple[str, str], int] = {}
    for src, _arrow, label, _dst in _edge_lines(chart):
        if not src.startswith("s_"):
            continue  # START / RESUME entry markers are not Routes
        for result in _label_results(label):
            seen[(src, result)] = seen.get((src, result), 0) + 1
    total = 0
    for step_id in workflow.steps:
        for result in workflow.effective_routes(step_id):
            total += 1
            assert seen.get((f"s_{step_id}".replace("-", "_"), result), 0) == 1, (
                f"{step_id}.{result} must appear in exactly one edge label"
            )
    assert sum(seen.values()) == total


def test_edge_labels_quote_and_escape_double_quotes() -> None:
    assert escape_edge_label('opened / "already-open"') == 'opened / #quot;already-open#quot;'


def test_golden_output_pins_the_route_view(tmp_path: Path) -> None:
    path = _write(tmp_path / "workflows.yaml", GOLDEN_BODY)
    workflow = _load_workflows(path)["demo"]
    assert render_workflow_routes_mermaid(workflow) == GOLDEN_CHART


def test_routes_cover_every_effective_route_in_rich_fixture(tmp_path: Path) -> None:
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    workflows = _load_workflows(path)
    assert set(workflows) == {"issue-demo", "pr-demo"}
    for workflow in workflows.values():
        _assert_full_coverage(workflow, render_workflow_routes_mermaid(workflow))


def test_routes_cover_the_reference_deployment_file() -> None:
    path = Path("docker/deployment/workflow.yml")
    workflows = _load_workflows(path)
    assert len(workflows) >= 2
    for workflow in workflows.values():
        _assert_full_coverage(workflow, render_workflow_routes_mermaid(workflow))


def test_edge_styles_distinguish_own_inherited_and_inheriting(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    chart = render_workflow_routes_mermaid(_load_workflows(path)["issue-demo"])
    arrows = {arrow for _src, arrow, _label, _dst in _edge_lines(chart)}
    assert arrows == {"-->", "-.->", "==>"}
    inheriting = [
        (src, label, dst)
        for src, arrow, label, dst in _edge_lines(chart)
        if arrow == "==>"
    ]
    assert inheriting != []
    assert any("done" in _label_results(label) for _src, label, _dst in inheriting)


def test_hide_defaults_removes_exactly_the_inherited_routes(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    workflow = _load_workflows(path)["issue-demo"]
    full = render_workflow_routes_mermaid(workflow)
    hidden = render_workflow_routes_mermaid(workflow, hide_defaults=True)
    full_results = {
        (src, result)
        for src, _arrow, label, _dst in _edge_lines(full)
        for result in _label_results(label)
    }
    hidden_results = {
        (src, result)
        for src, _arrow, label, _dst in _edge_lines(hidden)
        for result in _label_results(label)
    }
    own = {
        (f"s_{sid}".replace("-", "_"), result)
        for sid, step in workflow.steps.items()
        for result in step.routes
    }
    assert hidden_results == full_results & own
    assert full_results - hidden_results != set()
    assert not any(arrow == "-.->" for _s, arrow, _l, _d in _edge_lines(hidden))

    exit_code = cli.main(
        [
            "config",
            "graph",
            "--config",
            str(path),
            "--workflow",
            "issue-demo",
            "--hide-defaults",
        ]
    )
    assert exit_code == 0
    assert capture.readouterr().out.strip().endswith(hidden.strip())


def test_round_handoff_annotation_rides_the_label(tmp_path: Path) -> None:
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    chart = render_workflow_routes_mermaid(_load_workflows(path)["issue-demo"])
    assert '"pushed \u21e2 handoff:ai-assisted / no-changes \u21e2 handoff:hard"' in chart


def test_ci_resume_entry_gets_a_distinct_second_entry_edge(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    chart = render_workflow_routes_mermaid(_load_workflows(path)["pr-demo"])
    assert "  START(((start))) --> s_main" in chart.splitlines()
    assert '  RESUME((resume)) -.->|"ci-resume"| s_ci' in chart.splitlines()


def test_step_id_end_is_prefixed_not_a_keyword(tmp_path: Path) -> None:
    body = """\
workflows:
  enddemo:
    model: sonnet
    input: {type: issue, label: agent:enddemo}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: end
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: failed}}
    steps:
      end:
        agent:
          tools: [workspace-read]
          results: {done: {}}
        routes: {done: {end: completed}}
"""
    path = _write(tmp_path / "workflows.yaml", body)
    workflow = _load_workflows(path)["enddemo"]
    chart = render_workflow_routes_mermaid(workflow)
    assert "  START(((start))) --> s_end" in chart.splitlines()
    assert '  s_end[["end<br/><small>agent</small>"]]' in chart.splitlines()
    assert not any(
        line == "  end" or line.startswith("  end ") for line in chart.splitlines()
    )
    _assert_full_coverage(workflow, chart)


def test_graph_exits_zero_without_secrets(
    tmp_path: Path, monkeypatch: MonkeyPatch, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    mp = monkeypatch
    for var in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        mp.setenv(var, "test-value")
    for var in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
        mp.delenv(var)
    path = _write(tmp_path / "workflows.yaml", GOLDEN_BODY)
    assert cli.main(["config", "graph", "--config", str(path)]) == 0
    out = capture.readouterr().out
    assert "flowchart TD" in out
    assert "%% workflow: demo" in out


def test_workflow_selection_and_unknown_id(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    assert (
        cli.main(
            ["config", "graph", "--config", str(path), "--workflow", "pr-demo"]
        )
        == 0
    )
    out = capture.readouterr().out
    assert "%% workflow: pr-demo" in out
    assert "%% workflow: issue-demo" not in out

    assert (
        cli.main(["config", "graph", "--config", str(path), "--workflow", "nope"])
        == 1
    )
    err = capture.readouterr().err
    assert "unknown workflow 'nope'" in err
    assert "issue-demo" in err and "pr-demo" in err


def test_invalid_file_reports_the_validate_faults(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    body = """\
workflows:
  broken:
    model: sonnet
    input: {type: issue, label: agent:broken}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: only
    steps:
      only:
        agent:
          tools: [workspace-read]
          results: {done: {}}
        routes: {}
"""
    path = _write(tmp_path / "workflows.yaml", body)
    assert cli.main(["config", "validate", "--config", str(path)]) == 1
    validate_err = capture.readouterr().err
    assert cli.main(["config", "graph", "--config", str(path)]) == 1
    graph_err = capture.readouterr().err
    validate_faults = sorted(
        line.split("config validate: FAILED: ", 1)[1]
        for line in validate_err.splitlines()
        if "config validate: FAILED: " in line
    )
    graph_faults = sorted(
        line.split("config graph: FAILED: ", 1)[1]
        for line in graph_err.splitlines()
        if "config graph: FAILED: " in line
    )
    assert validate_faults != []
    assert graph_faults == validate_faults


def test_langgraph_source_matches_draw_mermaid(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    from langchain_core.runnables.graph import NodeStyles

    capture = capsys
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    workflow = _load_workflows(path)["pr-demo"]
    node_colors = NodeStyles(
        default=LANGGRAPH_NODE_COLORS["default"],
        first=LANGGRAPH_NODE_COLORS["first"],
        last=LANGGRAPH_NODE_COLORS["last"],
    )
    expected = (
        build_workflow_graph(workflow)
        .get_graph()
        .draw_mermaid(node_colors=node_colors)
        .strip()
    )
    assert cli.main(
        ["config", "graph", "--config", str(path), "--workflow", "pr-demo",
         "--source", "langgraph"]
    ) == 0
    out = capture.readouterr().out
    lines = out.strip().splitlines()
    assert lines[0] == "---"
    closing = lines.index("---", 1)
    assert lines[closing + 1] == "%% workflow: pr-demo"
    without_comment = "\n".join(
        line for line in lines if line != "%% workflow: pr-demo"
    )
    assert without_comment == expected
    assert (
        f"\tclassDef default {LANGGRAPH_NODE_COLORS['default']}" in out
    )
    assert f"\tclassDef first {LANGGRAPH_NODE_COLORS['first']}" in out
    assert f"\tclassDef last {LANGGRAPH_NODE_COLORS['last']}" in out


def test_end_node_styles_carry_explicit_dark_text_colour() -> None:
    assert END_NODE_STYLES == {
        "completed": "fill:#d4edda,stroke:#28a745,color:#1f2328",
        "blocked": "fill:#fff3cd,stroke:#d39e00,color:#1f2328",
        "unfinished": "fill:#d1ecf1,stroke:#17a2b8,color:#1f2328",
        "failed": "fill:#f8d7da,stroke:#dc3545,color:#1f2328",
        "internal-failure": "fill:#f8d7da,stroke:#dc3545,color:#1f2328",
    }


def test_langgraph_ignores_hide_defaults(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    path = _write(tmp_path / "workflows.yaml", RICH_BODY)
    args = ["config", "graph", "--config", str(path), "--workflow", "pr-demo",
            "--source", "langgraph"]
    assert cli.main(args) == 0
    plain = capture.readouterr().out
    assert cli.main([*args, "--hide-defaults"]) == 0
    assert capture.readouterr().out == plain


def test_markdown_wraps_each_chart_in_a_fence(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    path = _write(tmp_path / "workflows.yaml", GOLDEN_BODY)
    assert cli.main(["config", "graph", "--config", str(path), "--markdown"]) == 0
    out = capture.readouterr().out
    assert "## demo" in out
    assert "```mermaid" in out
    assert GOLDEN_CHART in out


def test_langgraph_plain_output_keeps_frontmatter_first(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    from langchain_core.runnables.graph import NodeStyles

    capture = capsys
    path = _write(tmp_path / "workflows.yaml", GOLDEN_BODY)
    assert cli.main(
        ["config", "graph", "--config", str(path), "--workflow", "demo",
         "--source", "langgraph"]
    ) == 0
    out = capture.readouterr().out
    lines = out.strip().splitlines()
    assert lines[0] == "---"
    closing = lines.index("---", 1)
    assert lines[closing + 1] == "%% workflow: demo"
    workflow = _load_workflows(path)["demo"]
    node_colors = NodeStyles(
        default=LANGGRAPH_NODE_COLORS["default"],
        first=LANGGRAPH_NODE_COLORS["first"],
        last=LANGGRAPH_NODE_COLORS["last"],
    )
    expected = (
        build_workflow_graph(workflow)
        .get_graph()
        .draw_mermaid(node_colors=node_colors)
        .strip()
        .splitlines()
    )
    without_comment = [line for line in lines if line != "%% workflow: demo"]
    assert without_comment == expected


def test_routes_plain_output_keeps_comment_first(
    tmp_path: Path, capsys: CaptureFixture[str]
) -> None:
    capture = capsys
    path = _write(tmp_path / "workflows.yaml", GOLDEN_BODY)
    assert cli.main(
        ["config", "graph", "--config", str(path), "--workflow", "demo"]
    ) == 0
    out = capture.readouterr().out
    lines = out.splitlines()
    assert lines[0] == "%% workflow: demo"
    assert lines[1] == "flowchart TD"
