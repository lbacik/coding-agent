"""One `ask_advisor` call run as a fresh Advisor conversation (§9, ADR 0036)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from langchain_core.messages import (
    BaseMessage,
)
from langchain_core.tools import BaseTool

if TYPE_CHECKING:
    pass

from coding_agent.provider.config import policy_for_pin
from coding_agent.provider.observed_identity import (
    PinViolation,
    gateway_identity_of,
    last_reported_model,
    observed_response_model,
)
from coding_agent.provider.pin_witness import PinWitness
from coding_agent.runtime.ceilings import (
    response_usage,
)
from coding_agent.runtime.conversation_context import (
    ConversationContextState,
)
from coding_agent.runtime.graph.advisor import (
    ADVISOR_ENDED_KIND,
    ADVISOR_STARTED_KIND,
    ADVISOR_TOOL_NAMES,
    REPORT_ADVICE_TOOL,
    AdvisorConsultation,
    AdvisorEnding,
    advisor_question_preview,
    advisor_tool_result_text,
    build_advisor_tools,
    compose_advisor_opening,
    estimate_advisor_admission,
)
from coding_agent.runtime.graph.agent_model_request import (
    ModelRequestEnding,
    RequestPin,
    _flush_attempt_usage,
    run_model_request,
)
from coding_agent.runtime.graph.step_deps import (
    AgentStepDeps,
)
from coding_agent.runtime.graph.step_opening import (
    _prompt_text,
    comments_block_for,
    linked_issue_comments_block_for,
)
from coding_agent.runtime.graph.subagent import (
    SubagentBase,
    SubagentCallbacks,
    SubagentLimits,
    SubagentRecord,
    SubagentResources,
    SubagentResult,
    SubagentTask,
    run_subagent,
)
from coding_agent.runtime.step_limits import (
    AdmissionHold,
    LimitFact,
)
from coding_agent.runtime.transcript import (
    fork_advisor_conversation,
)
from coding_agent.workflow.schema import (
    WorkflowStep,
)


def _advisor_opening_text(
    deps: AgentStepDeps,
    step: WorkflowStep,
    opening: Sequence[BaseMessage],
    prompt_text: str,
    question: str,
) -> str:
    """One Advisor's opening text: framing, caller data, prompt, question (§9).

    Items 1–3 of the caller's Pinned Prefix — the Attempt Header facts, the
    input framed as data, and the caller's declared inputs — but never the
    caller's Step Result contract: the Advisor answers under the operator's
    ``advisor.prompt`` role, not the caller's contract. The question travels
    verbatim last, so the Advisor works only from the question, the
    operator's role and the Attempt data below.
    """

    def _text(message: BaseMessage) -> str:
        content = message.content
        return content if isinstance(content, str) else str(content)

    header = _text(opening[0]) if opening else ""
    workflow_input = _text(opening[1]) if len(opening) > 1 else ""
    declared_inputs: str | None = None
    for message in opening[2:]:
        text = _text(message)
        if text.startswith("# Declared inputs"):
            declared_inputs = text
            break
    return compose_advisor_opening(
        attempt_header=header,
        workflow_input=workflow_input,
        comments=comments_block_for(step, deps.attempt),
        linked_issue_comments=linked_issue_comments_block_for(step, deps.attempt),
        declared_inputs=declared_inputs,
        prompt_text=prompt_text,
        question=question,
    )


def _run_advisor_call(
    deps: AgentStepDeps,
    step: WorkflowStep,
    seq: int,
    opening: Sequence[BaseMessage],
    call_id: str,
    question: str,
    record_event: Callable[[str, str, dict[str, object]], None],
) -> tuple[str, AdvisorConsultation, int, LimitFact | None]:
    """Run one ``ask_advisor`` call's fresh Advisor conversation (§9).

    One question, one fresh read-only conversation on the step's Advisor pin
    — the Pinned Model where ``agent.advisor`` names no ``model`` — with no
    caller history. The Advisor binds exactly the Sub-agent read-only set
    plus its own ``report_advice`` exit, runs the same bounded read-only
    loop as a Sub-agent, and returns its report (or its ending) as the
    caller's tool result; the caller continues in the same conversation.

    Every Advisor request is admitted individually on the Advisor pin and
    settles at the Advisor pin's prices against the calling Step Execution,
    its Step Allowance, the Work Pool or reserve, and the Attempt Ceiling —
    origin ``subagent``, so non-Advisor records never change shape (§11).
    A model failure or Context Overflow ends the Advisor and never the
    caller, and a pin violation on the Advisor pin propagates — halting the
    Worker — after its ``advisor_ended`` event is recorded.

    Returns the caller-facing tool result, the consultation for the
    Execution Summary, the member's billable tool-call total for the step
    tally, and the member's tool-call crossing fact (or ``None``): a
    crossing batch ends the calling Step Execution ``limit-exceeded`` like
    the spawn group's crossing fact.
    """
    assert step.agent is not None
    advisor_decl = step.agent.advisor
    assert advisor_decl is not None
    preview = advisor_question_preview(question)
    question_bytes = question.encode("utf-8")
    question_sha = hashlib.sha256(question_bytes).hexdigest()
    if advisor_decl.model is None:
        request_pin = RequestPin.from_groups(deps.model_access, deps.limits)
        pin_id = deps.model_id
        base_model = deps.model
    else:
        pin_id = advisor_decl.model
        advisor_pin = deps.pins[pin_id]
        advisor_policy = policy_for_pin(advisor_pin)
        assert advisor_policy.output_cap is not None
        assert advisor_policy.context_window is not None
        request_pin = RequestPin.from_pin(
            advisor_pin,
            deps.pin_prices[pin_id],
            advisor_policy.output_cap,
            advisor_policy.context_window,
        )
        base_model = deps.pin_models.get(pin_id, deps.model)
    record_event(
        ADVISOR_STARTED_KIND,
        f"advisor started {call_id!r}",
        {
            "attempt_id": deps.attempt.attempt_id,
            "step_id": step.id,
            "seq": seq,
            "call_id": call_id,
            "pin_id": pin_id,
            "question_bytes": len(question_bytes),
            "question_sha256": question_sha,
        },
    )
    record = SubagentRecord(description=preview)
    tools = build_advisor_tools(
        deps.workspace,
        record,
        artifact_store=deps.artifact_store,
        base_revision=deps.attempt.base_revision,
        change_artifact_id=f"read-change-{call_id}",
        base_tip=deps.attempt.base_tip,
    )
    assert {tool.name for tool in tools} == set(ADVISOR_TOOL_NAMES)
    opening_text = _advisor_opening_text(
        deps, step, opening, _prompt_text(advisor_decl.prompt, deps), question
    )
    before_cell = deps.budgets.step_by_origin(step.id)["subagent"]
    member_state = ConversationContextState()
    estimate = estimate_advisor_admission(opening_text, list(tools))
    fact, hold = deps.budgets.admit_hold(
        step.id,
        estimate,
        seq=seq,
        output_cap=request_pin.output_cap,
        prices=request_pin.prices,
        is_gateway=request_pin.is_gateway,
        origin="subagent",
    )
    if fact is not None:
        # The Advisor pin refused the first request: the Advisor never runs
        # and ends ``ceiling`` — never ``refused`` — while the caller
        # continues with the ending as its tool result (§9, §11.4).
        member_cell = deps.budgets.step_by_origin(step.id)["subagent"] - before_cell
        refused = SubagentResult(
            call_id=call_id,
            description=preview,
            status="no-report",
            reason="ceiling",
            report=None,
            messages=[],
        )
        record_event(
            ADVISOR_ENDED_KIND,
            f"advisor ended {call_id!r}",
            {
                "attempt_id": deps.attempt.attempt_id,
                "step_id": step.id,
                "seq": seq,
                "call_id": call_id,
                "pin_id": pin_id,
                "reported": False,
                "answering_model": None,
                "response_models": [],
                "ending": "ceiling",
                "duration_seconds": 0.0,
                "usage": member_cell.as_readable(),
                "max_rounds": request_pin.pin.max_rounds,
            },
        )
        consultation = AdvisorConsultation(
            question_preview=preview, ending="ceiling", pin_id=pin_id
        )
        return advisor_tool_result_text(refused, preview), consultation, 0, None
    assert hold is not None
    witness = PinWitness(
        record_event=record_event,
        attempt_id=deps.attempt.attempt_id,
        pin=request_pin.pin,
        step_id=step.id,
        seq=seq,
        call_id=call_id,
    )
    response_models: list[str | None] = []

    def _note_response(response: BaseMessage) -> None:
        # The shared lifecycle already asserted the response against the
        # Advisor pin and recorded its identity: only the observed model is
        # collected here, for the ``advisor_ended`` answering model (§13).
        if request_pin.pin.is_gateway:
            response_models.append(gateway_identity_of(response).model_group)
        else:
            response_models.append(observed_response_model(response))

    first_hold: AdmissionHold | None = hold

    def _request_model(
        bound_model: object,
        request_messages: list[BaseMessage],
        request_tools: list[BaseTool],
    ) -> BaseMessage | ModelRequestEnding:
        nonlocal first_hold
        this_hold = first_hold
        first_hold = None
        return run_model_request(
            witness,
            step.id,
            seq,
            bound_model,
            request_messages,
            request_tools,
            model_access=deps.model_access,
            limits=deps.limits,
            attempt=deps.attempt,
            recording=deps.recording,
            first_hold=this_hold,
            record_main_context=False,
            origin="subagent",
            context_state=member_state,
            request_pin=request_pin,
        )

    def _charge_tool_calls(count: int) -> LimitFact | None:
        member_fact = deps.budgets.note_tool_calls(step.id, count, origin="subagent")
        _flush_attempt_usage(deps.limits, deps.recording, deps.attempt)
        return member_fact

    try:
        result = run_subagent(
            fork_advisor_conversation(base_model, call_id, question_sha),
            task=SubagentTask(
                description=preview,
                instructions=question,
                call_id=call_id,
                opening_text=opening_text,
                report_tool_name=REPORT_ADVICE_TOOL,
                tool_set=tools,
                shared_record=record,
                context_state=member_state,
            ),
            resources=SubagentResources(
                workspace=deps.workspace,
                artifact_store=deps.artifact_store,
                redactions=deps.redactions,
                price=request_pin.prices,
                is_gateway=request_pin.is_gateway,
            ),
            limits=SubagentLimits(
                context_window=request_pin.context_window,
                max_rounds=request_pin.pin.max_rounds,
            ),
            callbacks=SubagentCallbacks(
                on_response=_note_response,
                is_stopped=deps.is_stopped,
                charge_tool_calls=_charge_tool_calls,
                request_model=_request_model,
            ),
            base=SubagentBase(
                base_revision=deps.attempt.base_revision,
                base_tip=deps.attempt.base_tip,
            ),
        )
    except PinViolation as exc:
        # A pin-violating Advisor ends with no report (§9.1, §12): its own
        # spend already settled from the carried response — or, where the
        # violation was observed on a failed request, charged at its hold's
        # worst case (§11.4) — and the violation propagates, halting the
        # Worker as on the Pinned Model.
        if first_hold is not None:
            if exc.response is None:
                first_hold.charge(origin="subagent")
            else:
                first_hold.settle(
                    response_usage(
                        exc.response,
                        request_pin.prices,
                        is_gateway=request_pin.is_gateway,
                    ),
                    step.id,
                    origin="subagent",
                    responses=1,
                )
        pin_cell = deps.budgets.step_by_origin(step.id)["subagent"] - before_cell
        pin_payload: dict[str, object] = {
            "attempt_id": deps.attempt.attempt_id,
            "step_id": step.id,
            "seq": seq,
            "call_id": call_id,
            "pin_id": pin_id,
            "reported": False,
            "answering_model": exc.observed,
            "response_models": [exc.observed],
            "ending": "pin-violation",
            "duration_seconds": 0.0,
            "usage": pin_cell.as_readable(),
            "max_rounds": request_pin.pin.max_rounds,
        }
        if member_state.peak is not None:
            pin_payload["conversation_context_peak"] = member_state.peak.to_record()
        record_event(
            ADVISOR_ENDED_KIND,
            f"advisor ended {call_id!r}",
            pin_payload,
        )
        raise
    # The context guard can end the member before its first request: no
    # request ran, so the spawn-time hold is still open. Settle it empty —
    # the member spent nothing — so the ended cell reads all zero.
    if first_hold is not None:
        first_hold.close()
    ending: AdvisorEnding = result.reason
    member_cell = deps.budgets.step_by_origin(step.id)["subagent"] - before_cell
    ended_payload: dict[str, object] = {
        "attempt_id": deps.attempt.attempt_id,
        "step_id": step.id,
        "seq": seq,
        "call_id": call_id,
        "pin_id": pin_id,
        "reported": result.status == "reported",
        "answering_model": last_reported_model(response_models),
        "response_models": list(response_models),
        "ending": ending,
        "duration_seconds": result.duration_seconds,
        "usage": member_cell.as_readable(),
        "max_rounds": result.max_rounds,
    }
    if result.peak_context is not None:
        ended_payload["conversation_context_peak"] = result.peak_context.to_record()
    if result.provider_error is not None:
        ended_payload["provider_error"] = result.provider_error
    if result.end_context is not None:
        ended_payload["conversation_context"] = result.end_context.to_record()
        if request_pin.context_window is not None:
            ended_payload["usable_threshold"] = request_pin.context_window.usable_threshold
    if ending == "context-window":
        if result.context_cause is not None:
            ended_payload["context_cause"] = result.context_cause
        if result.overflow_signal is not None:
            ended_payload["overflow_signal"] = result.overflow_signal
    record_event(
        ADVISOR_ENDED_KIND,
        f"advisor ended {call_id!r}",
        ended_payload,
    )
    consultation = AdvisorConsultation(
        question_preview=preview, ending=ending, pin_id=pin_id
    )
    return (
        advisor_tool_result_text(result, preview),
        consultation,
        result.billable_tool_calls,
        result.limit_fact,
    )
