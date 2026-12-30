"""One Step Execution's counters, meters, Execution Summary and every way it ends (§9.6, §9.7)."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from langchain_core.messages import (
    BaseMessage,
)

if TYPE_CHECKING:
    pass

from coding_agent.ledger.store import BudgetSnapshot
from coding_agent.runtime.ceilings import (
    ORIGINS,
    OriginCell,
    UsageTotals,
)
from coding_agent.runtime.conversation_context import (
    ConversationContext,
    ConversationContextState,
)
from coding_agent.runtime.exchange import ExchangeUnit
from coding_agent.runtime.graph.advisor import (
    AdvisorConsultation,
)
from coding_agent.runtime.graph.step_deps import (
    AgentStepDeps,
    AgentStepOutcome,
    AgentStepStatus,
)
from coding_agent.runtime.redaction import (
    Redactable,
    registry_from,
)
from coding_agent.runtime.step_limits import (
    DEADLINE_MOMENT,
    LimitFact,
)
from coding_agent.workflow.schema import (
    HARD_CONTEXT_RESULT,
    SOFT_CONTEXT_RESULT,
    FieldType,
    WorkflowStep,
)

CONTEXT_THRESHOLD_KIND = "context_threshold"
"""Run Ledger event kind: the main conversation reached the Usable Threshold.

Recorded once, as the Step Execution ends ``limit-exceeded`` on the context
threshold, with the crossing Conversation Context and the Usable Threshold
(§13.2); the operator's ``context_peak`` scans it beside ``model_response``.
"""


HARD_CONTEXT_THRESHOLD_KIND = "hard_context_threshold"
"""Run Ledger event kind: the main conversation reached a step's Hard Context Threshold.

Recorded once, as a Step Execution on a step carrying its own
``context-thresholds`` policy reports the ``hard-context-threshold`` Step
Result, with the crossing Conversation Context and the Hard Usable Threshold
in force (§3, §13.2); the operator's ``context_peak`` scans it beside
``model_response``.
"""


SOFT_CONTEXT_THRESHOLD_KIND = "soft_context_threshold"
"""Run Ledger event kind: the main conversation reached a step's Soft Context Threshold.

Recorded once, as a Step Execution on a step whose ``context-thresholds``
policy configures ``soft-tokens`` reports the ``soft-context-threshold``
Step Result, with the crossing Conversation Context and the Soft Usable
Threshold in force (§3, §13.2); the operator's ``context_peak`` scans it
beside ``model_response``. The hard guard is evaluated first, so this event
implies the crossing sat at or below the Hard Usable Threshold.
"""


EXECUTION_SUMMARY_CAP_BYTES = 8 * 1024
"""Code-owned cap on the redacted Execution Summary (§9.7)."""


@dataclass
class ExecutionTally:
    """One Step Execution's mutable counters and every way it can end (§9.6).

    Owned by the agent loop: the loop mutates the counters and the events as
    it runs, and every ``AgentStepOutcome`` the loop
    returns is built by one of these methods — the loop holds no
    outcome-building code of its own. The deadline ``LimitFact`` fallback
    (an ``attempt-ceiling`` / ``wall-clock-minutes`` fact at
    ``DEADLINE_MOMENT`` where ``check_after_spend`` returns none) lives in
    :meth:`deadline` alone.

    The hand-built zero shapes (prefix-too-large, missing inputs) carry the
    full meter shape with zeros per Usage Origin — never missing fields.
    The context-threshold shape is the ordinary ``limit-exceeded`` shape:
    the tally's counters plus the execution's own meter delta per origin.
    """

    deps: AgentStepDeps
    step: WorkflowStep
    seq: int
    baseline: UsageTotals
    """This Step Execution's meter spend at open; usage deltas from here."""
    baseline_by_origin: dict[str, OriginCell] = field(default_factory=dict)
    """This Step Execution's per-origin meter at open; origin deltas from here."""

    model_calls: int = 0
    tool_calls: int = 0
    subagent_reports: int = 0
    advisor_consultations: list[AdvisorConsultation] = field(default_factory=list)
    """Every ended ``ask_advisor`` call, in call order, for the summary (§9)."""
    corrections: int = 0
    events: list[dict[str, object]] = field(default_factory=list)
    history_units: list[ExchangeUnit] = field(default_factory=list)
    """Complete Exchange Units so far, in order (§8).

    Appended only when an assistant turn's tool results are all present;
    a trailing response with pending calls is dropped as a whole.
    """
    _event_lock: threading.Lock = field(
        default_factory=threading.Lock, repr=False, compare=False
    )
    """Serialises append + ledger write so tally order equals ledger order.

    Concurrent Sub-agent members record through this one tally (ADR 0020):
    without the lock, two threads could append in one order and write to
    the Run Ledger in the reverse order.
    """
    opening_tail: tuple[BaseMessage, ...] = ()
    """This execution's opening after the header and input (§8)."""
    context_state: ConversationContextState = field(
        default_factory=ConversationContextState
    )
    """The main conversation's anchoring state (§9.9).

    A new Step Execution starts a fresh state, so its first request is
    measured ``estimated``; every accepted main-conversation
    response anchors it. Sub-agents never touch this state — each admitted
    member anchors its own.
    """

    def record_event(
        self, kind: str, detail: str, payload: dict[str, object]
    ) -> None:
        """Record one Run Ledger event for this Step Execution (§13.2)."""
        with self._event_lock:
            self.events.append({"kind": kind, "detail": detail, "payload": payload})
            self.deps.ledger.record(
                self.deps.attempt.attempt_id,
                kind,
                BudgetSnapshot(elapsed_seconds=0.0, usage=UsageTotals()),
                detail=detail,
                payload=payload,
            )

    def _counters(self) -> dict[str, object]:
        """The three usage counters carried by every metered outcome."""
        return {
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "subagent_reports": self.subagent_reports,
        }

    def _meter_usage(self) -> dict[str, object]:
        """This Step Execution's own meter spend: now minus open (§11.2)."""
        usage: dict[str, object] = dict(self._counters())
        usage.update(
            _meter_usage_dict(
                self.deps, self.step.id, self.baseline, self.baseline_by_origin
            )
        )
        return usage

    def _spend(self) -> dict[str, object]:
        """The Execution Summary spend: counters plus the meter delta."""
        return _spend_dict(
            self.deps,
            self.step.id,
            {
                "model_calls": self.model_calls,
                "tool_calls": self.tool_calls,
                "subagent_reports": self.subagent_reports,
            },
            self.baseline,
            self.baseline_by_origin,
        )

    def _summary(
        self,
        limit: Mapping[str, object] | None,
        spend: Mapping[str, object],
        provider_failure: Mapping[str, object] | None = None,
    ) -> dict[str, object]:
        """The runtime-composed Execution Summary for an outcome (§9.7)."""
        return compose_execution_summary(
            changed_files=self.deps.changed_files,
            commands=list(_commands(self.deps)),
            evidence=_evidence_view(self.deps),
            limit=limit,
            spend=spend,
            redactions=self.deps.redactions,
            provider_failure=provider_failure,
            advisor_consultations=list(self.advisor_consultations),
        )

    def limit(self, fact: LimitFact, detail: str) -> AgentStepOutcome:
        """End ``limit-exceeded`` on the crossed ``fact`` (§11.7)."""
        return AgentStepOutcome(
            status="limit-exceeded",
            result_name=None,
            payload=None,
            artifacts={},
            summary=self._summary(fact.to_dict(), self._spend()),
            usage=self._meter_usage(),
            detail=detail,
            corrections=self.corrections,
            limit_fact=fact.to_dict(),
            events=tuple(self.events),
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def deadline(self, detail: str) -> AgentStepOutcome:
        """End ``limit-exceeded`` on the remaining wall-clock time (§11.5).

        The one owner of the deadline ``LimitFact`` fallback: where settled
        spend crossed no limit, the fact is an ``attempt-ceiling`` /
        ``wall-clock-minutes`` fact at ``DEADLINE_MOMENT``; otherwise the
        crossed fact re-stamped at ``DEADLINE_MOMENT``.
        """
        fact = self.deps.budgets.check_after_spend(
            self.step.id, moment=DEADLINE_MOMENT
        )
        if fact is None:
            fact = LimitFact(
                scope="attempt-ceiling",
                dimensions=("wall-clock-minutes",),
                limit={},
                spend={},
                moment=DEADLINE_MOMENT,
            )
        else:
            fact = LimitFact(
                scope=fact.scope,
                dimensions=fact.dimensions,
                limit=dict(fact.limit),
                spend=dict(fact.spend),
                moment=DEADLINE_MOMENT,
            )
        return self.limit(fact, detail)

    def error(
        self,
        detail: str,
        limit: Mapping[str, object] | None = None,
    ) -> AgentStepOutcome:
        """End ``error`` with the metered usage (§9.6).

        ``limit`` reaches the Execution Summary only — an ``error`` end
        carries no ``limit_fact`` — and the iteration backstop passes its
        ``step`` / ``iteration-backstop`` record here.
        """
        return AgentStepOutcome(
            status="error",
            result_name=None,
            payload=None,
            artifacts={},
            summary=self._summary(limit, self._spend()),
            usage=self._meter_usage(),
            detail=detail,
            corrections=self.corrections,
            events=tuple(self.events),
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def provider_error(
        self,
        detail: str,
        provider_failure: Mapping[str, object],
    ) -> AgentStepOutcome:
        """End ``error`` on a non-retryable or exhausted provider failure (§9.6).

        The failed request's hold is already charged at its worst case by
        the shared model-request lifecycle (§11.4); this only ends the Step
        Execution, naming the provider error class and status in the detail
        and in the Execution Summary's ``provider_failure`` marker. The
        marker is the durable fact the poll loop reads to count the routed
        ``error`` toward the halt-after-three (§4.4).
        """
        return AgentStepOutcome(
            status="error",
            result_name=None,
            payload=None,
            artifacts={},
            summary=self._summary(None, self._spend(), provider_failure),
            usage=self._meter_usage(),
            detail=detail,
            corrections=self.corrections,
            events=tuple(self.events),
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def reported(
        self, result_name: str, payload: dict[str, object]
    ) -> AgentStepOutcome:
        """End reported with the named Step Result and its payload (§9.5)."""
        assert self.step.agent is not None
        artifacts = store_step_artifacts(
            step_id=self.step.id,
            seq=self.seq,
            result_name=result_name,
            payload=payload,
            schema=self.step.agent.results[result_name],
            archive_dir=self.deps.archive_dir,
            redactions=self.deps.redactions,
        )
        return AgentStepOutcome(
            status="reported",
            result_name=result_name,
            payload=dict(payload),
            artifacts=artifacts,
            summary=self._summary(None, self._spend()),
            usage=self._meter_usage(),
            detail=f"reported {result_name}",
            corrections=self.corrections,
            events=tuple(self.events),
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def prefix_too_large(self) -> AgentStepOutcome:
        """End ``error``: the Pinned Prefix fits no usable context (§9.2)."""
        include_by_origin = self.deps.budgets.origins_enabled()
        zero_spend: dict[str, object] = {
            "model_calls": 0,
            "tool_calls": 0,
            "subagent_reports": 0,
        }
        zero_spend.update(_zero_meter_fields(include_by_origin=include_by_origin))
        summary = compose_execution_summary(
            changed_files=self.deps.changed_files,
            commands=[],
            evidence={},
            limit={"scope": "step", "reason": "prefix-too-large"},
            spend=dict(zero_spend),
            redactions=self.deps.redactions,
        )
        usage: dict[str, object] = {
            "model_calls": 0,
            "tool_calls": 0,
            "subagent_reports": 0,
        }
        usage.update(_zero_meter_fields(include_by_origin=include_by_origin))
        return AgentStepOutcome(
            status="error",
            result_name=None,
            payload=None,
            artifacts={},
            summary=summary,
            usage=usage,
            detail="the Pinned Prefix does not fit the usable context",
            corrections=0,
            limit_fact={"scope": "step", "reason": "prefix-too-large"},
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def missing_inputs(self, detail: str) -> AgentStepOutcome:
        """End ``error``: a required declared input cannot be satisfied (§9.7)."""
        include_by_origin = self.deps.budgets.origins_enabled()
        zero_spend: dict[str, object] = {
            "model_calls": 0,
            "tool_calls": 0,
            "subagent_reports": 0,
        }
        zero_spend.update(_zero_meter_fields(include_by_origin=include_by_origin))
        summary = compose_execution_summary(
            changed_files=self.deps.changed_files,
            commands=[],
            evidence={},
            limit=None,
            spend=dict(zero_spend),
            redactions=self.deps.redactions,
        )
        usage: dict[str, object] = {
            "model_calls": 0,
            "tool_calls": 0,
            "subagent_reports": 0,
        }
        usage.update(_zero_meter_fields(include_by_origin=include_by_origin))
        return AgentStepOutcome(
            status="error",
            result_name=None,
            payload=None,
            artifacts={},
            summary=summary,
            usage=usage,
            detail=detail,
            corrections=0,
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def _threshold_end(
        self,
        crossing: ConversationContext,
        usable_threshold: int,
        *,
        reason: str,
        event_kind: str,
        event_detail: str,
        status: AgentStepStatus,
        result_name: str | None,
        payload: dict[str, object] | None,
        detail: str,
        include_limit_fact: bool,
    ) -> AgentStepOutcome:
        """One threshold end: the shared record behind all three guards.

        The ``limit-exceeded`` end carries the limit as its ``limit_fact``;
        the routed hard/soft Step Results carry the same record in the
        Execution Summary only, so the operator's outcome reason reads the
        Workflow End the handoff reaches.
        """
        limit: dict[str, object] = {
            "scope": "step",
            "reason": reason,
            "conversation_context": crossing.to_record(),
            "usable_threshold": usable_threshold,
        }
        self.record_event(
            event_kind,
            event_detail,
            {
                "conversation_context": crossing.to_record(),
                "usable_threshold": usable_threshold,
            },
        )
        return AgentStepOutcome(
            status=status,
            result_name=result_name,
            payload=payload,
            artifacts={},
            summary=self._summary(limit, self._spend()),
            usage=self._meter_usage(),
            detail=detail,
            corrections=self.corrections,
            limit_fact=limit if include_limit_fact else None,
            events=tuple(self.events),
            history=tuple(self.history_units),
            opening_tail=self.opening_tail,
        )

    def context_threshold(
        self, crossing: ConversationContext, usable_threshold: int
    ) -> AgentStepOutcome:
        """End ``limit-exceeded``: the next request would cross the threshold (§9.9).

        The main conversation stops growing before a request whose
        Conversation Context exceeds the Usable Threshold; the Workflow
        routes the ``limit-exceeded`` result (for example to an AI-assisted
        handoff step). The limit and the ``context_threshold`` Run Ledger
        event carry the crossing Conversation Context and the Usable
        Threshold in force (§13.2).
        """
        return self._threshold_end(
            crossing,
            usable_threshold,
            reason="context-threshold",
            event_kind=CONTEXT_THRESHOLD_KIND,
            event_detail=f"context threshold in {self.step.id}#{self.seq}",
            status="limit-exceeded",
            result_name=None,
            payload=None,
            detail=(
                f"the conversation context ({crossing.value} tokens, "
                f"{crossing.basis}) would exceed the usable threshold "
                f"({usable_threshold} tokens)"
            ),
            include_limit_fact=True,
        )

    def hard_context_threshold(
        self, crossing: ConversationContext, usable_threshold: int
    ) -> AgentStepOutcome:
        """End reported with the ``hard-context-threshold`` Step Result (§3).

        The step carries its own ``context-thresholds`` policy: the next
        main-conversation request would cross the policy's Hard Usable
        Threshold, so the request is never sent — no Admission hold is taken
        and no provider call runs — and the Workflow routes the hard Step
        Result onward to the model-free Hard Handoff. The
        ``hard_context_threshold`` Run Ledger event and the Execution
        Summary's limit record carry the crossing Conversation Context and
        the Hard Usable Threshold in force (§13.2). The outcome carries no
        ``limit_fact``: it is a routed Step Result, not a ``limit-exceeded``
        end, so the operator's outcome reason reads the Workflow End the
        Hard Handoff reaches.
        """
        return self._threshold_end(
            crossing,
            usable_threshold,
            reason=HARD_CONTEXT_RESULT,
            event_kind=HARD_CONTEXT_THRESHOLD_KIND,
            event_detail=f"hard context threshold in {self.step.id}#{self.seq}",
            status="reported",
            result_name=HARD_CONTEXT_RESULT,
            payload={},
            detail=(
                f"the conversation context ({crossing.value} tokens, "
                f"{crossing.basis}) would exceed the hard usable threshold "
                f"({usable_threshold} tokens)"
            ),
            include_limit_fact=False,
        )

    def soft_context_threshold(
        self, crossing: ConversationContext, usable_threshold: int
    ) -> AgentStepOutcome:
        """End reported with the ``soft-context-threshold`` Step Result (§3).

        The step's ``context-thresholds`` policy configures ``soft-tokens``:
        the next main-conversation request would cross the policy's Soft
        Usable Threshold without crossing the hard one, so the request is
        never sent — no Admission hold is taken and no provider call runs —
        and the Workflow routes the soft Step Result onward over the
        step-local inheriting Route to the Reserved receiver, which writes
        its handoff note from the inherited history. The
        ``soft_context_threshold`` Run Ledger event and the Execution
        Summary's limit record carry the crossing Conversation Context and
        the Soft Usable Threshold in force (§13.2). The outcome carries no
        ``limit_fact``: it is a routed Step Result, not a ``limit-exceeded``
        end, so the operator's outcome reason reads the Workflow End the
        receiver's continuation reaches.
        """
        return self._threshold_end(
            crossing,
            usable_threshold,
            reason=SOFT_CONTEXT_RESULT,
            event_kind=SOFT_CONTEXT_THRESHOLD_KIND,
            event_detail=f"soft context threshold in {self.step.id}#{self.seq}",
            status="reported",
            result_name=SOFT_CONTEXT_RESULT,
            payload={},
            detail=(
                f"the conversation context ({crossing.value} tokens, "
                f"{crossing.basis}) would exceed the soft usable threshold "
                f"({usable_threshold} tokens)"
            ),
            include_limit_fact=False,
        )


def _commands(deps: AgentStepDeps) -> list[dict[str, str]]:
    existing: object = deps.__dict__.setdefault("_agent_commands", [])
    assert isinstance(existing, list)
    typed: list[dict[str, str]] = existing
    return typed


def compose_execution_summary(
    *,
    changed_files: Sequence[str],
    commands: Sequence[Mapping[str, str]],
    evidence: Mapping[str, object],
    limit: Mapping[str, object] | None,
    spend: Mapping[str, object],
    redactions: Redactable = None,
    provider_failure: Mapping[str, object] | None = None,
    advisor_consultations: Sequence[AdvisorConsultation] = (),
) -> dict[str, object]:
    """The runtime-composed Execution Summary (`<step>.facts`, §9.7).

    Redacted and size-capped. It holds the changed files, the commands and
    their results, revision-bound evidence, the limit crossed and the spend.
    A Step
    Execution that ended ``error`` on a provider failure (§9.6) also carries
    the ``provider_failure`` marker — the error class, the HTTP status where
    there is one, and whether it was a context overflow — composed before
    the redaction and the cap like every other field. Where the Step
    Execution consulted an Advisor, it also lists each consultation in call
    order — the first 120 characters of its question, its ending and its
    pin (§9). The key rides only on executions that consulted one:
    executions without an Advisor record byte-identical bytes without it.
    It never includes the Transcript or model message content.
    """
    registry = registry_from(redactions)
    summary: dict[str, object] = {
        "changed_files": list(changed_files),
        "commands": [dict(item) for item in commands],
        "evidence": dict(evidence),
        "limit": dict(limit) if limit is not None else None,
        "spend": dict(spend),
    }
    if provider_failure is not None:
        summary["provider_failure"] = dict(provider_failure)
    if advisor_consultations:
        summary["advisor_consultations"] = [
            {
                "question_preview": item.question_preview,
                "ending": item.ending,
                "pin_id": item.pin_id,
            }
            for item in advisor_consultations
        ]
    redacted = registry.redact_json(summary)
    assert isinstance(redacted, dict)
    encoded = json.dumps(redacted, sort_keys=True, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > EXECUTION_SUMMARY_CAP_BYTES:
        trimmed: dict[str, object] = dict(redacted)
        trimmed["commands"] = []
        trimmed["truncated"] = True
        encoded = json.dumps(trimmed, sort_keys=True, separators=(",", ":"))
        while len(encoded.encode("utf-8")) > EXECUTION_SUMMARY_CAP_BYTES:
            files_value = trimmed.get("changed_files")
            if not isinstance(files_value, list) or not files_value:
                break
            trimmed["changed_files"] = files_value[:-1]
            encoded = json.dumps(trimmed, sort_keys=True, separators=(",", ":"))
        while len(encoded.encode("utf-8")) > EXECUTION_SUMMARY_CAP_BYTES:
            evidence_value = trimmed.get("evidence")
            if not isinstance(evidence_value, dict) or not evidence_value:
                break
            evidence_value.pop(next(iter(evidence_value)))
            encoded = json.dumps(trimmed, sort_keys=True, separators=(",", ":"))
        return trimmed
    return redacted


def store_step_artifacts(
    *,
    step_id: str,
    seq: int,
    result_name: str,
    payload: Mapping[str, object],
    schema: Mapping[str, FieldType],
    archive_dir: Path | None,
    redactions: Redactable = None,
) -> dict[str, str]:
    """Store one Step Artifact per `document` payload field (§9.6).

    Named, immutable and redacted; stored outside the Target Repository
    tree, in the Attempt Archive. There is no artifact-writing tool.
    """
    registry = registry_from(redactions)
    stored: dict[str, str] = {}
    for name, field_type in schema.items():
        if field_type not in ("document", "trusted-document"):
            continue
        content = payload.get(name)
        assert isinstance(content, str)
        redacted = registry.redact(content)
        if archive_dir is not None:
            archive_dir.mkdir(parents=True, exist_ok=True)
            target = archive_dir / f"{step_id}.{seq}.{name}.md"
            if target.is_file():
                existing = target.read_text(encoding="utf-8")
                assert existing == redacted, f"artifact {target} is immutable"
            else:
                target.write_text(redacted, encoding="utf-8")
            stored[name] = str(target)
        else:
            stored[name] = redacted
    _ = result_name
    return stored


def _zero_origin_cells() -> dict[str, object]:
    """Zero per-origin cells, in flush order, as readable payload."""
    return {origin: OriginCell().as_readable() for origin in ORIGINS}


def _zero_meter_fields(*, include_by_origin: bool = True) -> dict[str, object]:
    """Zero meter fields plus zero per-origin cells for unmetered paths.

    ``by_origin`` travels only where per-origin tracking is enabled: an
    archived Attempt restored without it records no per-origin key, so the
    zeros of an unmetered path are never restarted against a restored total
    and sums read ``unavailable`` instead of 0.
    """
    fields: dict[str, object] = {
        "tokens": 0,
        "effective_tokens": 0,
        "cost_usd": 0.0,
        "tool_calls_meter": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    if include_by_origin:
        fields["by_origin"] = _zero_origin_cells()
    return fields


def _meter_usage_dict(
    deps: AgentStepDeps,
    step_id: str,
    baseline: UsageTotals,
    baseline_by_origin: Mapping[str, OriginCell] | None = None,
) -> dict[str, object]:
    """This Step Execution's own meter spend: the step meter now minus open.

    The step meter stays cumulative across executions of the step (routing
    back never renews the Step Allowance, §11.2); the recorded usage is the
    delta spent between this execution's open and its end, so summing the
    executions equals the Attempt meter. ``by_origin`` carries the same
    cells per Usage Origin: the step meter per origin now minus open. The
    key travels only where per-origin tracking is enabled — an archived
    Attempt restored without it records no per-origin key, so old spend is
    never assigned to an origin and sums read ``unavailable`` instead of 0.
    """
    delta = deps.budgets.step_totals(step_id) - baseline
    fields: dict[str, object] = {
        "tokens": delta.tokens,
        "effective_tokens": delta.effective_tokens,
        "cost_usd": delta.cost_usd,
        "tool_calls_meter": delta.tool_calls,
        "input_tokens": delta.input_tokens,
        "output_tokens": delta.output_tokens,
        "cache_read_tokens": delta.cache_read_tokens,
        "cache_write_tokens": delta.cache_write_tokens,
    }
    if deps.budgets.origins_enabled():
        now_by_origin = deps.budgets.step_by_origin(step_id)
        base = dict(baseline_by_origin) if baseline_by_origin is not None else {}
        by_origin: dict[str, object] = {}
        for origin in ORIGINS:
            open_cell = base.get(origin)
            if not isinstance(open_cell, OriginCell):
                open_cell = OriginCell()
            by_origin[origin] = (now_by_origin[origin] - open_cell).as_readable()
        fields["by_origin"] = by_origin
    return fields


def _spend_dict(
    deps: AgentStepDeps,
    step_id: str,
    extra: Mapping[str, object],
    baseline: UsageTotals,
    baseline_by_origin: Mapping[str, OriginCell] | None = None,
) -> dict[str, object]:
    spend: dict[str, object] = dict(extra)
    spend.update(_meter_usage_dict(deps, step_id, baseline, baseline_by_origin))
    return spend


def _evidence_view(deps: AgentStepDeps) -> dict[str, object]:
    return {
        test_id: {"passed": passed, "tree": tree}
        for test_id, (passed, tree) in deps.evidence._records.items()
    }
