"""The ``read-base-conflict`` runtime operation (ADR 0043, §10.11).

Read-only: the Base Conflict of the current pull request through the Code
Host port. Never calls a model, performs no external write, never satisfies
``requires`` and never counts as Validation Evidence (ADR 0018 unchanged).
Base-branch movement during an Attempt is not Drift; each read is pinned in
its step's facts and refreshed only by another read (§7.3, §7.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from coding_agent.inputs.port import BaseConflictState


class BaseConflictHost(Protocol):
    """The narrow Code Host surface ``read-base-conflict`` needs."""

    def fetch_base_conflict(self, number: int) -> BaseConflictState:
        ...


BASE_CONFLICT_RESULTS: tuple[str, ...] = ("conflicting", "clear", "unknown")
"""Admissible ``read-base-conflict`` business results (ADR 0043)."""


@dataclass(frozen=True)
class BaseConflictOutcome:
    """One ``read-base-conflict`` execution (§10.11)."""

    result: str
    payload: dict[str, object]
    facts: dict[str, object]
    detail: str


def classify_base_conflict(
    mergeable: bool | None, mergeable_state: str
) -> str:
    """Classify raw mergeability into a business result (ADR 0043).

    This classifies the shared/GitHub states handed to it by a Code
    Host: ``dirty`` is ``conflicting``; ``None``/``unknown`` is
    ``unknown``; any other known state is ``clear``. A GitLab host
    hands it the already-mapped shared state, so its exact-status
    mapping (§10.11: ``mergeable`` is ``clear``; ``conflict`` is
    ``conflicting`` only when ``has_conflicts`` is exactly ``True``,
    otherwise ``unknown``) is not re-decided here.
    """
    state = (mergeable_state or "").strip().lower()
    if state == "dirty":
        return "conflicting"
    if mergeable is None or state in ("", "unknown"):
        return "unknown"
    return "clear"


def run_read_base_conflict(
    *,
    host: BaseConflictHost,
    number: int,
    expected_head: str | None,
    pinned_base_tip: str | None,
) -> BaseConflictOutcome:
    """Read the Base Conflict of one pull request at this moment (ADR 0043).

    Only the Input Head exactly: when the judged head SHA differs from
    ``expected_head`` the outcome is ``error`` and guesses nothing (Drift
    is for the next Gate). No waiting: the single read classifies at once.
    """
    state = host.fetch_base_conflict(number)
    mergeable = state.mergeable
    mergeable_state = str(state.mergeable_state or "")
    judged_head = state.head_sha
    base_sha = state.base_sha
    if (
        expected_head is not None
        and judged_head is not None
        and judged_head.lower() != expected_head.lower()
    ):
        facts: dict[str, object] = {
            "revision": expected_head,
            "result": "error",
            "mergeable": mergeable,
            "mergeable_state": mergeable_state,
            "head_sha": judged_head,
            "base_sha": base_sha,
            "base_tip": pinned_base_tip,
            "error": (
                "base-conflict read judged a different head "
                f"({judged_head}) than the Input Head ({expected_head})"
            ),
        }
        return BaseConflictOutcome(
            result="error",
            payload={"result": "error", "revision": expected_head},
            facts=facts,
            detail=(
                "read-base-conflict: error on "
                f"{expected_head} (judged {judged_head})"
            ),
        )
    result = classify_base_conflict(mergeable, mergeable_state)
    revision = expected_head if expected_head is not None else judged_head
    facts2: dict[str, object] = {
        "revision": revision,
        "result": result,
        "mergeable": mergeable,
        "mergeable_state": mergeable_state,
        "head_sha": judged_head,
        "base_sha": base_sha,
        "base_tip": pinned_base_tip,
    }
    payload: dict[str, object] = {
        "result": result,
        "revision": revision,
        "mergeable": mergeable,
        "mergeable_state": mergeable_state,
        "head_sha": judged_head,
        "base_sha": base_sha,
    }
    detail = f"read-base-conflict: {result} on {revision}"
    return BaseConflictOutcome(
        result=result, payload=payload, facts=facts2, detail=detail
    )


def read_base_conflict_result(
    *,
    host: BaseConflictHost,
    number: int,
    expected_head: str | None,
) -> tuple[bool | None, bool, str | None, str | None]:
    """Read only the Base Conflict result for the Resume lane (§23).

    Returns ``(conflicting, unavailable, mergeable_state, head_sha)`` where
    ``conflicting`` is ``True`` only for ``conflicting`` (``unknown``
    counts as no conflict), ``unavailable`` where the read failed or judged
    a different head (fail-closed).
    """
    try:
        state = host.fetch_base_conflict(number)
    except Exception:
        return None, True, None, None
    judged = state.head_sha
    if (
        expected_head is not None
        and judged is not None
        and judged.lower() != expected_head.lower()
    ):
        return None, True, None, judged
    result = classify_base_conflict(state.mergeable, str(state.mergeable_state or ""))
    if result == "conflicting":
        return True, False, str(state.mergeable_state or ""), judged
    if result == "unknown":
        return False, False, str(state.mergeable_state or ""), judged
    return False, False, str(state.mergeable_state or ""), judged


def workflow_uses_base_conflict(workflow: object) -> bool:
    """Whether a Workflow needs the Base Conflict read permission (ADR 0043)."""
    try:
        for step in (getattr(workflow, "steps", {}) or {}).values():
            if getattr(step, "operation", None) == "read-base-conflict":
                return True
    except Exception:
        return False
    return False
