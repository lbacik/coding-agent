"""CI Status classification and log-tail caps (ADR 0040).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §5.3
(the ``ci-status`` selection filter), §7.3 (CI changes are not Drift)
and §10.10 (the ``read-ci-status`` catalog entry).

Pure: every function here takes reported facts and answers which bucket
or result holds. No network, no ledger, no clock. The operation runner
and the selection filter share this module so the filter and the
operation can never judge different sets of checks.

Row ids: INP-22 … INP-26, OP-27 … OP-31 (new rows for #767).
"""

from __future__ import annotations

from dataclasses import dataclass

CI_RESULTS: tuple[str, ...] = ("red", "green", "pending", "none")
"""Admissible ``input.ci-status`` values and ``read-ci-status`` business results."""

CI_PER_JOB_LOG_CAP = 8000
"""Capped tail characters kept per failed Actions job (§10.10)."""

CI_TOTAL_LOG_CAP = 32000
"""Capped tail characters kept across all failed Actions jobs (§10.10)."""

_SUCCESS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_FAILURE_CONCLUSIONS = frozenset(
    {
        "failure",
        "cancelled",
        "timed_out",
        "action_required",
        "startup_failure",
        "stale",
    }
)
_PENDING_CONCLUSIONS = frozenset(
    {"queued", "in_progress", "waiting", "requested", "pending"}
)

_SUCCESS_STATUS = frozenset({"success"})
_FAILURE_STATUS = frozenset({"failure", "error"})
_PENDING_STATUS = frozenset({"pending"})


def classify_conclusion(conclusion: str | None, status: str | None = None) -> str:
    """Bucket one Actions job conclusion (or in-flight status) (§10.10).

    ``success``/``neutral``/``skipped`` count as success; ``failure``,
    ``cancelled``, ``timed_out``, ``action_required``, ``startup_failure``
    and ``stale`` count as failure; ``queued``, ``in_progress``,
    ``waiting``, ``requested`` and ``pending`` count as pending. A missing
    conclusion falls back to the job status: a completed job without a
    known conclusion is failure (fail-closed), an in-flight status is
    pending, anything else is failure.
    """
    normalized = (conclusion or "").strip().lower()
    if normalized in _SUCCESS_CONCLUSIONS:
        return "success"
    if normalized in _FAILURE_CONCLUSIONS:
        return "failure"
    if normalized in _PENDING_CONCLUSIONS:
        return "pending"
    job_status = (status or "").strip().lower()
    if job_status in ("queued", "in_progress", "waiting", "requested", "pending"):
        return "pending"
    if job_status == "completed":
        return "failure"
    if job_status in ("success", "neutral", "skipped"):
        return "success"
    return "failure"


def classify_status_state(state: str) -> str:
    """Bucket one commit-status ``state`` (§10.10).

    ``success`` counts as success; ``failure`` and ``error`` count as
    failure; ``pending`` counts as pending. Unknown states are failure
    (fail-closed).
    """
    normalized = (state or "").strip().lower()
    if normalized in _SUCCESS_STATUS:
        return "success"
    if normalized in _PENDING_STATUS:
        return "pending"
    if normalized in _FAILURE_STATUS:
        return "failure"
    return "failure"


@dataclass(frozen=True)
class CiCheck:
    """One selected check for classification (§10.10).

    ``bucket`` is ``success``/``failure``/``pending``; ``key`` is the
    deduplication key the adapter already resolved (``(workflow, name)``
    for Actions jobs, ``context`` for commit statuses).
    """

    key: str
    bucket: str


def overall_result(buckets: list[str]) -> str:
    """The overall CI Status result for the selected buckets (§10.10).

    The first matching rule wins: no selected check → ``none``; any
    pending → ``pending``; any failure → ``red``; otherwise ``green``.
    ``pending`` outranks ``red`` on purpose: acting on a partial red
    means fixing some failures while others are still unknown.
    """
    if not buckets:
        return "none"
    if any(bucket == "pending" for bucket in buckets):
        return "pending"
    if any(bucket == "failure" for bucket in buckets):
        return "red"
    return "green"


def selected_buckets(keys_buckets: list[CiCheck], exclude: tuple[str, ...] = ()) -> list[str]:
    """Buckets of the selected checks: every check minus ``exclude`` (§10.10)."""
    excluded = set(exclude)
    return [check.bucket for check in keys_buckets if check.key not in excluded]


def trim_log_tails(tails: dict[str, str]) -> dict[str, str]:
    """Cap failed-job log tails: 8,000 per job, 32,000 in total (§10.10).

    Per-job tails are trimmed to their last 8,000 characters first; over
    the total, the longest tails are trimmed first until the total fits.
    No job is dropped whole.
    """
    capped: dict[str, str] = {}
    for key, tail in tails.items():
        text = tail or ""
        capped[key] = text[-CI_PER_JOB_LOG_CAP:] if len(text) > CI_PER_JOB_LOG_CAP else text
    total = sum(len(text) for text in capped.values())
    if total <= CI_TOTAL_LOG_CAP:
        return capped
    # Trim the longest tails first until the total fits.
    ordered = sorted(capped, key=lambda key: len(capped[key]), reverse=True)
    over = total - CI_TOTAL_LOG_CAP
    for key in ordered:
        if over <= 0:
            break
        removable = len(capped[key])
        if removable <= 0:
            continue
        cut = min(removable, over)
        capped[key] = capped[key][cut:]
        over -= cut
    return capped
