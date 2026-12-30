"""Probe mode for a stopped Worker's ``queue list`` (operator contract 1.3).

Contract: agent-operator-contract major 1 ``v1.3.0`` §3.4 (the Probe),
§4.1 (the Probe check order), §12.2 (the Probe producer) and §7.7 (the
QueueList). A consumer runs a throwaway container of the stopped Worker's
image with the same user, environment, networks and its volumes mounted
read-only, with ``agentctl --contract 1 --probe queue list [--limit N] --
<original command arguments>``. This module is the producer side: it
derives the Workflow Configuration and Target Repository from the
original arguments exactly as Worker startup would, then answers the same
QueueList the running Worker would answer from the same volume and
tracker.

In Probe mode the producer takes no volume lock (it only checks whether
one is held, without creating the lock file), writes nothing, opens no
Claim, binds no listener socket, needs no model credentials, makes no
provider call, does no archive repair or startup recovery, and does not
start the engine. It needs only the Workflow Configuration and the
tracker token. The enumeration reuses the online slice's read-only
iteration (:mod:`coding_agent.inputs.queue`), including its semantics:
Pickup remote verification skipped, instance-wide blockers ignored,
Claims in force excluded. Ledger lookups use a read-only ledger copy
(:mod:`coding_agent.ledger.offline`).

A missing tracker token is ``unavailable`` / ``credentials_missing``.
Other tracker failures map as online. Startup's write-permission checks
(e.g. push permission) are not required for a Probe.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

PROBE_QUEUE_TIMEOUT_SECONDS = 20.0
"""Bound for one Probe ``queue list`` read: the §3.3 producer budget."""

PROBE_QUEUE_LIMIT_DEFAULT = 100
"""The ``queue list --limit`` items default (§6.1, since 1.3)."""

PROBE_QUEUE_LIMIT_MAX = 100
"""The largest ``queue list --limit`` and so the most ``items`` (§6.1)."""

_FLAGS_WITH_VALUES: frozenset[str] = frozenset(
    {
        "request-id",
        "expect-repo",
        "after",
        "saved-at",
        "path",
        "limit",
        "before",
    }
)
"""Contract flags that consume the next token as their value (§6).

A standalone ``--`` immediately after one of these is that flag's value,
never the Probe separator.
"""


class MissingSeparator(ValueError):
    """No ``--`` separator stands where a Probe option would."""


class ProbeConfigError(ValueError):
    """The original Worker arguments carry no usable configuration."""


class ProbeUnavailable(Exception):
    """The tracker could not be read: the Probe answers ``unavailable``."""

    def __init__(self, reason: str) -> None:
        """Remember the ``details.reason`` the envelope carries."""
        super().__init__(f"probe tracker unavailable ({reason})")
        self.reason = reason


def split_probe_argv(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Split Probe argv into contract tokens and original Worker arguments.

    The first standalone ``--`` that stands where an option would ends
    the contract argv: everything after it is the Worker's original
    command arguments, passed through and never validated by the
    contract. A flag's value of ``--`` stays a value: a ``--`` directly
    after a flag that consumes a value belongs to that flag.
    Raises :class:`MissingSeparator` where no separator stands.
    """
    contract: list[str] = []
    expect_value = False
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--" and not expect_value:
            rest = tokens[i + 1 :]
            return contract, rest
        if tok == "--" and expect_value:
            contract.append(tok)
            expect_value = False
            i += 1
            continue
        contract.append(tok)
        if tok.startswith("--") and not expect_value:
            name = tok[2:]
            if name in _FLAGS_WITH_VALUES:
                expect_value = True
            else:
                expect_value = False
        else:
            expect_value = False
        i += 1
    raise MissingSeparator("expected '--' before the original command arguments")


@dataclass(frozen=True)
class ProbeOriginal:
    """The Worker startup coordinates a Probe derives from ``--`` arguments."""

    config: Path
    """The Workflow Configuration file (``--config``)."""

    workflow: str
    """The Workflow id (``--workflow``)."""

    state_dir: Path | None
    """The state directory (``--state-dir``), if the original carried one."""


def _original_value(args: list[str], name: str) -> str | None:
    """The value of ``--name`` in original Worker arguments, if present."""
    prefix = f"--{name}="
    for i, tok in enumerate(args):
        if tok == f"--{name}" and i + 1 < len(args):
            return args[i + 1]
        if tok.startswith(prefix):
            return tok[len(prefix) :]
    return None


def parse_original_args(original: list[str]) -> ProbeOriginal:
    """Extract ``--config``, ``--workflow`` and ``--state-dir`` from original args.

    A leading ``agent`` and ``run`` are the container's entrypoint and
    command and carry no configuration; every other positional is left
    for Worker startup to validate. Raises :class:`ProbeConfigError`
    where ``--config`` or ``--workflow`` is missing.
    """
    config_raw = _original_value(original, "config")
    workflow_raw = _original_value(original, "workflow")
    state_raw = _original_value(original, "state-dir")
    if config_raw is None or not config_raw:
        raise ProbeConfigError("the original command arguments carry no --config")
    if workflow_raw is None or not workflow_raw:
        raise ProbeConfigError("the original command arguments carry no --workflow")
    state_dir: Path | None = None
    if state_raw is not None and state_raw:
        state_dir = Path(state_raw)
    return ProbeOriginal(
        config=Path(config_raw), workflow=workflow_raw, state_dir=state_dir
    )


@dataclass(frozen=True)
class ProbeContext:
    """Everything one Probe ``queue list`` read needs, without an engine."""

    target_repository: str
    """The Target Repository from the Workflow Configuration."""

    claim_config: Any
    """The Selection-and-Claim configuration, without content pinning."""

    pickup: Any | None
    """The Round Handoff lane configuration, if the Workflow declares it."""

    relay: Any | None
    """The Relay lane configuration, if the Workflow declares one."""

    resume: Any | None
    """The CI Resume lane configuration, if the Workflow declares one."""

    tracker_factory: Callable[[], Any]
    """Build a fresh tracker per read, never the Worker's instance."""

    identity_mode: Any
    """The detected identity mode the guards evaluate under."""

    state_dir: Path
    """The state directory holding the Run Ledger and the volume lock."""

    ledger_path: Path
    """The Run Ledger file the read-only copy is taken from (may not exist yet)."""


def _tracker_error_reason(exc: BaseException) -> str:
    """The ``unavailable`` reason for a Probe tracker failure (as online)."""
    from coding_agent.inputs.queue import tracker_error_reason

    return tracker_error_reason(exc)


def load_probe_context(original_args: list[str]) -> ProbeContext:
    """Derive the Probe read context from the Worker's original arguments.

    Loads the Workflow Configuration exactly as Worker startup would
    (validated ``version: 4`` file, selected Workflow, Target Repository
    ``OWNER/REPO``), resolves the tracker token from the configured
    token variable, resolves the Agent Identity and identity mode over
    the tracker, and builds the lane configurations without the
    content-pinning (prompts, skill bundle, pricing) the Claim
    configuration normally carries. Takes no volume lock, writes
    nothing, needs no model credentials and starts no engine.

    Raises :class:`ProbeUnavailable` with the ``details.reason`` where
    the tracker cannot be read (missing token reads
    ``credentials_missing``); raises :class:`ProbeConfigError` where the
    original arguments or the Workflow Configuration are unusable.
    """
    from coding_agent.inputs.port import CodeHostPort
    from coding_agent.operator.paths import ledger_path_for_state, state_dir_path

    parsed = parse_original_args(original_args)
    state_dir = parsed.state_dir if parsed.state_dir is not None else state_dir_path()

    from coding_agent.workflow.configuration import load_workflow_configuration

    loaded, faults = load_workflow_configuration(parsed.config, parsed.workflow)
    if loaded is None:
        detail = "; ".join(
            f"{fault.path}: {fault.detail}" for fault in faults
        ) or "invalid workflow configuration"
        raise ProbeConfigError(f"{parsed.config}: {detail}")
    cfg = loaded.config
    selected = cfg.workflows.get(parsed.workflow)
    if selected is None:
        available = ", ".join(sorted(cfg.workflows))
        raise ProbeConfigError(
            f"{parsed.config}: unknown workflow {parsed.workflow!r}: "
            f"available: {available}"
        )
    repository = cfg.target.repository
    owner, sep, repo = repository.partition("/")
    if not sep or not owner or not repo or "/" in repo:
        raise ProbeConfigError(
            f"{parsed.config}: target.repository must be OWNER/REPO, "
            f"got {repository!r}"
        )
    base_branch = cfg.target.base_branch
    token_env = cfg.target.token_env
    token = os.environ.get(token_env)
    if not token:
        raise ProbeUnavailable("credentials_missing")

    from coding_agent.inputs.github import resolve_target_api_base_url

    try:
        api_base_url = resolve_target_api_base_url(cfg.target, os.environ)
    except ValueError as exc:
        raise ProbeConfigError(f"{parsed.config}: {exc}")

    identity = _resolve_probe_identity(token, base_url=api_base_url)
    tracker_factory = _tracker_factory_for(
        owner=owner, repo=repo, token=token, identity=identity, base_url=api_base_url
    )
    try:
        probe_tracker: CodeHostPort = tracker_factory()
        try:
            owner_id = probe_tracker.fetch_repository_owner_id()
        finally:
            _close_tracker(probe_tracker)
    except ProbeUnavailable:
        raise
    except Exception as exc:
        raise ProbeUnavailable(_tracker_error_reason(exc)) from exc
    from coding_agent.inputs.authorisation import detect_identity_mode

    identity_mode = detect_identity_mode(identity.account_id, owner_id)

    claim_config, pickup, relay, resume = _build_probe_lane_configs(
        selected,
        cfg,
        base_branch=base_branch,
        agent_login=identity.login,
        agent_id=identity.account_id,
    )
    ledger_path = ledger_path_for_state(state_dir)
    return ProbeContext(
        target_repository=repository,
        claim_config=claim_config,
        pickup=pickup,
        relay=relay,
        resume=resume,
        tracker_factory=tracker_factory,
        identity_mode=identity_mode,
        state_dir=state_dir,
        ledger_path=ledger_path,
    )


def _close_tracker(tracker: Any) -> None:
    """Close a probe tracker where it holds a closeable transport."""
    close = getattr(tracker, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _resolve_probe_identity(token: str, *, base_url: str | None = None) -> Any:
    """Resolve the Agent Identity over the tracker network (no push check).

    Uses only the non-mutating identity read; Startup's
    write-permission checks (e.g. push permission) are not required for
    a Probe. Raises :class:`ProbeUnavailable` with the mapped reason.
    """
    from coding_agent.identity.startup import resolve_identity
    from coding_agent.identity.token import TokenRejected, assert_fine_grained_token
    from coding_agent.inputs.errors import CredentialFailure, RateLimitExhausted
    from coding_agent.inputs.github import make_probe_transport

    try:
        assert_fine_grained_token(token)
    except TokenRejected as exc:
        raise ProbeUnavailable("credentials_missing") from exc
    # The adapter owns the concrete client: the Probe programs against
    # its structural HTTP surface and never names the client type.
    from coding_agent.inputs.github import DEFAULT_BASE_URL

    transport = make_probe_transport(token, base_url=base_url or DEFAULT_BASE_URL)
    try:
        identity, _response = resolve_identity(transport)
    except TokenRejected as exc:
        raise ProbeUnavailable("credentials_missing") from exc
    except CredentialFailure as exc:
        raise ProbeUnavailable("credentials_missing") from exc
    except RateLimitExhausted as exc:
        raise ProbeUnavailable("rate_limited") from exc
    except Exception as exc:
        raise ProbeUnavailable(_tracker_error_reason(exc)) from exc
    return identity


def _tracker_factory_for(
    *, owner: str, repo: str, token: str, identity: Any, base_url: str | None = None
) -> Callable[[], Any]:
    """Build fresh trackers per Probe read, never the Worker's instance."""

    def _factory() -> Any:
        from coding_agent.inputs.github import DEFAULT_BASE_URL, github_step_tracker

        return github_step_tracker(
            owner=owner,
            repo=repo,
            token=token,
            agent_login=identity.login,
            agent_id=identity.account_id,
            base_url=base_url or DEFAULT_BASE_URL,
        )

    return _factory


def _build_probe_lane_configs(
    selected: Any,
    config: Any,
    *,
    base_branch: str,
    agent_login: str,
    agent_id: int | None,
) -> tuple[Any, Any | None, Any | None, Any | None]:
    """Build the Claim and lane configs without content pinning.

    The same Workflow fields Worker startup reads — Selection Label and
    filters, drafts, CI status, the skip-open-agent-pr scan, the Round
    Handoff, Relay and CI Resume lane declarations — but with empty
    prompt, activation and profile blobs and a declaration-only Effective
    Configuration: a Probe pins nothing and archives nothing, while the
    Relay and CI Resume guards still vouch their declarations through the
    same ``workflow`` section derivation the pinned record carries.
    """
    from typing import cast

    from coding_agent.inputs.claim import ClaimConfig
    from coding_agent.inputs.comments import workflow_declares_input_comments
    from coding_agent.inputs.linked_issue import (
        issue_workflow_ids,
        workflow_declares_linked_issue,
        workflow_declares_linked_issue_comments,
    )
    from coding_agent.inputs.pickup import PickupConfig
    from coding_agent.inputs.port import InputType
    from coding_agent.inputs.relay import RelayConfig
    from coding_agent.inputs.resume import ResumeConfig
    from coding_agent.workflow.effective import probe_effective_configuration

    effective_configuration = probe_effective_configuration(selected, config)

    claim_config = ClaimConfig(
        workflow_id=selected.id,
        input_type=cast(InputType, selected.input.type),
        selection_label=selected.input.label,
        require_all=tuple(selected.input.require_all),
        require_any=tuple(selected.input.require_any),
        exclude=tuple(selected.input.exclude),
        drafts=selected.input.drafts or "exclude",
        ci_status=tuple(selected.input.ci_status)
        if selected.input.ci_status is not None
        else None,
        ci_exclude=tuple(selected.ci_exclude),
        skip_open_agent_pr=bool(selected.input.skip_open_agent_pr),
        description_blockers=bool(selected.input.description_blockers),
        base_branch=base_branch,
        agent_login=agent_login,
        agent_id=agent_id,
        effective_configuration=effective_configuration,
        prompt_texts={},
        activation_deliveries={},
        activation_components={},
        profile_text=None,
        comments_declared=workflow_declares_input_comments(selected),
        linked_issue_declared=workflow_declares_linked_issue(selected),
        linked_issue_comments_declared=workflow_declares_linked_issue_comments(selected),
        issue_workflow_ids=issue_workflow_ids(config.workflows),
    )
    pickup: PickupConfig | None = None
    enablement = selected.round_handoff
    if enablement is not None and selected.input.type == "issue":
        pickup = PickupConfig(
            workflow_id=selected.id,
            pickup_label=enablement.pickup_label,
            limit=enablement.max_automatic_pickups,
            agent_login=agent_login,
            agent_id=agent_id,
            base_branch=base_branch,
            effective_configuration=effective_configuration,
            prompt_texts={},
            activation_deliveries={},
            activation_components={},
            profile_text=None,
            verify_remote=None,
        )
    relay: RelayConfig | None = None
    if selected.input.relay_label is not None and selected.input.type in (
        "issue",
        "pull-request",
    ):
        relay = RelayConfig(
            workflow_id=selected.id,
            relay_label=selected.input.relay_label,
            agent_login=agent_login,
            agent_id=agent_id,
            base_branch=base_branch,
            effective_configuration=effective_configuration,
            prompt_texts={},
            activation_deliveries={},
            activation_components={},
            profile_text=None,
        )
    resume: ResumeConfig | None = None
    if selected.ci_resume is not None and selected.input.type == "pull-request":
        resume = ResumeConfig(
            workflow_id=selected.id,
            resume_label=selected.ci_resume.label,
            entry=selected.ci_resume.entry,
            limit=selected.ci_resume.max_resumes,
            agent_login=agent_login,
            agent_id=agent_id,
            base_branch=base_branch,
            effective_configuration=effective_configuration,
            prompt_texts={},
            activation_deliveries={},
            activation_components={},
            profile_text=None,
        )
    return claim_config, pickup, relay, resume


def serve_probe_queue(
    limit: int, original_args: list[str]
) -> dict[str, Any]:
    """Answer one Probe ``queue list`` read, or a listener-style error.

    Returns ``{"queue": QueueList}`` on success, ``{"error_code":
    "unavailable", "reason": ...}`` where the tracker cannot be read and
    ``{"error_code": "internal"}`` where the volume or configuration
    cannot serve the read. Takes no volume lock and writes nothing: the
    ledger is read through a read-only copy, or as empty when the file
    does not exist (a never-started Worker).
    """
    try:
        context = load_probe_context(original_args)
    except ProbeUnavailable as exc:
        return {"error_code": "unavailable", "reason": exc.reason}
    except Exception:
        return {"error_code": "internal"}
    return enumerate_probe_queue(context, limit=limit)


class _EmptyAttemptLookup:
    """The ``AttemptLookup`` of a volume where no Attempt ever opened."""

    def get_attempt(self, attempt_id: str) -> None:
        return None

    def get_outcome(self, attempt_id: str) -> None:
        return None


def enumerate_probe_queue(context: ProbeContext, *, limit: int) -> dict[str, Any]:
    """Enumerate the Probe QueueList for a loaded context (no engine).

    The same read-only enumeration the online slice uses: Pickup remote
    verification skipped, instance-wide blockers ignored, Claims in force
    excluded through a read-only ledger. Never a zero count for an
    unreadable tracker.
    """
    from coding_agent.inputs.queue import (
        QueueProgress,
        TrackerUnavailable,
        dedupe_queue_entries,
        list_eligible_inputs,
    )
    from coding_agent.ledger.offline import open_offline_ledger
    from coding_agent.operator.contract import utc_now_z

    try:
        # A never-started Worker has no ledger file: no Attempt ever opened,
        # exactly what a Worker starting on that volume would read.
        with (
            open_offline_ledger(context.ledger_path)
            if os.path.lexists(context.ledger_path)
            else nullcontext(_EmptyAttemptLookup())
        ) as ledger:
            progress = QueueProgress()
            deadline = time.monotonic() + PROBE_QUEUE_TIMEOUT_SECONDS
            box: dict[str, Any] = {}

            def _run() -> None:
                try:
                    tracker = context.tracker_factory()
                    try:
                        box["enumeration"] = list_eligible_inputs(
                            tracker,
                            tracker,
                            ledger,
                            context.claim_config,
                            pickup=context.pickup,
                            relay=context.relay,
                            resume=context.resume,
                            identity_mode=context.identity_mode,
                            deadline=deadline,
                            progress=progress,
                        )
                    finally:
                        _close_tracker(tracker)
                except TrackerUnavailable as exc:
                    box["unavailable"] = exc.reason
                except Exception as exc:
                    box["error"] = exc

            worker = threading.Thread(target=_run, name="probe-queue-list", daemon=True)
            worker.start()
            worker.join(PROBE_QUEUE_TIMEOUT_SECONDS)
            if "unavailable" in box:
                reason = box["unavailable"]
                if not isinstance(reason, str) or not reason:
                    reason = "tracker_unreachable"
                return {"error_code": "unavailable", "reason": reason}
            if "error" in box:
                return {"error_code": "internal"}
            if worker.is_alive():
                progress.note_incomplete("the producer budget ran out")
            published, whole, progress_reason = progress.snapshot()
            entries = dedupe_queue_entries(published)
            count: dict[str, Any] = {
                "value": len(entries),
                "unit": "count",
                "basis": "measured",
            }
            if not whole and progress_reason is not None:
                count["reason"] = progress_reason
            return {
                "queue": {
                    "items": [
                        {
                            "repository": context.target_repository,
                            "kind": entry.kind,
                            "number": entry.number,
                            "lane": entry.lane,
                        }
                        for entry in entries[:limit]
                    ],
                    "count": count,
                    "complete": whole,
                    "observed_at": utc_now_z(),
                }
            }
    except TrackerUnavailable as exc:
        reason = exc.reason if isinstance(exc.reason, str) and exc.reason else "tracker_unreachable"
        return {"error_code": "unavailable", "reason": reason}
    except (OSError, sqlite3.Error):
        return {"error_code": "internal"}
    except Exception:
        return {"error_code": "internal"}


__all__ = [
    "PROBE_QUEUE_LIMIT_DEFAULT",
    "PROBE_QUEUE_LIMIT_MAX",
    "PROBE_QUEUE_TIMEOUT_SECONDS",
    "MissingSeparator",
    "ProbeConfigError",
    "ProbeContext",
    "ProbeOriginal",
    "ProbeUnavailable",
    "enumerate_probe_queue",
    "load_probe_context",
    "parse_original_args",
    "serve_probe_queue",
    "split_probe_argv",
]
