"""One `agent` Workflow Step's execution: conversation, tools and report.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §9 (one
conversation per Step Execution, the opening frame, instructions, tool
groups, the named Step Result report with payload validation and bounded
correction, Step Artifacts, inputs and the Execution Summary, Sub-agents
without review attribution, the context threshold and the workspace).

Slice S4 of ``docs/plan/step-workflow-implementation-plan.md``. Reuses the
loop shape of ``runtime/graph/step.py``, skill bodies from
``skillbundle/activation.py``, file tools from ``runtime/toolset.py``, the
Execution Footprint, the Ref Guard, ``conversation_context`` and ``subagent``.

Matrix row ids: STEP-1 … STEP-14, STEP-16.

The graph node (``runtime/graph/workflow_graph.py``) opens the Step
Execution, calls :func:`run_agent_step` with the injected
:class:`AgentStepDeps`, and commits the end before the router runs. A Step
Execution ending ``error`` or ``limit-exceeded`` carries no Step Result and
no Step Artifact; its execution facts are kept and the workspace is never
rolled back.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool

if TYPE_CHECKING:
    pass

from coding_agent.provider.observed_identity import (
    PinViolation,
)
from coding_agent.provider.pin_witness import PinWitness
from coding_agent.runtime.conversation_context import (
    ConversationContext,
    ConversationContextState,
    measure_conversation_context,
)
from coding_agent.runtime.exchange import ExchangeUnit
from coding_agent.runtime.graph.advisor import (
    ASK_ADVISOR_TOOL,
    validate_advisor_args,
)
from coding_agent.runtime.graph.agent_model_request import (
    _flush_attempt_usage,
    _hard_usable_for,
    _soft_usable_for,
    request_model_response,
)
from coding_agent.runtime.graph.step_advisor import (
    _run_advisor_call,
)
from coding_agent.runtime.graph.step_deps import (
    AgentStepDeps,
    AgentStepOutcome,
    EvidenceStore,
    InheritedConversation,
    PriorStepExecution,
    ShutdownRequested,
    StepAttemptFacts,
    StepLimits,
    StepModelAccess,
    StepRecording,
    StepWorkspace,
)
from coding_agent.runtime.graph.step_opening import (
    comments_block_for,
    compose_attempt_header,
    compose_inherited_opening,
    compose_result_contract,
    compose_step_opening,
    instruction_texts,
    resolve_step_inputs,
)
from coding_agent.runtime.graph.step_report import (
    validate_step_report,
)
from coding_agent.runtime.graph.step_tally import (
    EXECUTION_SUMMARY_CAP_BYTES,
    ExecutionTally,
    _meter_usage_dict,
    compose_execution_summary,
    store_step_artifacts,
)
from coding_agent.runtime.graph.step_tools import (
    ACTIVATION_TOOL_NAME,
    REPORT_TOOL_NAME,
    SLICE_TOOL_NAME,
    SPAWN_TOOL_NAME,
    _step_command_runner,
    bound_tool_names,
    build_agent_step_tools,
)
from coding_agent.runtime.graph.subagent_member import SubagentMember
from coding_agent.runtime.graph.tool_call_turn import execute_tool_call
from coding_agent.runtime.redaction import (
    SecretRegistry,
    registry_from,
)
from coding_agent.runtime.result_capping import (
    DEFAULT_RESULT_CAP_LIMIT,
)
from coding_agent.runtime.step_limits import (
    LimitFact,
)
from coding_agent.runtime.transcript import (
    fork_conversation,
    work_conversation,
)
from coding_agent.workflow.schema import (
    WorkflowStep,
)

__all__ = [
    "ACTIVATION_TOOL_NAME",
    "EXECUTION_SUMMARY_CAP_BYTES",
    "MAX_AGENT_ITERATIONS",
    "MAX_REPORT_CORRECTIONS",
    "REPORT_TOOL_NAME",
    "SLICE_TOOL_NAME",
    "SPAWN_TOOL_NAME",
    "TOOL_LOOP_BACKSTOP_SLACK",
    "AgentStepDeps",
    "AgentStepOutcome",
    "EvidenceStore",
    "ExecutionTally",
    "InheritedConversation",
    "PriorStepExecution",
    "ShutdownRequested",
    "StepAttemptFacts",
    "StepLimits",
    "StepModelAccess",
    "StepRecording",
    "StepWorkspace",
    "_meter_usage_dict",
    "_run_advisor_call",
    "_step_command_runner",
    "bound_tool_names",
    "build_agent_step_tools",
    "comments_block_for",
    "compose_attempt_header",
    "compose_execution_summary",
    "compose_result_contract",
    "compose_step_opening",
    "instruction_texts",
    "resolve_step_inputs",
    "run_agent_step",
    "store_step_artifacts",
    "tool_loop_backstop",
    "validate_step_report",
]


MAX_REPORT_CORRECTIONS = 3
"""Bounded correction: malformed reports and report-less responses (§9.5).

The model gets this many corrections back as tool errors or continuations;
the next offense after the budget is spent ends the Step Execution
``error``.
"""


MAX_AGENT_ITERATIONS = 200
"""Unbound fallback for the tool-loop backstop (a runtime defect guard,
never a budget: reaching it ends the Step Execution ``error``).

Used only where no budgets are bound (unit-test seams). Where budgets are
bound the backstop is derived per Step Execution by :func:`tool_loop_backstop`
from the configured limits, in the same terms as the graph
``recursion_limit`` (§8.4: derived from the configured bounds, only a
backstop). The value stays generous on purpose: the configured meters and the
bounded correction count end the step first.
"""


TOOL_LOOP_BACKSTOP_SLACK = 5
"""Constant slack inside the derived tool-loop backstop (§11.1).

Covers the final report turn and any off-by-one between the room read at
Step Execution open and the spend settled per response, so the backstop can
fire only on a runtime defect, never on legitimate metered work.
"""


def tool_loop_backstop(remaining_tool_calls: int) -> int:
    """The tool-loop backstop for a Step Execution with this tool-call room.

    Pure derivation (§11.1): ``remaining_tool_calls`` is the step's remaining
    billable tool-call room — the minimum over its Step Allowance, the Work
    Pool or reserve, and the Attempt Ceiling — read at Step Execution open.
    Room only shrinks during a Step Execution, so the opening read is a valid
    upper bound. Every loop iteration then charges at least one billable tool
    call, uses a report correction, or returns, so the configured meters and
    ``MAX_REPORT_CORRECTIONS`` always end the step first.
    """
    return (
        max(0, remaining_tool_calls)
        + MAX_REPORT_CORRECTIONS
        + 1
        + TOOL_LOOP_BACKSTOP_SLACK
    )


def _threshold_outcome_for(
    tally: ExecutionTally,
    step: WorkflowStep,
    deps: AgentStepDeps,
    context: ConversationContext,
    *,
    opening: bool = False,
) -> AgentStepOutcome | None:
    """The threshold outcome for one compared request, if it crosses (§3).

    On an opted-in step the step's Hard Usable Threshold replaces the Pinned
    Model's Context Threshold guard, and the Soft Usable Threshold — where
    the policy configures ``soft-tokens`` — sits strictly below it. The
    hard guard is evaluated first: a request strictly over the hard bound
    selects the Hard Handoff even where it also crosses the soft bound; a
    request at or below hard but strictly over soft selects the soft
    continuation to the Reserved receiver. Equality passes at each bound.
    On other steps the pin guard applies — an opening that never fit ends
    ``prefix_too_large`` (``error``), while a later request that outgrows
    the conversation ends ``limit-exceeded``. Returns ``None`` where the
    request passes.
    """
    from coding_agent.runtime.context_budget import threshold_outcome

    hard_usable = _hard_usable_for(step, deps.limits)
    if hard_usable is not None:
        soft_usable = _soft_usable_for(step, deps.limits)
        outcome = threshold_outcome(
            context.value,
            hard_usable=hard_usable,
            soft_usable=soft_usable,
            pin_usable=None,
        )
        if outcome == "hard":
            return tally.hard_context_threshold(context, hard_usable)
        if outcome == "soft":
            assert soft_usable is not None
            return tally.soft_context_threshold(context, soft_usable)
        return None
    usable_threshold = (
        deps.context_window.usable_threshold if deps.context_window is not None else None
    )
    outcome = threshold_outcome(
        context.value,
        hard_usable=None,
        soft_usable=None,
        pin_usable=usable_threshold,
    )
    if outcome is not None:
        assert usable_threshold is not None
        if opening:
            return tally.prefix_too_large()
        return tally.context_threshold(context, usable_threshold)
    return None


def _main_estimate(
    deps: AgentStepDeps,
    step_id: str,
    seq: int,
    messages: Sequence[BaseMessage],
    tools: Sequence[BaseTool],
    state: ConversationContextState,
) -> ConversationContext:
    """The main conversation's next-request Context, recorded for the snapshot.

    The same Conversation Context the threshold guard compares against its
    Usable Threshold — the step's Hard Usable Threshold where the step
    carries its own ``context-thresholds`` policy, else the Pinned Model's:
    anchored on the last measured response where there is
    one, else the whole-request estimate. Recording it here keeps the
    published ``context_used`` exactly the value the loop decided on.
    Sub-agent admissions never pass through here.
    """
    context = measure_conversation_context(list(messages), list(tools), state)
    deps.budgets.note_main_context_estimate(
        context.value, work_conversation(step_id, seq), basis=context.basis
    )
    return context


def run_agent_step(
    step: WorkflowStep,
    seq: int,
    deps: AgentStepDeps,
    priors: Mapping[str, PriorStepExecution],
    inherited: InheritedConversation | None = None,
) -> AgentStepOutcome:
    """Run one Step Execution's conversation to its report (§9, §8).

    Fresh conversation per Step Execution unless ``inherited`` carries the
    eligible source history: the Attempt Header and Workflow Input come
    first, then the source history and the receiver entry frame (§8). The
    loop is owned by the runtime; the model answers through the Attempt's
    one Pinned Model, Sub-agents included (STEP-16).

    The Step Execution's wall duration folds into the step's own wall clock
    (§11.2), so a Step Allowance on ``wall-clock-minutes`` measures the
    step's executions, not the Attempt.
    """
    start = deps.budgets.clock()
    try:
        return _run_agent_step_inner(step, seq, deps, priors, inherited)
    finally:
        deps.budgets.add_step_seconds(step.id, deps.budgets.clock() - start)


@dataclass
class _AgentStepLoopState:
    """Mutable conversation-loop state shared by the round handlers (§9).

    Inputs mirror :func:`_run_agent_step_inner` parameters; the rest is
    the loop bookkeeping the round body used to hold as locals. Handlers
    take it as their single explicit input so the round order stays a
    call order in :func:`_agent_step_round`.
    """

    step: WorkflowStep
    seq: int
    deps: AgentStepDeps
    tally: ExecutionTally
    registry: SecretRegistry
    tools: tuple[BaseTool, ...]
    by_name: dict[str, BaseTool]
    bound_model: Any
    witness: PinWitness
    messages: list[BaseMessage]
    opening: list[BaseMessage]
    group_ordinal: int
    backstop: int


@dataclass
class _AgentStepToolTurn:
    """One tool-call turn's scratch results, shared by dispatch handlers."""

    results: list[ToolMessage] = field(default_factory=list)
    accepted: tuple[str, dict[str, object]] | None = None
    report_errors: list[str] = field(default_factory=list)
    pending_spawns: list[tuple[int, str, object, object]] = field(
        default_factory=list
    )
    advisor_billable_total: int = 0
    index: int = 0


def _agent_step_open(
    step: WorkflowStep,
    seq: int,
    deps: AgentStepDeps,
    priors: Mapping[str, PriorStepExecution],
    inherited: InheritedConversation | None = None,
) -> _AgentStepLoopState | AgentStepOutcome:
    """Open the Step Execution: tally, opening frame and loop state (§9).

    Returns the ready loop state, or the early :class:`AgentStepOutcome`
    where the opening already decides the execution.
    """
    assert step.agent is not None
    tally = ExecutionTally(
        deps=deps,
        step=step,
        seq=seq,
        baseline=deps.budgets.step_totals(step.id),
        baseline_by_origin=deps.budgets.step_by_origin(step.id),
    )
    deps.budgets.reset_main_context(work_conversation(step.id, seq))
    registry = registry_from(deps.redactions)
    resolved, missing = resolve_step_inputs(
        step,
        priors,
        handoff_note=deps.handoff_note,
        pinned_comments=deps.attempt.comments,
    )
    tools = build_agent_step_tools(step, deps)
    by_name = {tool.name: tool for tool in tools}
    if inherited is not None:
        opening = compose_inherited_opening(step, deps, resolved, inherited)
    else:
        opening = compose_step_opening(step, deps, resolved)
    tally.opening_tail = tuple(opening[2:])
    if inherited is not None and not inherited.units:
        detail = registry.redact(
            f"no eligible conversation history from "
            f"{inherited.source_step}#{inherited.source_seq} "
            f"(result {inherited.source_result})"
        )
        return tally.error(detail)
    opening_context = _main_estimate(
        deps, step.id, seq, opening, tools, tally.context_state
    )
    if missing is not None:
        return tally.missing_inputs(missing)
    opening_crossing = _threshold_outcome_for(
        tally, step, deps, opening_context, opening=True
    )
    if opening_crossing is not None:
        return opening_crossing
    messages: list[BaseMessage] = list(opening)
    group_ordinal = 0
    witness = PinWitness(
        record_event=tally.record_event,
        attempt_id=deps.attempt.attempt_id,
        pin=deps.pin,
        step_id=step.id,
        seq=seq,
    )
    execution_model = fork_conversation(deps.model, work_conversation(step.id, seq))
    caller_model = execution_model
    bound_model = caller_model.bind_tools(list(tools))
    backstop = tool_loop_backstop(deps.budgets.remaining_tool_calls(step.id))
    return _AgentStepLoopState(
        step=step,
        seq=seq,
        deps=deps,
        tally=tally,
        registry=registry,
        tools=tools,
        by_name=by_name,
        bound_model=bound_model,
        witness=witness,
        messages=messages,
        opening=opening,
        group_ordinal=group_ordinal,
        backstop=backstop,
    )


def _agent_step_request_model(
    state: _AgentStepLoopState,
) -> BaseMessage | AgentStepOutcome:
    """Run one round's stop check, threshold guard and model request (§9).

    Returns the model response, or the :class:`AgentStepOutcome`
    where the round already ends.
    """
    if state.deps.is_stopped():
        raise ShutdownRequested(step_id=state.step.id, seq=state.seq)
    next_context = _main_estimate(
        state.deps, state.step.id, state.seq, state.messages, state.tools, state.tally.context_state
    )
    crossing = _threshold_outcome_for(state.tally, state.step, state.deps, next_context)
    if crossing is not None:
        return crossing
    request_result = request_model_response(
        state.tally,
        state.witness,
        state.step.id,
        state.seq,
        state.bound_model,
        state.messages,
        state.tools,
        model_access=state.deps.model_access,
        limits=state.deps.limits,
        attempt=state.deps.attempt,
        recording=state.deps.recording,
        premeasured=next_context,
    )
    if isinstance(request_result, AgentStepOutcome):
        # A spent limit and a stop observed together end shutdown: the
        # stop takes precedence over the ceiling (§12).
        if state.deps.is_stopped():
            raise ShutdownRequested(step_id=state.step.id, seq=state.seq)
        return request_result
    response = request_result
    if state.deps.is_stopped():
        raise ShutdownRequested(step_id=state.step.id, seq=state.seq)
    return response


def _agent_step_charge_calls(
    state: _AgentStepLoopState, calls: list[Any],
) -> AgentStepOutcome | None:
    """Bill one round's requested calls; the crossed limit ends the step (§11).

    Returns the limit outcome, or ``None`` where the round proceeds.
    """
    billable = [
        call
        for call in calls
        if str(call.get("name")) != REPORT_TOOL_NAME
    ]
    tool_fact = state.deps.budgets.note_tool_calls(state.step.id, len(billable))
    _flush_attempt_usage(state.deps.limits, state.deps.recording, state.deps.attempt)
    if tool_fact is not None:
        state.tally.tool_calls += len(calls)
        return state.tally.limit(
            tool_fact,
            f"the tool-call limit is crossed: {tool_fact.scope}",
        )
    executable = [
        call
        for call in calls
        if str(call.get("name")) != REPORT_TOOL_NAME
    ]
    if executable and state.deps.budgets.remaining_wall_seconds(state.step.id) <= 0:
        state.tally.tool_calls += len(calls)
        return state.tally.deadline(
            "the remaining wall-clock time is exhausted before the tool ran"
        )
    return None


def _agent_step_handle_no_calls(
    state: _AgentStepLoopState, response: BaseMessage,
) -> AgentStepOutcome | None:
    """Record one report-less response and its bounded correction (§9.5).

    Returns the error outcome, or ``None`` to continue the loop.
    """
    if isinstance(response, AIMessage):
        state.tally.history_units.append(ExchangeUnit(response, ()))
    state.tally.corrections += 1
    if state.tally.corrections > MAX_REPORT_CORRECTIONS:
        state.tally.corrections -= 1
        return state.tally.error(
            "no Step Result report after bounded correction"
        )
    from langchain_core.messages import HumanMessage as _HumanMessage
    note = _HumanMessage(
        content=(
            "No Step Result was reported. Call "
            f"{REPORT_TOOL_NAME} with one declared result and its "
            "payload; nothing else ends the step."
        )
    )
    state.messages.append(note)
    return None


def _agent_step_handle_advisor(
    turn: _AgentStepToolTurn,
    state: _AgentStepLoopState,
    response: BaseMessage,
    calls: list[Any],
    call: Any,
    call_id: str,
    args: dict[Any, Any],
) -> AgentStepOutcome | None:
    """Run one advisor call in call order; a member limit ends the step (§9).

    Returns the limit outcome, or ``None`` to continue the turn.
    """
    question = args.get("question")
    invalid = validate_advisor_args(question)
    if invalid is not None:
        turn.results.append(ToolMessage(content=invalid, tool_call_id=call_id))
    else:
        assert isinstance(question, str)
        advisor_call_id = state.deps.advisor_tally.next_call_id()
        (
            advisor_text,
            advisor_consultation,
            advisor_member_billable,
            advisor_member_fact,
        ) = _run_advisor_call(
            state.deps,
            state.step,
            state.seq,
            state.opening,
            advisor_call_id,
            question,
            state.tally.record_event,
        )
        turn.results.append(
            ToolMessage(content=advisor_text, tool_call_id=call_id)
        )
        turn.advisor_billable_total += advisor_member_billable
        state.tally.advisor_consultations.append(advisor_consultation)
        if advisor_member_fact is not None:
            # The member's tool-call batch crossed a limit: like
            # the spawn group's crossing fact, the calling Step
            # Execution ends ``limit-exceeded`` with it (§11.7).
            # The post-loop count is skipped on this early return,
            # so the caller's own calls up to this one count here.
            state.messages.extend(turn.results)
            if isinstance(response, AIMessage):
                state.tally.history_units.append(
                    ExchangeUnit(response, tuple(turn.results))
                )
            state.tally.tool_calls += len(
                [
                    call
                    for call in calls[: turn.index + 1]
                    if str(call.get("name")) != SPAWN_TOOL_NAME
                ]
            )
            state.tally.tool_calls += turn.advisor_billable_total
            return state.tally.limit(
                advisor_member_fact,
                "the tool-call limit is crossed: "
                f"{advisor_member_fact.scope}",
            )
    turn.index += 1
    return None


def _agent_step_handle_report(
    turn: _AgentStepToolTurn,
    state: _AgentStepLoopState,
    call_id: str,
    args: dict[Any, Any],
) -> None:
    """Validate one Step Result report into the turn (§9.5)."""
    raw_result = args.get("result")
    raw_payload = args.get("payload_json", "{}")
    try:
        parsed_payload: object = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    except json.JSONDecodeError as exc:
        turn.report_errors.append(f"payload is not valid JSON: {exc.msg}")
        turn.results.append(ToolMessage(content=f"Error: {turn.report_errors[-1]}", tool_call_id=call_id))
        turn.index += 1
        return
    accepted_name, accepted_payload, report_violations = validate_step_report(
        state.step, raw_result, parsed_payload,
        evidence=state.deps.evidence, tree_id=state.deps.tree_id,
    )
    if accepted_name is None:
        text = "; ".join(report_violations)
        turn.report_errors.append(text)
        turn.results.append(ToolMessage(content=f"Error: {text}", tool_call_id=call_id))
    else:
        assert accepted_payload is not None
        turn.accepted = (accepted_name, accepted_payload)
        turn.results.append(ToolMessage(content="The Step Result is recorded.", tool_call_id=call_id))
    turn.index += 1
    return


def _agent_step_dispatch_one(
    turn: _AgentStepToolTurn,
    state: _AgentStepLoopState,
    response: BaseMessage,
    calls: list[Any],
) -> AgentStepOutcome | None:
    """Dispatch one tool call in call order; results stay in turn order (§9).

    Returns the advisor limit outcome, or ``None`` to continue the turn.
    """
    call = calls[turn.index]
    name = str(call.get("name"))
    call_id = str(call.get("id") or f"call-{turn.index}")
    args = call.get("args", {})
    if not isinstance(args, dict):
        args = {}
    if name == SPAWN_TOOL_NAME:
        end = turn.index
        while end < len(calls) and str(calls[end].get("name")) == SPAWN_TOOL_NAME:
            end += 1
        for position in range(turn.index, end):
            subcall = calls[position]
            sub_id = str(subcall.get("id") or f"subagent-{state.group_ordinal}-{position - turn.index}")
            sub_args = subcall.get("args", {})
            if not isinstance(sub_args, dict):
                sub_args = {}
            turn.pending_spawns.append(
                (position, sub_id, sub_args.get("description"), sub_args.get("instructions"))
            )
        state.group_ordinal += 1
        turn.index = end
        return None
    if name == ASK_ADVISOR_TOOL:
        return _agent_step_handle_advisor(
            turn, state, response, calls, call, call_id, args
        )
    if name == REPORT_TOOL_NAME:
        _agent_step_handle_report(turn, state, call_id, args)
        return None
    turn.results.append(
        execute_tool_call(
            call,
            index=turn.index,
            tools_by_name=state.by_name,
            registry=state.registry,
            limit=DEFAULT_RESULT_CAP_LIMIT,
            store=state.deps.artifact_store,
            exempt_tool_names=frozenset({ACTIVATION_TOOL_NAME}),
        )
    )
    turn.index += 1
    return None


def _agent_step_run_tool_calls(
    state: _AgentStepLoopState,
    response: BaseMessage,
    calls: list[Any],
) -> AgentStepOutcome | _AgentStepToolTurn:
    """Run one round's tool calls in order into a turn (§9).

    Returns the advisor limit outcome, or the finished turn.
    """
    turn = _AgentStepToolTurn()
    while turn.index < len(calls):
        outcome = _agent_step_dispatch_one(turn, state, response, calls)
        if outcome is not None:
            return outcome
    return turn


def _agent_step_finish_turn(
    state: _AgentStepLoopState,
    response: BaseMessage,
    calls: list[Any],
    turn: _AgentStepToolTurn,
) -> AgentStepOutcome | None:
    """Settle one tool turn: spawns, history, stop and the report (§9, §12).

    Returns the round's outcome, or ``None`` to continue the loop.
    """
    if turn.pending_spawns:
        ordered = sorted(turn.pending_spawns, key=lambda item: item[0])
        group_results, group_fact, group_billable = _run_spawn_group(
            state.deps, state.step, state.seq, ordered, state.tally.record_event
        )
        # The group's spent Sub-agent work is already metered; once the
        # signal is observed its results are discarded — no ToolMessage
        # joins the conversation and no ceiling the group crossed is
        # returned (§12). A stop observed inside the group raises out of
        # ``_run_spawn_group`` itself.
        if state.deps.is_stopped():
            raise ShutdownRequested(step_id=state.step.id, seq=state.seq)
        state.tally.tool_calls += len(ordered)
        state.tally.tool_calls += group_billable
        state.tally.tool_calls += turn.advisor_billable_total
        state.tally.tool_calls += len(
            [call for call in calls if str(call.get("name")) != SPAWN_TOOL_NAME]
        )
        state.tally.subagent_reports += sum(1 for ok in group_results if ok[2])
        for (_, sub_id, _, _), (text, _report, _ok) in zip(ordered, group_results):
            turn.results.append(ToolMessage(content=text, tool_call_id=sub_id))
        if group_fact is not None:
            if isinstance(response, AIMessage):
                state.tally.history_units.append(
                    ExchangeUnit(response, tuple(turn.results))
                )
            state.messages.extend(turn.results)
            return state.tally.limit(
                group_fact,
                f"the tool-call limit is crossed: {group_fact.scope}",
            )
    else:
        state.tally.tool_calls += turn.advisor_billable_total
        state.tally.tool_calls += len(
            [call for call in calls if str(call.get("name")) != SPAWN_TOOL_NAME]
        )
    state.messages.extend(turn.results)
    if isinstance(response, AIMessage):
        state.tally.history_units.append(ExchangeUnit(response, tuple(turn.results)))
    if state.deps.is_stopped():
        raise ShutdownRequested(step_id=state.step.id, seq=state.seq)
    if turn.accepted is not None and not turn.report_errors:
        result_name, payload = turn.accepted
        return state.tally.reported(result_name, payload)
    if turn.report_errors:
        state.tally.corrections += len(turn.report_errors)
        if state.tally.corrections > MAX_REPORT_CORRECTIONS:
            state.tally.corrections = MAX_REPORT_CORRECTIONS
            return state.tally.error(
                f"malformed Step Result report: {turn.report_errors[-1]}"
            )
        return None
    return None


def _agent_step_round(
    state: _AgentStepLoopState,
) -> AgentStepOutcome | None:
    """Run one conversation round to its outcome, if it ends (§9).

    Returns the round's outcome, or ``None`` to continue the loop.
    """
    response_or_outcome = _agent_step_request_model(state)
    if isinstance(response_or_outcome, AgentStepOutcome):
        return response_or_outcome
    response = response_or_outcome
    calls = list(response.tool_calls) if isinstance(response, AIMessage) else []
    if calls:
        limit_outcome = _agent_step_charge_calls(state, calls)
        if limit_outcome is not None:
            return limit_outcome
    if not calls:
        return _agent_step_handle_no_calls(state, response)
    turn_or_outcome = _agent_step_run_tool_calls(state, response, calls)
    if isinstance(turn_or_outcome, AgentStepOutcome):
        return turn_or_outcome
    return _agent_step_finish_turn(state, response, calls, turn_or_outcome)


def _agent_step_backstop_error(
    state: _AgentStepLoopState,
) -> AgentStepOutcome:
    """End the Step Execution where the iteration backstop fires (§11.1)."""
    return state.tally.error(
        f"the tool loop exceeded its iteration backstop of {state.backstop} iterations",
        limit={
            "scope": "step",
            "reason": "iteration-backstop",
            "backstop": state.backstop,
        },
    )


def _run_agent_step_inner(
    step: WorkflowStep,
    seq: int,
    deps: AgentStepDeps,
    priors: Mapping[str, PriorStepExecution],
    inherited: InheritedConversation | None = None,
) -> AgentStepOutcome:
    """Run one Step Execution's conversation to its report (§9, §8)."""
    opened = _agent_step_open(step, seq, deps, priors, inherited)
    if isinstance(opened, AgentStepOutcome):
        return opened
    state = opened
    for _ in range(state.backstop):
        outcome = _agent_step_round(state)
        if outcome is not None:
            return outcome
    return _agent_step_backstop_error(state)


def _primary_tool_fact(facts: list[LimitFact]) -> LimitFact | None:
    """The primary fact where several tool-call batches crossed (§11.7).

    The Attempt Ceiling beats the Work Pool / reserve, which beats the Step
    Allowance, which beats the Execution Ceiling; the first crossed fact wins
    a tie, so the recorded fact is deterministic in call order.
    """
    if not facts:
        return None
    precedence = {
        "attempt-ceiling": 0,
        "work-pool": 1,
        "reserve": 1,
        "step": 2,
        "execution-ceiling": 3,
    }
    ordered = sorted(
        enumerate(facts),
        key=lambda item: (precedence.get(item[1].scope, 99), item[0]),
    )
    return ordered[0][1]


def _run_spawn_group(
    deps: AgentStepDeps,
    step: WorkflowStep,
    seq: int,
    ordered: list[tuple[int, str, object, object]],
    record_event: Callable[[str, str, dict[str, object]], None],
) -> tuple[list[tuple[str, str | None, bool]], LimitFact | None, int]:
    """Run one consecutive spawn group in call order (§9.8, ADR 0020).

    The group admits in call order and members must tolerate concurrent
    execution (ADR 0020): the loop runs admitted members in call order —
    serially for now, ordered by slot index — while each member owns its
    admission, run, stop/ceiling observation and ending through its single
    entry point.

    Where budgets are bound every member is admitted up front, in call
    order, so the second of two concurrent-fitting-alone requests sees the
    first's hold in force (LIM-7, §11.4). A refused member never runs; its
    tool result carries the ``limit-exceeded`` fact. Queued members never
    start once the stop signal is observed (§12): the admitted members that
    never ran settle their spawn-time holds empty — they spent nothing —
    and record no queued/started/ended events. Every billable tool call a
    member requests — each batch except its ``report_subagent`` exit — is
    charged against the calling step before it runs (§11.5); a batch
    crossing a tool-call limit is not executed, ends that member
    ``no-report`` / ``ceiling``, and, once the group has settled, ends the
    calling Step Execution ``limit-exceeded`` with the primary crossing
    fact (moment ``tool-call``). Returns the per-call results in order, the
    primary crossing fact (or ``None``), and the members' billable
    tool-call total for the step tally.
    """
    members = [
        SubagentMember.admit(
            deps.model_access,
            deps.limits,
            deps.workspace_git,
            deps.recording,
            step,
            seq,
            call_id,
            description,
            instructions,
            record_event,
        )
        for _, call_id, description, instructions in ordered
    ]
    outcomes: list[tuple[str, str | None, bool]] = []
    tool_facts: list[LimitFact] = []
    group_billable = 0
    for index, member in enumerate(members):
        early = member.early_outcome
        if early is not None:
            outcomes.append((early.text, early.report, early.ok))
            continue
        # Queued members never start once the signal is observed (§12): the
        # members still queued settle their spawn-time holds empty — they
        # spent nothing — and the group ends here. The running member already
        # ended ``stopped`` at its own stop point; members that never started
        # record no queued/started/ended events.
        if deps.is_stopped():
            for queued in members[index:]:
                queued.discard_before_start()
            raise ShutdownRequested(step_id=step.id, seq=seq)
        try:
            outcome = member.run(
                deps.model_access,
                deps.limits,
                deps.workspace_git,
                deps.recording,
                step,
                record_event,
            )
        except PinViolation:
            # A pin-violating member ends with no report and its own
            # ``pin-violation`` ended event recorded by the member itself;
            # the violation propagates — no further member runs.
            for queued in members[index + 1 :]:
                queued.discard_before_start()
            raise
        outcomes.append((outcome.text, outcome.report, outcome.ok))
        group_billable += outcome.billable_tool_calls
        if outcome.limit_fact is not None:
            tool_facts.append(outcome.limit_fact)
    return outcomes, _primary_tool_fact(tool_facts), group_billable
