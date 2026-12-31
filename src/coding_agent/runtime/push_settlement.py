"""Durable git push settlement: repeat the recorded fast-forward once (§14.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §14.1 (every
push records an Effect Intent before the remote write with the remote ref
and the expected and intended heads, then its Effect Receipt separately)
and §14.2 (settlement on restart: look the write up remotely by its Effect
Intent key; a landed write records the receipt and is never written twice;
an absent write is performed once where the factual preconditions hold,
otherwise recorded ``not-performed``).

A push intent's ``expected_target`` carries ``operation:
commit-and-push``, ``branch``, ``revision`` (the intended head),
``expected_head`` (the prior remote state, ``""`` for absent) and
``remote_ref`` (``refs/heads/<branch>``). Settlement needs no workspace
to recognise a landed push: the remote ref already serving the intended
SHA records the receipt. Repeating the absent write re-checks the active
Claim and the Gate and the expected prior ref state, then pushes the
recorded SHA fast-forward only. A ref moved by another writer is left
untouched.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from coding_agent.inputs.gates import GateResult
from coding_agent.ledger.store import RunLedger, StepEffectRecord
from coding_agent.runtime.git import GitTimeout


@dataclass(frozen=True)
class PushTarget:
    """The recorded fast-forward write: branch, intended and expected heads."""

    branch: str
    revision: str
    expected_head: str | None
    remote_ref: str

    def to_dict(self) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return {
            "operation": "commit-and-push",
            "branch": self.branch,
            "revision": self.revision,
            "expected_head": self.expected_head or "",
            "remote_ref": self.remote_ref,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> PushTarget:
        """Parse today's ``expected_target`` dict; total over old rows."""
        branch = data.get("branch")
        revision = data.get("revision")
        expected = data.get("expected_head")
        ref = data.get("remote_ref")
        branch_s = branch if isinstance(branch, str) else ""
        revision_s = revision if isinstance(revision, str) else ""
        if isinstance(expected, str):
            expected_s: str | None = expected or None
        else:
            expected_s = None
        ref_s = (
            ref
            if isinstance(ref, str) and ref
            else f"refs/heads/{branch_s}"
        )
        return cls(
            branch=branch_s,
            revision=revision_s,
            expected_head=expected_s,
            remote_ref=ref_s,
        )


def push_target_from_intent(intent: StepEffectRecord) -> PushTarget | None:
    """The push target for one stored intent, or ``None`` where not a push."""
    target = intent.expected_target or {}
    if not isinstance(target, dict):
        return None
    if target.get("operation") != "commit-and-push":
        return None
    branch = target.get("branch")
    revision = target.get("revision")
    if not isinstance(branch, str) or not branch:
        return None
    if not isinstance(revision, str) or not revision:
        return None
    return PushTarget.from_dict(target)


def _normalise_expected(value: str | None) -> str | None:
    if value == "":
        return None
    return value


@dataclass(frozen=True)
class OwnHeadForGate:
    """The head the Attempt's own pushes advanced the input to (§7.2).

    ``head`` is ``None`` where the own pushes still leave the head at the
    Claim pin (so the Gate falls back to the pin) or where no derivation
    is possible. ``inconsistent`` marks a receipt chain that cannot be
    trusted as a single chain from the Claim head: the Gate fails closed
    as Drift on it (preserving its other verdicts).
    """

    head: str | None = None
    inconsistent: bool = False


def own_head_for_gate(
    ledger: RunLedger,
    attempt_id: str,
    *,
    claimed_head: str | None,
    head_branch: str | None,
    live_head: str | None,
    live_branch: str | None,
) -> OwnHeadForGate:
    """Reconstruct the Attempt's own head for a Gate re-read (§7.2, #987).

    Walks this Attempt's receipted push targets on the pinned head branch
    as a chain from ``claimed_head``; duplicate identical links are fine,
    but a fork, a loop, a receipt whose ``remote_id`` conflicts with its
    revision, or a receipt left disconnected from the chain is
    inconsistent. An open intent whose expected prior is the reconstructed
    head and whose revision is the live head exempts that live head (one
    such intent only); ``not-performed`` effects are ignored entirely.
    """
    if claimed_head is None or head_branch is None or live_head is None:
        return OwnHeadForGate()
    receipts: list[tuple[StepEffectRecord, PushTarget]] = []
    intents: list[PushTarget] = []
    for record in ledger.list_step_effects(attempt_id):
        if record.status == "not-performed":
            continue
        target = push_target_from_intent(record)
        if target is None or target.branch != head_branch:
            continue
        if record.status == "receipt":
            receipts.append((record, target))
        elif record.status == "intent":
            intents.append(target)
    for record, target in receipts:
        if record.remote_id is not None and record.remote_id != target.revision:
            return OwnHeadForGate(inconsistent=True)
    current = claimed_head
    seen = {claimed_head}
    remaining = list(receipts)
    while True:
        matches = [
            item
            for item in remaining
            if _normalise_expected(item[1].expected_head) == current
        ]
        if not matches:
            break
        revisions = {target.revision for _record, target in matches}
        if len(revisions) > 1:
            return OwnHeadForGate(inconsistent=True)
        next_head = next(iter(revisions))
        if next_head in seen:
            return OwnHeadForGate(inconsistent=True)
        remaining = [
            item
            for item in remaining
            if _normalise_expected(item[1].expected_head) != current
        ]
        seen.add(next_head)
        current = next_head
    if remaining:
        return OwnHeadForGate(inconsistent=True)
    if live_branch == head_branch:
        open_matches = [
            target
            for target in intents
            if _normalise_expected(target.expected_head) == current
            and target.revision == live_head
        ]
        if len(open_matches) > 1:
            return OwnHeadForGate(inconsistent=True)
        if len(open_matches) == 1:
            return OwnHeadForGate(head=live_head)
    return OwnHeadForGate(head=None if current == claimed_head else current)


def settle_push_intent(
    *,
    ledger: RunLedger,
    intent: StepEffectRecord,
    remote_sha: Callable[[str], str | None],
    push_ref: Callable[[str, str], None],
    gate: Callable[[], GateResult] | None = None,
    claim_active: bool = True,
) -> str:
    """Settle one push intent without a receipt (§14.2).

    Returns ``"receipt"`` where the remote ref already serves the intended
    SHA (the receipt is recorded, nothing pushed), ``"performed"`` where
    the absent write was repeated once, or ``"not-performed"`` with its
    reason recorded. A ref moved by another writer is left untouched.
    Lookup and push failures propagate so the intent stays open;
    :class:`CredentialFailure` always propagates.
    """
    if intent.status != "intent":
        return intent.status
    target = push_target_from_intent(intent)
    if target is None:
        return intent.status
    expected = _normalise_expected(target.expected_head)
    remote = remote_sha(target.branch)
    if remote == target.revision:
        ledger.record_step_effect_receipt(
            intent.attempt_id,
            intent.step_id,
            intent.execution_number,
            intent.ordinal,
            remote_id=target.revision,
        )
        return "receipt"
    if not claim_active:
        reason = "withdrawn: no active Claim for this Attempt"
        ledger.record_step_effect_not_performed(
            intent.attempt_id,
            intent.step_id,
            intent.execution_number,
            intent.ordinal,
            reason=reason,
        )
        return "not-performed"
    if gate is not None:
        verdict = gate()
        if verdict.status != "ok":
            reason = f"{verdict.status}: {verdict.reason or verdict.status}"
            ledger.record_step_effect_not_performed(
                intent.attempt_id,
                intent.step_id,
                intent.execution_number,
                intent.ordinal,
                reason=reason,
            )
            return "not-performed"
    if remote != expected:
        reason = "error: the remote branch moved; the push is not performed"
        ledger.record_step_effect_not_performed(
            intent.attempt_id,
            intent.step_id,
            intent.execution_number,
            intent.ordinal,
            reason=reason,
        )
        return "not-performed"
    try:
        push_ref(target.revision, target.branch)
    except GitTimeout:
        # Bounded during shutdown (#994): the push may or may not have
        # landed, so neither a receipt nor ``not-performed`` is recorded
        # and no recheck lookup runs; the intent stays open for restart.
        raise
    except Exception:
        moved = remote_sha(target.branch)
        if moved == target.revision:
            ledger.record_step_effect_receipt(
                intent.attempt_id,
                intent.step_id,
                intent.execution_number,
                intent.ordinal,
                remote_id=target.revision,
            )
            return "receipt"
        if moved != expected:
            reason = "error: the remote branch moved; the push is not performed"
            ledger.record_step_effect_not_performed(
                intent.attempt_id,
                intent.step_id,
                intent.execution_number,
                intent.ordinal,
                reason=reason,
            )
            return "not-performed"
        raise
    ledger.record_step_effect_receipt(
        intent.attempt_id,
        intent.step_id,
        intent.execution_number,
        intent.ordinal,
        remote_id=target.revision,
    )
    return "performed"


def settle_open_push_effects(
    *,
    ledger: RunLedger,
    attempt_id: str,
    remote_sha: Callable[[str], str | None],
    push_ref: Callable[[str, str], None],
    gate: Callable[[], GateResult] | None = None,
    claim_active: bool = True,
) -> dict[str, int]:
    """Settle every open push intent for one Attempt (§14.2)."""
    settled: dict[str, int] = {"receipt": 0, "performed": 0, "not-performed": 0}
    for intent in ledger.list_step_effects(attempt_id):
        if intent.status != "intent":
            continue
        if push_target_from_intent(intent) is None:
            continue
        outcome = settle_push_intent(
            ledger=ledger,
            intent=intent,
            remote_sha=remote_sha,
            push_ref=push_ref,
            gate=gate,
            claim_active=claim_active,
        )
        if outcome in settled:
            settled[outcome] += 1
    return settled


__all__ = [
    "OwnHeadForGate",
    "PushTarget",
    "own_head_for_gate",
    "push_target_from_intent",
    "settle_open_push_effects",
    "settle_push_intent",
]
