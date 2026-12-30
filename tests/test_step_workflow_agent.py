"""One `agent` Workflow Step: conversation, tools and the Step Result report.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §9 (one fresh
conversation per Step Execution, the opening frame, instructions, tool
groups, the named Step Result report with payload validation and bounded
correction, Step Artifacts, inputs and the Execution Summary, Sub-agents
without review attribution, the context threshold and the single
Pinned Model).

Slice S4 of ``docs/plan/step-workflow-implementation-plan.md``.

Matrix row ids: STEP-1 … STEP-14, STEP-16.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage
from support.agent_step_deps import FakeCommandRunner, make_agent_step_deps
from support.scripted_model import ScriptedModel

from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.conversation_context import (
    ContextWindowConfig,
    estimate_context_tokens,
)
from coding_agent.runtime.graph.agent_step import (
    ACTIVATION_TOOL_NAME,
    MAX_REPORT_CORRECTIONS,
    REPORT_TOOL_NAME,
    SLICE_TOOL_NAME,
    AgentStepDeps,
    EvidenceStore,
    PriorStepExecution,
    StepAttemptFacts,
    bound_tool_names,
    compose_attempt_header,
    compose_execution_summary,
    compose_result_contract,
    compose_step_opening,
    resolve_step_inputs,
    run_agent_step,
    store_step_artifacts,
    validate_step_report,
)
from coding_agent.runtime.graph.step_executor import ProductionStepExecutor
from coding_agent.runtime.graph.workflow_graph import run_workflow
from coding_agent.skillbundle.activation import ActivationRegistry
from coding_agent.workflow.schema import (
    Agent,
    AttemptCeiling,
    EnumType,
    FieldType,
    InputDecl,
    InputRef,
    Instruction,
    ListType,
    RouteTarget,
    Workflow,
    WorkflowStep,
)

SECRET = "github_pat_testtoken"


def _facts(**overrides: object) -> StepAttemptFacts:
    base: dict[str, Any] = {
        "attempt_id": "implement#7/1",
        "workflow_id": "implement",
        "input_type": "issue",
        "input_number": 7,
        "title": "Fix the crash",
        "body": "The worker crashes on startup.",
        "base_revision": "abc123",
        "current_revision": "abc123",
    }
    base.update(overrides)
    return StepAttemptFacts(
        attempt_id=str(base["attempt_id"]),
        workflow_id=str(base["workflow_id"]),
        input_type=str(base["input_type"]),
        input_number=int(base["input_number"]),
        title=str(base["title"]),
        body=str(base["body"]),
        base_revision=str(base["base_revision"]),
        current_revision=str(base["current_revision"]),
    )


def _agent_step(
    step_id: str,
    results: dict[str, dict[str, FieldType]],
    *,
    tools: tuple[str, ...] = ("workspace-read",),
    instructions: tuple[Instruction, ...] = (),
    inputs: tuple[InputRef, ...] = (),
    routes: dict[str, RouteTarget] | None = None,
    max_executions: int = 1,
) -> WorkflowStep:
    targets = routes or {"done": RouteTarget(end="completed")}
    return WorkflowStep(
        id=step_id,
        agent=Agent(
            instructions=instructions,
            tools=tools,
            inputs=inputs,
            results=results,
        ),
        max_executions=max_executions,
        routes=dict(targets),
    )


def _call(name: str, args: dict[str, object], call_id: str) -> dict[str, object]:
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


def _ai(
    calls: list[dict[str, object]] | None = None,
    content: str = "",
    usage: dict[str, object] | None = None,
) -> AIMessage:
    return AIMessage(content=content, tool_calls=list(calls or []), usage_metadata=usage)


def _report_call(
    result: str, payload: dict[str, object], call_id: str = "report-1"
) -> dict[str, object]:
    return _call(
        REPORT_TOOL_NAME,
        {"result": result, "payload_json": json.dumps(payload)},
        call_id,
    )


def _deps(
    attempt: StepAttemptFacts,
    model: ScriptedModel,
    workspace: Path,
    tmp_path: Path,
    **overrides: Any,
) -> AgentStepDeps:
    return make_agent_step_deps(
        model=model,
        workspace=workspace,
        tmp_path=tmp_path,
        attempt=attempt,
        **overrides,
    )


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "work"
    root.mkdir()
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    return root


def _workflow(
    workflow_id: str,
    steps: dict[str, WorkflowStep],
    start: str,
    *,
    defaults_routes: dict[str, RouteTarget] | None = None,
) -> Workflow:
    return Workflow(
        id=workflow_id,
        model="sonnet",
        input=InputDecl(type="issue", label="agent:test"),
        ceiling=AttemptCeiling(cost_usd=20, effective_tokens=1000, tool_calls=10, wall_clock_minutes=5),
        start=start,
        defaults_routes=defaults_routes
        or {"error": RouteTarget(end="failed"), "limit-exceeded": RouteTarget(end="unfinished")},
        steps=steps,
    )


# --- STEP-1: fresh conversation per Step Execution -------------------------------


def test_second_step_opens_with_no_message_history(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-1: the second step's conversation carries no first-step history."""
    first = _agent_step("one", {"done": {"summary": "document"}})
    second = _agent_step("two", {"done": {"summary": "document"}})
    attempt = _facts()
    marker = "first-step-marker-4d2a"
    model = ScriptedModel(
        [
            _ai([_report_call("done", {"summary": "first writes " + marker})]),
            _ai([_report_call("done", {"summary": "second report"})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    run_agent_step(first, 1, deps, {})
    run_agent_step(second, 1, deps, {})
    assert len(model.invocations) == 2
    second_opening = " ".join(str(message.content) for message in model.invocations[1])
    assert marker not in second_opening


def test_workspace_carries_over_between_steps(workspace: Path, tmp_path: Path) -> None:
    """STEP-1: the shared workspace is the only implicit continuity."""
    first = _agent_step(
        "one", {"done": {}}, tools=("workspace-read", "workspace-write")
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "write_file",
                        {"path": "note.txt", "content": "from step one"},
                        "w1",
                    )
                ]
            ),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(first, 1, deps, {})
    assert outcome.status == "reported"
    assert (workspace / "note.txt").read_text(encoding="utf-8") == "from step one"


# --- STEP-2: instruction activation -----------------------------------------------


def test_instructions_activate_in_declared_order_verbatim(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-2: skill and prompt bodies open the conversation verbatim, in order."""
    skill_body = "# code-review\n\nSYNTHETIC SKILL BODY 8f3a."
    prompt_body = "SYNTHETIC PROMPT BODY c1d9."
    step = _agent_step(
        "review",
        {"reviewed": {"body": "document"}},
        tools=("workspace-read",),
        instructions=(
            Instruction(skill="code-review"),
            Instruction(prompt="prompts/review-policy.md"),
        ),
    )
    attempt = _facts()
    model = ScriptedModel([_ai([_report_call("reviewed", {"body": "findings"})])])
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        activation_registry=ActivationRegistry(bodies={"code-review": skill_body}),
        prompt_texts={"prompts/review-policy.md": prompt_body},
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    opening = list(model.invocations[0])
    texts = [str(message.content) for message in opening]
    skill_at = next(i for i, text in enumerate(texts) if skill_body in text)
    prompt_at = next(i for i, text in enumerate(texts) if prompt_body in text)
    assert skill_at < prompt_at


def test_activation_grants_no_tool_and_no_authority(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-2/STEP-13: activating `code-review` binds no tool and triggers nothing."""
    skill_body = "# code-review\n\nSYNTHETIC SKILL BODY."
    step = _agent_step(
        "review",
        {"reviewed": {"body": "document"}},
        tools=("workspace-read",),
        instructions=(Instruction(skill="code-review"),),
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai([_call(ACTIVATION_TOOL_NAME, {"skill": "code-review"}, "a1")]),
            _ai([_report_call("reviewed", {"body": "findings"})]),
        ]
    )
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        activation_registry=ActivationRegistry(bodies={"code-review": skill_body}),
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    first_bind = model.bind_history[0][1]
    assert ACTIVATION_TOOL_NAME in first_bind
    assert "report_review" not in first_bind
    assert "commit" not in " ".join(first_bind)


# --- STEP-3: tool groups -------------------------------------------------------------


def test_only_declared_groups_plus_always_present_are_bound(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-3: `workspace-read` binds readers plus report/activation/slice."""
    step = _agent_step("s", {"done": {}}, tools=("workspace-read",))
    attempt = _facts()
    model = ScriptedModel([_ai([_report_call("done", {})])])
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    names = model.bind_history[0][1]
    assert set(names) == {
        "read_file",
        "list_directory",
        "find_files",
        "search_text",
        "read_lines",
        "read_change",
        REPORT_TOOL_NAME,
        ACTIVATION_TOOL_NAME,
        SLICE_TOOL_NAME,
    }


def test_no_github_tool_is_ever_bound(workspace: Path, tmp_path: Path) -> None:
    """STEP-3: no label/comment/assignment/review tool exists in any group."""
    for groups in [
        ("workspace-read",),
        ("workspace-write",),
        ("shell",),
        ("tests",),
        ("subagents",),
        ("workspace-read", "workspace-write", "shell", "tests", "subagents"),
    ]:
        assert all(
            not any(
                marker in name
                for marker in ("label", "comment", "assign", "pull", "github")
                if marker != "comment" or name != SLICE_TOOL_NAME
            )
            or name in (REPORT_TOOL_NAME, ACTIVATION_TOOL_NAME, SLICE_TOOL_NAME)
            for name in bound_tool_names(
                _agent_step("s", {"done": {}}, tools=tuple(groups))
            )
            if name not in (REPORT_TOOL_NAME, ACTIVATION_TOOL_NAME, SLICE_TOOL_NAME)
        )
    step = _agent_step(
        "s",
        {"done": {}},
        tools=("workspace-read", "workspace-write", "shell", "tests", "subagents"),
    )
    assert "spawn_subagent" in bound_tool_names(step)


# --- STEP-4: the opening frame ----------------------------------------------------------


def test_opening_frame_has_header_input_inputs_and_contract(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-4: header, input as data, declared inputs and the result contract."""
    step = _agent_step(
        "process",
        {"done": {"summary": "document"}},
        tools=("workspace-read",),
        inputs=(InputRef(reference="preflight.facts"),),
    )
    attempt = _facts(title="Crash on boot", body="Traceback included.")
    model = ScriptedModel([_ai([_report_call("done", {"summary": "fixed"})])])
    deps = _deps(attempt, model, workspace, tmp_path)
    priors = {
        "preflight": PriorStepExecution(
            step_id="preflight", seq=1, result="ready", payload={"ready": True},
            summary={"changed_files": [], "commands": []},
        )
    }
    outcome = run_agent_step(step, 1, deps, priors)
    assert outcome.status == "reported"
    header = compose_attempt_header(attempt)
    assert "implement#7/1" in header
    assert "issue #7" in header
    assert "Acceptance Criteria" not in header
    assert "Seam Set" not in header
    opening = compose_step_opening(
        step, deps, {"preflight.facts": priors["preflight"].summary}
    )
    texts = "\n".join(str(message.content) for message in opening)
    assert "Crash on boot" in texts
    assert "data" in texts
    assert "preflight.facts" in texts
    assert "done" in texts and "summary" in texts
    assert "Acceptance Criteria" not in texts
    assert "Seam Set" not in texts


# --- STEP-5/STEP-6: bounded correction -----------------------------------------------


def test_malformed_reports_are_corrected_then_end_error(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-5: undeclared names and schema violations return tool errors."""
    step = _agent_step("s", {"done": {"count": "integer"}})
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai([_report_call("bogus", {})]),
            _ai([_report_call("done", {"count": "not-an-int"})]),
            _ai([_report_call("done", {"count": 3})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    assert outcome.result_name == "done"
    assert outcome.corrections == 2


def test_correction_budget_exhausted_ends_error(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-5: after the bounded corrections the Step Execution ends `error`."""
    step = _agent_step("s", {"done": {}})
    attempt = _facts()
    model = ScriptedModel(
        [_ai([_report_call("bogus", {})]) for _ in range(MAX_REPORT_CORRECTIONS + 1)]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert outcome.result_name is None
    assert outcome.payload is None


def test_responses_without_a_report_take_the_same_bounded_path(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-6: silent responses draw continuations, then end `error`."""
    step = _agent_step("s", {"done": {}})
    attempt = _facts()
    model = ScriptedModel([_ai([]) for _ in range(MAX_REPORT_CORRECTIONS + 2)])
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert outcome.result_name is None


def test_output_cap_truncation_takes_the_bounded_path(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """STEP-6: an output-cap truncation still goes through bounded correction.

    Unlike a response cut short by the context window (§9.6), a response
    truncated at the output cap is an ordinary response (§9.5): with no
    report it draws continuations, then ends `error`.
    """
    from coding_agent.provider.observed_identity import MODEL_RESPONSE_KIND

    step = _agent_step("s", {"done": {}})
    attempt = _facts()
    capped = [
        _ai([], usage=_usage(10, 5)).model_copy(
            update={"response_metadata": {"finish_reason": "max_tokens"}}
        )
        for _ in range(MAX_REPORT_CORRECTIONS + 2)
    ]
    model = ScriptedModel(capped)
    deps = _deps(attempt, model, workspace, tmp_path, ledger=ledger)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert outcome.result_name is None
    assert outcome.corrections == MAX_REPORT_CORRECTIONS
    assert len(model.invocations) == MAX_REPORT_CORRECTIONS + 1
    responses = [
        record.payload
        for record in ledger.records(attempt.attempt_id)
        if record.kind == MODEL_RESPONSE_KIND
    ]
    assert len(responses) == MAX_REPORT_CORRECTIONS + 1
    assert all(response.get("cut_short") == "output-cap" for response in responses)


# --- STEP-7: evidence-ref ------------------------------------------------------------


def test_evidence_ref_holds_only_for_a_pass_on_the_current_tree(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-7: unrun, failed and stale test ids are malformed reports."""
    schema: dict[str, dict[str, FieldType]] = {"done": {"criteria": "evidence-ref"}}
    step = _agent_step("s", schema)
    evidence = EvidenceStore()
    accepted, payload, errors = validate_step_report(
        step, "done", {"criteria": "pkg::test_ok"}, evidence=evidence, tree_id="tree-1"
    )
    assert accepted is None and errors
    evidence.record("pkg::test_bad", False, "tree-1")
    accepted, _, errors = validate_step_report(
        step, "done", {"criteria": "pkg::test_bad"}, evidence=evidence, tree_id="tree-1"
    )
    assert accepted is None and errors
    evidence.record("pkg::test_old", True, "tree-0")
    accepted, _, errors = validate_step_report(
        step, "done", {"criteria": "pkg::test_old"}, evidence=evidence, tree_id="tree-1"
    )
    assert accepted is None and errors
    evidence.record("pkg::test_ok", True, "tree-1")
    accepted, payload, errors = validate_step_report(
        step, "done", {"criteria": "pkg::test_ok"}, evidence=evidence, tree_id="tree-1"
    )
    assert (accepted, errors) == ("done", [])
    assert payload == {"criteria": "pkg::test_ok"}


def test_evidence_ref_failure_is_corrected_not_accepted(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-7: a report naming an unbacked test is returned, then corrected."""
    from coding_agent.profile.schema import Evidence, ProjectProfile, Toolchain
    from coding_agent.validate.runner import ExecutedCommand

    step = _agent_step(
        "s", {"done": {"criteria": "evidence-ref"}}, tools=("workspace-read", "tests")
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai([_report_call("done", {"criteria": "pkg::missing"})]),
            _ai([_call("test_targeted", {"path": "pkg::real"}, "t1")]),
            _ai([_report_call("done", {"criteria": "pkg::real"})]),
        ]
    )

    class _PassingRunner(FakeCommandRunner):
        def __init__(self) -> None:
            super().__init__(stdout="1 passed", exit_code=0)

        def run(
            self,
            command: str,
            *,
            cwd: Path,
            timeout_seconds: float | None = None,
        ) -> ExecutedCommand:
            marker = "--junit-xml="
            if marker in command:
                report = command.split(marker, 1)[1].split()[0]
                Path(report).parent.mkdir(parents=True, exist_ok=True)
                Path(report).write_text(
                    '<testsuite><testcase classname="pkg" name="real"/>'
                    "</testsuite>",
                    encoding="utf-8",
                )
            return super().run(command, cwd=cwd, timeout_seconds=timeout_seconds)

    profile = ProjectProfile(
        schema=2,
        language="python",
        working_directory=".",
        toolchain=Toolchain(runtime="python", version="3.13", package_manager="uv"),
        bootstrap="true",
        test_all="true",
        test_targeted="run {path} --junit-xml={evidence_dir}/targeted.xml",
        evidence=Evidence(
            format="junit-xml",
            test_all="{evidence_dir}/all.xml",
            test_targeted="{evidence_dir}/targeted.xml",
        ),
        checks=(),
        services=(),
    )
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir(parents=True, exist_ok=True)
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        profile=profile,
        runner=_PassingRunner(),
        evidence_dir=evidence_dir,
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    assert outcome.payload == {"criteria": "pkg::real"}
    assert outcome.corrections == 1


# --- STEP-8: Step Artifacts ------------------------------------------------------------


def test_document_fields_become_named_immutable_redacted_artifacts(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-8: `document` fields land outside the tree, redacted and immutable."""
    step = _agent_step("process", {"done": {"summary": "document", "n": "integer"}})
    attempt = _facts()
    model = ScriptedModel(
        [_ai([_report_call("done", {"summary": f"plan with {SECRET}", "n": 1})])]
    )
    archive = tmp_path / "archive"
    deps = _deps(
        attempt, model, workspace, tmp_path,
        archive_dir=archive, redactions={"TOKEN": SECRET},
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    assert set(outcome.artifacts) == {"summary"}
    artifact = Path(outcome.artifacts["summary"])
    assert archive in artifact.parents
    assert workspace not in artifact.parents
    assert SECRET not in artifact.read_text(encoding="utf-8")
    assert outcome.payload is not None
    again = store_step_artifacts(
        step_id="process", seq=1, result_name="done",
        payload={"summary": outcome.payload["summary"], "n": 1},
        schema=step.agent.results["done"] if step.agent else {},
        archive_dir=archive, redactions={"TOKEN": SECRET},
    )
    assert again == outcome.artifacts


# --- STEP-9: endings without a result -----------------------------------------------------


def test_error_endings_keep_facts_but_hold_no_result_or_artifact(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-9: `error` keeps Transcript/evidence/footprint/usage, rolls nothing back."""
    step = _agent_step("s", {"done": {"summary": "document"}})
    attempt = _facts()
    (workspace / "keep.txt").write_text("stays\n", encoding="utf-8")
    model = ScriptedModel(
        [_ai([_report_call("bogus", {})]) for _ in range(MAX_REPORT_CORRECTIONS + 1)]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert outcome.result_name is None
    assert outcome.payload is None
    assert outcome.artifacts == {}
    assert set(outcome.summary) >= {
        "changed_files", "commands", "evidence", "spend",
    }
    assert "Transcript" not in json.dumps(outcome.summary)
    assert (workspace / "keep.txt").read_text(encoding="utf-8") == "stays\n"


# --- STEP-11: inputs --------------------------------------------------------------------------


def test_inputs_read_the_latest_execution_and_absent_optionals(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-11: latest wins; absent optionals are stated absent."""
    step = _agent_step(
        "consumer",
        {"done": {}},
        inputs=(
            InputRef(reference="process.done.summary"),
            InputRef(reference="never.facts", optional=True),
        ),
    )
    priors = {
        "process": PriorStepExecution(
            step_id="process", seq=2, result="done",
            payload={"summary": "second"},
            summary={"changed_files": []},
        )
    }
    resolved, missing = resolve_step_inputs(step, priors)
    assert missing is None
    assert resolved["process.done.summary"] == "second"
    assert resolved["never.facts"] is None


def test_missing_required_input_ends_error_without_a_model_call(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-11: a required input missing at run time ends `error` silently."""
    step = _agent_step(
        "consumer", {"done": {}}, inputs=(InputRef(reference="process.done.summary"),)
    )
    attempt = _facts()
    model = ScriptedModel([_ai([_report_call("done", {})])])
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert "process.done.summary" in outcome.detail
    assert model.invocations == []


# --- STEP-12: the Execution Summary -------------------------------------------------------


def test_facts_input_after_limit_exceeded_carries_the_summary() -> None:
    """STEP-12: `<step>.facts` exists with files/commands/evidence/limit/spend."""
    step = _agent_step("b", {"done": {}}, inputs=(InputRef(reference="a.facts"),))
    priors = {
        "a": PriorStepExecution(
            step_id="a",
            seq=1,
            result="limit-exceeded",
            payload=None,
            summary={
                "changed_files": ["x.py"],
                "commands": [{"command": "run_command true", "result": "ok"}],
                "evidence": {"pkg::t": {"passed": True}},
                "limit": {"scope": "step", "reason": "context-threshold"},
                "spend": {"model_calls": 2},
            },
        )
    }
    resolved, missing = resolve_step_inputs(step, priors)
    assert missing is None
    summary = resolved["a.facts"]
    assert isinstance(summary, dict)
    assert set(summary) >= {
        "changed_files", "commands", "evidence", "limit", "spend",
    }
    assert "Transcript" not in json.dumps(summary)


# --- STEP-13: Sub-agents without review attribution --------------------------------------


def test_subagents_run_read_only_and_count_against_the_step(
    workspace: Path, tmp_path: Path, ledger: RunLedger
) -> None:
    """STEP-13: a spawn group runs read-only; spend counts; no review is attributed."""
    from coding_agent.runtime.graph.subagent import SUBAGENT_TOOL_NAMES

    step = _agent_step(
        "review",
        {"reviewed": {"body": "document"}},
        tools=("workspace-read", "subagents"),
        instructions=(Instruction(skill="code-review"),),
    )
    attempt = _facts()
    from support.scripted_model import ScriptedModel as _SM

    assert SUBAGENT_TOOL_NAMES == frozenset(
        {
            "read_file",
            "list_directory",
            "find_files",
            "search_text",
            "read_lines",
            "read_result_slice",
            "read_change",
            "report_subagent",
        }
    )

    model = _SM(
        [
            _ai(
                [
                    _call(ACTIVATION_TOOL_NAME, {"skill": "code-review"}, "a1"),
                    _call(
                        "spawn_subagent",
                        {"description": "check diff", "instructions": "read the diff"},
                        "s1",
                    ),
                ]
            ),
            _ai(
                [
                    _call(
                        "report_subagent",
                        {"report": "Sub-agent report body."},
                        "sub-1",
                    )
                ]
            ),
            _ai([_report_call("reviewed", {"body": "review notes"})]),
        ]
    )
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        activation_registry=ActivationRegistry(
            bodies={"code-review": "# code-review\n\nBody."}
        ),
        ledger=ledger,
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    queued_payloads: list[dict[str, object]] = []
    ended_payloads: list[dict[str, object]] = []
    for event in outcome.events:
        if event["kind"] not in ("subagent_queued", "subagent_ended"):
            continue
        payload = event.get("payload")
        assert isinstance(payload, dict)
        if event["kind"] == "subagent_queued":
            queued_payloads.append(dict(payload))
        else:
            ended_payloads.append(dict(payload))
    assert [payload["call_id"] for payload in queued_payloads] == ["s1"]
    assert queued_payloads[0]["description"] == "check diff"
    assert len(ended_payloads) == 1
    assert ended_payloads[0]["reported"] is True
    tool_calls = outcome.usage["tool_calls"]
    assert isinstance(tool_calls, int) and tool_calls >= 1
    kinds = [event["kind"] for event in outcome.events]
    assert kinds == [
        "model_response",
        "subagent_queued",
        "subagent_started",
        "model_response",
        "subagent_ended",
        "model_response",
    ]
    assert ledger.list_step_effects(attempt.attempt_id) == ()


def test_subagent_spawn_validation_errors_start_nothing(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-13: an invalid spawn call is refused with no Sub-agent event."""
    step = _agent_step(
        "s", {"done": {}}, tools=("workspace-read", "subagents")
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "spawn_subagent",
                        {"description": "", "instructions": "do it"},
                        "s1",
                    )
                ]
            ),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    kinds = [event["kind"] for event in outcome.events]
    assert kinds == ["model_response", "model_response"]
    assert not any(str(kind).startswith("subagent_") for kind in kinds)


# --- STEP-14: context threshold ----------------------------------------------------------------


def _calibrated_window(
    step: WorkflowStep, deps: AgentStepDeps, slack: int = 400, anchor: int | None = None
) -> ContextWindowConfig:
    """A window whose usable threshold the opening fits but the opening plus
    one padded turn exceeds (§9.9): the first request is sent, the second
    would cross. With ``anchor=None`` no response reports usage, so the
    Conversation Context stays estimated. With ``anchor`` (the first response
    reports ``anchor`` input tokens) the usable value sits one slack turn
    above the anchor, so the anchored context that follows crosses it."""
    from coding_agent.runtime.graph.agent_step import build_agent_step_tools

    tools = build_agent_step_tools(step, deps)
    opening = compose_step_opening(step, deps, {})
    if anchor is None:
        usable = estimate_context_tokens(list(opening), [], list(tools)) + slack
    else:
        usable = anchor + 500
    window = ContextWindowConfig(
        threshold_tokens=usable + 1_000 + 2_000,
        safety_margin_tokens=1_000,
        request_overhead_tokens=2_000,
    )
    assert window.usable_threshold == usable
    return window


def _usage(input_tokens: int, output_tokens: int) -> dict[str, object]:
    """Complete provider usage for one scripted response."""
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }


_BIG = "p" * 4000


def _big_tool_call(call_id: str = "big-1") -> dict[str, object]:
    return _call("read_file", {"path": "README.md"}, call_id)


def test_context_threshold_ends_limit_exceeded(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-14: the next request over the Usable Threshold is never sent.

    The Step Execution ends ``limit-exceeded`` with the ``context-threshold``
    fact, routed by the Workflow like any other limit; the crossing
    Conversation Context and the Usable Threshold reach the limit fact, the
    Execution Summary and a ``context_threshold`` Run Ledger event.
    """
    step = _agent_step("s", {"done": {}})
    model = ScriptedModel(
        [
            _ai([_big_tool_call()], content=_BIG),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(_facts(), model, workspace, tmp_path)
    window = _calibrated_window(step, deps)
    deps.context_window = window
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "limit-exceeded"
    assert outcome.result_name is None
    assert len(model.invocations) == 1
    fact = outcome.limit_fact
    assert fact is not None
    assert fact["scope"] == "step"
    assert fact["reason"] == "context-threshold"
    assert fact["usable_threshold"] == window.usable_threshold
    crossing = fact["conversation_context"]
    assert isinstance(crossing, dict)
    assert crossing["basis"] == "estimated"
    assert crossing["value"] > window.usable_threshold
    assert outcome.summary["limit"] == fact
    assert "snapshot_digest" not in outcome.summary
    assert "handoffs" not in outcome.usage
    events = [e for e in outcome.events if e["kind"] == "context_threshold"]
    assert len(events) == 1
    assert events[0]["payload"] == {
        "conversation_context": crossing,
        "usable_threshold": window.usable_threshold,
    }


def test_context_threshold_compares_the_anchored_context(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-14: a measured response anchors the compared value (ADR 0031)."""
    step = _agent_step("s", {"done": {}})
    model = ScriptedModel(
        [
            _ai([_big_tool_call()], content=_BIG, usage=_usage(40_000, 100)),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(_facts(), model, workspace, tmp_path)
    window = _calibrated_window(step, deps, anchor=40_000)
    deps.context_window = window
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "limit-exceeded"
    assert len(model.invocations) == 1
    assert outcome.limit_fact is not None
    crossing = outcome.limit_fact["conversation_context"]
    assert isinstance(crossing, dict)
    assert crossing["basis"] == "anchored"
    assert crossing["anchor_input_tokens"] == 40_000
    assert crossing["value"] > window.usable_threshold


def test_prefix_that_cannot_fit_refuses_before_any_model_work(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-14/§9.9: an over-large Pinned Prefix ends `error` with no model call."""
    step = _agent_step("s", {"done": {}})
    attempt = _facts()
    model = ScriptedModel([_ai([_report_call("done", {})])])
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        context_window=ContextWindowConfig(threshold_tokens=2_001),
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert model.invocations == []


# --- STEP-16: one Pinned Model ---------------------------------------------------------------


def test_every_request_uses_the_one_pinned_model(
    workspace: Path, tmp_path: Path
) -> None:
    """STEP-16: main and Sub-agent requests share one model object."""
    step = _agent_step(
        "s", {"done": {}}, tools=("workspace-read", "subagents")
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "spawn_subagent",
                        {"description": "look", "instructions": "read files"},
                        "s1",
                    )
                ]
            ),
            _ai(
                [
                    _call(
                        "report_subagent",
                        {"report": "looked"},
                        "sub-1",
                    )
                ]
            ),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        context_window=None,
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    assert len(model.invocations) == 3, "the one model answered every request"


# --- Graph integration: error routing and Execution Summary facts -----------------------


def test_graph_routes_agent_error_and_records_facts(
    ledger: RunLedger, workspace: Path, tmp_path: Path
) -> None:
    """§8.4/§9.6: the router follows the Step Result name; ends record facts."""
    bad = _agent_step("s", {"done": {}})
    attempt = _facts(attempt_id="w#1/1", workflow_id="w")
    model = ScriptedModel(
        [_ai([_report_call("bogus", {})]) for _ in range(MAX_REPORT_CORRECTIONS + 1)]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    workflow = _workflow(
        "w",
        {"s": bad},
        "s",
        defaults_routes={
            "done": RouteTarget(end="completed"),
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
    )
    result = run_workflow(
        workflow=workflow,
        attempt_id="w#1/1",
        ledger=ledger,
        step_executor=ProductionStepExecutor(agent_deps=deps),
    )
    assert result.outcome == "failed"
    executions = ledger.list_step_executions("w#1/1")
    assert [(record.step_id, record.seq, record.result) for record in executions] == [
        ("s", 1, "error")
    ]
    assert executions[0].payload is None
    assert executions[0].facts is not None
    assert set(executions[0].facts) >= {"changed_files", "commands", "spend"}


def test_graph_routes_reported_result_and_reads_latest_inputs(
    ledger: RunLedger, workspace: Path, tmp_path: Path
) -> None:
    """STEP-11 at the graph level: the consumer reads the latest execution."""
    first = _agent_step(
        "process",
        {"done": {"summary": "document"}},
        routes={"done": RouteTarget(step="consumer")},
    )
    second = _agent_step(
        "consumer",
        {"done": {}},
        inputs=(InputRef(reference="process.done.summary"),),
        routes={"done": RouteTarget(end="completed")},
    )
    attempt = _facts(attempt_id="w#2/1", workflow_id="w")
    model = ScriptedModel(
        [
            _ai([_report_call("done", {"summary": "the summary"})]),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    workflow = _workflow(
        "w",
        {"process": first, "consumer": second},
        "process",
        defaults_routes={
            "done": RouteTarget(end="completed"),
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
    )
    result = run_workflow(
        workflow=workflow,
        attempt_id="w#2/1",
        ledger=ledger,
        step_executor=ProductionStepExecutor(agent_deps=deps),
    )
    assert result.outcome == "completed"
    executions = ledger.list_step_executions("w#2/1")
    assert [record.step_id for record in executions] == ["process", "consumer"]
    assert executions[0].payload == {"summary": "the summary"}


# --- Code-review follow-ups (§9.7/§9.8/§9.9/§13.3) --------------------------------------


def test_subagent_events_carry_attempt_step_and_call_ids(
    ledger: RunLedger, workspace: Path, tmp_path: Path
) -> None:
    """§9.8: queued/started/ended carry the Attempt id, Step Execution, call id."""
    step = _agent_step("s", {"done": {}}, tools=("workspace-read", "subagents"))
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "spawn_subagent",
                        {"description": "look", "instructions": "read files"},
                        "s1",
                    )
                ]
            ),
            _ai(
                [
                    _call(
                        "report_subagent",
                        {"report": "looked"},
                        "sub-1",
                    )
                ]
            ),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(
        attempt,
        model,
        workspace,
        tmp_path,
        ledger=ledger,
    )
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    kinds = [event["kind"] for event in outcome.events]
    assert kinds == [
        "model_response",
        "subagent_queued",
        "subagent_started",
        "model_response",
        "subagent_ended",
        "model_response",
    ]
    for event in outcome.events:
        payload = event["payload"]
        assert isinstance(payload, dict)
        assert payload["attempt_id"] == attempt.attempt_id
        assert payload["step_id"] == "s"
        assert payload["seq"] == 1
        if str(event["kind"]).startswith("subagent_"):
            assert payload["call_id"] == "s1"


def test_summary_cap_trims_evidence_when_still_over_cap() -> None:
    """§9.7: the size cap trims evidence entries once commands/files are gone."""
    from coding_agent.runtime.graph.agent_step import EXECUTION_SUMMARY_CAP_BYTES

    evidence = {
        f"pkg::test-{index}": {
            "passed": True,
            "tree": "tree-1",
            "note": "y" * 200,
        }
        for index in range(200)
    }
    summary = compose_execution_summary(
        changed_files=[],
        commands=[],
        evidence=evidence,
        limit=None,
        spend={"model_calls": 1, "tool_calls": 0},
        redactions=None,
    )
    assert summary.get("truncated") is True
    encoded = json.dumps(summary, sort_keys=True, separators=(",", ":"))
    assert len(encoded.encode("utf-8")) <= EXECUTION_SUMMARY_CAP_BYTES


def _records(path: Path) -> list[dict[str, Any]]:
    """The live Transcript records at ``path`` in file order."""
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _record_tool_calls(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Tool calls of a live Transcript ``response`` record, typed for mypy."""
    message = record.get("message", {})
    if not isinstance(message, dict):
        return []
    tool_calls = message.get("tool_calls", [])
    if not isinstance(tool_calls, list):
        return []
    return [call for call in tool_calls if isinstance(call, dict)]


def _record_seqs(records: list[dict[str, Any]]) -> list[int]:
    """Integer ``seq`` values of live Transcript records, in file order."""
    seqs: list[int] = []
    for record in records:
        seq = record.get("seq")
        assert isinstance(seq, int)
        seqs.append(seq)
    return seqs


def test_live_transcript_written_while_step_runs(
    workspace: Path, tmp_path: Path
) -> None:
    """§13.3: the archive Transcript gains the spawning response mid-step."""
    step = _agent_step(
        "s", {"done": {}}, tools=("workspace-read", "subagents")
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "spawn_subagent",
                        {"description": "check diff", "instructions": "read"},
                        "s1",
                    )
                ],
                content="spawning",
            ),
            _ai(
                [
                    _call(
                        "report_subagent",
                        {"report": "Sub-agent report body."},
                        "sub-1",
                    )
                ]
            ),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    # The member executes between model calls: the spawning response was
    # already in the archive Transcript before the member ran, so the
    # member's conversation follows it in file order.
    assert deps.archive_dir is not None
    records = _records(deps.archive_dir / "transcript.jsonl")
    assert {record["conversation"] for record in records} == {
        "step/s/1",
        "subagent:s1",
    }
    spawning = [
        record
        for record in records
        if record.get("kind") == "response"
        and record.get("conversation") == "step/s/1"
        and any(
            call.get("name") == "spawn_subagent"
            and call.get("id") == "s1"
            and isinstance(call.get("args"), dict)
            for call in _record_tool_calls(record)
        )
    ]
    assert len(spawning) == 1
    assert records.index(spawning[0]) < next(
        index
        for index, record in enumerate(records)
        if record.get("conversation") == "subagent:s1"
    )
    seqs = _record_seqs(records)
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert all(record["at"] for record in records)


def test_live_transcript_execution_labels_and_subagent(
    workspace: Path, tmp_path: Path
) -> None:
    """§13.3: executions, Sub-agents share one file sequence, never ``caller``."""
    step = _agent_step(
        "s", {"done": {}}, tools=("workspace-read", "subagents")
    )
    attempt = _facts()
    model = ScriptedModel(
        [
            _ai(
                [
                    _call(
                        "spawn_subagent",
                        {"description": "check diff", "instructions": "read"},
                        "s1",
                    )
                ],
                content="spawning",
            ),
            _ai(
                [_call("report_subagent", {"report": "sub findings"}, "subrep-1")],
                content="reporting",
            ),
            _ai([_report_call("done", {})]),
            _ai([_report_call("done", {})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    first = run_agent_step(step, 1, deps, {})
    assert first.status == "reported"
    second = run_agent_step(step, 2, deps, {})
    assert second.status == "reported"
    assert deps.archive_dir is not None
    records = _records(deps.archive_dir / "transcript.jsonl")
    conversations = {record["conversation"] for record in records}
    assert conversations == {"step/s/1", "subagent:s1", "step/s/2"}
    assert not any(
        record["conversation"] == "caller" for record in records
    )
    seqs = _record_seqs(records)
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert all(record["at"] for record in records)
    subagent_requests = [
        record
        for record in records
        if record.get("kind") == "request"
        and record.get("conversation") == "subagent:s1"
    ]
    assert subagent_requests
    assert subagent_requests[0].get("description") == "check diff"
    step_responses = [
        record
        for record in records
        if record.get("kind") == "response"
        and record.get("conversation") == "step/s/1"
    ]
    assert any(
        any(
            call.get("name") == "spawn_subagent"
            and call.get("id") == "s1"
            and isinstance(call.get("args"), dict)
            for call in _record_tool_calls(record)
        )
        for record in step_responses
    )
    assert any(
        record.get("conversation") == "step/s/2"
        and record.get("kind") == "response"
        for record in records
    )
# --- STEP-5/STEP-9: Step Result contract and list-item diagnostics (issue #772) ---


def test_list_field_contract_describes_json_array_shape() -> None:
    """STEP-9.2: a `{list: evidence-ref}` field reads as a JSON array, not DSL."""
    step = _agent_step(
        "s",
        {
            "done": {
                "criteria": ListType(item="evidence-ref"),
                "summary": "document",
                "mode": EnumType(values=("a", "b")),
            }
        },
    )
    contract = compose_result_contract(step)
    assert "{list:" not in contract
    assert "{enum" not in contract
    assert "criteria: JSON array of test identifier strings" in contract
    assert '["tests/test_x.py", "tests/test_y.py::test_z"]' in contract
    assert "summary: non-blank string (document text)" in contract
    assert 'mode: one of "a", "b"' in contract


def test_list_item_object_names_index_and_types() -> None:
    """STEP-5: an object list item names its index and both shapes."""
    step = _agent_step("s", {"done": {"criteria": ListType(item="evidence-ref")}})
    accepted, _, errors = validate_step_report(
        step,
        "done",
        {"criteria": [{"evidence-ref": "tests/test_x.py", "list": "tests/test_y.py"}]},
        evidence=EvidenceStore(),
        tree_id="tree-1",
    )
    assert accepted is None
    assert len(errors) == 1
    message = errors[0]
    assert "list item 0" in message
    assert "test identifier string" in message
    assert "object" in message
    assert '"evidence-ref"' in message and '"list"' in message


def test_list_item_blank_string_names_index() -> None:
    """STEP-5: a blank list item names its index and the expected shape."""
    step = _agent_step("s", {"done": {"criteria": ListType(item="evidence-ref")}})
    accepted, _, errors = validate_step_report(
        step,
        "done",
        {"criteria": ["   "]},
        evidence=EvidenceStore(),
        tree_id="tree-1",
    )
    assert accepted is None
    assert len(errors) == 1
    message = errors[0]
    assert "list item 0" in message
    assert "test identifier" in message
    assert "blank string" in message


def test_list_evidence_ref_items_checked_against_store() -> None:
    """STEP-7/STEP-9.5: `{list: evidence-ref}` items hold only on this tree."""
    step = _agent_step("s", {"done": {"criteria": ListType(item="evidence-ref")}})
    evidence = EvidenceStore()
    evidence.record("tests/test_ok.py", True, "tree-1")
    accepted, _, errors = validate_step_report(
        step,
        "done",
        {"criteria": ["tests/test_ok.py", "tests/test_missing.py"]},
        evidence=evidence,
        tree_id="tree-1",
    )
    assert accepted is None
    assert len(errors) == 1
    assert "list item 1" in errors[0]
    assert "tests/test_missing.py" in errors[0]
    accepted, payload, errors = validate_step_report(
        step,
        "done",
        {"criteria": ["tests/test_ok.py"]},
        evidence=evidence,
        tree_id="tree-1",
    )
    assert (accepted, errors) == ("done", [])
    assert payload == {"criteria": ["tests/test_ok.py"]}


def test_trusted_document_report_limit_boundary_and_excess() -> None:
    step = _agent_step("s", {"done": {"brief": "trusted-document"}})
    accepted, _, errors = validate_step_report(
        step,
        "done",
        {"brief": "x" * 8001},
        evidence=EvidenceStore(),
        tree_id="tree-1",
    )
    assert accepted is None
    assert len(errors) == 1
    assert "'brief'" in errors[0]
    assert "8001" in errors[0]
    assert "8000" in errors[0]
    assert "by 1" in errors[0] or "excess" in errors[0]

    accepted, payload, errors = validate_step_report(
        step,
        "done",
        {"brief": "  " + "x" * 8000 + "\n"},
        evidence=EvidenceStore(),
        tree_id="tree-1",
    )
    assert (accepted, errors) == ("done", [])
    assert payload is not None


def test_trusted_document_report_counts_unicode_and_disclaimer() -> None:
    step = _agent_step("s", {"done": {"brief": "trusted-document"}})
    text = "*Drafted by AI.*\n" + "é" * 7988
    # 17 disclaimer chars (incl. newline) + 7988 = 8005 stripped characters.
    accepted, _, errors = validate_step_report(
        step,
        "done",
        {"brief": text},
        evidence=EvidenceStore(),
        tree_id="tree-1",
        trusted_comment_max_chars=8000,
    )
    assert accepted is None
    assert "8005" in errors[0]


def test_trusted_document_contract_shows_limit_only_on_trusted_fields() -> None:
    step = _agent_step(
        "s",
        {
            "done": {
                "brief": "trusted-document",
                "summary": "document",
                "notes": ListType(item="trusted-document"),
            }
        },
    )
    contract = compose_result_contract(step, trusted_comment_max_chars=12000)
    assert "12000" in contract
    assert "including any disclaimer text" in contract
    assert "runtime footer excluded" in contract
    # The plain document field keeps its unchanged wording.
    assert "summary: non-blank string (document text)" in contract


def test_trusted_document_over_limit_asks_to_shorten_then_exhausts(
    workspace: Path, tmp_path: Path
) -> None:
    from dataclasses import replace

    step = _agent_step("s", {"done": {"brief": "trusted-document"}})
    attempt = replace(_facts(), trusted_comment_max_chars=10)
    model = ScriptedModel(
        [_ai([_report_call("done", {"brief": "x" * 20})]) for _ in range(10)]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "error"
    assert outcome.payload is None


def test_trusted_document_shortened_retry_is_accepted(
    workspace: Path, tmp_path: Path
) -> None:
    from dataclasses import replace

    step = _agent_step("s", {"done": {"brief": "trusted-document"}})
    attempt = replace(_facts(), trusted_comment_max_chars=10)
    model = ScriptedModel(
        [
            _ai([_report_call("done", {"brief": "x" * 20})]),
            _ai([_report_call("done", {"brief": "short"})]),
        ]
    )
    deps = _deps(attempt, model, workspace, tmp_path)
    outcome = run_agent_step(step, 1, deps, {})
    assert outcome.status == "reported"
    assert outcome.payload == {"brief": "short"}
    assert outcome.corrections == 1
