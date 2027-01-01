"""The single intent → lookup → write → receipt sequence (§14, §14.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §14.1 (every
write has an Effect Intent keyed ``(Attempt, step, n, ordinal)`` with the
rendered payload and expected target state, written after the Gate
immediately before the write, and an Effect Receipt) and §14.2 (settlement
on restart: look the write up remotely by its Effect Intent key; a landed
write records the receipt and is never written twice; an absent write is
performed once where the factual preconditions hold, otherwise recorded
``not-performed``; a human-closed own pull request is never re-created).

The driver records the Effect Intent only on the forward path; settlement
finds the intent row already recorded. A failed precondition or settle
check records ``not-performed`` with its reason. An exception from the
lookup or the write reports ``failed`` and the driver records nothing for
it: the entry points keep their own failure policy (forward maps it to
``not-performed`` plus an ``error`` Step Result; settlement re-raises so the
intent stays open and the restart loop counts the failure). A
:class:`CredentialFailure` always propagates, never wrapped.

A transient failure on the write (a 5xx, a connection error or a timeout,
§14.4) is retried in place within the §14.4 bound — 3 attempts, 5 minutes
total wait, exponential backoff from the initial backoff — as lookup first,
then perform again: the write is re-looked up by its Attempt Marker, and a
landed write records its receipt instead of being written twice. The clock
and the sleep are injectable so tests script them instead of sleeping.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import requests

from coding_agent.inputs.errors import (
    CredentialFailure,
    HostFailure,
    RateLimitExhausted,
)
from coding_agent.inputs.gates import GateResult
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import CodeHostPort, InputPort, InputType
from coding_agent.inputs.retry import (
    INITIAL_BACKOFF_SECONDS,
    MAX_IN_PLACE_ATTEMPTS,
    MAX_IN_PLACE_WAIT_SECONDS,
)
from coding_agent.ledger.protocols import StepEffectLedger

if TYPE_CHECKING:
    from coding_agent.runtime.effects.modules import EffectModule


@dataclass(frozen=True)
class EffectContext:
    """Where the write lands: the input the Attempt was claimed for.

    ``settling`` marks the settlement phase (§14.2): the driver sets it
    from ``not record_intent`` (settlement is the only such caller) and
    switches it on before the in-place-retry lookup and the perform that
    follows it, so a module can be strict about a landed write it did not
    itself confirm (#1017) without changing forward already-enabled
    behaviour.
    """

    number: int
    input_type: InputType
    settling: bool = False


@dataclass(frozen=True)
class EffectIdentity:
    """Which effect is driven: the Attempt, step, execution and input."""

    attempt_id: str
    step_id: str
    seq: int
    ordinal: int
    number: int
    input_type: InputType


@dataclass(frozen=True)
class EffectPorts:
    """The effect's recorders: wire ports and the step-effect ledger."""

    inputs: InputPort
    code_host: CodeHostPort
    ledger: StepEffectLedger


@dataclass(frozen=True)
class EffectPayload:
    """What the effect writes: module, target, body and intent."""

    module: EffectModule[Any]
    target: Any
    body: str
    intent_payload: str
    record_intent: bool


@dataclass(frozen=True)
class EffectGuards:
    """The factual preconditions gating the write."""

    gate: Callable[[], GateResult] | None = None
    claim_active: bool = True
    recheck: Callable[[], str | None] | None = None


@dataclass(frozen=True)
class EffectRetry:
    """The §14.4 in-place retry bound with its injectable clock."""

    now: Callable[[], float] = field(default_factory=lambda: time.time)
    sleep: Callable[[float], None] = field(default_factory=lambda: time.sleep)
    max_attempts: int = MAX_IN_PLACE_ATTEMPTS
    max_wait_seconds: float = MAX_IN_PLACE_WAIT_SECONDS
    initial_backoff_seconds: float = INITIAL_BACKOFF_SECONDS


@dataclass(frozen=True)
class Landed:
    """The write had already landed: the receipt is recorded, nothing written."""

    remote_id: str | None
    effect: Any


@dataclass(frozen=True)
class Performed:
    """The absent write was performed once: the receipt is recorded."""

    remote_id: str | None
    effect: Any


@dataclass(frozen=True)
class NotPerformed:
    """A precondition or settle check refused the write: ``not-performed``."""

    reason: str


@dataclass(frozen=True)
class PerformAlreadyLanded:
    """A ``perform`` that found its write already landed and wrote nothing.

    Carries the receipt object (pull request or state); the driver unwraps
    it into :class:`Landed` with the ordinary receipt (§10.9, #998).
    """

    pull: Any


@dataclass(frozen=True)
class Failed:
    """The lookup or the write raised: the driver recorded nothing.

    ``ambiguous_write`` is sticky: once a write in this execution may have
    landed, a later failed lookup/recheck/perform keeps it set so the
    caller leaves the Intent open instead of recording not-performed.
    """

    error: Exception
    ambiguous_write: bool = False


EffectOutcome = Landed | Performed | NotPerformed | Failed
"""What one driven effect did: landed, performed, not-performed, or failed."""


def _is_transient_perform_error(exc: BaseException) -> bool:
    """Whether a failed write may be repeated after a marker lookup (§14.4).

    Transient is a 5xx, a connection error or a timeout. The tracker marks
    its own 5xx write failures; an infrastructure-class ``github`` failure
    carrying a 5xx status counts too, while an exhausted bound
    (:class:`RateLimitExhausted`), a refusal and a credential failure never
    retry. Classification never reads message text: only the error's own
    flags and identity decide.
    """
    if isinstance(
        exc, (requests.ConnectionError, requests.Timeout, ConnectionError, TimeoutError)
    ):
        return True
    if isinstance(exc, RateLimitExhausted):
        return False
    if isinstance(exc, HostFailure):
        if exc.transient:
            return True
        return (
            exc.failure_class in ("github", "jira", "gitlab")
            and 500 <= exc.status_code <= 599
        )
    return False


def _error_is_ambiguous(exc: BaseException) -> bool:
    """Whether ``exc`` marks a write that may have landed (§14.2, #998)."""
    return bool(getattr(exc, "ambiguous_write", False))


def _transient_exhaustion_error(
    operation: str, ctx: EffectContext, last: BaseException
) -> HostFailure:
    """The infrastructure-class failure a transient bound ends with (§14.4).

    Exhaustion reports ``infrastructure-failure`` / ``github`` like an
    exhausted rate limit, carrying the failed call's method, path and status
    where the failure names them (``0`` where no response ever arrived).
    Where the failure names no call, the operation and target identity
    stand in for the method and path.
    """
    if isinstance(last, HostFailure):
        exhausted = HostFailure(
            last.method,
            last.path,
            last.status_code,
            reason="infrastructure-failure",
            failure_class=(
                last.failure_class
                if last.failure_class in ("github", "jira", "gitlab")
                else "github"
            ),
        )
        exhausted.ambiguous_write = _error_is_ambiguous(last)
        return exhausted
    method = getattr(last, "method", None)
    path = getattr(last, "path", None)
    status_code = getattr(last, "status_code", None)
    exhausted = HostFailure(
        method if isinstance(method, str) else operation,
        path if isinstance(path, str) else f"{ctx.input_type} {ctx.number}",
        status_code if isinstance(status_code, int) else 0,
        reason="infrastructure-failure",
        failure_class="github",
    )
    exhausted.ambiguous_write = _error_is_ambiguous(last)
    return exhausted


def drive_effect(
    *,
    identity: EffectIdentity,
    ports: EffectPorts,
    payload: EffectPayload,
    guards: EffectGuards | None = None,
    retry: EffectRetry | None = None,
) -> EffectOutcome:
    """Run one marker-looked-up effect through its module (§14.1, §14.2, §14.4).

    Where ``record_intent`` holds (the forward path: publication, the
    terminal comment) the Effect Intent is recorded before anything else;
    settlement finds it already recorded and instead re-checks the active
    Claim and the Gate before writing. The Attempt Marker key travels in the
    write's body, so the lookup key is the marker, never the text.

    A transient failure on the write (a 5xx, a connection error or a
    timeout) is retried within the §14.4 bound — ``max_attempts`` total
    writes, ``max_wait_seconds`` total waiting, exponential backoff from
    ``initial_backoff_seconds`` — as lookup before each repeat: a write
    that landed records its receipt and is reported landed, otherwise the
    write is performed again, so one landed write never becomes two.
    Exhaustion returns ``Failed`` with an infrastructure-class failure of
    the tracker's own class, exactly like an exhausted rate limit.
    ``now`` and ``sleep`` are injectable so tests script the clock instead
    of sleeping.

    Where ``recheck`` is supplied it re-verifies the write's factual
    preconditions immediately before every perform — the first write and
    every in-place retry alike: a refusal records ``not-performed`` with
    its reason and no write is attempted. The module ``check`` still runs
    once up front (and settlement replays it from the persisted target);
    ``recheck`` is the caller's live re-resolution, which the wire ports
    cannot perform.
    """
    active_guards = guards if guards is not None else EffectGuards()
    active_retry = retry if retry is not None else EffectRetry()
    inputs = ports.inputs
    code_host = ports.code_host
    ledger = ports.ledger
    attempt_id = identity.attempt_id
    step_id = identity.step_id
    seq = identity.seq
    ordinal = identity.ordinal
    module = payload.module
    target = payload.target
    body = payload.body
    intent_payload = payload.intent_payload
    record_intent = payload.record_intent
    gate = active_guards.gate
    claim_active = active_guards.claim_active
    recheck = active_guards.recheck
    sleep = active_retry.sleep
    max_attempts = active_retry.max_attempts
    max_wait_seconds = active_retry.max_wait_seconds
    initial_backoff_seconds = active_retry.initial_backoff_seconds
    if record_intent:
        ledger.record_step_effect_intent(
            attempt_id,
            step_id,
            seq,
            ordinal,
            rendered_payload=intent_payload,
            expected_target=module.target_to_dict(target),
        )
    ctx = EffectContext(
        number=identity.number,
        input_type=identity.input_type,
        settling=not record_intent,
    )
    marker = AttemptMarker(
        attempt=attempt_id,
        kind=module.marker_kind,
        step=step_id,
        execution_number=seq,
        ordinal=ordinal,
    )
    try:
        existing = module.find(inputs, code_host, ctx, target, marker)
    except CredentialFailure:
        raise
    except Exception as exc:
        return Failed(exc, ambiguous_write=_error_is_ambiguous(exc))
    if existing is not None:
        remote = module.remote_id(existing)
        ledger.record_step_effect_receipt(
            attempt_id, step_id, seq, ordinal, remote_id=remote
        )
        return Landed(remote_id=remote, effect=existing)
    try:
        precondition = module.check(inputs, code_host, ctx, target)
    except CredentialFailure:
        raise
    except Exception as exc:
        return Failed(exc, ambiguous_write=_error_is_ambiguous(exc))
    if precondition is not None:
        ledger.record_step_effect_not_performed(
            attempt_id, step_id, seq, ordinal, reason=precondition
        )
        return NotPerformed(precondition)
    if not record_intent:
        if not claim_active:
            reason = "withdrawn: no active Claim for this Attempt"
            ledger.record_step_effect_not_performed(
                attempt_id, step_id, seq, ordinal, reason=reason
            )
            return NotPerformed(reason)
        if gate is not None:
            verdict = gate()
            if verdict.status != "ok":
                reason = f"{verdict.status}: {verdict.reason or verdict.status}"
                ledger.record_step_effect_not_performed(
                    attempt_id, step_id, seq, ordinal, reason=reason
                )
                return NotPerformed(reason)
    performs = 0
    waited_seconds = 0.0
    ambiguous_write = False
    while True:
        if recheck is not None:
            try:
                refused = recheck()
            except CredentialFailure:
                raise
            except Exception as exc:
                return Failed(
                    exc,
                    ambiguous_write=ambiguous_write or _error_is_ambiguous(exc),
                )
            if refused is not None:
                if ambiguous_write:
                    # Sticky ambiguous write (#998): never record the
                    # earlier write as not performed; leave Intent open.
                    return Failed(
                        HostFailure(
                            module.operation,
                            refused,
                            0,
                            reason="refused-after-ambiguous-write",
                            failure_class="gitlab",
                        ),
                        ambiguous_write=True,
                    )
                ledger.record_step_effect_not_performed(
                    attempt_id, step_id, seq, ordinal, reason=refused
                )
                return NotPerformed(refused)
        try:
            written = module.perform(inputs, code_host, ctx, target, body, marker)
        except CredentialFailure:
            raise
        except Exception as exc:
            if _error_is_ambiguous(exc):
                ambiguous_write = True
            if not _is_transient_perform_error(exc):
                return Failed(exc, ambiguous_write=ambiguous_write)
            performs += 1
            if performs >= max_attempts:
                return Failed(
                    _transient_exhaustion_error(module.operation, ctx, exc),
                    ambiguous_write=ambiguous_write,
                )
            delay = initial_backoff_seconds * (2.0 ** (performs - 1))
            if waited_seconds + delay > max_wait_seconds:
                return Failed(
                    _transient_exhaustion_error(module.operation, ctx, exc),
                    ambiguous_write=ambiguous_write,
                )
            sleep(delay)
            waited_seconds += delay
            # From here the driver is settling its own earlier write: the
            # retry lookup and the perform that follows it run in the
            # settlement phase, retaining any sticky ambiguity above.
            ctx = replace(ctx, settling=True)
            try:
                existing = module.find(inputs, code_host, ctx, target, marker)
            except CredentialFailure:
                raise
            except Exception as find_exc:
                return Failed(
                    find_exc,
                    ambiguous_write=ambiguous_write or _error_is_ambiguous(find_exc),
                )
            if existing is not None:
                remote = module.remote_id(existing)
                ledger.record_step_effect_receipt(
                    attempt_id, step_id, seq, ordinal, remote_id=remote
                )
                return Landed(remote_id=remote, effect=existing)
            continue
        if isinstance(written, PerformAlreadyLanded):
            effect = written.pull
            remote = module.remote_id(effect)
            ledger.record_step_effect_receipt(
                attempt_id, step_id, seq, ordinal, remote_id=remote
            )
            return Landed(remote_id=remote, effect=effect)
        remote = module.remote_id(written)
        ledger.record_step_effect_receipt(
            attempt_id, step_id, seq, ordinal, remote_id=remote
        )
        return Performed(remote_id=remote, effect=written)
