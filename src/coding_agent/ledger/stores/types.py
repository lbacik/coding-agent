"""Shared Run Ledger vocabulary: constants, states and pure helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Literal

from coding_agent.ledger.records import AttemptRecord

OPEN = "open"
CLAIM_CONFIRMED = "claim-confirmed"
OUTCOME_RECORDED = "outcome-recorded"
FINISHED = "finished"
RELEASED = "released"

AttemptState = Literal["open", "claim-confirmed", "outcome-recorded", "finished", "released"]

PROGRESS_ACCEPTANCE = "acceptance_criterion"
PROGRESS_SEAM = "seam_set"
PROGRESS_READINESS = "readiness"
PROGRESS_DIFF = "diff"
PROGRESS_TARGETED_RESULT = "targeted_result"
PROGRESS_VALIDATION_RESULT = "validation_result"

USAGE_KIND = "usage"
"""Run Ledger event kind for a flushed usage record (contract §11, C-LIM-1).

One row per model response and per tool result while the Attempt runs, plus
one final row before the hard-ceiling finalization. The payload carries the
cumulative totals plus per-bucket tokens and dollars, so the terminal comment
and an operator report the spend directly instead of computing
limit-minus-remaining.
"""


def digest_effective_configuration(settings: Mapping[str, object]) -> str:
    """Digest the Effective Configuration bytes the ledger pins per Attempt.

    SHA-256 of the canonical identity core: sorted keys, compact
    separators, ``ensure_ascii=True``, ``allow_nan=False``, no BOM and no
    trailing newline (SKV3-26/27, ``version: 2``).
    """
    from coding_agent.workflow.effective import dumps_effective_canonical

    return hashlib.sha256(dumps_effective_canonical(dict(settings))).hexdigest()


LEDGER_SCHEMA_VERSION = 1
"""The explicit Run Ledger schema version (step-workflow contract §13.1).

The MVP wrote ledgers with no version; the first versioned schema is 1.
Every later change is additive: ``RunLedger`` creates missing tables and
columns on open, so a ledger file written by the MVP runtime keeps working
until the S10 cutover (matrix row REC-3). ``ledger_schema`` holds exactly
one row with this version.
"""


def legacy_unfinished_attempts(
    attempts: tuple[AttemptRecord, ...],
) -> tuple[AttemptRecord, ...]:
    """Every unfinished Legacy Attempt in ``attempts`` (§16.4, REC-11).

    Only states outside ``finished``/``released`` refuse startup; finished
    legacy Attempts remain read-only history for numbering and ``attempts
    list``. A stored id that is not an Attempt Id at all is not legacy:
    see :func:`malformed_unfinished_attempts`.
    """
    from coding_agent.attempt_id import AttemptId

    return tuple(
        attempt
        for attempt in attempts
        if attempt.state not in ("finished", "released")
        and (parsed := AttemptId.try_parse(attempt.attempt_id)) is not None
        and parsed.is_legacy
    )


def malformed_unfinished_attempts(
    attempts: tuple[AttemptRecord, ...],
) -> tuple[AttemptRecord, ...]:
    """Every unfinished Attempt in ``attempts`` whose id is not an Attempt Id.

    Like :func:`legacy_unfinished_attempts`, only states outside
    ``finished``/``released`` refuse startup. A malformed row refuses
    startup with its own reason: the ledger holds a row that is not an
    Attempt Id — never the "unfinished MVP Attempt" message.
    """
    from coding_agent.attempt_id import AttemptId

    return tuple(
        attempt
        for attempt in attempts
        if attempt.state not in ("finished", "released")
        and AttemptId.try_parse(attempt.attempt_id) is None
    )

STEP_EXECUTION_OPEN = "open"
STEP_EXECUTION_ENDED = "ended"
STEP_EXECUTION_INTERRUPTED = "interrupted"

StepExecutionState = Literal["open", "ended", "interrupted"]

STEP_TRANSITION_ROUTE = "route"
STEP_TRANSITION_REFUSED = "refused"
STEP_TRANSITION_END = "end"

StepTransitionKind = Literal["route", "refused", "end"]

ADMISSION_HOLD_HELD = "held"
ADMISSION_HOLD_SETTLED = "settled"
ADMISSION_HOLD_CHARGED = "charged"

AdmissionHoldStatus = Literal["held", "settled", "charged"]

STEP_EFFECT_STATUS_INTENT = "intent"
STEP_EFFECT_STATUS_RECEIPT = "receipt"
STEP_EFFECT_STATUS_NOT_PERFORMED = "not-performed"

StepEffectStatus = Literal["intent", "receipt", "not-performed"]


def digest_effect_payload(payload: Mapping[str, object]) -> str:
    """Digest an effect payload's canonical JSON bytes for audit (§13)."""
    canonical = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def step_effect_key(attempt_id: str, step_id: str, execution_number: int, ordinal: int) -> str:
    """The Effect Intent key text ``(Attempt, step, n, ordinal)`` (§14.1)."""
    return f"{attempt_id}/{step_id or '<claim>'}/{execution_number}/{ordinal}"
