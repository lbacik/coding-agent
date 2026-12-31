"""Worker startup: the ordered phases behind one call, one refusal path.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §4 (startup in
order — validate the Workflow Configuration, take the exclusive volume lock,
open the operator store, load the Toolchain Matrix, check the
instance-supplied Project Profile (ADR 0030), verify the Skill Bundle,
check the selected secrets' presence, run the non-mutating provider checks
of §18 (GitHub, or Jira Cloud plus GitLab Self-Managed on ``version: 5``),
run the Provider Capability Assertion, open the Run Ledger, then settle
and finalise every unfinished Attempt; a refusal at any step exits non-zero
with no Attempt opened and no provider write; startup recovery refuses on a
legacy Attempt). ``version: 4`` and ``version: 5`` run: a ``version: 3`` file
is refused with a migration diagnostic and a ``version: 2`` file is refused
at step 1 with a migration diagnostic, and a ``version: 1`` file with the
drain instruction (§16.4).

Every startup step runs here, in the same order and behind the same
``run: startup: <phase> started|ok|skipped (...)`` stderr lines as before.
Each step signals a refusal by raising :class:`StartupRefused`; :func:`start`
catches it in exactly one place, records the Halt where the operator store
is already open, unwinds every open resource in reverse order, prints the
existing refusal line once and returns a :class:`StartupRefusal`. No other
code in startup records a Halt or prints the refusal line.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any, Self, cast

import requests

from coding_agent.identity.startup import (
    Identity,
    StartupCheckFailed,
)
from coding_agent.identity.token import TokenRejected
from coding_agent.inputs.authorisation import IdentityMode
from coding_agent.inputs.claim import ClaimConfig
from coding_agent.inputs.pickup import PickupConfig
from coding_agent.inputs.port import CodeHostPort, InputType, IssueTrackerPort
from coding_agent.inputs.relay import RelayConfig
from coding_agent.inputs.resume import ResumeConfig
from coding_agent.ledger.store import RunLedger
from coding_agent.operator.listener import OperatorListener
from coding_agent.operator.live import LiveView
from coding_agent.operator.paths import worker_socket_path
from coding_agent.operator.store import OPERATOR_BACKEND, OperatorStore, agent_version
from coding_agent.profile.parser import (
    InvalidProfile,
    MissingReadinessFacts,
    UnknownSchema,
    parse_profile_yaml,
)
from coding_agent.profile.schema import ProjectProfile
from coding_agent.profile.toolchain import (
    MalformedToolchainMatrix,
    SupportedToolchainMatrix,
    load_supported_toolchain_matrix,
    resolve_toolchain_matrix_path,
)
from coding_agent.provider.capability import (
    ProviderCapabilityRefused,
    ProviderCapabilityReport,
)
from coding_agent.provider.config import policy_for_pin
from coding_agent.provider.pinned_model import (
    DEFAULT_MAX_ROUNDS,
    Effort,
    Endpoint,
    GatewayKind,
    PinnedModel,
    Provider,
)
from coding_agent.provider.pinned_model import (
    resolve_gateway_url as _real_resolve_gateway_url,
)
from coding_agent.provider.price_table import PriceTable, TokenPrices
from coding_agent.provider.tracing import (
    ResolvedTracing,
    disable_langsmith_tracing,
    resolve_tracing,
)
from coding_agent.runtime.ceilings import LoopCeilings
from coding_agent.runtime.conversation_context import ContextWindowConfig
from coding_agent.runtime.redaction import SecretRegistry, install_stream_redaction
from coding_agent.runtime.step_operations import PROFILE_RELPATH
from coding_agent.skillbundle.activation import ActivationRegistry
from coding_agent.skillbundle.deployment import (
    RunVerificationRefusal,
    VerifiedRunInputs,
)
from coding_agent.validate.runner import CredentialStrippedCommandRunner
from coding_agent.worker.ports import (
    CodeHostStartupPort,
    WorkerPorts,
)
from coding_agent.worker.run import (
    HALT_LEGACY_ATTEMPT,
    HALT_MALFORMED_ATTEMPT,
    HALT_RECOVERY_REFUSED,
    HALT_STARTUP_CHECK_REFUSED,
    checkpoint_or_ignore,
)
from coding_agent.worker.volume import VolumeLockHeld, acquire_volume_lock
from coding_agent.workflow.configuration import load_workflow_configuration
from coding_agent.workflow.effective import (
    build_effective_configuration,
    build_verified_bindings,
    build_verified_gitlab_bindings,
    build_verified_jira_gitlab_bindings,
    effective_config_version,
    prompt_texts_from_run_inputs,
    skill_names_for_workflow,
)
from coding_agent.workflow.schema import (
    ModelDecl,
    TargetV5,
    Workflow,
    WorkflowConfiguration,
)

PROVIDER_KEY_ENV_VARS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY")
"""The provider SDKs' default credential variables (§18)."""


@dataclass(frozen=True)
class SkillDeploymentCheck:
    """What startup step 3 verifies the prepared Skill Bundle against (§4, SKV3).

    The skill policy, the bundle directory holding the generated records, and
    the runtime user's home whose managed store the deployment is verified
    against. Verified read-only before any secret or live check; the
    activation registry is then built from the same verified bytes.
    """

    policy: Path
    bundle_dir: Path
    home: Path


def credential_env_vars(
    token_env: str, *api_key_envs: str | None
) -> list[str]:
    """The variables stripped from every Validation Contract command (§18).

    The Agent Identity's token, the provider SDKs' default key variables and
    every referenced pin's configured ``api_key_env``: a command from the
    Target Repository never sees a credential the Worker holds.
    """
    names = [token_env, *PROVIDER_KEY_ENV_VARS]
    for api_key_env in api_key_envs:
        if api_key_env and api_key_env not in names:
            names.append(api_key_env)
    return names


GatewayUrlResolver = Callable[[str, str, Mapping[str, str]], str]
"""Resolves an env-sourced gateway address, as the model port does."""


def configured_pin(
    model: ModelDecl,
    *,
    env: Mapping[str, str] | None = None,
    gateway_url_resolver: GatewayUrlResolver = _real_resolve_gateway_url,
) -> tuple[PinnedModel, TokenPrices]:
    """The Pinned Model and its per-bucket prices from one ``models`` entry.

    Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.1, §2.9,
    §4.1. Provider (or gateway kind), model, endpoint and effort come from the
    YAML; so do the four ``prices_usd_per_mtok`` buckets and the pin's own
    Model Context Window, output cap and context-window threshold. A
    gateway pin with ``gateway.url-env`` resolves its address from the
    environment here — once per Worker process, before the Provider
    Capability Assertion — through the same rules as a literal
    ``gateway.url``; an unset, empty or malformed value raises
    ``ValueError`` naming the variable, never the value. Nothing here reads
    a code-owned price.

    ``gateway_url_resolver`` is the model port's gateway lookup: startup
    passes its port so fakes observe the lookup; direct callers use the
    production rules.
    """
    assert model.output_cap_tokens is not None
    assert model.context_threshold_tokens is not None
    assert model.context_window_tokens is not None
    if model.gateway_kind is not None:
        if model.gateway_url_env is not None:
            if model.gateway_url is not None:
                raise ValueError(
                    f"models.{model.id}.gateway: exactly one of 'url' or "
                    "'url-env' is required"
                )
            source = os.environ if env is None else env
            gateway_url = gateway_url_resolver(
                model.id, model.gateway_url_env, source
            )
        else:
            assert model.gateway_url is not None
            gateway_url = model.gateway_url
        pin = PinnedModel(
            provider=cast(GatewayKind, model.gateway_kind),
            model=model.model,
            endpoint=cast(Endpoint, model.endpoint),
            effort=cast(Effort, model.effort),
            gateway_url=gateway_url,
            output_cap_tokens=model.output_cap_tokens,
            context_threshold_tokens=model.context_threshold_tokens,
            context_window_tokens=model.context_window_tokens,
            max_rounds=(
                model.max_rounds
                if model.max_rounds is not None
                else DEFAULT_MAX_ROUNDS
            ),
        )
    else:
        assert model.provider is not None
        pin = PinnedModel(
            provider=cast(Provider, model.provider),
            model=model.model,
            endpoint=cast(Endpoint, model.endpoint),
            effort=cast(Effort, model.effort),
            output_cap_tokens=model.output_cap_tokens,
            context_threshold_tokens=model.context_threshold_tokens,
            context_window_tokens=model.context_window_tokens,
            max_rounds=(
                model.max_rounds
                if model.max_rounds is not None
                else DEFAULT_MAX_ROUNDS
            ),
        )
    prices = TokenPrices(
        input=model.prices.input,
        output=model.prices.output,
        cache_read=model.prices.cache_read,
        cache_write=model.prices.cache_write,
    )
    return pin, prices


def referenced_model_decls(
    cfg: WorkflowConfiguration,
    workflow: Workflow,
    *,
    source: str,
) -> list[ModelDecl]:
    """The referenced pins' ``models`` entries, in assertion order (§4.1).

    The single resolution of :meth:`Workflow.referenced_pins`: the
    Workflow's own pin first, then any other referenced pin by id. An
    unknown id refuses startup at the configuration phase, naming the pin.
    """
    try:
        return [cfg.models[pin_id] for pin_id in workflow.referenced_pins]
    except KeyError as exc:
        (missing,) = exc.args
        raise StartupRefused(
            "configuration",
            f"{source}: workflows.{workflow.id}.model: "
            f"unknown model {missing!r}",
        ) from exc


def configured_ceilings(workflow: Workflow) -> LoopCeilings:
    """The Attempt ceilings: the Workflow's Attempt Ceiling (§2.2, §11)."""
    return LoopCeilings(
        max_wall_clock_seconds=workflow.ceiling.wall_clock_minutes * 60,
        max_cost_usd=workflow.ceiling.cost_usd,
        max_effective_tokens=int(workflow.ceiling.effective_tokens),
        max_tool_calls=int(workflow.ceiling.tool_calls),
    )


class StartupRefused(Exception):
    """A startup step's refusal, caught in exactly one place (§4).

    ``halt_reason`` defaults to the startup-check refusal: every refusal
    after the operator store opens records it as a durable Halt. Refusals
    before the store opens record nothing. ``halt_detail`` defaults to the
    refusal message itself.
    """

    def __init__(
        self,
        phase: str,
        message: str,
        halt_reason: str = HALT_STARTUP_CHECK_REFUSED,
        halt_detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.phase = phase
        self.message = message
        self.halt_reason = halt_reason
        self.halt_detail = halt_detail if halt_detail is not None else message


@dataclass(frozen=True)
class StartupRefusal:
    """What :func:`start` returns where a startup step refused (§4)."""

    phase: str
    """The startup phase that was in progress when startup stopped."""
    message: str
    """The refusal message, carrying no credential values."""


@dataclass
class Ready:
    """Everything the poll loop and the Attempt run need (§4).

    Owns the startup :class:`ExitStack`: leaving the context closes every
    startup resource in reverse order — stream redaction first, then the Run
    Ledger checkpoint and close, then the listener stop, the store close and
    the volume-lock release — exactly as the inline ``finally`` blocks did.
    """

    config: WorkflowConfiguration
    """The validated Workflow Configuration (§2.7–§2.9)."""
    workflow: Workflow
    """The selected Workflow: input type, labels and end labels (§2.2)."""
    model_decl: ModelDecl
    """The selected Workflow's configured model entry."""
    pins: dict[str, PinnedModel]
    """Every referenced pin, by pin id, in assertion order (§4.1).

    Today the one entry is the Workflow's own pin; the Advisor slice adds
    each step's advisor pin. The singular ``pin``/``price``/``model`` fields
    below always carry the Workflow's own pin: the Attempt's default.
    """
    pin_prices: dict[str, TokenPrices]
    """Every referenced pin's per-bucket prices, by pin id (§2.9)."""
    pin_models: dict[str, Any]
    """Every referenced pin's built chat model, by pin id (§2.1)."""
    matrix: SupportedToolchainMatrix
    """The loaded Supported Toolchain Matrix."""
    run_inputs: VerifiedRunInputs
    """The verified run inputs the Effective Configuration pins (§2.10)."""
    activation_registry: ActivationRegistry
    """The activation registry built from the same verified bytes."""
    prompt_texts: dict[str, str]
    """The selected Workflow's prompt texts decoded from the verified bytes."""
    registry: SecretRegistry
    """The redaction registry built from the configuration's secret names."""
    pin: PinnedModel
    """The Workflow's Pinned Model (§2.1, §2.9)."""
    price: TokenPrices
    """The pin's per-bucket prices from the configuration alone."""
    price_table: PriceTable
    """The single-entry price table the Capability Assertion ran under."""
    model: Any
    """The chat model the Capability Assertion passed for the pin."""
    output_cap: int
    """The code-owned output cap for the pinned model.

    Startup refuses a pin with no output cap before building :class:`Ready`,
    so the Attempt run always carries a concrete cap.
    """
    context_window: ContextWindowConfig
    """The Pinned Model's context policy (contract §9.9).

    The step loop decides against ``usable_threshold``; anything publishing
    the configured value reads ``threshold_tokens`` off this config.
    """
    tracker: IssueTrackerPort
    """The Issue Tracker binding the poll loop selects and claims through.

    The v4 GitHub arrangement binds this to the same verified repository,
    credential and Agent Identity as :attr:`code_host` (ADR 0038); issue
    selection, authorisation, Claim and tracker lifecycle writes use this
    port.
    """
    code_host: CodeHostPort
    """The Code Host binding for repository reads, Git and delivery.

    The v4 GitHub arrangement binds this to the same verified repository,
    credential and Agent Identity as :attr:`tracker`; pull-request input,
    repository reads, Git and delivery use this port. Git authenticates
    through the existing credential helper with the Code Host credential.
    """
    ledger: RunLedger
    """The open Run Ledger (§15)."""
    live: LiveView | None
    """The prepared live view the control listener reads.

    ``None`` where no listener observes the run: the Attempt runner then
    reports no phase and no activity, as it did before live reporting.
    """
    claim_config: ClaimConfig
    """The Selection-and-Claim sweep parameters (§5, §6)."""
    identity: Identity
    """The Agent Identity the GitHub checks returned."""
    identity_mode: IdentityMode
    """The detected identity mode for the target repository."""
    state_dir: Path
    """The state volume directory holding the lock and the ledger."""
    mirror_dir: Path
    """The mirror checkout directory for the target repository."""
    workspace_dir: Path
    """The workspace checkout directory for Attempts."""
    canonical_remote: str
    """The credential-free remote URL git authenticates against."""
    token: str
    """The Code Host credential (never logged).

    The v4 GitHub arrangement uses this one credential for both roles;
    Git reaches it only through the existing credential helper while the
    remote URL stays credential-free.
    """
    token_env: str
    """The configured variable holding the Code Host credential."""
    api_key_env: str
    """The configured variable holding the selected model's API key."""
    owner: str
    """The target repository owner."""
    repo: str
    """The target repository name."""
    command_runner: CredentialStrippedCommandRunner
    """The Attempt command runner stripped of every credential variable."""
    pinned_configuration: dict[str, object]
    """The pinned Effective Configuration record the Claim pins (§2.10)."""
    relay_config: RelayConfig | None = None
    """The Relay intake parameters, tried after pickup (§22).

    ``None`` where the selected Workflow declares no ``input.relay-label``.
    """
    resume_config: ResumeConfig | None = None
    """The CI Resume intake parameters, tried ahead of selection (§23)."""
    pickup_config: PickupConfig | None = None
    """The Round Handoff pickup parameters, tried ahead of selection (§8).

    ``None`` where the selected Workflow leaves Round Handoff disabled or
    takes a pull-request input.
    """
    tracing: ResolvedTracing | None = field(default=None, repr=False)
    """The resolved LangSmith destination (ADR 0047).

    ``None`` where the configuration declares no `tracing` section: no
    Attempt Trace is exported. The API key lives only here (never in the
    environment after startup) and is excluded from `repr`.
    """
    _stack: ExitStack = field(default_factory=ExitStack, repr=False)
    """The startup resources, closed in reverse order on exit."""

    def __enter__(self) -> Self:
        """Enter the run: the resources stay open until the block exits."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close every startup resource in reverse order (§4, §17)."""
        self._stack.close()


def _log_startup_phase_started(phase: str) -> None:
    """Announce the startup phase now running, before its slow work (§4)."""
    print(f"run: startup: {phase} started", file=sys.stderr)


def _log_startup_phase_ok(phase: str) -> None:
    """Announce a startup phase's successful completion (§4)."""
    print(f"run: startup: {phase} ok", file=sys.stderr)


def _log_startup_phase_skipped(phase: str, detail: str) -> None:
    """Announce startup work with nothing to do, distinct from success (§4)."""
    print(f"run: startup: {phase} skipped ({detail})", file=sys.stderr)


def _record_startup_halt(
    store: OperatorStore | None,
    live: LiveView | None,
    *,
    reason: str,
    detail: str,
    registry: object | None = None,
) -> None:
    """Record the durable Halt and its ``halted`` event before exiting.

    Best-effort: a halt write that itself fails never masks the refusal it
    follows. ``store`` is the operator store (same SQLite file); ``live``
    supplies nothing beyond its existence here — the event is tagged from
    the instance row the store already holds.
    """
    if store is None:
        return
    try:
        reg = registry if isinstance(registry, SecretRegistry) else None
        store.record_halt(reason=reason, detail=detail, registry=reg)
    except Exception as exc:
        print(f"run: could not record halt ({exc})", file=sys.stderr)


def _record_capability_report(
    store: OperatorStore | None,
    pin_id: str,
    report: ProviderCapabilityReport,
    *,
    registry: object | None = None,
) -> None:
    """Persist one pin's Provider Capability Report, best-effort.

    Runs on a passed assertion and on a refused one (before the Halt, so
    the offline ``status`` names the refused check after the Worker exits):
    a failed write never masks the outcome it records. Every referenced
    pin keeps its latest report, so a refused startup keeps the reports of
    the pins checked before the refusal.
    """
    if store is None:
        return
    try:
        reg = registry if isinstance(registry, SecretRegistry) else None
        store.record_provider_capability_report(
            pin_id, report.to_dict(), registry=reg
        )
    except Exception as exc:
        print(
            f"run: could not record provider capability report ({exc})",
            file=sys.stderr,
        )


def _emit_startup_event(
    store: OperatorStore,
    *,
    event_type: str,
    text: str,
    registry: object | None = None,
    check: str | None = None,
    result: str | None = None,
    agent_version: str | None = None,
) -> None:
    """Emit one startup Contract Event through the operator store.

    Best-effort: a failed emit prints the same stderr line and never
    stops startup. Contract ``v1.0.4`` extras: ``process_started`` carries
    ``agent_version``, ``startup_check`` carries ``check`` and ``result``.
    """
    try:
        reg = registry if isinstance(registry, SecretRegistry) else None
        store.emit_startup_event(
            event_type=event_type,
            text=text,
            registry=reg,
            check=check,
            result=result,
            agent_version=agent_version,
        )
    except Exception as exc:
        print(f"run: could not emit {event_type} ({exc})", file=sys.stderr)


def read_target_repository_profile(
    *,
    github: CodeHostStartupPort,
    token: str,
    code_host: CodeHostPort,
    owner: str,
    repo: str,
    base_branch: str,
    base_url: str | None = None,
) -> str:
    """Read the Target Repository's Project Profile at the base tip (§10.2).

    ADR 0037: a Workflow that needs a Validation Contract and names no
    ``target.profile`` reads ``docs/agents/project-profile.yml`` from the
    Target Repository at the base-branch tip through the code-host adapter.
    Parse plus schema only — toolchain and service fit stay in
    ``check-readiness``, which reports them as ``not-ready``. A missing,
    unreadable or invalid profile raises :class:`StartupRefused` (phase
    ``project-profile``) naming the searched path and the revision read.
    """
    try:
        tip = code_host.fetch_base_tip(base_branch)
    except Exception as exc:
        raise StartupRefused(
            "project-profile",
            f"cannot resolve the base tip of {owner}/{repo}#{base_branch} "
            f"to read {PROFILE_RELPATH}: {exc}",
        ) from exc
    try:
        kwargs: dict[str, object] = {
            "token": token,
            "owner": owner,
            "repo": repo,
            "rev": tip,
            "path": PROFILE_RELPATH,
        }
        if base_url is not None:
            kwargs["base_url"] = base_url
        response = github.fetch_repository_file(**kwargs)  # type: ignore[arg-type]
    except requests.RequestException as exc:
        raise StartupRefused(
            "project-profile",
            f"cannot read {PROFILE_RELPATH} at revision {tip} "
            f"on {owner}/{repo}: {exc}",
        ) from exc
    if response.status_code == 404:
        raise StartupRefused(
            "project-profile",
            f"{owner}/{repo} has no {PROFILE_RELPATH} at revision {tip}: "
            "a Workflow that needs a Validation Contract requires "
            "target.profile or the repository profile",
        )
    if response.status_code != 200:
        raise StartupRefused(
            "project-profile",
            f"cannot read {PROFILE_RELPATH} at revision {tip} "
            f"on {owner}/{repo}: GET returned {response.status_code}",
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise StartupRefused(
            "project-profile",
            f"{PROFILE_RELPATH} at revision {tip} on {owner}/{repo} "
            f"returned no JSON body: {exc}",
        ) from exc
    if not isinstance(payload, dict) or not isinstance(
        payload.get("content"), str
    ):
        raise StartupRefused(
            "project-profile",
            f"{PROFILE_RELPATH} at revision {tip} on {owner}/{repo} "
            "is not a readable file",
        )
    try:
        text = base64.b64decode(payload["content"]).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise StartupRefused(
            "project-profile",
            f"{PROFILE_RELPATH} at revision {tip} on {owner}/{repo} "
            f"does not decode: {exc}",
        ) from exc
    outcome = parse_profile_yaml(text)
    if isinstance(outcome, ProjectProfile):
        return text
    if isinstance(outcome, UnknownSchema):
        detail = (
            "declared schema "
            f"{outcome.declared!r} is not one this image understands"
        )
    elif isinstance(outcome, MissingReadinessFacts):
        detail = "missing Readiness Facts: " + "; ".join(outcome.missing)
    elif isinstance(outcome, InvalidProfile):
        detail = outcome.detail
    else:  # pragma: no cover - the parser's outcome set is closed
        raise AssertionError(  # noqa: TRY004 -- closed outcome set: an internal invariant, not a caller type error
            f"unexpected profile outcome {type(outcome).__name__}"
        )
    raise StartupRefused(
        "project-profile",
        f"{PROFILE_RELPATH} at revision {tip} on {owner}/{repo} "
        f"is not a valid Validation Contract: {detail}",
    )


@dataclass
class _StartupState:
    """Mutable cross-phase startup state for the named phases below.

    Each field is written by exactly one phase and read by the ones
    after it; phases take it as their single explicit input so the
    contract order stays a call order in :func:`start`.
    """

    config: Path
    workflow: str | None
    state_dir: Path
    skill_deployment: SkillDeploymentCheck
    toolchain_matrix_path: Path | None
    ports: WorkerPorts
    stack: ExitStack
    activation_registry: Any = None
    advisor_ids: Any = None
    api_key_env: str = None  # type: ignore[assignment]
    assertion: Any = None
    available: str = None  # type: ignore[assignment]
    canonical_remote: str = None  # type: ignore[assignment]
    ceilings: LoopCeilings = None  # type: ignore[assignment]
    cfg: WorkflowConfiguration = None  # type: ignore[assignment]
    claim_config: ClaimConfig = None  # type: ignore[assignment]
    command_runner: Any = None
    context_window: Any = None
    detail: str = None  # type: ignore[assignment]
    early_registry: SecretRegistry | None = None
    enablement: Any = None
    failed: Any = None
    faults: Any = None
    identity: Any = None
    identity_mode: Any = None
    ids: str = None  # type: ignore[assignment]
    ledger: Any = None
    ledger_path: Path = None  # type: ignore[assignment]
    legacy: Any = None
    live: LiveView | None = None
    loaded: Any = None
    malformed: Any = None
    matrix: Any = None
    mirror_dir: Path = None  # type: ignore[assignment]
    model: Any = None
    model_decl: ModelDecl = None  # type: ignore[assignment]
    operator_listener: Any = None
    operator_started_at: Any = None
    output_cap: Any = None
    owner: str = None  # type: ignore[assignment]
    parsed_profile: Any = None
    pickup_config: PickupConfig | None = None
    pin: Any = None
    pin_api_key: str = None  # type: ignore[assignment]
    pin_model: Any = None
    pin_models: dict[str, Any] = None  # type: ignore[assignment]
    pin_policy: Any = None
    pin_prices: dict[str, TokenPrices] = None  # type: ignore[assignment]
    pinned_configuration: Any = None
    pins: dict[str, PinnedModel] = None  # type: ignore[assignment]
    policy: Any = None
    price: Any = None
    price_table: PriceTable = None  # type: ignore[assignment]
    profile_deferred: bool = None  # type: ignore[assignment]
    prompt_texts: Any = None
    referenced_decls: Any = None
    registry: SecretRegistry = None  # type: ignore[assignment]
    relay_config: RelayConfig | None = None
    resume_config: ResumeConfig | None = None
    repair_summary: Any = None
    repo: str = None  # type: ignore[assignment]
    resolved_matrix_path: Path = None  # type: ignore[assignment]
    result: Any = None
    run_inputs: VerifiedRunInputs = None  # type: ignore[assignment]
    selected: Workflow = None  # type: ignore[assignment]
    separator: str = None  # type: ignore[assignment]
    startup: Any = None
    startup_elapsed: float = None  # type: ignore[assignment]
    startup_started: float = None  # type: ignore[assignment]
    static_names: Any = None
    store: OperatorStore | None = None
    token: str = None  # type: ignore[assignment]
    token_env: str = None  # type: ignore[assignment]
    tracing: Any = None
    api_base_url: str = None  # type: ignore[assignment]
    tracker: Any = None
    code_host: Any = None
    unfinished: Any = None
    uninstall_streams: Any = None
    unknown_static: Any = None
    volume_lock: Any = None
    workspace_dir: Path = None  # type: ignore[assignment]
    tracker_token: str = None  # type: ignore[assignment]
    tracker_token_env: str = None  # type: ignore[assignment]
    tracker_email: str = None  # type: ignore[assignment]
    tracker_email_env: str = None  # type: ignore[assignment]
    gitlab_token: str = None  # type: ignore[assignment]
    gitlab_token_env: str = None  # type: ignore[assignment]
    instance_url: str = None  # type: ignore[assignment]
    gitlab_project_path: str = None  # type: ignore[assignment]
    jira_site_url: str = None  # type: ignore[assignment]
    jira_cloud_id: str = None  # type: ignore[assignment]
    jira_project_key: str = None  # type: ignore[assignment]
    jira_identity: Any = None
    jira_project: Any = None
    gitlab_identity: Any = None
    gitlab_project: Any = None


def _startup_phase_configuration(state: _StartupState, config: Path, workflow: str | None) -> None:
    """Validate the Workflow Configuration (step 1).

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    # Step 1: the Workflow Configuration, validated the way ``agent config
    # validate`` does (§2.7–§2.9, SKV3-01, SKV3-05). Only ``version: 4``
    # runs: a ``version: 2`` file is refused here with a migration
    # diagnostic before installation, live calls, Claim or GitHub writes,
    # and a ``version: 1`` file with the drain instruction (§16.4). The
    # whole file is always validated even though only one Workflow runs;
    # the whole ``skills`` declaration always counts as the bundle
    # membership (SKV3-05).
    _log_startup_phase_started("configuration")
    try:
        state.loaded, state.faults = load_workflow_configuration(config, workflow)
    except Exception as exc:
        raise StartupRefused(
            "configuration",
            f"{config}: cannot validate the workflow configuration: {exc}",
        )
    if state.loaded is None:
        state.detail = "; ".join(
            f"{fault.path}: {fault.detail}" for fault in state.faults
        ) or "invalid workflow configuration"
        raise StartupRefused("configuration", f"{config}: {state.detail}")
    state.cfg = state.loaded.config
    if workflow is None or workflow not in state.cfg.workflows:
        state.available = ", ".join(sorted(state.cfg.workflows))
        raise StartupRefused(
            "configuration",
            f"{config}: unknown workflow {workflow!r}: available: {state.available}",
        )
    state.selected = state.cfg.workflows[workflow]
    print(
        "run: SIGTERM handling installed "
        f"(shutdown_grace_seconds={state.cfg.worker.shutdown_grace_seconds})",
        file=sys.stderr,
    )
    _target_v5 = state.cfg.target
    assert isinstance(_target_v5, TargetV5) if state.cfg.version == 5 else True
    if state.cfg.version == 5 and isinstance(state.cfg.target, TargetV5) and state.cfg.target.code_host.kind == "gitlab":
        state.gitlab_project_path = state.cfg.target.code_host.repository
        # Filesystem sharding only: the verified Git remote (pinned at
        # Claim time) is the write address, never a reconstruction.
        safe_repo = state.gitlab_project_path.replace("/", "__")
        state.owner, state.separator, state.repo = "gitlab", "/", safe_repo
    else:
        state.owner, state.separator, state.repo = state.cfg.target.repository.partition("/")
        if not state.separator or not state.owner or not state.repo:
            raise StartupRefused(
                "configuration",
                f"{config}: target.repository must be OWNER/REPO, "
                f"got {state.cfg.target.repository!r}",
            )
    _log_startup_phase_ok("configuration")


def _startup_phase_redaction_registry(state: _StartupState, config: Path) -> None:
    """Build the secret redaction registry from credential names.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    # The redaction registry is built from the configuration's credential
    # names right after validation: startup Contract Events and Halt details
    # redact through it from the first event on.
    state.referenced_decls = referenced_model_decls(
        state.cfg, state.selected, source=str(config)
    )
    state.model_decl = state.referenced_decls[0]
    try:
        _redact_target = state.cfg.target
        if (
            state.cfg.version == 5
            and isinstance(_redact_target, TargetV5)
            and _redact_target.code_host.kind == "gitlab"
            and _redact_target.tracker is not None
            and _redact_target.tracker.kind == "jira"
        ):
            # Jira/GitLab: both credentials (and the Jira email) register
            # before any use. GitLab-only registers its one credential in
            # the branch below — no Jira variable is consulted (#883).
            tracker = _redact_target.tracker
            assert tracker.token_env is not None
            assert tracker.email_env is not None
            state.early_registry = SecretRegistry.from_environment(
                credential_env_vars(
                    state.cfg.target.token_env,
                    tracker.token_env,
                    tracker.email_env,
                    state.cfg.tracing.api_key_env
                    if state.cfg.tracing is not None
                    else None,
                    *(decl.api_key_env for decl in state.referenced_decls),
                )
            )
        else:
            state.early_registry = SecretRegistry.from_environment(
                credential_env_vars(
                    state.cfg.target.token_env,
                    state.cfg.tracing.api_key_env
                    if state.cfg.tracing is not None
                    else None,
                    *(decl.api_key_env for decl in state.referenced_decls),
                )
            )
    except Exception:
        state.early_registry = SecretRegistry({})


def _startup_phase_tracing(state: _StartupState) -> None:
    """Resolve the configured `tracing` section, then clear the environment.

    Contract: ADR 0047. Runs right after the redaction registry phase --
    which has already captured the tracing key's value under its
    configured name -- and before anything builds a model or asserts
    provider capability. The variables named by `api-key-env` and
    `url-env` (including `LANGSMITH_API_KEY` / `LANGSMITH_ENDPOINT`) are
    read into startup state here; a missing key or a missing or
    malformed address refuses startup with no Attempt opened. The
    environment is then cleared exactly as #887 requires, so neither
    LangChain's native tracing nor a child process can resurrect an
    export the configuration did not declare, and building a model or
    calling a tool afterwards cannot turn the configured one off.
    """
    _log_startup_phase_started("tracing")
    assert state.cfg is not None
    settings = state.cfg.tracing
    if settings is None:
        disable_langsmith_tracing()
        _log_startup_phase_ok("tracing")
        return
    try:
        resolved = resolve_tracing(settings, os.environ)
    except ValueError as exc:
        raise StartupRefused("tracing", f"tracing: {exc}") from exc
    state.tracing = resolved
    disable_langsmith_tracing()
    os.environ.pop(settings.api_key_env, None)
    if settings.url_env is not None:
        os.environ.pop(settings.url_env, None)
    print(
        f"run: tracing export configured (content: {settings.content}); "
        "environment cleared",
        file=sys.stderr,
    )
    _log_startup_phase_ok("tracing")


def _startup_phase_volume_lock(state: _StartupState, state_dir: Path, stack: ExitStack) -> None:
    """Take the exclusive volume lock (step 2).

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    # Step 2: the exclusive volume lock on the state volume, taken right
    # after validating the configuration (§4). A second process using the
    # same state directory is refused here, before any GitHub call. The
    # lock is held until the Worker exits.
    _log_startup_phase_started("volume-lock")
    try:
        state.volume_lock = acquire_volume_lock(state_dir)
    except VolumeLockHeld as exc:
        raise StartupRefused("volume-lock", str(exc))
    except OSError as exc:
        raise StartupRefused(
            "volume-lock",
            f"cannot take the exclusive lock on {state_dir}: {exc}",
        )
    stack.callback(state.volume_lock.release)
    _log_startup_phase_ok("volume-lock")


def _startup_phase_operator_store(state: _StartupState, state_dir: Path, stack: ExitStack) -> None:
    """Open the operator store and start the control listener (step 2b).

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    # Step 2b: the operator store and control listener. The store opens
    # right after the volume lock, in the ledger's SQLite file with separate
    # tables and its own connection; the listener starts right after the
    # store opens. Both stop only when the process exits, so a SIGTERM
    # shutdown keeps serving reads until then.
    from datetime import datetime

    from coding_agent.operator.events import EVENT_PROCESS_STARTED

    state.operator_started_at = datetime.now(UTC)
    state.ledger_path = state_dir / "run-ledger.sqlite3"
    state.store = OperatorStore(state.ledger_path)
    stack.callback(state.store.close)
    state.store.write_instance_metadata(
        target_repository=state.cfg.target.repository,
        backend=OPERATOR_BACKEND,
        version=agent_version(),
        process_started_at=state.operator_started_at,
    )
    state.live = LiveView(process_started_at=state.operator_started_at)
    # The listener is already serving ``status``: report ``starting`` with
    # a valid ``startup_check`` until readiness (contract §7.2 requires a
    # non-null check while ``starting``).
    state.live.set_startup_check("operator-store")
    _emit_startup_event(
        state.store,
        event_type=EVENT_PROCESS_STARTED,
        text=f"worker started on {state.cfg.target.repository}",
        registry=state.early_registry,
        agent_version=agent_version(),
    )
    state.operator_listener = OperatorListener(
        ledger_path=state.ledger_path,
        socket_path=worker_socket_path(state_dir),
        live=state.live,
        registry=state.early_registry,
    )
    stack.callback(state.operator_listener.stop)
    try:
        state.operator_listener.start()
    except OSError as exc:
        raise StartupRefused(
            "operator-listener", f"cannot bind the operator socket: {exc}"
        )


def _startup_phase_toolchain_matrix(state: _StartupState, toolchain_matrix_path: Path | None) -> None:
    """Load the Supported Toolchain Matrix.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK
    _log_startup_phase_started("toolchain-matrix")
    state.resolved_matrix_path = resolve_toolchain_matrix_path(toolchain_matrix_path)
    state.live.set_startup_check("toolchain-matrix")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="toolchain-matrix",
        registry=state.early_registry,
        check="toolchain-matrix",
        result="started",
    )
    try:
        state.matrix = load_supported_toolchain_matrix(state.resolved_matrix_path)
    except (
        OSError,
        json.JSONDecodeError,
        MalformedToolchainMatrix,
        ValueError,
    ) as exc:
        raise StartupRefused(
            "toolchain-matrix",
            "could not load the Supported Toolchain Matrix from "
            f"{state.resolved_matrix_path}: {exc}",
        )
    _log_startup_phase_ok("toolchain-matrix")


def _startup_phase_project_profile(state: _StartupState, config: Path) -> None:
    """Check the instance-supplied Project Profile, unless deferred.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    # The instance-supplied Project Profile (ADR 0030): where the
    # Workflow Configuration names `target.profile` its text was
    # resolved at load; parse it with the schema-2 parser and assert
    # its toolchain against the loaded matrix. A Toolchain Gap here is
    # a fact about the deployment, never a per-Attempt `not-ready`
    # result. Any failure is a Startup Refusal naming the phase.
    _log_startup_phase_started("project-profile")
    state.live.set_startup_check("project-profile")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="project-profile",
        registry=state.early_registry,
        check="project-profile",
        result="started",
    )
    # Where the Workflow needs a Validation Contract and names no
    # `target.profile`, the repository read is deferred to after
    # `github-checks`: it needs the GitHub client and the tracker's base
    # tip (ADR 0037). The started line and event above stand; `ok` (or
    # the refusal) lands there. A Workflow that needs no Validation
    # Contract keeps the exact `skipped` line.
    state.profile_deferred = (
        state.cfg.target.profile is None and state.selected.needs_validation_contract
    )
    if state.profile_deferred:
        pass
    elif state.cfg.target.profile is None:
        _log_startup_phase_skipped(
            "project-profile", "profile from Target Repository"
        )
    else:
        from coding_agent.workflow.instance_profile import (
            InstanceProfileError,
            assert_instance_profile_toolchain,
            parse_instance_profile,
        )

        try:
            state.parsed_profile = parse_instance_profile(state.loaded.profile_text or "")
        except InstanceProfileError as exc:
            raise StartupRefused(
                "project-profile",
                f"{config}: target.profile: {exc}",
            )
        try:
            assert_instance_profile_toolchain(state.parsed_profile, state.matrix)
        except InstanceProfileError as exc:
            raise StartupRefused(
                "project-profile",
                f"{config}: target.profile: {exc}",
            )
        _log_startup_phase_ok("project-profile")


def _startup_phase_skill_bundle(state: _StartupState, skill_deployment: SkillDeploymentCheck, ports: WorkerPorts) -> None:
    """Verify the Skill Bundle deployment (step 3).

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    # Step 3: the Skill Bundle the steps activate. This repeats the full
    # offline deployment verification before any secret or live check,
    # then builds the activation registry from the same verified bytes.
    # The build-only prepare path is unreachable from here.
    _log_startup_phase_started("skill-bundle")
    state.live.set_startup_check("skill-bundle")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="skill-bundle",
        registry=state.early_registry,
        check="skill-bundle",
        result="started",
    )
    state.result = ports.skills.verify_run_inputs(
        config=state.loaded,
        policy=skill_deployment.policy,
        bundle_dir=skill_deployment.bundle_dir,
        home=skill_deployment.home,
    )
    if isinstance(state.result, RunVerificationRefusal):
        if state.result.error is not None:
            state.detail = (
                "could not verify the Skill Bundle deployment: "
                f"{state.result.error}"
            )
        else:
            state.failed = "; ".join(str(fault) for fault in state.result.faults)
            state.detail = (
                "Skill Bundle deployment verification failed: "
                f"{state.failed}"
            )
        raise StartupRefused("skill-bundle", state.detail)
    state.run_inputs = state.result
    _log_startup_phase_ok("skill-bundle")


def _startup_phase_credentials(state: _StartupState, config: Path) -> None:
    """Check the selected secrets' presence.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    # Selected-secret presence: the target token and the selected
    # Workflow's model key only. A key used only by another Workflow
    # never blocks startup. This runs after the local checks and
    # before any live call, Attempt or GitHub write.
    _log_startup_phase_started("credentials")
    state.live.set_startup_check("credentials")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="credentials",
        registry=state.early_registry,
        check="credentials",
        result="started",
    )
    state.token_env = state.cfg.target.token_env
    state.api_key_env = state.model_decl.api_key_env
    _cred_target = state.cfg.target
    if (
        state.cfg.version == 5
        and isinstance(_cred_target, TargetV5)
        and _cred_target.code_host.kind == "gitlab"
    ):
        # Every GitLab-backed arrangement needs the Code Host credential;
        # only the Jira tracker adds its own variables. A GitLab-only
        # start needs no Jira variable (#883).
        state.gitlab_token_env = _cred_target.code_host.token_env
        assert state.gitlab_token_env is not None
        if not os.environ.get(state.gitlab_token_env):
            raise StartupRefused(
                "credentials",
                f"{config}: target.code-host.token-env: {state.gitlab_token_env} is not set",
            )
        tracker = _cred_target.tracker
        if tracker is not None and tracker.kind == "jira":
            assert tracker.token_env is not None
            assert tracker.email_env is not None
            state.tracker_token_env = tracker.token_env
            state.tracker_email_env = tracker.email_env
            if not os.environ.get(state.tracker_token_env):
                raise StartupRefused(
                    "credentials",
                    f"{config}: target.tracker.token-env: {state.tracker_token_env} is not set",
                )
            if not os.environ.get(state.tracker_email_env):
                raise StartupRefused(
                    "credentials",
                    f"{config}: target.tracker.email-env: {state.tracker_email_env} is not set",
                )
    else:
        if not os.environ.get(state.token_env):
            raise StartupRefused(
                "credentials",
                f"{config}: target.token-env: {state.token_env} is not set",
            )
    # Every referenced pin's key must be present: a key used only by
    # another Workflow never blocks startup, but every pin the selected
    # Workflow references does (§4.1).
    for decl in state.referenced_decls:
        if not os.environ.get(decl.api_key_env):
            raise StartupRefused(
                "credentials",
                f"{config}: models.{decl.id}.api-key-env: "
                f"{decl.api_key_env} is not set",
            )
    _log_startup_phase_ok("credentials")


def _startup_phase_github_checks(state: _StartupState, config: Path, ports: WorkerPorts) -> None:
    """Run the non-mutating provider checks (step 4).

    GitHub on ``version: 4`` and the GitHub ``version: 5`` arrangement;
    Jira Cloud plus GitLab Self-Managed on the ``version: 5`` Jira/GitLab
    arrangement; GitLab-only on the ``version: 5`` arrangement whose
    tracker is omitted or ``gitlab`` (#883). One named phase of
    :func:`start`; raises :class:`StartupRefused` to refuse startup
    exactly as the inline phase did.
    """
    if _is_jira_gitlab_arrangement(state):
        _startup_phase_jira_gitlab_checks(state, config, ports)
        return
    if _is_gitlab_only_arrangement(state):
        _startup_phase_gitlab_only_checks(state, config, ports)
        return
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    # Step 4: the non-mutating GitHub checks of §18.
    _log_startup_phase_started("github-checks")
    state.live.set_startup_check("github-checks")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="github-checks",
        registry=state.early_registry,
        check="github-checks",
        result="started",
    )
    state.token_env = state.cfg.target.token_env
    _token = os.environ.get(state.token_env)
    if not _token:
        raise StartupRefused(
            "github-checks",
            f"{config}: target.token-env: {state.token_env} is not set",
        )
    state.token = _token
    try:
        from coding_agent.inputs import github as _github_adapter_resolve

        state.api_base_url = _github_adapter_resolve.resolve_target_api_base_url(
            state.cfg.target, os.environ
        )
    except ValueError as exc:
        raise StartupRefused("github-checks", f"{config}: {exc}")
    try:
        kwargs_checks: dict[str, object] = {}
        if state.api_base_url is not None:
            kwargs_checks["base_url"] = state.api_base_url
        state.startup = ports.github.run_checks(
            state.token, state.owner, state.repo, **kwargs_checks  # type: ignore[arg-type]
        )
    except (TokenRejected, StartupCheckFailed, requests.RequestException) as exc:
        raise StartupRefused(
            "github-checks", f"GitHub startup check failed: {exc}"
        )
    if not state.startup.push_allowed:
        raise StartupRefused(
            "github-checks",
            f"permissions.push is not true on {state.owner}/{state.repo}",
        )
    state.identity = state.startup.identity
    # The GitHub arrangement serves both roles from the same verified
    # repository, credential and Agent Identity (ADR 0038): build two
    # bindings with separate transports over the same canonical endpoint.
    # Issue selection, authorisation, Claim and tracker lifecycle writes
    # use the Issue Tracker binding; pull-request input, repository reads,
    # Git and delivery use the Code Host binding. Both bindings share the
    # Code Host endpoint on ``version: 5`` as on ``version: 4``.
    state.tracker = ports.github.make_tracker(
        owner=state.owner,
        repo=state.repo,
        token=state.token,
        identity=state.identity,
        base_url=state.api_base_url,
    )
    state.code_host = ports.github.make_tracker(
        owner=state.owner,
        repo=state.repo,
        token=state.token,
        identity=state.identity,
        base_url=state.api_base_url,
    )
    # The credential-free remote is derived here so the ``version: 5``
    # verified bindings pinned at Claim time carry the Code Host write
    # address; the finalize phase recomputes the same value.
    state.canonical_remote = ports.github.target_repository_url(
        state.owner, state.repo
    )
    try:
        state.identity_mode = ports.github.resolve_identity_mode(state.tracker, state.identity)
    except Exception as exc:
        raise StartupRefused(
            "github-checks",
            f"could not resolve the repository owner: {exc}",
        )
    try:
        from coding_agent.runtime.ci_status import config_uses_ci_status

        if config_uses_ci_status(state.cfg):
            from coding_agent.inputs import github as _github_adapter

            _github_adapter.probe_ci_status_permissions(
                owner=state.owner,
                repo=state.repo,
                token=state.token,
                base_branch=state.cfg.target.base_branch,
                base_url=state.api_base_url,
            )
    except StartupRefused:
        raise
    except StartupCheckFailed as exc:
        raise StartupRefused("github-checks", f"CI Status permission probe failed: {exc}")
    except Exception:
        pass
    _log_startup_phase_ok("github-checks")


def _is_jira_gitlab_arrangement(state: _StartupState) -> bool:
    """Whether the configuration selects Jira plus GitLab (§2.11).

    The arrangement decision considers the tracker as well as the Code
    Host (#883): a GitLab Code Host with a ``gitlab`` (or omitted)
    tracker is the GitLab-only arrangement, not this one.
    """
    target = state.cfg.target
    return (
        state.cfg.version == 5
        and isinstance(target, TargetV5)
        and target.code_host.kind == "gitlab"
        and target.tracker is not None
        and target.tracker.kind == "jira"
    )


def _is_gitlab_only_arrangement(state: _StartupState) -> bool:
    """Whether the configuration selects GitLab issues on a GitLab host."""
    target = state.cfg.target
    return (
        state.cfg.version == 5
        and isinstance(target, TargetV5)
        and target.code_host.kind == "gitlab"
        and (target.tracker is None or target.tracker.kind == "gitlab")
    )


def _is_gitlab_code_host_arrangement(state: _StartupState) -> bool:
    """Whether either GitLab Code Host arrangement is selected (§2.11)."""
    return _is_jira_gitlab_arrangement(state) or _is_gitlab_only_arrangement(state)


def _startup_phase_jira_gitlab_checks(
    state: _StartupState, config: Path, ports: WorkerPorts
) -> None:
    """Run the non-mutating Jira Cloud and GitLab checks (§18).

    Verifies one Jira Cloud project as the Issue Tracker and one GitLab
    Self-Managed project as the Code Host through the normal ``version: 5``
    Worker startup path. Reports the verified targets on success; a refusal
    names the responsible role, provider, field or target, and the failure
    category. No Attempt is opened and no provider write is performed.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    assert isinstance(state.cfg.target, TargetV5)
    tracker_cfg = state.cfg.target.tracker
    assert tracker_cfg is not None
    assert tracker_cfg.site_url is not None
    assert tracker_cfg.cloud_id is not None
    assert tracker_cfg.project_key is not None

    # --- Tracker checks (role: tracker, provider: jira) ---
    _log_startup_phase_started("jira-checks")
    state.live.set_startup_check("jira-checks")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="jira-checks",
        registry=state.early_registry,
        check="jira-checks",
        result="started",
    )
    assert state.tracker_token_env is not None
    assert state.tracker_email_env is not None
    jira_token = os.environ.get(state.tracker_token_env)
    if not jira_token:
        raise StartupRefused(
            "jira-checks",
            f"{config}: target.tracker.token-env: {state.tracker_token_env} "
            "is not set (role tracker, provider jira, category credential-failure)",
        )
    jira_email = os.environ.get(state.tracker_email_env)
    if not jira_email:
        raise StartupRefused(
            "jira-checks",
            f"{config}: target.tracker.email-env: {state.tracker_email_env} "
            "is not set (role tracker, provider jira, category credential-failure)",
        )
    state.tracker_token = jira_token
    state.tracker_email = jira_email
    state.jira_site_url = tracker_cfg.site_url
    state.jira_cloud_id = tracker_cfg.cloud_id
    state.jira_project_key = tracker_cfg.project_key
    try:
        from coding_agent.inputs import jira as _tracker_adapter

        _tracker, _identity, _project = (
            _tracker_adapter.verify_tracker_at_startup(
                site_url=state.jira_site_url,
                cloud_id=state.jira_cloud_id,
                project_key=state.jira_project_key,
                email=jira_email,
                token=jira_token,
            )
        )
    except StartupRefused:
        raise
    except Exception as exc:
        raise StartupRefused(
            "jira-checks",
            f"tracker startup check failed (role tracker, provider jira, "
            f"target {state.jira_site_url} project {state.jira_project_key}): {exc}",
        ) from exc
    state.tracker = _tracker
    state.jira_identity = _identity
    state.jira_project = _project
    _log_startup_phase_ok(
        f"jira-checks (tracker jira project {_project.key} "
        f"site {state.jira_site_url})"
    )

    _run_gitlab_code_host_checks(state, config, require_issues=False)



def _run_gitlab_code_host_checks(
    state: _StartupState, config: Path, *, require_issues: bool
) -> None:
    """The non-mutating GitLab Code Host checks both arrangements run.

    Verifies the numeric Agent Identity, the project, base-branch and
    merge-request access, and the verified Git remote. With
    ``require_issues`` (GitLab-only) it additionally verifies issues
    enabled, a role of at least Developer and readable issues. A
    refusal names the role, provider, target or field and the failure
    category. No provider write is performed.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    assert isinstance(state.cfg.target, TargetV5)
    code_cfg = state.cfg.target.code_host
    # --- Code-host checks (role: code_host, provider: gitlab) ---
    _log_startup_phase_started("gitlab-checks")
    state.live.set_startup_check("gitlab-checks")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="gitlab-checks",
        registry=state.early_registry,
        check="gitlab-checks",
        result="started",
    )
    assert state.gitlab_token_env is not None
    gitlab_token = os.environ.get(state.gitlab_token_env)
    if not gitlab_token:
        raise StartupRefused(
            "gitlab-checks",
            f"{config}: target.code-host.token-env: {state.gitlab_token_env} "
            "is not set (role code_host, provider gitlab, category credential-failure)",
        )
    state.gitlab_token = gitlab_token
    state.token = gitlab_token
    try:
        from coding_agent.inputs import gitlab_host as _host_adapter

        state.instance_url = _host_adapter.resolve_code_host_instance_url(
            code_cfg, os.environ
        )
    except ValueError as exc:
        raise StartupRefused(
            "gitlab-checks",
            f"{config}: {exc} (role code_host, provider gitlab, "
            "field target.code-host.instance-url)",
        )
    try:
        from coding_agent.inputs import gitlab_host as _host_adapter2

        assert state.instance_url is not None
        _host, _host_identity, _host_project, _host_api_base = (
            _host_adapter2.verify_code_host_at_startup(
                instance_url=state.instance_url,
                project_path=state.gitlab_project_path,
                base_branch=state.cfg.target.base_branch,
                token=gitlab_token,
                require_issues=require_issues,
            )
        )
    except StartupRefused:
        raise
    except Exception as exc:
        _category = getattr(exc, "category", "provider-check-failed")
        _role = getattr(exc, "role", "code_host")
        raise StartupRefused(
            "gitlab-checks",
            f"code-host startup check failed (role {_role}, provider gitlab, "
            f"target {state.instance_url} "
            f"project {state.gitlab_project_path}, category {_category}): {exc}",
        ) from exc
    state.code_host = _host
    state.gitlab_identity = _host_identity
    state.gitlab_project = _host_project
    # Role-specific authentication is verified above (each probe ran under
    # its own credential); the verified Git remote is pinned before any
    # credential is attached to git.
    state.canonical_remote = _host_project.http_url_to_repo
    state.api_base_url = _host_api_base
    from coding_agent.identity.startup import Identity as _AgentIdentity

    state.identity_mode = "dedicated"
    # The Git credential helper is scoped to the verified remote and
    # supplies only the Code Host credential: the tracker credential never
    # reaches git.
    state.identity = _AgentIdentity(
        account_id=_host_identity.account_id,
        login=_host_identity.username,
    )
    try:
        from coding_agent.runtime.ci_status import config_uses_ci_status

        if config_uses_ci_status(state.cfg):
            from coding_agent.inputs import gitlab_host as _host_adapter3

            assert state.instance_url is not None
            try:
                _host_adapter3.probe_code_host_ci_permissions(
                    instance_url=state.instance_url,
                    token=gitlab_token,
                    project_id=_host_project.project_id,
                    base_branch=state.cfg.target.base_branch,
                )
            except Exception as exc:
                raise StartupRefused(
                    "gitlab-checks",
                    "GitLab CI permission probe failed (role code_host, "
                    f"provider gitlab, category permission-refusal): {exc}",
                ) from exc
    except StartupRefused:
        raise
    except Exception:
        pass
    _log_startup_phase_ok(
        f"gitlab-checks (code_host gitlab project "
        f"{_host_project.path_with_namespace} "
        f"remote {state.canonical_remote})"
    )
def _startup_phase_gitlab_only_checks(
    state: _StartupState, config: Path, ports: WorkerPorts
) -> None:
    """Run the non-mutating GitLab-only checks (§18, #883).

    One GitLab project is both Issue Tracker and Code Host: the shared
    Code Host checks run with the issue gates on, the tracker binding is
    built over the same verified project, numeric Agent Identity and the
    one credential, and a merge that will not close the issue (a
    non-default base branch, or automatic closing turned off) prints a
    notice — never a refusal. No Jira variable is consulted and no
    provider write is performed.
    """
    _ = ports
    _run_gitlab_code_host_checks(state, config, require_issues=True)
    assert state.instance_url is not None
    assert state.gitlab_token is not None
    assert state.gitlab_identity is not None
    assert state.gitlab_project is not None
    from coding_agent.inputs.gitlab_tracker import make_gitlab_tracker

    state.tracker = make_gitlab_tracker(
        project_path=state.gitlab_project.path_with_namespace,
        project_id=state.gitlab_project.project_id,
        instance_url=state.instance_url,
        token=state.gitlab_token,
        agent_login=state.gitlab_identity.username,
        agent_id=state.gitlab_identity.account_id,
    )
    from coding_agent.gitlab.startup import merge_close_notices

    for notice in merge_close_notices(
        state.gitlab_project, state.cfg.target.base_branch
    ):
        print(f"run: startup: gitlab-checks notice: {notice}", file=sys.stderr)
    _log_startup_phase_ok(
        f"gitlab-only-checks (tracker gitlab project "
        f"{state.gitlab_project.path_with_namespace})"
    )


def _read_gitlab_repository_profile(state: _StartupState) -> None:
    """Read the Project Profile from the GitLab repository at the base tip.

    Adapter-owned transport: the fetch, decode and validation live in the
    Code Host adapter; failures surface here as a ``project-profile``
    refusal naming the path and revision read.
    """
    from coding_agent.inputs import gitlab_host as _host_adapter

    assert state.instance_url is not None
    assert state.gitlab_token is not None
    assert state.gitlab_project is not None
    try:
        _host_adapter.fetch_code_host_profile_text(
            instance_url=state.instance_url,
            token=state.gitlab_token,
            project_id=state.gitlab_project.project_id,
            base_branch=state.cfg.target.base_branch,
        )
    except Exception as exc:
        raise StartupRefused("project-profile", f"{exc}") from exc


def _startup_phase_project_profile_deferred(state: _StartupState, ports: WorkerPorts) -> None:
    """Read the deferred Project Profile from the target repository.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.live is not None

    if state.profile_deferred:
        # The deferred Target Repository read: the Workflow needs a
        # Validation Contract and names no `target.profile`, so the
        # profile comes from the repository at the base tip (ADR 0037).
        # Missing, unreadable or invalid content refuses here, naming
        # the searched path and the revision read; toolchain and
        # service fit stay in `check-readiness`.
        state.live.set_startup_check("project-profile")
        if _is_gitlab_code_host_arrangement(state):
            _read_gitlab_repository_profile(state)
        else:
            read_target_repository_profile(
                github=ports.github,
                token=state.token,
                code_host=state.code_host,
                owner=state.owner,
                repo=state.repo,
                base_branch=state.cfg.target.base_branch,
                base_url=state.api_base_url,
            )
        _log_startup_phase_ok("project-profile")


def _startup_phase_provider_capability(state: _StartupState, config: Path, ports: WorkerPorts) -> None:
    """Assert the Provider Capability for every distinct pin (step 5).

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_STARTUP_CHECK

    # Step 5: the Provider Capability Assertion for every distinct pin
    # the selected Workflow references, in that order — the Workflow's
    # own pin first — each with its own output cap, effort and gateway
    # identity, priced by the configuration alone (§2.9, §4.1).
    _log_startup_phase_started("provider-capability")
    state.live.set_startup_check("provider-capability")
    _emit_startup_event(
        state.store,
        event_type=EVENT_STARTUP_CHECK,
        text="provider-capability",
        registry=state.early_registry,
        check="provider-capability",
        result="started",
    )
    state.pins = {}
    state.pin_prices = {}
    state.pin_models = {}
    state.price_table = {}
    for decl in state.referenced_decls:
        try:
            state.pin, state.price = configured_pin(
                decl,
                gateway_url_resolver=ports.model.resolve_gateway_url,
            )
        except ValueError as exc:
            # An env-sourced gateway address that is unset, empty or
            # malformed (§4.1): the refusal names the variable, never the
            # refused value, which may carry userinfo.
            raise StartupRefused("provider-capability", f"{config}: {exc}")
        state.price_table[state.pin.key] = state.price
        _pin_api_key = os.environ.get(decl.api_key_env)
        if not _pin_api_key:
            raise StartupRefused(
                "provider-capability",
                f"{config}: models.{decl.id}.api-key-env: "
                f"{decl.api_key_env} is not set",
            )
        state.pin_api_key = _pin_api_key
        state.pin_model = ports.model.build_chat_model(state.pin, api_key=state.pin_api_key)
        state.pin_policy = policy_for_pin(state.pin)
        try:
            state.assertion = ports.model.assert_provider_capability(
                state.pin, state.pin_model, state.price_table, max_tokens=state.pin_policy.output_cap
            )
        except ProviderCapabilityRefused as exc:
            if exc.report is not None:
                _record_capability_report(
                    state.store, decl.id, exc.report, registry=state.early_registry
                )
            raise StartupRefused(
                "provider-capability",
                f"provider-capability-refused: pin {decl.id!r}: {exc}",
            )
        _record_capability_report(
            state.store, decl.id, state.assertion.report, registry=state.early_registry
        )
        state.pins[decl.id] = state.pin
        state.pin_prices[decl.id] = state.price
        state.pin_models[decl.id] = state.pin_model
    state.pin = state.pins[state.model_decl.id]
    state.price = state.pin_prices[state.model_decl.id]
    state.model = state.pin_models[state.model_decl.id]
    state.policy = policy_for_pin(state.pin)
    state.output_cap = state.policy.output_cap
    state.context_window = state.policy.context_window
    if state.context_window is None:
        raise StartupRefused(
            "provider-capability",
            "no context-window configuration for pinned model"
            f" {state.pin.key!r}",
        )
    if state.output_cap is None:
        raise StartupRefused(
            "provider-capability",
            "no output cap for pinned model"
            f" {state.pin.key!r}",
        )
    _log_startup_phase_ok("provider-capability")


def _unfinished_pinned_from_other_version(
    unfinished: object, *, current_version: int
) -> tuple[int, list[str]] | None:
    """The first archived configuration version differing from current.

    Returns the archived version with its unfinished Attempt ids, or
    ``None`` where every unfinished Attempt was pinned from the running
    version. Records whose archived configuration is missing or unreadable
    are skipped here: recovery refuses them with ``PinnedConfiguration``.
    """
    from collections.abc import Mapping as _Mapping
    from typing import Any as _Any
    from typing import cast as _cast

    by_version: dict[int, list[str]] = {}
    records: object = unfinished
    if not isinstance(records, (list, tuple)):
        return None
    for record in records:
        attempt_id = getattr(record, "attempt_id", None)
        archived = getattr(record, "effective_configuration", None)
        if not isinstance(attempt_id, str) or not isinstance(archived, _Mapping):
            continue
        archived_version = effective_config_version(
            _cast("_Mapping[str, _Any]", archived)
        )
        if archived_version != current_version:
            by_version.setdefault(archived_version, []).append(attempt_id)
    if not by_version:
        return None
    archived_version = sorted(by_version)[0]
    return archived_version, sorted(by_version[archived_version])


def _startup_phase_run_ledger(state: _StartupState, state_dir: Path, stack: ExitStack) -> None:
    """Open the Run Ledger and build the effective configuration (step 6).

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """

    # Step 6: the Run Ledger. A ledger holding an unfinished legacy
    # Attempt refuses startup here (REC-11, §16.4): before the tracker
    # exists, so no GitHub write is possible. Unfinished step Attempts
    # are settled by the poll loop before the first selection (§4.1,
    # §16.1), so recovery precedes the first Claim and a failed
    # recovery write is retried on the next poll cycle.
    _log_startup_phase_started("run-ledger")
    assert state.live is not None
    state.live.set_startup_check("run-ledger")
    state.ceilings = configured_ceilings(state.selected)
    assert state.early_registry is not None
    state.registry = state.early_registry
    state.ledger = RunLedger(
        state_dir / "run-ledger.sqlite3", ceilings=state.ceilings, registry=state.registry
    )
    stack.callback(state.ledger.close)
    stack.callback(checkpoint_or_ignore, state.ledger)
    try:
        from coding_agent.ledger.store import (
            legacy_unfinished_attempts,
            malformed_unfinished_attempts,
        )

        state.legacy = legacy_unfinished_attempts(state.ledger.unfinished_attempts())
        if state.legacy:
            state.ids = ", ".join(attempt.attempt_id for attempt in state.legacy)
            state.detail = (
                "the state volume holds unfinished MVP Attempt(s): "
                f"{state.ids}; drain them with the last pre-change release "
                "before upgrading (step-workflow contract §16.4)"
            )
            raise StartupRefused(
                "run-ledger", state.detail, halt_reason=HALT_LEGACY_ATTEMPT
            )
        state.malformed = malformed_unfinished_attempts(state.ledger.unfinished_attempts())
        if state.malformed:
            state.ids = ", ".join(attempt.attempt_id for attempt in state.malformed)
            state.detail = (
                "the state volume holds a row that is not an Attempt Id: "
                f"{state.ids}; it identifies no Attempt"
            )
            raise StartupRefused(
                "run-ledger", state.detail, halt_reason=HALT_MALFORMED_ATTEMPT
            )
        state.unfinished = state.ledger.unfinished_attempts()
        # A configuration-version switch with unfinished work is refused
        # here, before the first Claim and before any recovery lookup,
        # replay or Claim cleanup: an open Attempt, an unconfirmed Claim
        # or unfinished lifecycle work pinned from another version must be
        # recovered with its own version's YAML on the same Worker
        # release. The diagnostic names the Attempts and directs the
        # operator back to the recorded version.
        mismatched = _unfinished_pinned_from_other_version(
            state.unfinished, current_version=state.cfg.version
        )
        if mismatched is not None:
            archived_version, attempt_ids = mismatched
            state.detail = (
                "the state volume holds unfinished Attempt(s) "
                f"{', '.join(attempt_ids)} pinned from version "
                f"{archived_version}; recover with the existing version "
                f"{archived_version} YAML on the same Worker release "
                f"before switching to version {state.cfg.version} "
                "(step-workflow contract §16.4)"
            )
            raise StartupRefused(
                "run-ledger", state.detail, halt_reason=HALT_RECOVERY_REFUSED
            )
    except StartupRefused:
        raise
    except Exception as exc:
        raise StartupRefused(
            "run-ledger",
            f"cannot read the Run Ledger: {exc}",
            halt_reason=HALT_RECOVERY_REFUSED,
        )
    # The run inputs come from the single skill-bundle read: the prompt
    # texts decode from the verified prompt bytes, and the registry,
    # members and contents are used as verified — never re-read, never
    # copied. A prompt that changed after verification was already
    # refused by the skill-bundle phase's time-of-check re-read.
    state.prompt_texts = prompt_texts_from_run_inputs(state.run_inputs, state.selected)
    # The activation registry comes from the same verified bytes step 3
    # checked: static instructions resolve declared names only, and an
    # unknown name refuses before any Attempt opens. The version-2
    # identity core covers every available member, not just the static
    # texts, with exact deliveries and framing version.
    state.activation_registry = state.run_inputs.registry
    state.static_names = skill_names_for_workflow(state.selected)
    state.unknown_static = [
        name for name in state.static_names if name not in state.activation_registry.bodies
    ]
    if state.unknown_static:
        state.detail = f"could not read a skill file: {state.unknown_static[0]!r} is not in the activation registry"
        raise StartupRefused("run-ledger", state.detail)
    state.advisor_ids = [
        pin_id
        for pin_id in state.pins
        if pin_id != state.model_decl.id and pin_id != state.selected.model
    ]
    # Before the first external Claim write, the ``version: 5`` record pins
    # both verified bindings in its digested identity core: provider, the
    # canonical endpoint, the stable numeric repository and account ids,
    # the write addresses, the base branch and the credential reference
    # names (ADR 0038). ``version: 4`` records pin neither.
    bindings: dict[str, dict[str, object]] | None = None
    if state.cfg.version == 5 and _is_jira_gitlab_arrangement(state):
        assert isinstance(state.cfg.target, TargetV5)
        assert state.jira_identity is not None
        assert state.jira_project is not None
        assert state.gitlab_identity is not None
        assert state.gitlab_project is not None
        assert state.instance_url is not None
        assert state.jira_site_url is not None
        assert state.jira_cloud_id is not None
        assert state.tracker_token_env is not None
        assert state.gitlab_token_env is not None
        assert state.canonical_remote is not None
        bindings = build_verified_jira_gitlab_bindings(
            tracker_endpoint=state.jira_site_url,
            tracker_project_key=state.jira_project.key,
            tracker_project_id=state.jira_project.project_id,
            tracker_cloud_id=state.jira_cloud_id,
            tracker_account_id=state.jira_identity.account_id,
            tracker_account_login=state.jira_identity.display_name,
            tracker_token_env=state.tracker_token_env,
            tracker_write_address=f"{state.jira_site_url}/rest/api/3/issue",
            code_host_endpoint=state.instance_url,
            code_host_repository=state.gitlab_project.path_with_namespace,
            code_host_repository_id=state.gitlab_project.project_id,
            code_host_account_id=state.gitlab_identity.account_id,
            code_host_account_login=state.gitlab_identity.username,
            code_host_token_env=state.gitlab_token_env,
            code_host_write_address=state.canonical_remote,
            base_branch=state.cfg.target.base_branch,
            code_host_allow_insecure_http=state.cfg.target.code_host.allow_insecure_http,
        )
    elif state.cfg.version == 5 and _is_gitlab_only_arrangement(state):
        # GitLab-only (#883): both roles pin provider gitlab, the instance
        # endpoint, the project path and numeric ID and the numeric Agent
        # Identity, with each role's own write address. A rotated token
        # proving the same bot user recovers; a changed project, instance
        # or account — or a switch from the Jira arrangement — refuses in
        # recovery before any read or write (find_binding_mismatch runs
        # first in worker/run.py).
        assert isinstance(state.cfg.target, TargetV5)
        assert state.gitlab_identity is not None
        assert state.gitlab_project is not None
        assert state.instance_url is not None
        assert state.api_base_url is not None
        assert state.gitlab_token_env is not None
        assert state.canonical_remote is not None
        bindings = build_verified_gitlab_bindings(
            endpoint=state.instance_url,
            repository=state.gitlab_project.path_with_namespace,
            repository_id=state.gitlab_project.project_id,
            account_id=state.gitlab_identity.account_id,
            account_login=state.gitlab_identity.username,
            base_branch=state.cfg.target.base_branch,
            token_env=state.gitlab_token_env,
            tracker_write_address=(
                f"{state.api_base_url}/projects/"
                f"{state.gitlab_project.project_id}/issues"
            ),
            code_host_write_address=state.canonical_remote,
            allow_insecure_http=state.cfg.target.code_host.allow_insecure_http,
        )
    elif state.cfg.version == 5:
        endpoint = state.api_base_url
        repository = f"{state.owner}/{state.repo}"
        tracker_write_address = f"{endpoint}/repos/{state.owner}/{state.repo}/issues"
        code_host_write_address = state.canonical_remote or (
            state.ports.github.target_repository_url(state.owner, state.repo)
        )
        bindings = build_verified_bindings(
            provider="github",
            endpoint=endpoint,
            repository=repository,
            repository_id=state.startup.repository_id,
            owner_id=state.startup.owner_id,
            account_id=state.identity.account_id,
            account_login=state.identity.login,
            base_branch=state.cfg.target.base_branch,
            token_env=state.cfg.target.token_env,
            tracker_write_address=tracker_write_address,
            code_host_write_address=code_host_write_address,
        )
    state.pinned_configuration = build_effective_configuration(
        state.run_inputs,
        workflow=state.selected,
        pin=state.pin,
        prices=state.price,
        advisor_pins={pin_id: state.pins[pin_id] for pin_id in state.advisor_ids},
        advisor_prices={
            pin_id: state.pin_prices[pin_id] for pin_id in state.advisor_ids
        },
        bindings=bindings,
    )
    _log_startup_phase_ok("run-ledger")


def _startup_phase_archive_repair(state: _StartupState, state_dir: Path) -> None:
    """Sweep sealed-archive repairs, best-effort.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    # The sealed-archive repair sweep: archives sealed before the
    # duplicate-``attempt_finished`` fix carry one trailing line past
    # their manifest. Truncate those back to the sealed bytes before
    # the first Claim (Intake opens no Claim until the poll loop
    # selects), best-effort: a failure repairs nothing and never
    # refuses startup or stops the sweep.
    _log_startup_phase_started("archive-repair")
    assert state.live is not None
    state.live.set_startup_check("archive-repair")
    try:
        from coding_agent.operator import archive as attempt_archives

        state.repair_summary = attempt_archives.sweep_sealed_archive_repairs(state_dir)
        print(
            "run: archive repair: "
            f"{state.repair_summary['repaired']} repaired of "
            f"{state.repair_summary['scanned']} archives scanned",
            file=sys.stderr,
        )
    except Exception as exc:
        print(f"run: archive repair skipped ({exc})", file=sys.stderr)
    _log_startup_phase_ok("archive-repair")


def _startup_phase_startup_recovery(state: _StartupState) -> None:
    """Report recovery state and mark readiness.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    assert state.store is not None
    assert state.live is not None
    from coding_agent.operator.events import EVENT_READY
    _log_startup_phase_started("startup-recovery")
    state.live.set_startup_check("startup-recovery")
    if state.unfinished:
        print(
            "run: the Run Ledger holds unfinished Attempts: "
            + ", ".join(attempt.attempt_id for attempt in state.unfinished),
            file=sys.stderr,
        )
        state.live.set_recovering(True)
        _log_startup_phase_ok("startup-recovery")
    else:
        # Nothing to settle: readiness is reached before the first
        # sweep, with the ``ready`` event. Where unfinished Attempts
        # remain, the poll loop settles them first and marks readiness
        # only after recovery.
        state.live.set_recovering(False)
        state.live.set_ready()
        _emit_startup_event(
            state.store,
            event_type=EVENT_READY,
            text="ready",
            registry=state.registry,
        )
        _log_startup_phase_skipped(
            "startup-recovery", "no unfinished Attempts in the Run Ledger"
        )


def _startup_phase_finalize_ready_assemble(state: _StartupState, state_dir: Path, ports: WorkerPorts, stack: ExitStack) -> None:
    """Assemble mirrors, runners and intake configs.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """

    if _is_gitlab_code_host_arrangement(state):
        # The verified Git remote was pinned during gitlab-checks before any
        # credential reached git; never reconstruct it here. Mirror and
        # workspace sharding keeps one state volume per target path so
        # different GitLab projects never share checkouts.
        assert state.canonical_remote is not None
        assert state.gitlab_token_env is not None
        if _is_jira_gitlab_arrangement(state):
            assert state.tracker_token_env is not None
            assert state.tracker_email_env is not None
    else:
        state.canonical_remote = ports.github.target_repository_url(state.owner, state.repo)
    state.mirror_dir = state_dir / "mirrors" / state.owner / f"{state.repo}.git"
    state.workspace_dir = state_dir / "workspaces" / state.owner / state.repo
    if _is_jira_gitlab_arrangement(state):
        assert state.gitlab_token_env is not None
        assert state.tracker_token_env is not None
        assert state.tracker_email_env is not None
        _runner_envs = credential_env_vars(
            state.gitlab_token_env,
            state.tracker_token_env,
            state.tracker_email_env,
            state.cfg.tracing.api_key_env
            if state.cfg.tracing is not None
            else None,
            *(decl.api_key_env for decl in state.referenced_decls),
        )
    elif _is_gitlab_only_arrangement(state):
        # The one GitLab credential is withheld from project processes,
        # exactly as the Jira/GitLab pair withholds both of its secrets.
        assert state.gitlab_token_env is not None
        _runner_envs = credential_env_vars(
            state.gitlab_token_env,
            state.cfg.tracing.api_key_env
            if state.cfg.tracing is not None
            else None,
            *(decl.api_key_env for decl in state.referenced_decls),
        )
    else:
        _runner_envs = credential_env_vars(
            state.token_env,
            state.cfg.tracing.api_key_env
            if state.cfg.tracing is not None
            else None,
            *(decl.api_key_env for decl in state.referenced_decls),
        )
    state.command_runner = CredentialStrippedCommandRunner(
        _runner_envs,
        timeout_seconds=state.cfg.worker.command_timeout_seconds,
    )
    state.uninstall_streams = install_stream_redaction(state.registry)
    stack.callback(state.uninstall_streams)

    from coding_agent.inputs.comments import workflow_declares_input_comments
    from coding_agent.inputs.linked_issue import (
        issue_workflow_ids,
        workflow_declares_linked_issue,
        workflow_declares_linked_issue_comments,
    )

    state.claim_config = ClaimConfig(
        workflow_id=state.selected.id,
        input_type=cast(InputType, state.selected.input.type),
        selection_label=state.selected.input.label,
        require_all=tuple(state.selected.input.require_all),
        require_any=tuple(state.selected.input.require_any),
        exclude=tuple(state.selected.input.exclude),
        drafts=state.selected.input.drafts or "exclude",
        ci_status=tuple(state.selected.input.ci_status)
        if state.selected.input.ci_status is not None
        else None,
        ci_exclude=tuple(state.selected.ci_exclude),
        skip_open_agent_pr=bool(state.selected.input.skip_open_agent_pr),
        description_blockers=bool(state.selected.input.description_blockers),
        base_branch=state.cfg.target.base_branch,
        agent_login=(
            state.jira_identity.display_name
            if _is_jira_gitlab_arrangement(state)
            and state.selected.input.type != "pull-request"
            and state.jira_identity is not None
            else state.identity.login
        ),
        agent_id=(
            None
            if _is_jira_gitlab_arrangement(state)
            and state.selected.input.type != "pull-request"
            else state.identity.account_id
        ),
        effective_configuration=state.pinned_configuration,
        prompt_texts=state.prompt_texts,
        activation_deliveries=state.run_inputs.registry.bodies,
        activation_components=state.run_inputs.contents,
        profile_text=state.loaded.profile_text,
        comments_declared=workflow_declares_input_comments(state.selected),
        linked_issue_declared=workflow_declares_linked_issue(state.selected),
        linked_issue_comments_declared=workflow_declares_linked_issue_comments(
            state.selected
        ),
        issue_workflow_ids=issue_workflow_ids(state.cfg.workflows),
    )
    # The Round Handoff pickup lane runs ahead of the Selection
    # Label sweep only for issue Workflows that opt in (§8): the
    # resolved Pickup Label and the positive pickup limit come from
    # the selected Workflow, never from the deployed file at sweep
    # time. Anything else leaves the ordinary selection path alone.
    state.pickup_config = None
    state.enablement = state.selected.round_handoff
    if state.enablement is not None and state.selected.input.type == "issue":
        _pickup_login = (
            state.jira_identity.display_name
            if _is_jira_gitlab_arrangement(state) and state.jira_identity is not None
            else state.identity.login
        )
        _pickup_agent_id = (
            None if _is_jira_gitlab_arrangement(state) else state.identity.account_id
        )
        state.pickup_config = PickupConfig(
            workflow_id=state.selected.id,
            pickup_label=state.enablement.pickup_label,
            limit=state.enablement.max_automatic_pickups,
            agent_login=_pickup_login,
            agent_id=_pickup_agent_id,
            base_branch=state.cfg.target.base_branch,
            effective_configuration=state.pinned_configuration,
            prompt_texts=state.prompt_texts,
            activation_deliveries=state.run_inputs.registry.bodies,
            activation_components=state.run_inputs.contents,
            profile_text=state.loaded.profile_text,
        )
    # The Relay lane runs after pickup and ahead of selection (and ahead
    # of CI Resume, §22-§23) for Workflows that declare a Relay Label. The
    # pinned record vouches for the Relays the Workflow receives. An issue
    # Workflow sends to an issue or pull-request Workflow; a pull-request
    # Workflow only receives.
    _intake_login = (
        state.jira_identity.display_name
        if _is_jira_gitlab_arrangement(state)
        and state.selected.input.type != "pull-request"
        and state.jira_identity is not None
        else state.identity.login
    )
    _intake_agent_id = (
        None
        if _is_jira_gitlab_arrangement(state)
        and state.selected.input.type != "pull-request"
        else state.identity.account_id
    )
    state.relay_config = None
    if state.selected.input.relay_label is not None and state.selected.input.type in (
        "issue",
        "pull-request",
    ):
        state.relay_config = RelayConfig(
            workflow_id=state.selected.id,
            relay_label=state.selected.input.relay_label,
            agent_login=_intake_login,
            agent_id=_intake_agent_id,
            base_branch=state.cfg.target.base_branch,
            effective_configuration=state.pinned_configuration,
            prompt_texts=state.prompt_texts,
            activation_deliveries=state.run_inputs.registry.bodies,
            activation_components=state.run_inputs.contents,
            profile_text=state.loaded.profile_text,
        )
    # The CI Resume lane runs ahead of selection only for pull-request
    # Workflows that declare ``ci-resume`` (§23).
    state.resume_config = None
    if state.selected.ci_resume is not None and state.selected.input.type == "pull-request":
        state.resume_config = ResumeConfig(
            workflow_id=state.selected.id,
            resume_label=state.selected.ci_resume.label,
            entry=state.selected.ci_resume.entry,
            limit=state.selected.ci_resume.max_resumes,
            agent_login=state.identity.login,
            agent_id=state.identity.account_id,
            base_branch=state.cfg.target.base_branch,
            effective_configuration=state.pinned_configuration,
            prompt_texts=state.prompt_texts,
            activation_deliveries=state.run_inputs.registry.bodies,
            activation_components=state.run_inputs.contents,
            profile_text=state.loaded.profile_text,
        )
    # The ``next issue N`` eligibility read gets its own tracker
    # instance — never the Worker thread's. A fresh client per
    # commit keeps even the transport separate.


def _listener_tracker_for(state: _StartupState, ports: WorkerPorts) -> Any:
    """The tracker binding operator diagnostics read through (§2.11).

    ``next issue`` and queue reads go through the Issue Tracker role: on
    either GitLab-backed arrangement that is the verified tracker binding
    — Jira/GitLab's Jira tracker, GitLab-only's GitLab tracker over the
    same project — so the diagnostics read GitLab issues on a GitLab-only
    Worker (#883).
    """
    if _is_gitlab_code_host_arrangement(state):
        return state.tracker
    return ports.github.make_tracker(
        owner=state.owner,
        repo=state.repo,
        token=state.token,
        identity=state.identity,
        base_url=state.api_base_url,
    )


def _fresh_gitlab_code_host_for(state: _StartupState) -> Any:
    """A fresh GitLab Code Host per listener read (#996).

    Never the Worker's instance, so even the transport stays separate;
    the Worker's ``/blocks`` warning state is shared, so the
    missing-endpoint warning fires once per start total (#965).
    """
    assert state.instance_url is not None
    assert state.gitlab_token is not None
    assert state.gitlab_identity is not None
    assert state.gitlab_project is not None
    from coding_agent.inputs.gitlab_host import (
        MergeRequestDependenciesWarningState,
        make_gitlab_code_host,
    )

    shared_warning_state = getattr(
        state.code_host, "mr_dependencies_warning_state", None
    )
    return make_gitlab_code_host(
        project_path=state.gitlab_project.path_with_namespace,
        project_id=state.gitlab_project.project_id,
        instance_url=state.instance_url,
        token=state.gitlab_token,
        agent_login=state.gitlab_identity.username,
        agent_id=state.gitlab_identity.account_id,
        base_branch=state.cfg.target.base_branch,
        canonical_remote=state.canonical_remote,
        mr_dependencies_warning_state=(
            shared_warning_state
            if isinstance(shared_warning_state, MergeRequestDependenciesWarningState)
            else None
        ),
    )


def _listener_code_host_for(state: _StartupState, ports: WorkerPorts) -> Any:
    """The code-host binding operator diagnostics scan pull requests through.

    On a GitLab arrangement the issue tracker cannot list open merge
    requests (GitLab-only's is the issue facet; Jira/GitLab's is Jira),
    so queue and next-eligibility reads get a fresh GitLab Code Host
    per read — the host is its own ``pull_requests`` facet, serving
    both the merge-request queue lane and the open-MR scan (#996).
    Issue guards keep the tracker factory. Everywhere else the
    tracker doubles as its own code host, as before.
    """
    if _is_gitlab_code_host_arrangement(state) and (
        state.instance_url is not None
        and state.gitlab_token is not None
        and state.gitlab_identity is not None
        and state.gitlab_project is not None
    ):
        return _fresh_gitlab_code_host_for(state).pull_requests
    return _listener_tracker_for(state, ports)


def _listener_queue_inputs_for(state: _StartupState, ports: WorkerPorts) -> Any:
    """The binding a queue read enumerates candidates through.

    A GitLab-only pull-request Workflow queues merge requests, not
    issues: the queue factory builds a fresh GitLab merge-request port
    per read — never the Worker's instance, so even the transport
    stays separate (the operator listener contract) — and
    ``iter_resume_eligible`` sees the MR candidates the sweep claims
    (#948). Every other arrangement keeps the ``next issue`` tracker.
    """
    if (
        _is_gitlab_only_arrangement(state)
        and state.selected is not None
        and state.selected.input.type == "pull-request"
    ):
        return _fresh_gitlab_code_host_for(state).pull_requests
    return _listener_tracker_for(state, ports)


def _startup_phase_finalize_ready(state: _StartupState, state_dir: Path, ports: WorkerPorts, stack: ExitStack) -> Ready:
    """Configure intake, announce readiness and hand over Ready.

    One named phase of :func:`start`; raises :class:`StartupRefused`
    to refuse startup exactly as the inline phase did.
    """
    def _listener_tracker() -> Any:
        # Operator diagnostics (next-issue, queue) read through the Issue
        # Tracker role: a fresh binding per read, never the Worker's
        # instances, so even the transport stays separate. Either GitLab
        # arrangement reuses the verified tracker binding (distinct
        # credentials stay scoped to their roles on Jira/GitLab).
        return _listener_tracker_for(state, ports)

    def _listener_queue() -> Any:
        # Queue reads enumerate the selected Workflow's input kind: a
        # GitLab-only pull-request Workflow queues merge requests
        # through a fresh MR port per read (#948); ``next issue``
        # keeps the tracker above.
        return _listener_queue_inputs_for(state, ports)

    def _listener_code_host() -> Any:
        # The open-merge-request scan (skip-open-agent-pr, #996) reads
        # through a fresh code host per read on GitLab arrangements:
        # the GitLab-only issue tracker cannot list merge requests.
        return _listener_code_host_for(state, ports)

    state.operator_listener.configure_next_issue(
        state.claim_config,
        _listener_tracker,
        state.ledger,
        state.identity_mode,
        code_host_factory=_listener_code_host,
    )
    state.operator_listener.configure_queue(
        state.claim_config,
        _listener_queue,
        state.ledger,
        state.identity_mode,
        pickup=state.pickup_config,
        relay=state.relay_config,
        resume=state.resume_config,
        code_host_factory=_listener_code_host,
    )
    state.operator_listener.configure_input_type(state.selected.input.type)
    state.startup_elapsed = time.monotonic() - state.startup_started
    print(
        f"run: startup complete in {state.startup_elapsed:.2f}s",
        file=sys.stderr,
    )
    print(
        f"run: worker started on {state.owner}/{state.repo} as {state.identity.login} "
        f"(workflow {state.selected.id!r})"
    )
    return Ready(
        config=state.cfg,
        workflow=state.selected,
        model_decl=state.model_decl,
        pins=state.pins,
        pin_prices=state.pin_prices,
        pin_models=state.pin_models,
        matrix=state.matrix,
        run_inputs=state.run_inputs,
        activation_registry=state.activation_registry,
        prompt_texts=state.prompt_texts,
        registry=state.registry,
        pin=state.pin,
        price=state.price,
        price_table=state.price_table,
        model=state.model,
        output_cap=state.output_cap,
        context_window=state.context_window,
        tracker=state.tracker,
        code_host=state.code_host,
        ledger=state.ledger,
        live=state.live,
        claim_config=state.claim_config,
        identity=state.identity,
        identity_mode=state.identity_mode,
        state_dir=state_dir,
        mirror_dir=state.mirror_dir,
        workspace_dir=state.workspace_dir,
        canonical_remote=state.canonical_remote,
        token=state.token,
        token_env=state.token_env,
        api_key_env=state.api_key_env,
        owner=state.owner,
        repo=state.repo,
        command_runner=state.command_runner,
        pinned_configuration=state.pinned_configuration,
        pickup_config=state.pickup_config,
        relay_config=state.relay_config,
        resume_config=state.resume_config,
        tracing=state.tracing,
        _stack=stack,
    )



def start(
    *,
    config: Path,
    workflow: str | None,
    state_dir: Path,
    skill_deployment: SkillDeploymentCheck,
    toolchain_matrix_path: Path | None = None,
    ports: WorkerPorts,
) -> Ready | StartupRefusal:
    """Run Worker startup in contract order, then hand over a :class:`Ready`.

    Contract: ``docs/contract/step-workflow-runtime-contract.md`` §4. Every
    external collaborator comes through ``ports``; every refusal raises
    :class:`StartupRefused` internally and is caught in exactly one place
    below, which records the Halt where the operator store is already open,
    unwinds every open resource in reverse order, prints the existing
    refusal line once and returns a :class:`StartupRefusal`.
    """
    from coding_agent.runtime.shutdown import install_shutdown_handlers

    startup_started = time.monotonic()
    print(
        f"run: startup started (config {config}, workflow {workflow!r})",
        file=sys.stderr,
    )
    install_shutdown_handlers()
    state = _StartupState(
        config=config,
        workflow=workflow,
        state_dir=state_dir,
        skill_deployment=skill_deployment,
        toolchain_matrix_path=toolchain_matrix_path,
        ports=ports,
        stack=ExitStack(),
    )
    state.startup_started = startup_started
    try:
        _startup_phase_configuration(state, config=config, workflow=workflow)
        _startup_phase_redaction_registry(state, config=config)
        _startup_phase_tracing(state)
        _startup_phase_volume_lock(state, state_dir=state_dir, stack=state.stack)
        _startup_phase_operator_store(state, state_dir=state_dir, stack=state.stack)
        _startup_phase_toolchain_matrix(state, toolchain_matrix_path=toolchain_matrix_path)
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(state, skill_deployment=skill_deployment, ports=ports)
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=ports)
        _startup_phase_project_profile_deferred(state, ports=ports)
        _startup_phase_provider_capability(state, config=config, ports=ports)
        _startup_phase_run_ledger(state, state_dir=state_dir, stack=state.stack)
        _startup_phase_archive_repair(state, state_dir=state_dir)
        _startup_phase_startup_recovery(state)
        _startup_phase_finalize_ready_assemble(state, state_dir=state_dir, ports=ports, stack=state.stack)
        return _startup_phase_finalize_ready(state, state_dir=state_dir, ports=ports, stack=state.stack)
    except StartupRefused as refused:
        if state.store is not None:
            _record_startup_halt(
                state.store,
                state.live,
                reason=refused.halt_reason,
                detail=refused.halt_detail,
                registry=state.early_registry,
            )
        state.stack.close()
        elapsed = time.monotonic() - startup_started
        print(
            f"run: startup refused at {refused.phase} after {elapsed:.2f}s: {refused.message}",
            file=sys.stderr,
        )
        return StartupRefusal(phase=refused.phase, message=refused.message)
    except BaseException:
        state.stack.close()
        raise


__all__ = [
    "PROVIDER_KEY_ENV_VARS",
    "GatewayUrlResolver",
    "Ready",
    "SkillDeploymentCheck",
    "StartupRefusal",
    "StartupRefused",
    "checkpoint_or_ignore",
    "configured_ceilings",
    "configured_pin",
    "credential_env_vars",
    "read_target_repository_profile",
    "referenced_model_decls",
    "start",
]
