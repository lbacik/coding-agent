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
    "PushTarget",
    "push_target_from_intent",
    "settle_open_push_effects",
    "settle_push_intent",
]
