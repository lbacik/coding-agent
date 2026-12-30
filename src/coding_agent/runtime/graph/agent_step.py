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

import contextvars
import json
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool

if TYPE_CHECKING:
    pass

from coding_agent.provider.observed_identity import (
    PinViolation,
)
from coding_agent.provider.pin_witness import PinWitness
from coding_agent.provider.tracing import (
    CapturedTraceParent,
    capture_trace_parent,
    trace_parent_scope,
    trace_span,
)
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
from coding_agent.runtime.graph.conversation_loop import (
    Ended,
    OrdinaryTools,
    ToolTurn,
    run_conversation,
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
    linked_issue_block_for,
    linked_issue_comments_block_for,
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
from coding_agent.runtime.graph.subagent_member import (
    SubagentMember,
    SubagentMemberOutcome,
)
from coding_agent.runtime.graph.tool_call_turn import tool_call_id_for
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
    "linked_issue_block_for",
    "linked_issue_comments_block_for",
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
class _TurnScratch:
    """What one tool turn collects besides its results."""

    accepted: tuple[str, dict[str, object]] | None = None
    report_errors: list[str] = field(default_factory=list)
    pending_spawns: list[tuple[int, str, object, object]] = field(
        default_factory=list
    )
    advisor_billable: int = 0


@dataclass
class _StepConversation:
    """One Step Execution's decisions inside the shared loop (§9).

    Implements :class:`~coding_agent.runtime.graph.conversation_loop.Conversation`:
    the stop signal raises :class:`ShutdownRequested`, limits and thresholds
    end through the tally, and only an accepted ``report_step_result`` ends
    the run ``reported``.
    """

    step: WorkflowStep
    seq: int
    deps: AgentStepDeps
    tally: ExecutionTally
    registry: SecretRegistry
    tools: tuple[BaseTool, ...]
    ordinary: OrdinaryTools
    bound_model: Any
    witness: PinWitness
    messages: list[BaseMessage]
    opening: list[BaseMessage]
    backstop: int
    group_ordinal: int = 0
    premeasured: ConversationContext | None = None
    scratch: _TurnScratch = field(default_factory=_TurnScratch)

    def before_request(self) -> Ended[AgentStepOutcome] | None:
        """Observe the stop signal, then the context thresholds (§3, §12)."""
        self._raise_if_stopped()
        self.premeasured = _main_estimate(
            self.deps, self.step.id, self.seq, self.messages, self.tools,
            self.tally.context_state,
        )
        crossing = _threshold_outcome_for(
            self.tally, self.step, self.deps, self.premeasured
        )
        return None if crossing is None else Ended(crossing)

    def request(self) -> BaseMessage | Ended[AgentStepOutcome]:
        """Send one metered request; a stop beats a spent limit (§12)."""
        result = request_model_response(
            self.tally,
            self.witness,
            self.step.id,
            self.seq,
            self.bound_model,
            self.messages,
            self.tools,
            model_access=self.deps.model_access,
            limits=self.deps.limits,
            attempt=self.deps.attempt,
            recording=self.deps.recording,
            premeasured=self.premeasured,
        )
        self._raise_if_stopped()
        return Ended(result) if isinstance(result, AgentStepOutcome) else result

    def on_silence(self, response: BaseMessage) -> Ended[AgentStepOutcome] | None:
        """Ask for the missing report, within the bounded correction (§9.5)."""
        if isinstance(response, AIMessage):
            self.tally.history_units.append(ExchangeUnit(response, ()))
        if self.tally.corrections >= MAX_REPORT_CORRECTIONS:
            return Ended(
                self.tally.error("no Step Result report after bounded correction")
            )
        self.tally.corrections += 1
        self.messages.append(
            HumanMessage(
                content=(
                    "No Step Result was reported. Call "
                    f"{REPORT_TOOL_NAME} with one declared result and its "
                    "payload; nothing else ends the step."
                )
            )
        )
        return None

    def charge(self, calls: list[Any]) -> Ended[AgentStepOutcome] | None:
        """Bill every call but the report; a crossed limit ends the step (§11)."""
        billable = sum(1 for call in calls if str(call.get("name")) != REPORT_TOOL_NAME)
        fact = self.deps.budgets.note_tool_calls(self.step.id, billable)
        _flush_attempt_usage(self.deps.limits, self.deps.recording, self.deps.attempt)
        if fact is not None:
            self.tally.tool_calls += len(calls)
            return self._tool_limit(fact)
        if billable and self.deps.budgets.remaining_wall_seconds(self.step.id) <= 0:
            self.tally.tool_calls += len(calls)
            return Ended(
                self.tally.deadline(
                    "the remaining wall-clock time is exhausted before the tool ran"
                )
            )
        return None

    def run_next_call(self, turn: ToolTurn) -> Ended[AgentStepOutcome] | None:
        """Route one call: spawn run, advisor, report or ordinary tool (§9)."""
        name = str(turn.calls[turn.index].get("name"))
        if name == SPAWN_TOOL_NAME:
            self._collect_spawns(turn)
            return None
        # ADR 0020 barrier: an intervening non-spawn call ends the pending
        # spawn run as its own group, before that call runs — otherwise
        # both runs would merge into one late group at settle_turn.
        flushed = self._flush_pending_spawns(turn)
        if flushed is not None:
            return flushed
        if name == ASK_ADVISOR_TOOL:
            return self._run_advisor(turn)
        if name == REPORT_TOOL_NAME:
            with trace_span(
                f"tool:{REPORT_TOOL_NAME}",
                "tool",
                {"tool_name": REPORT_TOOL_NAME},
            ):
                self._validate_report(turn)
            return None
        self.ordinary.run_next(turn)
        return None

    def settle_turn(self, turn: ToolTurn) -> Ended[AgentStepOutcome] | None:
        """Run the pending spawns, extend the history, read the report (§9, §12)."""
        scratch, self.scratch = self.scratch, _TurnScratch()
        group_fact: LimitFact | None = None
        if scratch.pending_spawns:
            group_fact = self._run_spawns(turn, scratch.pending_spawns)
        self.tally.tool_calls += scratch.advisor_billable + _count_non_spawn(turn.calls)
        self._close_turn(turn)
        if group_fact is not None:
            return self._tool_limit(group_fact)
        self._raise_if_stopped()
        if scratch.report_errors:
            self.tally.corrections += len(scratch.report_errors)
            if self.tally.corrections > MAX_REPORT_CORRECTIONS:
                self.tally.corrections = MAX_REPORT_CORRECTIONS
                return Ended(
                    self.tally.error(
                        f"malformed Step Result report: {scratch.report_errors[-1]}"
                    )
                )
            return None
        if scratch.accepted is not None:
            return Ended(self.tally.reported(*scratch.accepted))
        return None

    def exhausted(self) -> AgentStepOutcome:
        """End ``error`` where the iteration backstop fires (§11.1)."""
        return self.tally.error(
            f"the tool loop exceeded its iteration backstop of {self.backstop} iterations",
            limit={
                "scope": "step",
                "reason": "iteration-backstop",
                "backstop": self.backstop,
            },
        )

    def _raise_if_stopped(self) -> None:
        if self.deps.is_stopped():
            raise ShutdownRequested(step_id=self.step.id, seq=self.seq)

    def _tool_limit(self, fact: LimitFact) -> Ended[AgentStepOutcome]:
        return Ended(
            self.tally.limit(fact, f"the tool-call limit is crossed: {fact.scope}")
        )

    def _close_turn(self, turn: ToolTurn) -> None:
        self.messages.extend(turn.results)
        self.tally.history_units.append(
            ExchangeUnit(turn.response, tuple(turn.results))
        )

    def _collect_spawns(self, turn: ToolTurn) -> None:
        """Queue one unbroken run of ``spawn_subagent`` calls (ADR 0020)."""
        start = turn.index
        while (
            turn.index < len(turn.calls)
            and str(turn.calls[turn.index].get("name")) == SPAWN_TOOL_NAME
        ):
            call = turn.calls[turn.index]
            args = _call_args(call)
            call_id = str(
                call.get("id") or f"subagent-{self.group_ordinal}-{turn.index - start}"
            )
            self.scratch.pending_spawns.append(
                (turn.index, call_id, args.get("description"), args.get("instructions"))
            )
            turn.index += 1
        self.group_ordinal += 1

    def _flush_pending_spawns(
        self, turn: ToolTurn
    ) -> Ended[AgentStepOutcome] | None:
        """Run the pending spawn run before an intervening call (§9.8).

        The run's results join the turn in emitted order, ahead of the
        intervening call's result. A crossed limit ends the Step Execution
        here exactly as ``settle_turn`` ends it for a trailing group: the
        turn closes with the results gathered so far and the primary fact
        decides. A stop raises ``ShutdownRequested`` out of the group run,
        discarding these results (§12).
        """
        if not self.scratch.pending_spawns:
            return None
        ordered = self.scratch.pending_spawns
        self.scratch.pending_spawns = []
        fact = self._run_spawns(turn, ordered)
        if fact is None:
            return None
        self._close_turn(turn)
        self.tally.tool_calls += self.scratch.advisor_billable + _count_non_spawn(
            turn.calls[: turn.index]
        )
        return self._tool_limit(fact)

    def _run_spawns(
        self,
        turn: ToolTurn,
        ordered: list[tuple[int, str, object, object]],
    ) -> LimitFact | None:
        """Run one queued spawn group; a stop discards their results (§12)."""
        group_results, group_fact, group_billable = _run_spawn_group(
            self.deps, self.step, self.seq, ordered, self.tally.record_event
        )
        self._raise_if_stopped()
        self.tally.tool_calls += len(ordered) + group_billable
        self.tally.subagent_reports += sum(1 for _, _, ok in group_results if ok)
        for (_, call_id, _, _), (text, _, _) in zip(ordered, group_results):
            turn.results.append(ToolMessage(content=text, tool_call_id=call_id))
        return group_fact

    def _run_advisor(self, turn: ToolTurn) -> Ended[AgentStepOutcome] | None:
        """Run one advisor call; its crossed limit ends the step (§9, §11.7)."""
        call = turn.calls[turn.index]
        call_id = tool_call_id_for(call, turn.index)
        question = _call_args(call).get("question")
        turn.index += 1
        invalid = validate_advisor_args(question)
        if invalid is not None:
            turn.results.append(ToolMessage(content=invalid, tool_call_id=call_id))
            return None
        assert isinstance(question, str)
        with trace_span(
            "advisor",
            "chain",
            {"step_id": self.step.id, "seq": self.seq, "origin": "advisor"},
        ):
            text, consultation, billable, fact = _run_advisor_call(
                self.deps,
                self.step,
                self.seq,
                self.opening,
                self.deps.advisor_tally.next_call_id(),
                question,
                self.tally.record_event,
            )
        turn.results.append(ToolMessage(content=text, tool_call_id=call_id))
        self.scratch.advisor_billable += billable
        self.tally.advisor_consultations.append(consultation)
        if fact is None:
            return None
        self._close_turn(turn)
        self.tally.tool_calls += self.scratch.advisor_billable + _count_non_spawn(
            turn.calls[: turn.index]
        )
        return self._tool_limit(fact)

    def _validate_report(self, turn: ToolTurn) -> None:
        """Validate one Step Result report into the turn (§9.5)."""
        call = turn.calls[turn.index]
        call_id = tool_call_id_for(call, turn.index)
        turn.index += 1
        text = self._report_error(_call_args(call))
        if text is None:
            content = "The Step Result is recorded."
        else:
            self.scratch.report_errors.append(text)
            content = f"Error: {text}"
        turn.results.append(ToolMessage(content=content, tool_call_id=call_id))

    def _report_error(self, args: Mapping[Any, Any]) -> str | None:
        """Accept the report into the scratch, or say what is wrong with it."""
        raw_payload = args.get("payload_json", "{}")
        try:
            payload: object = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            )
        except json.JSONDecodeError as exc:
            return f"payload is not valid JSON: {exc.msg}"
        name, accepted_payload, violations = validate_step_report(
            self.step, args.get("result"), payload,
            evidence=self.deps.evidence, tree_id=self.deps.tree_id,
            trusted_comment_max_chars=self.deps.attempt.trusted_comment_max_chars,
        )
        if name is None:
            return "; ".join(violations)
        assert accepted_payload is not None
        self.scratch.accepted = (name, accepted_payload)
        return None


def _call_args(call: Any) -> dict[Any, Any]:
    args = call.get("args", {})
    return args if isinstance(args, dict) else {}


def _count_non_spawn(calls: Sequence[Any]) -> int:
    return sum(1 for call in calls if str(call.get("name")) != SPAWN_TOOL_NAME)


def _open_step_conversation(
    step: WorkflowStep,
    seq: int,
    deps: AgentStepDeps,
    priors: Mapping[str, PriorStepExecution],
    inherited: InheritedConversation | None = None,
) -> _StepConversation | AgentStepOutcome:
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
        relay_note=deps.relay_note,
        pinned_comments=deps.attempt.comments,
        linked_issue=deps.attempt.linked_issue,
        linked_issue_comments=deps.attempt.linked_issue_comments,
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
    return _StepConversation(
        step=step,
        seq=seq,
        deps=deps,
        tally=tally,
        registry=registry,
        tools=tools,
        ordinary=OrdinaryTools(
            by_name=by_name,
            registry=registry,
            limit=DEFAULT_RESULT_CAP_LIMIT,
            store=deps.artifact_store,
            exempt=frozenset({ACTIVATION_TOOL_NAME}),
        ),
        bound_model=bound_model,
        witness=witness,
        messages=messages,
        opening=opening,
        backstop=backstop,
    )


def _run_agent_step_inner(
    step: WorkflowStep,
    seq: int,
    deps: AgentStepDeps,
    priors: Mapping[str, PriorStepExecution],
    inherited: InheritedConversation | None = None,
) -> AgentStepOutcome:
    """Run one Step Execution's conversation to its report (§9, §8)."""
    opened = _open_step_conversation(step, seq, deps, priors, inherited)
    if isinstance(opened, AgentStepOutcome):
        return opened
    return run_conversation(opened, opened.backstop)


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
    """Run one consecutive spawn group concurrently, bounded (§9.8, ADR 0020).

    Admission stays serial on this thread in call order — validation, the
    toolset build, the spawn-time hold and the ``queued`` event — so a
    later member sees every earlier member's hold in force (LIM-7, §11.4).
    Invalid and refused members keep their early outcomes from admission
    and never enter the pool. The runnable members then run on a
    ``ThreadPoolExecutor`` of at most ``deps.limits.max_parallel_subagents``
    workers, submitted in call order, each under a fresh copy of this
    thread's context and the captured trace parentage, with its
    ``subagent`` span opened inside the worker.

    Start order is call order, enforced by a FIFO gate rather than pool
    queueing: a member emits ``started`` only when every earlier runnable
    member has started (gate check and started-marking are atomic under
    the gate lock, held across the emission), so results and facts are
    assembled by slot index after the join, never by completion order.

    A stop (or a peer's pin violation, which also sets the group's abort)
    closes the gate: members still queued never start, settle their holds
    empty and record exactly one ``ended``/``stopped``; running members
    stop at their next stop point (ADR 0024). A pin violation anywhere
    aborts the group — the lowest call-order violation is reraised after
    every member settles, beating the shutdown outcome, and no results
    return. An ordinary provider failure ends only its own member (§9.8).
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
    outcomes_by_slot: list[SubagentMemberOutcome | None] = [None] * len(members)
    runnable: list[tuple[int, SubagentMember]] = []
    for slot, member in enumerate(members):
        if member.early_outcome is not None:
            outcomes_by_slot[slot] = member.early_outcome
        else:
            runnable.append((slot, member))
    if not runnable:
        return _group_results(outcomes_by_slot)
    workers = max(1, min(deps.limits.max_parallel_subagents, len(runnable)))

    pin_abort = threading.Event()
    gate_condition = threading.Condition()
    next_position = 0
    gate_closed = False
    stop_observed = False

    def _group_stopped() -> bool:
        return deps.recording.is_stopped() or pin_abort.is_set()

    def _close_gate() -> None:
        nonlocal gate_closed
        with gate_condition:
            gate_closed = True
            gate_condition.notify_all()

    def _pin_abort_now() -> None:
        pin_abort.set()
        _close_gate()

    @contextmanager
    def _start_gate(position: int) -> Iterator[bool]:
        """Yield whether ``position`` may start, held across its emission.

        A member whose turn has not come waits (polling so an external
        stop closes the gate promptly); the member whose turn it is marks
        the next slot and yields ``True`` with the gate lock still held,
        so no later member can emit ``started`` first. A closed gate or a
        stop signal yields ``False``: the member is discarded pre-start.
        """
        nonlocal next_position, gate_closed, stop_observed
        with gate_condition:
            while not gate_closed and position != next_position:
                if _group_stopped():
                    gate_closed = True
                    gate_condition.notify_all()
                    break
                gate_condition.wait(timeout=0.02)
            if gate_closed or _group_stopped():
                # Remember a stop observed here: settling the discarded
                # holds may itself clear the predicate a test or a signal
                # handler reads (holds open == stopped), and the group
                # must still end ``ShutdownRequested`` (§12).
                if _group_stopped() and not pin_abort.is_set():
                    stop_observed = True
                gate_closed = True
                gate_condition.notify_all()
                yield False
                return
            next_position += 1
            gate_condition.notify_all()
            yield True

    def _run_member(
        position: int,
        slot: int,
        member: SubagentMember,
        parent: CapturedTraceParent | None,
    ) -> None:
        try:
            with trace_parent_scope(parent), trace_span(
                "subagent",
                "chain",
                {"step_id": step.id, "seq": seq, "origin": "subagent"},
            ):
                outcome = member.run(
                    deps.model_access,
                    deps.limits,
                    deps.workspace_git,
                    deps.recording,
                    step,
                    record_event,
                    is_stopped=_group_stopped,
                    start_gate=lambda: _start_gate(position),
                    on_pin_violation=_pin_abort_now,
                )
        except PinViolation:
            _pin_abort_now()
            raise
        outcomes_by_slot[slot] = outcome

    pin_violations: list[tuple[int, PinViolation]] = []
    unexpected: list[tuple[int, BaseException]] = []
    submission_error: BaseException | None = None
    with ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="spawn-group"
    ) as executor:
        futures: list[Future[None]] = []
        for position, (slot, member) in enumerate(runnable):
            try:
                parent = capture_trace_parent()
                context = contextvars.copy_context()
                futures.append(
                    executor.submit(context.run, _run_member, position, slot, member, parent)
                )
            except BaseException as exc:  # submission OS/thread failure
                submission_error = exc
                _pin_abort_now()
                break
        for position, future in enumerate(futures):
            slot = runnable[position][0]
            try:
                future.result()
            except PinViolation as exc:
                pin_violations.append((slot, exc))
                _pin_abort_now()
            except BaseException as exc:
                unexpected.append((slot, exc))
        if submission_error is not None:
            # Members never submitted settle exactly once, here.
            for _, member in runnable[len(futures) :]:
                member.discard_before_start(record_event)
    if pin_violations:
        pin_violations.sort(key=lambda item: item[0])
        raise pin_violations[0][1]
    if submission_error is not None:
        raise submission_error
    if unexpected:
        unexpected.sort(key=lambda item: item[0])
        raise unexpected[0][1]
    if stop_observed or deps.recording.is_stopped():
        raise ShutdownRequested(step_id=step.id, seq=seq)
    return _group_results(outcomes_by_slot)


def _group_results(
    outcomes_by_slot: list[SubagentMemberOutcome | None],
) -> tuple[list[tuple[str, str | None, bool]], LimitFact | None, int]:
    """Assemble one settled group's return in call order (§9.8)."""
    outcomes: list[SubagentMemberOutcome] = []
    for outcome in outcomes_by_slot:
        assert outcome is not None
        outcomes.append(outcome)
    tool_facts = [
        outcome.limit_fact for outcome in outcomes if outcome.limit_fact is not None
    ]
    return (
        [(outcome.text, outcome.report, outcome.ok) for outcome in outcomes],
        _primary_tool_fact(tool_facts),
        sum(outcome.billable_tool_calls for outcome in outcomes),
    )
