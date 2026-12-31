"""The production Attempt run: one claimed Attempt through one Workflow run.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §4 (the
Attempt run to its recorded Terminal Outcome) and §18 (every registered
secret passes through the one redaction registry; git authenticates
through a credential helper while the remote URL stays the canonical
credential-free form).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from typing import Any

from coding_agent.attempt_id import AttemptId
from coding_agent.identity.commit_identity import noreply_author
from coding_agent.inputs.claim import ConfirmedClaim
from coding_agent.inputs.gates import GateResult, check_gate
from coding_agent.inputs.pinning import PinnedInput
from coding_agent.inputs.port import CodeHostPort, InputPort, InputType
from coding_agent.ledger.store import BudgetSnapshot, RunLedger
from coding_agent.profile.schema import ProjectProfile
from coding_agent.profile.services import SocketServiceProber
from coding_agent.provider.observed_identity import PIN_VIOLATION_REASON
from coding_agent.provider.pinned_model import PinnedModel
from coding_agent.provider.price_table import TokenPrices
from coding_agent.provider.tracing import (
    AttemptTraceRecorder,
    export_attempt_trace,
)
from coding_agent.runtime.ceilings import UsageTotals
from coding_agent.runtime.ci_resume import (
    CiResumeRecord,
    LiveResumeClaim,
    ResumeDiagnostic,
    decide_live_ci_resume,
)
from coding_agent.runtime.conversation_context import ContextWindowConfig
from coding_agent.runtime.git import (
    GitFailure,
    head_revision,
    is_ancestor,
    remote_ref_sha,
)
from coding_agent.runtime.graph.agent_step import (
    AgentStepDeps,
    StepAttemptFacts,
    StepLimits,
    StepModelAccess,
    StepRecording,
    StepWorkspace,
)
from coding_agent.runtime.graph.step_executor import ProductionStepExecutor
from coding_agent.runtime.graph.workflow_graph import (
    WorkflowResult,
    run_workflow,
)
from coding_agent.runtime.push_settlement import own_head_for_gate
from coding_agent.runtime.redaction import (
    GitCredentialHelper,
    Redactable,
    temporary_git_credential_helper,
)
from coding_agent.runtime.round_handoff import (
    HandoffDiagnostic,
    LiveClaim,
    RoundHandoffOffer,
    SummaryInput,
    decide_live_handoff,
    hard_handoff_note,
    truncate_note,
)
from coding_agent.runtime.shutdown import shutdown_grace_deadline
from coding_agent.runtime.step_finalisation import (
    AttemptDecision,
    FinalisationTarget,
    GateStopped,
    InternalFailure,
    PinViolated,
    WorkflowEnded,
    count_uncommitted_files,
    finish_attempt,
)
from coding_agent.runtime.step_limits import AttemptBudgets, build_budgets
from coding_agent.runtime.step_operations import (
    LocalOperationRunner,
    ProfileUnavailable,
    tree_identity,
)
from coding_agent.runtime.step_publication import (
    DocumentResolutionError,
    PublishingOperationRunner,
    resolve_document,
)
from coding_agent.runtime.step_recovery import (
    SHUTDOWN_REASON,
    GateCheck,
    finalise_shutdown,
)
from coding_agent.runtime.target_mirror import TargetMirror
from coding_agent.runtime.transcript import (
    TRANSCRIPT_FILE_NAME,
    TranscriptModel,
    TranscriptWriter,
)
from coding_agent.runtime.workspace_git import AttemptWorkspaceGit, GitHubRemote
from coding_agent.skillbundle.activation import ActivationRegistry
from coding_agent.validate.runner import CommandRunner
from coding_agent.worker.startup import Ready
from coding_agent.workflow.effective_reads import pinned_trusted_comment_limits
from coding_agent.workflow.schema import Workflow

WorkflowRunner = Callable[..., WorkflowResult]
"""Runs the Workflow graph for one Attempt (production or a test fake)."""


def _attempt_inputs(ready: Ready) -> InputPort:
    """The input port an Attempt publishes and finalises through.

    Mirrors the poll loop's selection port in ``supervisor.py``: a
    pull-request Workflow works on the Code Host's pull-request facet
    (the merge-request port on GitLab), every other Workflow on the
    Issue Tracker binding. On GitLab-only the tracker is the
    issue-only binding, so routing a pull-request Attempt's terminal
    notes, labels and Gate reads through it would write to issue
    notes instead of the merge request (#948).
    """
    if ready.workflow.input.type == "pull-request":
        return ready.code_host.pull_requests
    return ready.tracker


def _live_gate(
    inputs: InputPort,
    code_host: CodeHostPort,
    pin: PinnedInput,
    *,
    selection_label: str,
    base_branch: str,
    ledger: RunLedger,
    attempt_id: str,
) -> GateCheck:
    """The live SIGTERM-finalisation Gate over the Claim pin (§12, §7.3).

    Mirrors the restart Gate: re-reads the input and the base tip and
    answers Drift or withdrawal through :func:`check_gate`, so the shutdown
    finalisation ends ``withdrawn`` where the input was withdrawn meanwhile
    instead of ``interrupted`` / ``shutdown``. The expected head is the
    Attempt's own reconstructed head (§7.2, #987), with an inconsistent
    own-push chain failing closed as ``head-changed`` Drift.
    """

    def gate() -> GateResult:
        current = inputs.fetch_input(pin.input_number, pin.input_type)
        try:
            base_tip_now = code_host.fetch_base_tip(base_branch)
        except Exception:
            base_tip_now = None
        own = own_head_for_gate(
            ledger,
            attempt_id,
            claimed_head=pin.input_head,
            head_branch=pin.head_branch,
            live_head=current.head_sha,
            live_branch=current.head_branch,
        )
        result = check_gate(
            current,
            pin,
            selection_label=selection_label,
            expected_head=own.head,
            base_tip_now=base_tip_now,
        )
        if own.inconsistent and result.status == "ok":
            return GateResult(
                status="drift", reason="head-changed", base_moved=result.base_moved
            )
        return result

    return gate


@dataclass(frozen=True)
class StepModelInputs:
    """The raw model bundle an Attempt run wires through the Transcript."""

    model: Any
    pin: PinnedModel
    activation_registry: ActivationRegistry
    pins: Mapping[str, PinnedModel] | None = None
    pin_prices: Mapping[str, TokenPrices] | None = None
    pin_models: Mapping[str, Any] | None = None
    model_id: str = ""


@dataclass(frozen=True)
class StepWorkspaceInputs:
    """Where the Attempt works: paths, branches, profile and evidence."""

    workspace_path: Path
    tree_id: str
    attempt_branch: str | None
    profile: ProjectProfile | None
    command_runner: CommandRunner
    evidence_dir: Path
    archive_dir: Path | None
    profile_source: str = "target-repository"
    profile_error: str | None = None


@dataclass(frozen=True)
class StepLimitsInputs:
    """What bounds the Attempt: meters, prices and the context policy."""

    budgets: AttemptBudgets
    prices: TokenPrices
    output_cap: int
    context_window: ContextWindowConfig | None


@dataclass(frozen=True)
class StepRecordingInputs:
    """What the Attempt records: prompts, ledger, redactions and hooks."""

    prompt_texts: Mapping[str, str]
    ledger: RunLedger
    redactions: Redactable
    on_activity: Callable[[], None] | None = None
    handoff_note: str | None = None
    relay_note: str | None = None


def build_agent_step_deps(
    *,
    attempt: StepAttemptFacts,
    models: StepModelInputs,
    workspace: StepWorkspaceInputs,
    limits: StepLimitsInputs,
    recording: StepRecordingInputs,
    transcript: TranscriptWriter,
) -> AgentStepDeps:
    """Build every agent Step Execution's deps exactly as the Attempt run does.

    The one production wiring for :class:`AgentStepDeps`: the Attempt's one
    Pinned Model under the live Transcript, the redaction registry, and the
    step's Pinned Model context policy (contract §9.9). Every referenced pin
    rides along too — each Advisor conversation is forked from its own pin's
    model under the live Transcript — with the Workflow's `models` id for
    the ledger pin id where an Advisor uses the Pinned Model (§9).
    """
    wrapped_pin_models: dict[str, Any] = {}
    for pin_key, pin_model in (models.pin_models or {}).items():
        if isinstance(pin_model, TranscriptModel):
            wrapped_pin_models[pin_key] = pin_model
        else:
            wrapped_pin_models[pin_key] = TranscriptModel(pin_model, transcript)
    model_access = StepModelAccess(
        model=TranscriptModel(models.model, transcript),
        pin=models.pin,
        activation_registry=models.activation_registry,
        pins=dict(models.pins) if models.pins is not None else {},
        pin_prices=(
            dict(models.pin_prices) if models.pin_prices is not None else {}
        ),
        pin_models=wrapped_pin_models,
        model_id=models.model_id,
    )
    step_limits = StepLimits(
        budgets=limits.budgets,
        prices=limits.prices,
        output_cap=limits.output_cap,
        context_window=limits.context_window,
        is_gateway=models.pin.is_gateway,
    )
    step_workspace = StepWorkspace(
        attempt=attempt,
        workspace=workspace.workspace_path,
        tree_id=workspace.tree_id,
        runner=workspace.command_runner,
        evidence_dir=workspace.evidence_dir,
        profile=workspace.profile,
        attempt_branch=workspace.attempt_branch,
        profile_source=workspace.profile_source,
        profile_error=workspace.profile_error,
        archive_dir=workspace.archive_dir,
    )
    step_recording = StepRecording(
        ledger=recording.ledger,
        prompt_texts=dict(recording.prompt_texts),
        redactions=recording.redactions,
        on_activity=recording.on_activity,
        handoff_note=recording.handoff_note,
        relay_note=recording.relay_note,
    )
    deps = AgentStepDeps(
        model_access=model_access,
        limits=step_limits,
        workspace_git=step_workspace,
        recording=step_recording,
    )
    from coding_agent.runtime.graph.agent_model_request import wire_meter_to_ledger

    wire_meter_to_ledger(
        limits.budgets, recording.ledger, attempt_id=attempt.attempt_id
    )
    return deps


def pinned_profile_text(ledger: RunLedger, attempt_id: str) -> str | None:
    """The Attempt's pinned Validation Contract text, where one was pinned (ADR 0030).

    Reads the ``project_profile`` section from the Attempt's recorded
    Effective Configuration, then the digest-addressed blob from the Attempt
    Archive, decoded as strict UTF-8. ``None`` where the record carries no
    ``project_profile`` key — the profile comes from the Target Repository
    and the runner re-reads it at the start commit. ``ValueError`` where the
    section is malformed or the blob is missing or undecodable: recovery
    never guesses a contract.
    """
    from coding_agent.operator.archive import content_blob_path
    from coding_agent.workflow.effective import (
        project_profile_section as _project_profile_section,
    )

    record = ledger.get_attempt(attempt_id)
    section = _project_profile_section(record.effective_configuration)
    if section is None:
        return None
    if not isinstance(section, dict):
        raise ValueError(  # noqa: TRY004 -- ValueError is the documented contract; callers catch ValueError
            f"cannot run Attempt {attempt_id!r}: "
            "its Effective Configuration carries a malformed project_profile section"
        )
    digest = section.get("sha256")
    if not isinstance(digest, str) or not digest:
        raise ValueError(
            f"cannot run Attempt {attempt_id!r}: "
            "its Effective Configuration carries a project_profile without a digest"
        )
    archive_dir = ledger.archive_dir_for(attempt_id)
    if archive_dir is None:
        raise ValueError(
            f"cannot run Attempt {attempt_id!r}: "
            "its Attempt Archive cannot be resolved"
        )
    try:
        raw = content_blob_path(archive_dir, digest).read_bytes()
    except OSError as exc:
        raise ValueError(
            f"cannot run Attempt {attempt_id!r}: "
            f"its pinned Project Profile blob {digest!r} cannot be read: {exc}"
        ) from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"cannot run Attempt {attempt_id!r}: "
            "its pinned Project Profile blob is not valid UTF-8"
        ) from exc


def run_attempt(
    ready: Ready,
    claimed: ConfirmedClaim,
    *,
    workflow_runner: WorkflowRunner = run_workflow,
) -> WorkflowResult:
    """Run one claimed Attempt to its recorded Terminal Outcome (§4).

    Takes every input from ``ready`` and the claim: the mirror and the
    workspace stay real. The evidence directory layout, the transcript
    path, the provenance footer digest (taken from the Run Ledger's
    recorded Effective Configuration digest, never the current file) and
    the printed ``run:`` lines are unchanged from the inline run.
    """
    assert isinstance(claimed, ConfirmedClaim)
    pin_facts = claimed.pin
    attempt_inputs = _attempt_inputs(ready)
    canonical_remote = ready.canonical_remote
    registry = ready.registry
    # Git reaches the Code Host credential only through the credential
    # helper while the remote URL stays credential-free; the v4 GitHub
    # arrangement uses the one verified credential for both roles.
    mirror = TargetMirror(
        ready.mirror_dir, canonical_remote, ready.token, registry
    )
    pinned_base: str | None = None
    if pin_facts.input_type == "issue" and pin_facts.base_revision:
        pinned_base = pin_facts.base_revision
    workspace = mirror.open_workspace(
        ready.workspace_dir,
        branch=ready.config.target.base_branch,
        at_revision=pinned_base,
    )
    branch = AttemptId(
        ready.workflow.id,
        claimed.input_number,
        claimed.n,
    ).branch(pin_facts.title)
    # A pickup Claim opens a Continuation at the recorded work commit on
    # the new Attempt branch (§8): the remote still serves the exact work
    # commit at its named ref with the recorded Base Revision in history.
    # Any failed verification raises GitFailure, and the Attempt ends
    # ``internal-failure`` through the poll loop's infrastructure path —
    # never model work on a moved or unavailable revision.
    #
    # A pull-request Attempt instead opens its pinned Input Head on the
    # pull request's head branch (§7.2, §9.10): the remote serves the
    # exact head SHA, which is fetched and checked out before any model
    # work. A missing head fails the same way — GitFailure before any
    # model call — never model work on the base-branch tip.
    continuation_note: str | None = None
    if claimed.pickup_offer is not None:
        mirror.open_for_continuation(
            workspace_path=workspace.path,
            offer=claimed.pickup_offer,
            attempt_branch=branch,
        )
        continuation_note = claimed.pickup_offer.note
        working_branch = branch
    elif pin_facts.input_type == "pull-request":
        if not pin_facts.head_branch:
            raise GitFailure(
                "pull-request: the pinned head branch is missing"
            )
        if not pin_facts.input_head:
            raise GitFailure(
                "pull-request: the pinned Input Head is missing"
            )
        mirror.open_for_pull_request(
            workspace_path=workspace.path,
            input_head=pin_facts.input_head,
            head_branch=pin_facts.head_branch,
        )
        working_branch = pin_facts.head_branch
    else:
        working_branch = branch
    with temporary_git_credential_helper(
        ready.token, remote_url=canonical_remote
    ) as helper:
        start_commit = head_revision(workspace.path)
        evidence_dir = (
            ready.state_dir
            / "evidence"
            / ready.owner
            / ready.repo
            / str(claimed.input_number)
            / str(claimed.n)
        )
        evidence_dir.mkdir(parents=True, exist_ok=True)
        # The Attempt id is known at Claim: resolve the Attempt Archive
        # once here, never per step inside the graph. The live Transcript
        # is contract-shaped (§13.3) and lives in the archive; where the
        # archive cannot resolve the Attempt still runs and the Transcript
        # falls back to the MVP evidence layout.
        archive_dir = ready.ledger.archive_dir_for(claimed.attempt_id)
        transcript = TranscriptWriter(
            (archive_dir / TRANSCRIPT_FILE_NAME)
            if archive_dir is not None
            else (evidence_dir / TRANSCRIPT_FILE_NAME),
            registry,
        )
        # Trusted Comment caps come from the Attempt's pinned Effective
        # Configuration (ADR 0051) — never the live file: a Claim (or a
        # recovery re-run) keeps the limits it was claimed under, with
        # the §2.1 defaults for a legacy record predating the keys.
        (
            trusted_comment_max_chars,
            trusted_comments_max_chars,
        ) = pinned_trusted_comment_limits(
            ready.ledger.get_attempt(claimed.attempt_id).effective_configuration
        )
        facts = StepAttemptFacts(
            attempt_id=claimed.attempt_id,
            workflow_id=ready.workflow.id,
            input_type=pin_facts.input_type,
            input_number=claimed.input_number,
            title=pin_facts.title,
            body=pin_facts.body,
            base_revision=pin_facts.base_revision,
            current_revision=(
                claimed.pickup_offer.work_commit
                if claimed.pickup_offer is not None
                else (
                    pin_facts.input_head
                    if pin_facts.input_type == "pull-request"
                    and pin_facts.input_head is not None
                    else pin_facts.base_revision
                )
            ),
            base_branch=pin_facts.base_branch
            or ready.config.target.base_branch,
            head_branch=pin_facts.head_branch,
            input_head=pin_facts.input_head,
            base_tip=pin_facts.base_tip
            if pin_facts.input_type == "pull-request"
            else None,
            comments=tuple(claimed.pinned_comments),
            linked_issue=claimed.linked_issue,
            linked_issue_comments=claimed.linked_issue_comments,
            trusted_comment_max_chars=trusted_comment_max_chars,
            trusted_comments_max_chars=trusted_comments_max_chars,
        )
        attempt_budgets = build_budgets(
            ready.workflow,
            prices=ready.price,
            output_cap=ready.output_cap,
            attempt_id=claimed.attempt_id,
            is_gateway=ready.pin.is_gateway,
            code_owned_command_timeout=ready.config.worker.command_timeout_seconds,
        )
        author_name, author_email = noreply_author(ready.identity)
        pinned_override_text = pinned_profile_text(
            ready.ledger, claimed.attempt_id
        )
        workspace_git = AttemptWorkspaceGit(
            workspace.path,
            author_name,
            author_email,
            GitHubRemote(
                workspace.path, canonical_remote, helper=helper, redact=registry
            ),
        )
        claimed_handoff_ref = (
            claimed.pickup_offer.ref if claimed.pickup_offer is not None else None
        )
        claimed_handoff_commit = (
            claimed.pickup_offer.work_commit
            if claimed.pickup_offer is not None
            else None
        )
        local_runner = LocalOperationRunner(
            git=workspace_git,
            start_commit=start_commit,
            claimed_work_commit=claimed_handoff_commit,
            claimed_ref=claimed_handoff_ref,
            claimed_base_revision=pin_facts.base_revision,
            matrix=ready.matrix,
            service_env={},
            prober=SocketServiceProber(),
            runner=ready.command_runner,
            evidence_dir=evidence_dir,
            attempt_branch=working_branch,
            input_type=str(pin_facts.input_type),
            head_branch=pin_facts.head_branch,
            expected_head=pin_facts.input_head,
            base_tip=pin_facts.base_tip
            if pin_facts.input_type == "pull-request"
            else None,
            input_number=claimed.input_number,
            profile_text_override=pinned_override_text,
            budgets=attempt_budgets,
            code_host=ready.code_host,
            ci_exclude=tuple(ready.workflow.ci_exclude),
        )
        profile, profile_detail = local_runner.pin_validation_contract()
        if profile is not None:
            profile_source = (
                "workflow-configuration"
                if pinned_override_text is not None
                else "target-repository"
            )
            profile_error: str | None = None
        elif ready.workflow.needs_validation_contract:
            raise ProfileUnavailable(
                f"cannot run Attempt {claimed.attempt_id!r}: {profile_detail}"
            )
        else:
            profile_source = "none"
            profile_error = profile_detail
            try:
                ready.ledger.record(
                    claimed.attempt_id,
                    "profile",
                    BudgetSnapshot(elapsed_seconds=0.0, usage=UsageTotals()),
                    detail=f"no Validation Contract: {profile_detail}",
                    payload={
                        "profile_source": profile_source,
                        "profile_error": profile_detail,
                    },
                )
            except Exception:
                pass
        live = ready.live
        phase_hook = live.set_phase if live is not None else None
        deps = build_agent_step_deps(
            attempt=facts,
            models=StepModelInputs(
                model=ready.model,
                pin=ready.pin,
                activation_registry=ready.activation_registry,
                pins=ready.pins,
                pin_prices=ready.pin_prices,
                pin_models=ready.pin_models,
                model_id=ready.model_decl.id,
            ),
            workspace=StepWorkspaceInputs(
                workspace_path=workspace.path,
                tree_id=tree_identity(workspace.path),
                attempt_branch=working_branch,
                profile=profile,
                command_runner=ready.command_runner,
                evidence_dir=evidence_dir,
                archive_dir=archive_dir,
                profile_source=profile_source,
                profile_error=profile_error,
            ),
            limits=StepLimitsInputs(
                budgets=attempt_budgets,
                prices=ready.price,
                output_cap=ready.output_cap,
                context_window=ready.context_window,
            ),
            recording=StepRecordingInputs(
                prompt_texts=ready.prompt_texts,
                ledger=ready.ledger,
                redactions=registry,
                on_activity=(live.touch if live is not None else None),
                handoff_note=continuation_note,
                relay_note=claimed.pin.relay_note,
            ),
            transcript=transcript,
        )
        # The provenance footer carries the Attempt's own Effective
        # Configuration digest, stored in the Run Ledger at Claim
        # (§2.10, §10, CFG-41) — never the current file's bytes.
        operation_runner = PublishingOperationRunner(
            local=local_runner,
            tracker=attempt_inputs,
            code_host=ready.code_host,
            workflow_id=ready.workflow.id,
            config_digest=ready.ledger.get_attempt(
                claimed.attempt_id
            ).effective_configuration_digest,
            issue_title=pin_facts.title,
            base_branch=ready.config.target.base_branch,
            base_revision=pin_facts.base_revision,
            claimed_work_commit=claimed_handoff_commit,
            claimed_ref=claimed_handoff_ref,
            claimed_base_revision=pin_facts.base_revision,
            workflow_steps=ready.workflow.steps,
            trusted_comment_max_chars=trusted_comment_max_chars,
        )
        step_executor = ProductionStepExecutor(
            agent_deps=deps,
            operation_runner=operation_runner,
        )
        # A CI Resume enters the graph at its ``ci-resume.entry``
        # ``read-ci-status`` or ``read-base-conflict`` step, never at
        # ``start`` (§23, ADR 0043): entering at ``start`` would run the
        # Workflow's work again. The entry comes from the running Workflow's
        # own ``ci-resume`` enablement; an unknown step or a non-entry
        # operation starts at ``start`` rather than failing the Attempt
        # before any model work.
        start_step: str | None = None
        if claimed.resume_offer is not None and ready.workflow.ci_resume is not None:
            entry = ready.workflow.ci_resume.entry
            entry_step = ready.workflow.steps.get(entry)
            if entry_step is not None and entry_step.operation in (
                "read-ci-status",
                "read-base-conflict",
            ):
                start_step = entry
        # One Attempt Trace per Attempt when a `tracing` section is
        # configured (ADR 0047; redacted content only on the ADR 0048
        # opt-in): the recorder is ambient only
        # around the Workflow run itself, so the Provider Capability
        # Assertion (startup) and finalisation after a restart, both
        # outside this block, are never exported. Export failure only
        # warns; it cannot change the Attempt's outcome.
        recorder: AttemptTraceRecorder | None = None
        if ready.tracing is not None:
            recorder = AttemptTraceRecorder(
                attempt_id=claimed.attempt_id,
                workflow=ready.workflow.id,
                target_repository=ready.config.target.repository,
                input_number=claimed.input_number,
                pinned_model=ready.pin.model,
                input_type=pin_facts.input_type,
                pinned_provider=ready.pin.provider,
                pinned_endpoint=ready.pin.endpoint,
                content=ready.tracing.content,
                project=ready.tracing.project,
            )
        try:
            with recorder.activate() if recorder is not None else nullcontext():
                result = workflow_runner(
                    workflow=ready.workflow,
                    attempt_id=claimed.attempt_id,
                    ledger=ready.ledger,
                    step_executor=step_executor,
                    budgets=attempt_budgets,
                    phase_hook=phase_hook,
                    start_step=start_step,
                )
        except BaseException as exc:
            if recorder is not None:
                assert ready.tracing is not None
                recorder.finish_root(
                    error_type=type(exc).__name__,
                    error_text=f"{type(exc).__name__}: {exc}",
                )
                export_attempt_trace(recorder, ready.tracing, redactions=registry)
            raise
        if recorder is not None:
            assert ready.tracing is not None
            recorder.finish_root(outcome=result.outcome)
        # Finalise before exporting (#913): a slow LangSmith server must
        # not delay the terminal comment and labels. The ``finally``
        # exports the trace exactly once whether finalisation returns
        # or raises; a finalisation exception then propagates unchanged.
        try:
            _finalise_live_attempt(
                inputs=attempt_inputs,
                code_host=ready.code_host,
                ledger=ready.ledger,
                result=result,
                number=claimed.input_number,
                input_type=pin_facts.input_type,
                selection_label=ready.workflow.input.label,
                end_labels_for=ready.workflow.outcomes,
                workspace_path=workspace.path,
                workflow=ready.workflow,
                attempt_branch=working_branch,
                canonical_remote=canonical_remote,
                helper=helper,
                redact=registry,
                gate=_live_gate(
                    attempt_inputs,
                    ready.code_host,
                    claimed.pin,
                    selection_label=ready.workflow.input.label,
                    base_branch=claimed.pin.base_branch
                    or ready.config.target.base_branch,
                    ledger=ready.ledger,
                    attempt_id=result.attempt_id,
                ),
                push_remote_sha=workspace_git.remote_sha,
                push_ref=workspace_git.push_ref,
                shutdown_grace_seconds=ready.config.worker.shutdown_grace_seconds,
            )
        finally:
            if recorder is not None:
                assert ready.tracing is not None
                export_attempt_trace(recorder, ready.tracing, redactions=registry)
        from coding_agent.operator.runlog import print_line

        try:
            stored = ready.ledger.get_outcome(result.attempt_id)
        except Exception:
            stored = None
        outcome = stored.outcome if stored is not None else result.outcome
        reason = stored.reason if stored is not None else result.reason
        print_line(
            f"run: {outcome} ({reason}); "
            f"attempt={result.attempt_id}{_spend_suffix(ready.ledger, result.attempt_id)}"
        )
        print_line(f"run: transcript {transcript.path}")
        return result


def _spend_suffix(ledger: RunLedger, attempt_id: str) -> str:
    """The Attempt spend suffix for the end-of-Attempt line (best-effort).

    Reuses the spend projection the status snapshot already uses
    (:func:`operator.step_projection.spend_from_executions`): summed tokens,
    cost, tool calls and wall-clock seconds since the Attempt opened. An
    unmetered Attempt prints zeros and ``elapsed 0.0s`` rather than failing
    the line.
    """
    from datetime import datetime

    from coding_agent.operator.step_projection import spend_from_executions

    try:
        executions = ledger.list_step_executions(attempt_id)
        spend = spend_from_executions(executions)
        tokens = spend.get("effective_tokens", 0)
        cost = spend.get("cost_usd", 0.0)
        tool_calls = spend.get("tool_calls", 0)
        wall_clock = spend.get("wall_clock_seconds")
        try:
            opened_at = ledger.attempt_opened_at(attempt_id)
            elapsed = (datetime.now(UTC) - opened_at).total_seconds()
            elapsed = max(0.0, elapsed)
        except Exception:
            elapsed = float(wall_clock) if isinstance(wall_clock, (int, float)) else 0.0
        try:
            cost_value = float(cost)
        except (TypeError, ValueError):
            cost_value = 0.0
        try:
            tokens_value = int(tokens)
        except (TypeError, ValueError):
            tokens_value = 0
        try:
            calls_value = int(tool_calls)
        except (TypeError, ValueError):
            calls_value = 0
        return (
            f"; tokens={tokens_value} cost_usd={cost_value:.4f} "
            f"tool_calls={calls_value} elapsed={elapsed:.1f}s"
        )
    except Exception:
        return ""


def _resolve_live_handoff_note(
    *,
    ledger: RunLedger,
    attempt_id: str,
    annotation_kind: str | None,
    annotation_note: str | None,
    context: Sequence[str] = (),
) -> str | None:
    """Resolve the live round's handoff note text, bounded (§8).

    An ``ai-assisted`` round resolves its declared note Step Artifact; a
    ``hard`` round composes the model-free account from the ledger's
    available Execution Summaries. ``None`` where no note could be built —
    an empty note is a missing note, never an empty offer.
    """
    if annotation_kind == "ai-assisted":
        if not annotation_note:
            return None
        try:
            text, pointer = resolve_document(ledger, attempt_id, annotation_note)
        except DocumentResolutionError:
            return None
        bounded, _ = truncate_note(text, pointer=pointer)
        return bounded or None
    if annotation_kind == "hard":
        summaries = [
            SummaryInput(
                step_id=record.step_id,
                seq=record.seq,
                facts=record.facts or {},
            )
            for record in ledger.list_step_executions(attempt_id)
            if record.facts
        ]
        return hard_handoff_note(summaries, context=context)
    return None


def _live_push_evidence(
    *,
    ledger: RunLedger,
    attempt_id: str,
    ref: str,
) -> tuple[bool, str | None]:
    """The publishing push evidence: landed flag and revision (§8, §14.1).

    Scans the ledger's step effects for the latest ``commit-and-push``
    receipt naming this Attempt branch. ``no-changes`` rounds record no
    receipt, so the remote read-back below still gets its say.
    """
    landed_revision: str | None = None
    for effect in ledger.list_step_effects(attempt_id):
        if effect.status != "receipt":
            continue
        target = effect.expected_target or {}
        if target.get("operation") != "commit-and-push":
            continue
        if target.get("branch") != ref:
            continue
        if not effect.remote_id:
            continue
        revision = target.get("revision")
        landed_revision = (
            revision if isinstance(revision, str) and revision else effect.remote_id
        )
    return landed_revision is not None, landed_revision


def _read_live_remote_evidence(
    *,
    workspace_path: Path,
    canonical_remote: str,
    ref: str,
    base_revision: str | None,
    helper: GitCredentialHelper | None,
    redact: Redactable,
) -> tuple[str | None, str | None, bool]:
    """Read the workspace HEAD and verify it against the remote (§8).

    Returns the work commit, the sha the remote serves at the Attempt
    branch ref, and whether the Base Revision is an ancestor of the work
    commit. Any transport or git failure degrades to ``None``/``False`` —
    the decision below diagnoses the round instead of failing finalisation.
    """
    try:
        work_commit = head_revision(workspace_path)
    except Exception:
        return None, None, False
    try:
        remote_sha = remote_ref_sha(
            canonical_remote, ref, redact=redact, helper=helper
        )
    except Exception:
        remote_sha = None
    ancestor = False
    if base_revision and work_commit:
        try:
            ancestor = is_ancestor(
                workspace_path, base_revision, work_commit, redact=redact
            )
        except GitFailure:
            ancestor = False
        except Exception:
            ancestor = False
    return work_commit, remote_sha, ancestor


def _decide_live_handoff(
    *,
    ledger: RunLedger,
    workflow: Workflow,
    result: WorkflowResult,
    number: int,
    workspace_path: Path,
    attempt_branch: str,
    canonical_remote: str,
    helper: GitCredentialHelper | None = None,
    redact: Redactable = None,
) -> RoundHandoffOffer | HandoffDiagnostic | None:
    """Decide the live round through the Round Handoff module (§8).

    Production wiring only: extracts the taken Route and enablement facts,
    builds the lazy Git and Run Ledger accessors — keeping all network,
    checkout and credential handling outside the module — and calls
    :func:`round_handoff.decide_live_handoff` unconditionally. The module
    owns eligibility, the counter, ref selection and diagnostic
    interpretation; this wrapper performs none of its own.
    """
    step = workflow.steps.get(result.ending_step)
    route = step.routes.get(result.step_result) if step is not None else None
    route_end = route.end if route is not None else None
    annotation_kind = (
        route.round_handoff.kind
        if route is not None and route.round_handoff is not None
        else None
    )
    annotation_note = (
        route.round_handoff.note
        if route is not None and route.round_handoff is not None
        else None
    )
    enablement = workflow.round_handoff
    pickup_label = enablement.pickup_label if enablement is not None else None
    deployed_limit = (
        enablement.max_automatic_pickups if enablement is not None else None
    )

    def read_claim() -> LiveClaim | None:
        try:
            pin = ledger.get_attempt_pin(result.attempt_id)
        except Exception:
            return None
        if pin is None:
            return None
        return LiveClaim(
            base_revision=pin.base_revision,
            pickup_source_attempt=pin.pickup_source_attempt,
            pickup_ref=pin.pickup_ref,
            pickup_work_commit=pin.pickup_work_commit,
            pickup_used=pin.pickup_used,
            pickup_limit=pin.pickup_limit,
            selection_actor=pin.selection_actor,
            selection_actor_id=pin.selection_actor_id,
            selection_actor_type=pin.selection_actor_type,
            selection_actor_at=pin.selection_actor_at,
            identity_mode=pin.identity_mode,
        )

    def resolve_note() -> str | None:
        return _resolve_live_handoff_note(
            ledger=ledger,
            attempt_id=result.attempt_id,
            annotation_kind=annotation_kind,
            annotation_note=annotation_note,
            context=(result.reason,) if result.reason else (),
        )

    def push_evidence() -> tuple[bool, str | None]:
        return _live_push_evidence(
            ledger=ledger, attempt_id=result.attempt_id, ref=attempt_branch
        )

    def read_remote(
        ref: str, base_revision: str | None
    ) -> tuple[str | None, str | None, bool]:
        return _read_live_remote_evidence(
            workspace_path=workspace_path,
            canonical_remote=canonical_remote,
            ref=ref,
            base_revision=base_revision,
            helper=helper,
            redact=redact,
        )

    return decide_live_handoff(
        workflow_id=workflow.id,
        issue=number,
        attempt=result.attempt_id,
        attempt_branch=attempt_branch,
        outcome=result.outcome,
        ended=result.ended,
        ending_step=result.ending_step,
        step_result=result.step_result,
        route_end=route_end,
        annotation_kind=annotation_kind,
        pickup_label=pickup_label,
        deployed_limit=deployed_limit,
        read_claim=read_claim,
        resolve_note=resolve_note,
        push_evidence=push_evidence,
        read_remote=read_remote,
    )


def _decide_live_ci_resume(
    *,
    ledger: RunLedger,
    workflow: Workflow,
    result: WorkflowResult,
    number: int,
    attempt_branch: str,
) -> CiResumeRecord | ResumeDiagnostic | None:
    """Decide the live Resume Offer through the CI Resume module (§23).

    Production wiring only: extracts the taken Route, the ending step's
    operation and the enablement facts, builds the lazy Run Ledger
    accessors — keeping all network handling outside the module — and
    calls :func:`ci_resume.decide_live_ci_resume` unconditionally. The
    module owns eligibility, the counter and diagnostic interpretation;
    this wrapper performs none of its own. ``None`` where the Workflow
    declares no ``ci-resume`` or the input is not a pull request.
    """
    if workflow.input.type != "pull-request":
        return None
    enablement = workflow.ci_resume
    if enablement is None:
        return None
    step = workflow.steps.get(result.ending_step)
    route = step.routes.get(result.step_result) if step is not None else None
    route_end = route.end if route is not None else None
    step_operation = step.operation if step is not None else None

    def read_claim() -> LiveResumeClaim | None:
        try:
            pin = ledger.get_attempt_pin(result.attempt_id)
        except Exception:
            return None
        if pin is None:
            return None
        return LiveResumeClaim(
            selection_actor=pin.selection_actor,
            selection_actor_id=pin.selection_actor_id,
            selection_actor_type=pin.selection_actor_type,
            selection_actor_at=pin.selection_actor_at,
            identity_mode=pin.identity_mode,
            resume_head_sha=pin.resume_head_sha,
            resume_used=pin.resume_used,
            resume_limit=pin.resume_limit,
        )

    def push_evidence() -> tuple[bool, str | None]:
        return _live_push_evidence(
            ledger=ledger, attempt_id=result.attempt_id, ref=attempt_branch
        )

    return decide_live_ci_resume(
        workflow_id=workflow.id,
        pull_request=number,
        attempt=result.attempt_id,
        outcome=result.outcome,
        ended=result.ended,
        ending_step=result.ending_step,
        step_result=result.step_result,
        route_end=route_end,
        step_operation=step_operation,
        resume_label=enablement.label,
        deployed_limit=enablement.max_resumes,
        read_claim=read_claim,
        push_evidence=push_evidence,
    )


def _finalise_live_attempt(
    *,
    inputs: InputPort,
    code_host: CodeHostPort,
    ledger: RunLedger,
    result: WorkflowResult,
    number: int,
    input_type: InputType,
    selection_label: str,
    end_labels_for: Mapping[str, tuple[str, ...]],
    workspace_path: Path,
    workflow: Workflow,
    attempt_branch: str,
    canonical_remote: str,
    helper: GitCredentialHelper | None = None,
    redact: Redactable = None,
    gate: GateCheck | None = None,
    shutdown_grace_seconds: float | None = None,
    push_remote_sha: Callable[[str], str | None] | None = None,
    push_ref: Callable[[str, str], None] | None = None,
) -> None:
    """Publish the live Attempt's terminal writes after the Workflow run.

    The graph never records a Terminal Outcome: this builds the outcome
    decision from the run result — a reached Workflow End, a Gate stop, a
    pin violation, an observed SIGTERM, or an internal failure — decides
    the Round Handoff round and the CI Resume offer from the live
    evidence, and ends the Attempt through the finalisation entry point,
    which records once before publishing (§15.2, §15.3, §8, §23). A SIGTERM observed at a step boundary
    (``interrupted`` / ``shutdown``, never ended) finalises through the
    shutdown path instead: the in-flight write settles under the shutdown
    grace bound and the Attempt ends ``interrupted`` / ``shutdown``, or
    ``withdrawn`` where the input was withdrawn meanwhile (§12).
    """
    if result.outcome == "interrupted" and result.reason == SHUTDOWN_REASON:
        try:
            uncommitted = count_uncommitted_files(workspace_path)
        except Exception:
            uncommitted = 0
        deadline: float | None = None
        if shutdown_grace_seconds is not None:
            try:
                deadline = shutdown_grace_deadline(shutdown_grace_seconds)
            except Exception:
                deadline = None
        finalise_shutdown(
            inputs=inputs,
            code_host=code_host,
            ledger=ledger,
            attempt_id=result.attempt_id,
            number=number,
            input_type=input_type,
            selection_label=selection_label,
            end_labels_for=end_labels_for,
            gate=gate,
            uncommitted_count=uncommitted,
            ending_step=result.ending_step,
            step_result=result.step_result,
            workflow_end=result.workflow_end,
            deadline=deadline,
            push_remote_sha=push_remote_sha,
            push_ref=push_ref,
        )
        return
    if result.ended:
        decision: AttemptDecision = WorkflowEnded(
            category=result.outcome,
            reason=result.reason,
            ending_step=result.ending_step,
            step_result=result.step_result,
            workflow_end=result.workflow_end or result.outcome,
        )
    elif result.outcome in ("drift", "withdrawn"):
        decision = GateStopped(
            outcome=result.outcome,
            reason=f"{result.outcome}: {result.reason or result.outcome}",
        )
    elif (
        result.outcome == "interrupted"
        and result.reason == PIN_VIOLATION_REASON
    ):
        decision = PinViolated(step=result.ending_step)
    else:
        decision = InternalFailure(reason=result.reason)
    handoff: RoundHandoffOffer | HandoffDiagnostic | None = None
    try:
        handoff = _decide_live_handoff(
            ledger=ledger,
            workflow=workflow,
            result=result,
            number=number,
            workspace_path=workspace_path,
            attempt_branch=attempt_branch,
            canonical_remote=canonical_remote,
            helper=helper,
            redact=redact,
        )
    except Exception:
        handoff = None
    resume: CiResumeRecord | ResumeDiagnostic | None = None
    try:
        resume = _decide_live_ci_resume(
            ledger=ledger,
            workflow=workflow,
            result=result,
            number=number,
            attempt_branch=attempt_branch,
        )
    except Exception:
        resume = None
    try:
        uncommitted = count_uncommitted_files(workspace_path)
    except Exception:
        uncommitted = 0
    finish_attempt(
        inputs=inputs,
        code_host=code_host,
        ledger=ledger,
        attempt_id=result.attempt_id,
        target=FinalisationTarget(
            number=number,
            input_type=input_type,
            selection_label=selection_label,
        ),
        decision=decision,
        end_labels_for=end_labels_for,
        uncommitted_count=uncommitted,
        handoff=handoff,
        resume=resume,
    )


__all__ = [
    "WorkflowRunner",
    "pinned_profile_text",
    "run_attempt",
]
