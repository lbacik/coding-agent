"""The ``read-ci-status`` runtime operation (ADR 0040, §10.10).

Read-only: the CI Status of the current Input Head through the Code Host
port. Never calls a model, performs no external write, never satisfies
``requires`` and never counts as Validation Evidence (ADR 0018 unchanged).
CI changes during an Attempt are not Drift; each read is pinned in its
step's facts and refreshed only by another read (§7.3).

Row ids: OP-29, OP-30 (new rows for #767).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from coding_agent.inputs.ci_status import (
    CiCheck,
    classify_conclusion,
    classify_status_state,
    overall_result,
    trim_log_tails,
)
from coding_agent.inputs.port import CiActionsJob, CiCommitStatus
from coding_agent.runtime.redaction import Redactable, registry_from


class CiStatusHost(Protocol):
    """The narrow Code Host surface ``read-ci-status`` needs."""

    def list_ci_actions_jobs(self, head_sha: str) -> list[CiActionsJob]:
        ...

    def list_ci_commit_statuses(self, head_sha: str) -> list[CiCommitStatus]:
        ...

    def fetch_ci_job_log(self, job_id: int) -> str:
        ...


@dataclass(frozen=True)
class CiStatusOutcome:
    """One ``read-ci-status`` execution (§10.10)."""

    result: str
    payload: dict[str, object]
    facts: dict[str, object]
    blobs: dict[str, bytes]
    detail: str


def _check_entries(
    jobs: list[CiActionsJob],
    statuses: list[CiCommitStatus],
) -> tuple[list[dict[str, Any]], list[CiCheck], dict[str, CiActionsJob]]:
    """Build per-check fact entries plus classification inputs."""
    entries: list[dict[str, Any]] = []
    checks: list[CiCheck] = []
    failed_jobs: dict[str, CiActionsJob] = {}
    for job in jobs:
        bucket = classify_conclusion(job.conclusion, job.status)
        key = f"{job.workflow_name}/{job.job_name}" if job.workflow_name else job.job_name
        display = job.job_name
        checks.append(CiCheck(key=key or display, bucket=bucket))
        entry: dict[str, Any] = {
            "workflow": job.workflow_name,
            "name": job.job_name,
            "source": "actions-job",
            "state": job.raw_status
            or (job.conclusion if job.conclusion is not None else job.status),
            "normalized_state": job.conclusion
            if job.conclusion is not None
            else job.status,
            "allow_failure": job.allow_failure,
            "bucket": bucket,
            "head_sha": job.head_sha,
            "details_url": job.details_url,
            "job_id": job.job_id,
            "run_id": job.run_id,
        }
        entries.append(entry)
        if bucket == "failure":
            failed_jobs[key or display] = job
    for status in statuses:
        bucket = classify_status_state(status.state)
        checks.append(CiCheck(key=status.context, bucket=bucket))
        entries.append(
            {
                "workflow": "",
                "name": status.context,
                "source": "commit-status",
                "state": status.raw_status or status.state,
                "normalized_state": status.state,
                "allow_failure": status.allow_failure,
                "bucket": bucket,
                "head_sha": status.head_sha,
                "details_url": status.target_url,
                "description": status.description or "",
                "status_id": status.status_id,
            }
        )
    return entries, checks, failed_jobs


def run_read_ci_status(
    *,
    host: CiStatusHost,
    head_sha: str,
    exclude: tuple[str, ...] = (),
    archive_dir: Path | None = None,
    redactions: Redactable = None,
) -> CiStatusOutcome:
    """Read the CI Status of the Input Head at this moment (ADR 0040).

    Only the Input Head exactly: no fallback to an earlier SHA. Latest per
    check: the adapter already dedupes ``(workflow name, job name)`` and
    ``context``. Every check counts (``all``) minus ``exclude``, matched
    exactly against the job name or the status context. No waiting: the
    state is returned at once.

    Job logs and provider text are redacted here, before a log is cut to
    its tail, hashed or archived (§9.7, §18): a cut through a secret would
    leave a fragment no later redaction recognises.
    """
    registry = registry_from(redactions)
    jobs = host.list_ci_actions_jobs(head_sha)
    statuses = host.list_ci_commit_statuses(head_sha)
    entries, checks, failed_jobs = _check_entries(jobs, statuses)

    excluded = set(exclude)
    selected_entries: list[dict[str, Any]] = []
    selected_checks: list[CiCheck] = []
    # Match exclude exactly against the job name or the status context,
    # which is the name GitHub shows for the check (decision 4).
    for entry, check in zip(entries, checks):
        name = str(entry.get("name") or "")
        workflow = str(entry.get("workflow") or "")
        qualified = f"{workflow}/{name}" if workflow and entry.get("source") == "actions-job" else name
        if name in excluded or qualified in excluded or check.key in excluded:
            continue
        selected_entries.append(entry)
        selected_checks.append(check)

    buckets = [check.bucket for check in selected_checks]
    result = overall_result(buckets)

    tails: dict[str, str] = {}
    blobs: dict[str, bytes] = {}
    digests: dict[str, str] = {}
    selected_keys = {
        str(entry.get("name") or "") for entry in selected_entries
    } | {
        f"{str(entry.get('workflow') or '')}/{str(entry.get('name') or '')}"
        for entry in selected_entries
        if entry.get("source") == "actions-job"
    }
    for key, job in failed_jobs.items():
        # Only failed jobs selected for judgement contribute logs; an
        # excluded failure stays invisible (decision 5: one declaration).
        if key not in selected_keys and job.job_name not in selected_keys:
            continue
        try:
            full = registry.redact(host.fetch_ci_job_log(job.job_id) or "")
        except Exception:
            full = ""
        raw = full.encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        digests[key] = digest
        blobs[digest] = raw
        tails[key] = full[-8000:] if len(full) > 8000 else full

    capped = trim_log_tails(tails)
    for entry in selected_entries:
        if entry.get("source") != "actions-job":
            continue
        name = str(entry.get("name") or "")
        workflow = str(entry.get("workflow") or "")
        qualified = f"{workflow}/{name}" if workflow else name
        tail_key: str | None = None
        for candidate in (qualified, name, entry.get("name")):
            if isinstance(candidate, str) and candidate in capped:
                tail_key = candidate
                break
        # Fall back to the (workflow/name) check key used for classification.
        if tail_key is None:
            for candidate in (qualified, name):
                if candidate in digests:
                    tail_key = candidate
                    break
        if tail_key is not None:
            entry["log_tail"] = capped[tail_key]
            entry["log_digest"] = digests[tail_key]

    if archive_dir is not None and blobs:
        try:
            from coding_agent.operator.archive import store_content_blobs

            store_content_blobs(archive_dir, blobs)
        except Exception:
            pass

    selected_entries = [
        dict(registry.redact_json(entry)) for entry in selected_entries
    ]
    facts: dict[str, object] = {
        "revision": head_sha,
        "result": result,
        "checks": selected_entries,
    }
    payload: dict[str, object] = {
        "result": result,
        "revision": head_sha,
        "checks": [
            {
                "name": entry.get("name"),
                "source": entry.get("source"),
                "state": entry.get("state"),
                "bucket": entry.get("bucket"),
                "job_id": entry.get("job_id"),
                "run_id": entry.get("run_id"),
                "status_id": entry.get("status_id"),
                "log_digest": entry.get("log_digest"),
            }
            for entry in selected_entries
        ],
    }
    detail = f"read-ci-status: {result} on {head_sha} ({len(selected_entries)} checks)"
    return CiStatusOutcome(result=result, payload=payload, facts=facts, blobs=blobs, detail=detail)


def read_ci_result(
    *,
    host: CiStatusHost,
    head_sha: str,
    exclude: tuple[str, ...] = (),
) -> tuple[str, str]:
    """Read only the CI Status result for selection (no logs) (ADR 0040, §5.3).

    Returns ``(result, head_sha)``. A failed read raises, so the caller
    excludes fail-closed (selection) or releases the Claim (read-back).
    """
    jobs = host.list_ci_actions_jobs(head_sha)
    statuses = host.list_ci_commit_statuses(head_sha)
    excluded = set(exclude)
    buckets: list[str] = []
    for job in jobs:
        bucket = classify_conclusion(job.conclusion, job.status)
        key = (
            f"{job.workflow_name}/{job.job_name}"
            if job.workflow_name
            else job.job_name
        )
        if job.job_name in excluded or key in excluded:
            continue
        buckets.append(bucket)
    for status in statuses:
        if status.context in excluded:
            continue
        buckets.append(classify_status_state(status.state))
    return overall_result(buckets), head_sha


def workflow_uses_ci_status(workflow: Any) -> bool:
    """Whether a Workflow needs the CI Status permissions (ADR 0040 decision 10)."""
    try:
        if getattr(getattr(workflow, "input", None), "ci_status", None):
            return True
        for step in (getattr(workflow, "steps", {}) or {}).values():
            if getattr(step, "operation", None) == "read-ci-status":
                return True
    except Exception:
        return False
    return False


def config_uses_ci_status(config: Any) -> bool:
    """Whether any declared Workflow uses the CI Status surface."""
    try:
        workflows = getattr(config, "workflows", {}) or {}
        return any(workflow_uses_ci_status(workflow) for workflow in workflows.values())
    except Exception:
        return False
