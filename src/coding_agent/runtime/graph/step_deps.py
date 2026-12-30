"""The data one `agent` Step Execution reads and returns: facts, dependencies, outcome (§9)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from langchain_core.messages import (
    BaseMessage,
)

if TYPE_CHECKING:
    from coding_agent.inputs.comments import PinnedComment
    from coding_agent.inputs.linked_issue import (
        LinkedIssueCommentsPin,
        LinkedIssuePin,
    )

from coding_agent.ledger.store import RunLedger
from coding_agent.profile.schema import ProjectProfile
from coding_agent.provider.pinned_model import InvokableToolModel, PinnedModel
from coding_agent.provider.price_table import TokenPrices
from coding_agent.runtime.conversation_context import (
    ContextWindowConfig,
)
from coding_agent.runtime.exchange import ExchangeUnit
from coding_agent.runtime.graph.advisor import (
    AdvisorCallTally,
)
from coding_agent.runtime.redaction import (
    Redactable,
)
from coding_agent.runtime.result_capping import (
    ArtifactStore,
    InMemoryArtifactStore,
)
from coding_agent.runtime.shutdown import is_shutdown_requested
from coding_agent.runtime.step_limits import (
    AttemptBudgets,
)
from coding_agent.skillbundle.activation import (
    ActivationRegistry,
)
from coding_agent.validate.runner import (
    CommandRunner,
)
from coding_agent.workflow.schema import (
    DEFAULT_TRUSTED_COMMENT_MAX_CHARS,
    DEFAULT_TRUSTED_COMMENTS_MAX_CHARS,
)


@dataclass(frozen=True)
class StepAttemptFacts:
    """The Attempt facts one step's opening frame carries (§7.4, §9.2).

    Comments reach a step only as declared data: the Trusted Comments
    pinned at Claim (ADR 0035) ride here for steps declaring
    ``input.comments``; reviews, labels and author are never supplied.
    CI Status reaches only steps that run ``read-ci-status``, as that
    step's pinned facts (ADR 0040); a Base Conflict reaches only steps
    that run ``read-base-conflict``, as that step's pinned facts
    (ADR 0043, §7.4).
    """

    attempt_id: str
    workflow_id: str
    input_type: str
    input_number: int
    title: str
    body: str
    base_revision: str
    current_revision: str
    base_branch: str | None = None
    head_branch: str | None = None
    input_head: str | None = None
    base_tip: str | None = None
    comments: tuple[PinnedComment, ...] = ()
    """The Trusted Comments pinned at Claim, oldest first (§7.4, ADR 0035).

    Empty where the Workflow declares no ``input.comments`` step or where
    the pin held no Trusted Comments. A Continuation pins afresh at its
    own Claim, so this always reflects the current Attempt.
    """
    linked_issue: LinkedIssuePin | None = None
    """The linked-issue resolution pinned at Claim (§7.4, ADR 0046).

    ``None`` where the Workflow declares no ``input.linked-issue``
    step. Present or absent-with-reason, it rides here for declaring
    steps; the title and body are framed as data, never instructions.
    """
    linked_issue_comments: LinkedIssueCommentsPin | None = None
    """The linked issue's Trusted Comments pinned at Claim (ADR 0050).

    ``None`` where the Workflow declares no
    ``input.linked-issue.comments`` step. Present or
    unavailable-with-reason, it rides here for declaring steps; the
    comments are framed as data, never instructions.
    """
    trusted_comment_max_chars: int = DEFAULT_TRUSTED_COMMENT_MAX_CHARS
    """Per-comment Trusted Comment cap in force for this Attempt (ADR 0051).

    Read from the pinned Effective Configuration at Claim (never the
    live file); also the limit a ``trusted-document`` Step Result field
    is checked against.
    """
    trusted_comments_max_chars: int = DEFAULT_TRUSTED_COMMENTS_MAX_CHARS
    """Aggregate Trusted Comment cap pinned for this Attempt (ADR 0051)."""


@dataclass(frozen=True)
class PriorStepExecution:
    """The latest Step Execution of one step, as the consumer reads it (§9.7)."""

    step_id: str
    seq: int
    result: str
    payload: dict[str, object] | None
    summary: dict[str, object] | None
    artifacts: dict[str, str] = field(default_factory=dict)


@dataclass
class EvidenceStore:
    """Test-identifier evidence recorded by the `tests` group (§9.5, §13.4).

    Each entry binds a test id to the tree it passed on. A Step Result
    `evidence-ref` holds only where the named test ran through the evidence
    tool, passed, and the tree has not moved since.
    """

    _records: dict[str, tuple[bool, str]] = field(default_factory=dict)

    def record(self, test_id: str, passed: bool, tree_id: str) -> None:
        """Record one evidence-tool run of ``test_id`` on ``tree_id``."""
        self._records[test_id] = (passed, tree_id)

    def check(self, test_id: str, tree_id: str) -> str | None:
        """Return the caller-facing error where ``test_id`` does not hold."""
        entry = self._records.get(test_id)
        if entry is None:
            return f"evidence-ref {test_id!r} did not run through the tests tool"
        passed, recorded_tree = entry
        if not passed:
            return f"evidence-ref {test_id!r} did not pass"
        if recorded_tree != tree_id:
            return f"evidence-ref {test_id!r} ran on an earlier tree"
        return None


AgentStepStatus = Literal["reported", "error", "limit-exceeded"]
"""How one Step Execution ended: a Step Result, or the reserved end (§9.6)."""


@dataclass(frozen=True)
class InheritedConversation:
    """The eligible source history for one inherited entry (§8).

    The exact immediate source Step Execution's conversation, kept in
    memory: its opening tail (everything after the Attempt Header and
    Workflow Input, including its earlier step framing) and its complete
    Exchange Units through the last whole unit, using the original
    provider-returned assistant objects and all matching tool results
    without rewriting. A pending incomplete unit is never carried: the
    source loop drops it as a whole. Empty ``units`` means no eligible
    history (including where the refused source step never executed in
    this Attempt, or its latest executed execution holds no complete
    unit).

    Where the immediate source entry was refused in the same live Attempt
    (``refused_source``), ``source_seq`` names the refused step's latest
    *executed* sequence number and ``source_result`` names the incoming
    Route result (``limit-exceeded``) that reached the receiver; the
    refusal itself created no Step Execution. The opening frame states
    that distinction explicitly.
    """

    source_step: str
    source_seq: int
    source_result: str
    opening_tail: tuple[BaseMessage, ...] = ()
    units: tuple[ExchangeUnit, ...] = ()
    refused_source: bool = False


@dataclass(frozen=True)
class AgentStepOutcome:
    """One Step Execution's end, for the graph node to commit (§13.2)."""

    status: AgentStepStatus
    result_name: str | None
    payload: dict[str, object] | None
    artifacts: dict[str, str]
    summary: dict[str, object]
    usage: dict[str, object]
    detail: str
    corrections: int = 0
    limit_fact: dict[str, object] | None = None
    events: tuple[dict[str, object], ...] = ()
    history: tuple[ExchangeUnit, ...] = ()
    """This execution's complete Exchange Units, in order (§8).

    Text-only turns carry empty results; a trailing assistant turn with
    pending tool calls is dropped as a whole and never appears here.
    """
    opening_tail: tuple[BaseMessage, ...] = ()
    """This execution's opening after the header and input (§8).

    For a fresh entry the declared inputs, contract and instructions;
    for an inherited entry the source history plus the receiver entry
    frame. Stored in memory so a later inheriting Route can carry it.
    """


class ShutdownRequested(Exception):
    """SIGTERM observed at a step-loop stop point: the Attempt ends here (§12).

    Raised wherever the loop observes the stop signal — at the loop top,
    after every model response and after every tool result — and across a
    spawn group whose queued members never start. Never routed through the
    Workflow graph's Routes: the runner catches it like a pin violation and
    ends the Attempt ``interrupted`` / ``shutdown`` through the runtime-only
    finalisation. Carries the in-flight Step Execution so the ending names it.

    A plain exception, not a frozen dataclass: the graph runner attaches
    tracebacks to in-flight errors, which frozen attribute assignment
    rejects.
    """

    def __init__(self, step_id: str = "", seq: int = 0) -> None:
        super().__init__(step_id, seq)
        self.step_id = step_id
        self.seq = seq


@dataclass(frozen=True)
class StepModelAccess:
    """Who answers: the model, its pin and every referenced pin (§9.1)."""

    model: InvokableToolModel
    pin: PinnedModel
    """The Attempt's one Pinned Model the step loop asserts every response against (§9.1)."""
    activation_registry: ActivationRegistry
    """The Worker's startup activation snapshot (§9.3)."""
    pins: Mapping[str, PinnedModel] = field(default_factory=dict)
    """Every referenced pin, by pin id, in assertion order (§9.1)."""
    pin_prices: Mapping[str, TokenPrices] = field(default_factory=dict)
    """Every referenced pin's per-bucket prices, by pin id (§11.4)."""
    pin_models: Mapping[str, Any] = field(default_factory=dict)
    """Every referenced pin's built chat model, by pin id (§9.1)."""
    model_id: str = ""
    """The Workflow's configured `models` id, for the ledger pin id (§13.2)."""


@dataclass(frozen=True)
class StepLimits:
    """What bounds the step: meters, prices, caps and the context policy."""

    budgets: AttemptBudgets
    """The Attempt's live meter state: spend, holds and admission (§11)."""
    prices: TokenPrices
    """The settlement prices behind every response (§11.4)."""
    output_cap: int
    """The per-request output cap carried into every model call (§11)."""
    context_window: ContextWindowConfig | None = None
    """The step's Pinned Model context policy (§9.9)."""
    max_parallel_subagents: int = 2
    is_gateway: bool = False
    """Whether the Attempt's pin reaches its model through a Model Gateway."""
    advisor_tally: AdvisorCallTally = field(default_factory=AdvisorCallTally)
    """Attempt-wide counter assigning call ids to Advisor calls (§9)."""


@dataclass(frozen=True)
class StepWorkspace:
    """Where the step works: Attempt facts, tree, runner and profile."""

    attempt: StepAttemptFacts
    workspace: Path
    tree_id: str
    runner: CommandRunner
    """The credential-free command runner behind ``shell`` and ``tests`` (§9.4)."""
    evidence_dir: Path
    """The per-Attempt evidence directory the ``tests`` tools record into (§9.5)."""
    profile: ProjectProfile | None = None
    """The pinned Validation Contract binding the ``tests`` tools (§9.4)."""
    attempt_branch: str | None = None
    changed_files: tuple[str, ...] = ()
    profile_source: str = "target-repository"
    """Where the pinned profile came from (§10.2, ADR 0030, ADR 0037)."""
    profile_error: str | None = None
    """Why no profile could be pinned, where ``profile_source`` is ``none``."""
    archive_dir: Path | None = None


@dataclass(frozen=True)
class StepRecording:
    """Where the step records: ledger, artifacts, redactions and live hooks."""

    ledger: RunLedger
    """The Run Ledger mirroring holds and per-execution usage (§13.2)."""
    evidence: EvidenceStore = field(default_factory=EvidenceStore)
    artifact_store: ArtifactStore = field(default_factory=InMemoryArtifactStore)
    prompt_texts: Mapping[str, str] = field(default_factory=dict)
    redactions: Redactable = None
    on_activity: Callable[[], None] | None = None
    """Best-effort activity hook, called once per settled model response."""
    is_stopped: Callable[[], bool] = field(
        default_factory=lambda: is_shutdown_requested
    )
    """The stop-signal source the step loop and Sub-agents observe (§12)."""
    handoff_note: str | None = None
    """The Continuation's pinned handoff note, where this Attempt picks up (§8)."""
    relay_note: str | None = None
    """The Relay note pinned at this Attempt's Claim, where it claimed (§22)."""


@dataclass
class AgentStepDeps:
    """Everything one `agent` Step Execution needs besides the step (§9).

    Made of named groups: model access, limits and accounting, workspace
    and Git, recording and events. Each consumer receives only the groups
    it reads; the flat properties below keep existing readers working.
    """

    model_access: StepModelAccess
    limits: StepLimits
    workspace_git: StepWorkspace
    recording: StepRecording

    @property
    def attempt(self) -> StepAttemptFacts:
        return self.workspace_git.attempt

    @property
    def model(self) -> InvokableToolModel:
        return self.model_access.model

    @property
    def workspace(self) -> Path:
        return self.workspace_git.workspace

    @property
    def tree_id(self) -> str:
        return self.workspace_git.tree_id

    @property
    def pin(self) -> PinnedModel:
        return self.model_access.pin

    @property
    def activation_registry(self) -> ActivationRegistry:
        return self.model_access.activation_registry

    @property
    def ledger(self) -> RunLedger:
        return self.recording.ledger

    @property
    def budgets(self) -> AttemptBudgets:
        return self.limits.budgets

    @property
    def prices(self) -> TokenPrices:
        return self.limits.prices

    @property
    def output_cap(self) -> int:
        return self.limits.output_cap

    @property
    def profile(self) -> ProjectProfile | None:
        return self.workspace_git.profile

    @property
    def runner(self) -> CommandRunner:
        return self.workspace_git.runner

    @property
    def evidence_dir(self) -> Path:
        return self.workspace_git.evidence_dir

    @property
    def evidence(self) -> EvidenceStore:
        return self.recording.evidence

    @property
    def prompt_texts(self) -> Mapping[str, str]:
        return self.recording.prompt_texts

    @prompt_texts.setter
    def prompt_texts(self, value: Mapping[str, str]) -> None:
        object.__setattr__(self.recording, "prompt_texts", value)

    @property
    def archive_dir(self) -> Path | None:
        return self.workspace_git.archive_dir

    @archive_dir.setter
    def archive_dir(self, value: Path | None) -> None:
        object.__setattr__(
            self.workspace_git, "archive_dir", value
        )

    @property
    def artifact_store(self) -> ArtifactStore:
        return self.recording.artifact_store

    @property
    def context_window(self) -> ContextWindowConfig | None:
        return self.limits.context_window

    @context_window.setter
    def context_window(self, value: ContextWindowConfig | None) -> None:
        object.__setattr__(self.limits, "context_window", value)

    @property
    def max_parallel_subagents(self) -> int:
        return self.limits.max_parallel_subagents

    @property
    def redactions(self) -> Redactable:
        return self.recording.redactions

    @property
    def changed_files(self) -> tuple[str, ...]:
        return self.workspace_git.changed_files

    @property
    def attempt_branch(self) -> str | None:
        return self.workspace_git.attempt_branch

    @property
    def is_gateway(self) -> bool:
        return self.limits.is_gateway

    @property
    def on_activity(self) -> Callable[[], None] | None:
        return self.recording.on_activity

    @property
    def relay_note(self) -> str | None:
        return self.recording.relay_note

    @relay_note.setter
    def relay_note(self, value: str | None) -> None:
        object.__setattr__(self.recording, "relay_note", value)

    @property
    def handoff_note(self) -> str | None:
        return self.recording.handoff_note

    @handoff_note.setter
    def handoff_note(self, value: str | None) -> None:
        object.__setattr__(self.recording, "handoff_note", value)

    @property
    def is_stopped(self) -> Callable[[], bool]:
        return self.recording.is_stopped

    @is_stopped.setter
    def is_stopped(self, value: Callable[[], bool]) -> None:
        object.__setattr__(self.recording, "is_stopped", value)

    @property
    def pins(self) -> Mapping[str, PinnedModel]:
        return self.model_access.pins

    @pins.setter
    def pins(self, value: Mapping[str, PinnedModel]) -> None:
        object.__setattr__(self.model_access, "pins", value)

    @property
    def pin_prices(self) -> Mapping[str, TokenPrices]:
        return self.model_access.pin_prices

    @pin_prices.setter
    def pin_prices(self, value: Mapping[str, TokenPrices]) -> None:
        object.__setattr__(self.model_access, "pin_prices", value)

    @property
    def pin_models(self) -> Mapping[str, Any]:
        return self.model_access.pin_models

    @pin_models.setter
    def pin_models(self, value: Mapping[str, Any]) -> None:
        object.__setattr__(self.model_access, "pin_models", value)

    @property
    def model_id(self) -> str:
        return self.model_access.model_id

    @model_id.setter
    def model_id(self, value: str) -> None:
        object.__setattr__(self.model_access, "model_id", value)

    @property
    def advisor_tally(self) -> AdvisorCallTally:
        return self.limits.advisor_tally

    @property
    def profile_source(self) -> str:
        return self.workspace_git.profile_source

    @property
    def profile_error(self) -> str | None:
        return self.workspace_git.profile_error


def _registry_for(deps: AgentStepDeps) -> ActivationRegistry:
    """The step's activation source: the Worker startup snapshot (§9.3)."""
    return deps.activation_registry
