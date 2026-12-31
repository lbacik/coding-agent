"""Narrow ledger protocols for per-concern callers.

Each protocol names only the ledger surface its callers use, so
``inputs/claim.py``, ``runtime/step_finalisation.py`` and
``runtime/step_publication.py`` are typed against the area they need
instead of the full :class:`RunLedger`. The facade satisfies every
protocol structurally; tests keep building a real ledger.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from coding_agent.ledger.records import (
    AttemptPin,
    AttemptRecord,
    MergePending,
    OutcomeRecord,
    PinnedCommentSet,
    StepEffectRecord,
    StepExecutionRecord,
    StepTransitionRecord,
)
from coding_agent.ledger.stores.types import AttemptState

if TYPE_CHECKING:
    from coding_agent.inputs.comments import PinnedComment
    from coding_agent.inputs.linked_issue import (
        LinkedIssueCommentsPin,
        LinkedIssuePin,
    )

class ClaimLedger(Protocol):
    """The ledger surface the claim path needs (intake, pins and claim writes)."""

    def get_attempt(self, attempt_id: str) -> AttemptRecord:
        ...

    def get_outcome(self, attempt_id: str) -> OutcomeRecord | None:
        ...

    def next_workflow_attempt_number(
        self, workflow_id: str, input_number: int
    ) -> int:
        ...

    def open_attempt_if_intake_open(
        self,
        attempt_id: str,
        *,
        effective_configuration: Mapping[str, object],
        fingerprint: str | None = None,
        base_revision: str | None = None,
        agent_identity_id: int | None = None,
        assigned_by_us: bool | None = None,
    ) -> AttemptRecord | None:
        ...

    def record_attempt_pin(self, pin: AttemptPin) -> AttemptPin:
        ...

    def set_attempt_claim_pins(
        self, attempt_id: str, *, fingerprint: str, base_revision: str
    ) -> None:
        ...

    def confirm_priority_claim(
        self, attempt_id: str, request_id: str, *, detail: str
    ) -> None:
        ...

    def set_attempt_state(
        self, attempt_id: str, state: AttemptState, *, reason: str | None = None
    ) -> None:
        ...

    def archive_dir_for(self, attempt_id: str) -> Path | None:
        ...

    def record_pinned_comments(
        self,
        attempt_id: str,
        comments: Sequence[PinnedComment],
        *,
        issue_author_id: int | None,
        owner_id: int | None,
        agent_id: int | None,
    ) -> str:
        ...

    def record_pinned_linked_issue(
        self, attempt_id: str, pin: LinkedIssuePin
    ) -> None:
        ...

    def get_pinned_linked_issue(
        self, attempt_id: str
    ) -> LinkedIssuePin | None:
        ...

    def record_pinned_linked_issue_comments(
        self, attempt_id: str, pin: LinkedIssueCommentsPin
    ) -> LinkedIssueCommentsPin:
        ...

    def get_pinned_linked_issue_comments(
        self, attempt_id: str
    ) -> LinkedIssueCommentsPin | None:
        ...

    def resolve_next_command(
        self, request_id: str, acknowledgement: str, *, detail: str
    ) -> bool:
        ...

    def release_priority_claim(
        self, attempt_id: str, request_id: str, *, detail: str, reason: str | None = None
    ) -> None:
        ...

    def set_assigned_by_us(self, attempt_id: str, assigned: bool) -> None:
        ...

    def record_step_effect_intent(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        rendered_payload: str,
        expected_target: Mapping[str, object],
    ) -> StepEffectRecord:
        ...

    def record_step_effect_receipt(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        remote_id: str | None = None,
    ) -> StepEffectRecord:
        ...


class FinalisationLedger(Protocol):
    """The ledger surface step finalisation needs (reads plus terminal writes)."""
    def record_step_effect_not_performed(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        reason: str,
    ) -> StepEffectRecord:
        ...

    def get_pinned_comment_set(self, attempt_id: str) -> PinnedCommentSet | None:
        ...

    def get_pinned_comments(self, attempt_id: str) -> list[PinnedComment] | None:
        ...

    def get_attempt(self, attempt_id: str) -> AttemptRecord:
        ...

    def record_step_effect_intent(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        rendered_payload: str,
        expected_target: Mapping[str, object],
    ) -> StepEffectRecord:
        ...

    def record_step_effect_receipt(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        remote_id: str | None = None,
    ) -> StepEffectRecord:
        ...

    def get_step_effect(
        self, attempt_id: str, step_id: str, execution_number: int, ordinal: int
    ) -> StepEffectRecord | None:
        ...

    def list_step_effects(self, attempt_id: str) -> tuple[StepEffectRecord, ...]:
        ...

    def list_step_transitions(self, attempt_id: str) -> tuple[StepTransitionRecord, ...]:
        ...

    def list_step_executions(self, attempt_id: str) -> tuple[StepExecutionRecord, ...]:
        ...

    def close_interrupted_step_executions(
        self, attempt_id: str, *, reason: str = "process-loss"
    ) -> int:
        ...

    def get_outcome(self, attempt_id: str) -> OutcomeRecord | None:
        ...

    def set_attempt_state(self, attempt_id: str, state: AttemptState) -> None:
        ...

    def get_attempt_pin(self, attempt_id: str) -> AttemptPin | None:
        ...

    def record_terminal_outcome(
        self,
        attempt_id: str,
        *,
        outcome: str,
        reason: str,
        pull_request_body: str = "",
        terminal_comment_body: str = "",
        writes: tuple[str, ...] | list[str] = (),
    ) -> OutcomeRecord:
        ...


class PublicationLedger(Protocol):
    """The ledger surface step publication needs."""

    def record_step_effect_intent(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        rendered_payload: str,
        expected_target: Mapping[str, object],
    ) -> StepEffectRecord:
        ...

    def record_step_effect_receipt(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        remote_id: str | None = None,
    ) -> StepEffectRecord:
        ...

    def list_step_executions(self, attempt_id: str) -> tuple[StepExecutionRecord, ...]:
        ...

    def record_step_effect_not_performed(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        reason: str,
    ) -> StepEffectRecord:
        ...


class StepEffectLedger(Protocol):
    """The ledger surface step-effect writes need (intent, receipt, verdict)."""

    def record_step_effect_intent(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        rendered_payload: str,
        expected_target: Mapping[str, object],
    ) -> StepEffectRecord:
        ...

    def record_step_effect_receipt(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        remote_id: str | None = None,
    ) -> StepEffectRecord:
        ...

    def record_step_effect_not_performed(
        self,
        attempt_id: str,
        step_id: str,
        execution_number: int,
        ordinal: int,
        *,
        reason: str,
    ) -> StepEffectRecord:
        ...


class AttemptLookup(Protocol):
    """The ledger surface a finished-attempt read-back needs."""

    def get_attempt(self, attempt_id: str) -> AttemptRecord | None:
        ...

    def get_outcome(self, attempt_id: str) -> OutcomeRecord | None:
        ...


class LocalOperationLedger(StepEffectLedger, Protocol):
    """The ledger surface local operation steps need (merge plus effects)."""

    def record_merge_pending(
        self,
        attempt_id: str,
        *,
        base_tip: str,
        auto_tree: str,
        conflicted_paths: tuple[str, ...] | list[str],
    ) -> None:
        ...

    def get_merge_pending(self, attempt_id: str) -> MergePending | None:
        ...

    def clear_merge_pending(self, attempt_id: str) -> None:
        ...


class PublishingOperationLedger(LocalOperationLedger, PublicationLedger, Protocol):
    """The ledger surface publishing operation steps need.

    Publishing steps delegate local operations (merge plus effects) and run
    publishing executors (documents plus effect verdicts): the composition
    of both narrow surfaces, never the full ledger.
    """

    ...
