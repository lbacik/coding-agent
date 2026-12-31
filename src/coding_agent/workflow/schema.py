"""Typed Workflow Configuration objects (`version: 4` and `version: 5`).

`version: 3` is no longer supported — `agent config validate`
and `agent run` refuse it with a migration diagnostic.


Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2 (the file,
the Workflow keys, steps, results, payload types, inputs, operation
parameters) and §8.5 (the reserved end-node prefix).

Slice S1 of ``docs/plan/step-workflow-implementation-plan.md``. These
dataclasses are the typed shape the static validator
(``coding_agent.workflow._checks``) returns. Frozen so that a value, once
loaded, is the pin — a later edit to the YAML cannot reach back and change an
open Attempt's own configuration (§2.10, pinned fully in S2).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from coding_agent.provider.pinned_model import DEFAULT_MAX_ROUNDS, MAX_ROUNDS_CAP
from coding_agent.workflow._fields import GUIDE, ID_PATTERN, described

# --- Vocabulary shared with the validator (and later slices) -----------------

RESERVED_RESULTS: tuple[str, ...] = ("error", "limit-exceeded")
"""Step Results the runtime produces; a Workflow never declares them (§2.4)."""

HARD_CONTEXT_RESULT = "hard-context-threshold"
"""The Step Result selecting the Hard Handoff Route (§2.4).

Reserved to the runtime only on agent steps with a ``context-thresholds``
policy: such a step never declares it, and the runtime reports it when the
next main-conversation request would cross the hard Usable Threshold. Steps
without the policy keep it as an ordinary business result spelling
(``soft-context-threshold`` is likewise reserved on any opted-in step, so
the spelling can never shadow the runtime result).
"""

SOFT_CONTEXT_RESULT = "soft-context-threshold"
"""The Step Result selecting the AI-assisted Handoff Route (§2.4).

Reserved to the runtime on any agent step with a ``context-thresholds``
policy, including a hard-only one: such a step never declares it, and the
runtime reports it when the next main-conversation request would cross the
soft Usable Threshold without crossing the hard one. Steps without the
policy keep it as an ordinary business result spelling.
"""

CONDITIONAL_RESULTS: tuple[str, ...] = (
    "requirement-unmet",
    "stale-head",
    "no-changes-with-handoff",
    "unavailable-revision",
)
"""Catalog results a step produces only under a condition (§2.4, §3)."""

YAML_ENDS: dict[str, bool] = {
    "completed": False,
    "blocked": False,
    "unfinished": True,
    "failed": True,
}
"""YAML-selectable Workflow Ends; the value says whether a runtime-reserved
result may route directly to it (§3, §15.1)."""

RUNTIME_ONLY_OUTCOMES: tuple[str, ...] = (
    "withdrawn",
    "drift",
    "interrupted",
    "internal-failure",
)
"""Terminal Outcomes the runtime selects; never a Route target (§3, §12)."""

ALL_OUTCOMES: tuple[str, ...] = tuple(YAML_ENDS) + RUNTIME_ONLY_OUTCOMES
"""Every key `outcomes` may name (§3, §15.1). There is no `canceled`."""

TOOL_GROUPS: tuple[str, ...] = (
    "workspace-read",
    "workspace-write",
    "shell",
    "tests",
    "subagents",
    "advisor",
)
"""Tool groups an `agent` step may declare (§9.4)."""

ALWAYS_PRESENT_TOOLS: tuple[str, ...] = (
    "report",
    "report-result",
    "activate-skill",
    "read-result",
)
"""Tools every `agent` step binds without declaration; declaring one is
refused (§9.4)."""

METERS: tuple[str, ...] = ("cost-usd", "effective-tokens", "tool-calls", "wall-clock-minutes")
"""The four limit dimensions (§11.1)."""

FIELD_TYPES: tuple[str, ...] = (
    "document",
    "trusted-document",
    "string",
    "integer",
    "boolean",
    "evidence-ref",
)
"""Scalar Step Result payload field types (§2.4).

``trusted-document`` is a ``document`` carrying the Trusted Comment
per-comment length rule: the runtime refuses a report whose stripped
text exceeds the effective per-comment limit (ADR 0051)."""

TARGET_KINDS: tuple[str, ...] = ("github", "gitlab")
"""Allowed `target.kind` values (§2.1)."""

SUPPORTED_CONFIG_VERSIONS: tuple[int, ...] = (4, 5)
"""Workflow Configuration versions this release runs (§2.1, ADR 0038).

``4`` keeps the flat GitHub ``target``; ``5`` splits it into ``code-host``
(``github`` or ``gitlab``) plus a tracker: omitted or explicit ``github``
sharing the Code Host repository, credential and Agent Identity, omitted
or explicit ``gitlab`` sharing the GitLab Code Host repository,
credential and Agent Identity, or an explicit ``jira`` tracker paired
with a ``gitlab`` Code Host with distinct credentials. All resolve into
the same Worker runtime.
"""

TRACKER_KINDS: tuple[str, ...] = ("github", "gitlab", "jira")
"""Allowed ``target.tracker.kind`` values on ``version: 5`` (§2.1).

An omitted tracker means issues come from the Code Host (the GitHub
arrangement, or the GitLab-only arrangement); an explicit
``{kind: github}`` tracker shares the GitHub Code Host repository,
credential and Agent Identity; an explicit ``{kind: gitlab}`` tracker
carries only ``kind`` and shares the GitLab Code Host repository,
credential and Agent Identity; an explicit ``{kind: jira}`` tracker pins
one Jira Cloud project and pairs only with a ``gitlab`` Code Host on
distinct credentials (ADR 0038).
"""

EFFORTS: tuple[str, ...] = ("low", "medium", "high")
"""Allowed `models.<id>.effort` values (§2.1)."""

INPUT_TYPES: tuple[str, ...] = ("issue", "pull-request")
"""Allowed `workflows.<id>.input.type` values (§2.2, §5)."""

AUTO_MERGE_METHODS: tuple[str, ...] = ("merge", "squash", "rebase")
"""Allowed `enable-auto-merge` `with.method` values (§10.9)."""

DEFAULT_AUTO_MERGE_METHOD = "squash"
"""The `with.method` an `enable-auto-merge` step uses when it names none (§10.9)."""

INPUT_DRAFTS: tuple[str, ...] = ("include", "exclude")
"""Allowed `workflows.<id>.input.drafts` values (pull-request inputs only)."""

CI_RESULTS: tuple[str, ...] = ("red", "green", "pending", "none")
"""Allowed `workflows.<id>.input.ci-status` values (pull-request inputs only, ADR 0040)."""

ROUND_HANDOFF_KINDS: tuple[str, ...] = ("ai-assisted", "hard")
"""Allowed `round-handoff` annotation kinds on a publishing Route (§8).

``ai-assisted`` publishes the declared note Step Artifact; ``hard`` publishes
the model-free runtime account. Only the spelling is shared here; placement
and proof live in ``coding_agent.workflow._checks``.
"""

ROUND_HANDOFF_NOTE_REF = "round-handoff.note"
"""The special Continuation note input, declared optional on possible first
agent steps of an issue Workflow (§2.5). Absent on a fresh Attempt; rejected
in pull-request Workflows."""

RELAY_NOTE_REF = "relay.note"
"""The reserved declared-input reference for a Relay's carried note (§22).

Accepted only as ``{optional: relay.note}`` on an agent step of a
``pull-request`` Workflow declaring ``input.relay-label``: the note a
``pull-request`` sender's Relay carried from its declared ``document``
field, bounded and redacted like a Round Handoff note, pinned at the
receiver's Claim. Absent — stated as absent like any optional input —
for a Selection, a CI Resume and a Relay without a note. ``relay`` is a
reserved step id so the spelling can never name a step (§2.5)."""

INPUT_COMMENTS_REF = "input.comments"
"""The reserved declared-input reference for an issue's Trusted Comments (§7.4).

Accepted on any agent step of an issue Workflow, required or optional: the
input is always present (an empty list is present, not absent). Rejected in
pull-request Workflows and as an operation body reference."""

INPUT_LINKED_ISSUE_REF = "input.linked-issue"
"""The reserved declared-input reference for a pull request's linked issue (§7.4).

Accepted only as `{optional: input.linked-issue}` on an agent step of a
pull-request Workflow: the issue the pull request is for, read once at
Claim and pinned (ADR 0046). Absent — with its reason — where no source
names one. Rejected required, in issue Workflows and as an operation
body reference."""

INPUT_LINKED_ISSUE_COMMENTS_REF = "input.linked-issue.comments"
"""The reserved declared-input reference for a linked issue's Trusted Comments (§7.4).

Accepted only as `{optional: input.linked-issue.comments}` on an agent
step of a pull-request Workflow: the Trusted Comments on the linked
issue, read once at Claim and pinned (ADR 0052, as ADR 0035 for
``input.comments``). Absent — with its reason — where no linked issue
was pinned or the comment list could not be read or trusted. Rejected
required, in issue Workflows and as an operation body reference."""

DEFAULT_ROUND_HANDOFF_PICKUP_LABEL = "round-finished"
"""The default Pickup Label for an opted-in issue Workflow (§8).

An enabled Workflow without an explicit ``pickup-label`` publishes and picks
up under this label. Explicit and implicit forms canonicalise identically in
the Effective Configuration digest."""


@dataclass(frozen=True)
class OperationSpec:
    """One catalog Runtime Operation: its business results, allowed `with`
    keys, input-type restriction and whether it publishes a body (§10.1)."""

    business: tuple[str, ...]
    with_keys: frozenset[str]
    input_type: str | None
    needs_body: bool


OPERATIONS: dict[str, OperationSpec] = {
    "check-readiness": OperationSpec(
        business=("ready", "not-ready"),
        with_keys=frozenset(),
        input_type=None,
        needs_body=False,
    ),
    "run-validation": OperationSpec(
        business=("passed", "failed"),
        with_keys=frozenset(),
        input_type=None,
        needs_body=False,
    ),
    "commit-and-push": OperationSpec(
        business=("pushed", "no-changes"),
        with_keys=frozenset({"requires", "report-inherited-work"}),
        input_type=None,
        needs_body=False,
    ),
    "update-from-base": OperationSpec(
        business=("merged", "conflicted", "up-to-date"),
        with_keys=frozenset(),
        input_type="pull-request",
        needs_body=False,
    ),
    "open-pull-request": OperationSpec(
        business=("opened", "already-open"),
        with_keys=frozenset({"body", "draft", "requires"}),
        input_type="issue",
        needs_body=True,
    ),
    "enable-auto-merge": OperationSpec(
        business=("enabled", "already-enabled", "unavailable"),
        with_keys=frozenset({"method", "requires"}),
        input_type=None,
        needs_body=False,
    ),
    "publish-review": OperationSpec(
        business=("published", "stale-head"),
        with_keys=frozenset({"body", "requires"}),
        input_type="pull-request",
        needs_body=True,
    ),
    "post-comment": OperationSpec(
        business=("posted",),
        with_keys=frozenset({"body", "requires"}),
        input_type=None,
        needs_body=True,
    ),
    "read-ci-status": OperationSpec(
        business=("red", "green", "pending", "none"),
        with_keys=frozenset(),
        input_type="pull-request",
        needs_body=False,
    ),
    "read-base-conflict": OperationSpec(
        business=("conflicting", "clear", "unknown"),
        with_keys=frozenset(),
        input_type="pull-request",
        needs_body=False,
    ),
}
"""The operation catalog (§10.1).

Closed in the first release; extended by one operation for ``pull-request``
Workflows only by ADR 0034 (``update-from-base``), by the native
auto-merge operation for ``issue`` Workflows by ADR 0039
(``enable-auto-merge``), by the read-only CI Status operation for
``pull-request`` Workflows by ADR 0040 (``read-ci-status``), by the
pull-request Input auto-merge extension by ADR 0042
(``enable-auto-merge`` on the Input pull request), and by the read-only
Base Conflict operation for ``pull-request`` Workflows by ADR 0043
(``read-base-conflict``)."""

REQUIRABLE: frozenset[tuple[str, str]] = frozenset({("run-validation", "passed")})
"""The only requirable evidence in the first release (§10.1)."""

END_NODE_PREFIX = "~end:"
"""Reserved end-node prefix (§8.5). It contains characters outside
`[a-z0-9-]`, so no step id matching `[a-z0-9]+(-[a-z0-9]+)*` can collide with
it; the id check below enforces the guarantee structurally."""

DEFAULT_POLL_INTERVAL_SECONDS = 60.0
"""Default idle sleep between selection sweeps (§2.1)."""

DEFAULT_SHUTDOWN_GRACE_SECONDS = 30.0
"""Default SIGTERM grace for the live Attempt (§2.1)."""

DEFAULT_MAX_PARALLEL_SUBAGENTS = 2
"""Default concurrent Sub-agents per group (§2.2)."""

DEFAULT_COMMAND_TIMEOUT_SECONDS = 600.0
"""Default per-command timeout in seconds (§2.1, §11.5)."""

DEFAULT_TRUSTED_COMMENT_MAX_CHARS = 8000
"""Default per-comment cap for Trusted Comments (§2.1, §7.4, ADR 0051)."""

DEFAULT_TRUSTED_COMMENTS_MAX_CHARS = 64000
"""Default aggregate cap for a pinned Trusted Comment set (§2.1, §7.4, ADR 0051)."""

MAX_COMMAND_TIMEOUT_SECONDS = 3600.0
"""Code-owned upper bound for the per-command timeout (§2.1, §11.5)."""

TRACING_KINDS: tuple[str, ...] = ("langsmith",)
"""The admissible `tracing.kind` values (ADR 0047)."""

TRACING_CONTENTS: tuple[str, ...] = ("metadata", "none", "redacted")
"""The admissible `tracing.content` values (ADR 0047, ADR 0048).

`metadata` is the default: structure only, no Attempt content. `none`
is accepted as the original spelling of that same content-free mode.
`redacted` exports Attempt content after the redaction registry has
been applied to the whole record.
"""


# --- Typed shape ---------------------------------------------------------------


@dataclass(frozen=True)
class ModelPrices:
    """A Pinned Model's per-bucket prices in USD per million tokens (§2.1)."""

    input: float = described(
        "input",
        "positive_number",
        required=True,
        description="The input price.",
    )
    output: float = described(
        "output",
        "positive_number",
        required=True,
        description="The output price.",
    )
    cache_read: float = described(
        "cache-read",
        "positive_number",
        required=True,
        description="The cache-read price.",
    )
    cache_write: float = described(
        "cache-write",
        "positive_number",
        required=True,
        description="The cache-write price.",
    )


@dataclass(frozen=True)
class ModelDecl:
    """One `models.<id>` entry: a Pinned Model (§2.1).

    A direct pin names ``provider``; a gateway pin names ``gateway_kind``
    (with the canonical ``gateway_url``, or — resolved at ``run`` startup —
    the ``gateway_url_env`` name it is read from). Every pin — direct or
    gateway — carries its own ``context_window_tokens`` (the Model Context
    Window a request and its response share), ``output_cap_tokens`` and
    ``context_threshold_tokens``. Exactly one of ``provider`` or
    ``gateway_kind`` is ever set, and a gateway pin carries exactly one of
    ``gateway_url`` or ``gateway_url_env``.
    """

    id: str
    provider: str | None = described(
        "provider",
        "custom",
        required=False,
        description="The model provider (direct pins only).",
        schema={"type": "string"},
    )
    model: str = described(
        "model",
        "custom",
        required=True,
        description=(
            "The pinned model id (the gateway's own name on a gateway pin)."
        ),
        schema={"type": "string"},
    )
    endpoint: str = described(
        "endpoint",
        "custom",
        required=True,
        description="The pinned endpoint (part of the pin).",
        schema={"type": "string"},
    )
    effort: str = described(
        "effort",
        "custom",
        required=True,
        description="The pinned effort level.",
        schema={"enum": sorted(EFFORTS)},
    )
    api_key_env: str = described(
        "api-key-env",
        "nonempty_str",
        required=True,
        description="The environment-variable name holding the key.",
    )
    prices: ModelPrices = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "prices-usd-per-mtok",
        "custom",
        required=True,
        description="Per-bucket prices in USD per million tokens.",
    )
    gateway_kind: str | None = described(
        "gateway.kind",
        "custom",
        required=True,
        description="The gateway kind (today only `litellm`).",
        label="'gateway.kind'",
        schema={"type": "string"},
        default=None,
    )
    gateway_url: str | None = described(
        "gateway.url",
        "custom",
        required=False,
        description="The gateway URL (literal `http`/`https`).",
        label="'gateway.url'",
        schema={"type": "string", "minLength": 1},
        default=None,
    )
    gateway_url_env: str | None = described(
        "gateway.url-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the "
            "gateway URL (resolved at `run` startup)."
        ),
        label="'gateway.url-env'",
        default=None,
    )
    output_cap_tokens: int | None = described(
        "output-cap-tokens",
        "positive_int",
        required=True,
        description="The per-request output cap (every pin).",
        default=None,
    )
    context_threshold_tokens: int | None = described(
        "context-threshold-tokens",
        "positive_int",
        required=True,
        description="The context-window threshold (every pin).",
        default=None,
    )
    context_window_tokens: int | None = described(
        "context-window-tokens",
        "positive_int",
        required=True,
        description="The Model Context Window (every pin).",
        default=None,
    )
    max_rounds: int | None = described(
        "max-rounds",
        "int_1_to_cap",
        required=False,
        description=(
            "The round bound for Advisor calls and Sub-agent runs this pin "
            f"answers (default {DEFAULT_MAX_ROUNDS}, at most "
            f"{MAX_ROUNDS_CAP}). A round is one model response plus its tool "
            "results; reaching the bound without a report ends the run "
            "`no-report` / `round-limit`."
        ),
        default=None,
    )


@dataclass(frozen=True)
class TargetRepository:
    """The `target` block: which repository, branch and credential (§2.1)."""

    kind: str = described(
        "kind",
        "custom",
        required=True,
        description="The target kind.",
        label="'target.kind'",
        schema={"enum": ["github"]},
    )
    repository: str = described(
        "repository",
        "nonempty_str",
        required=True,
        description="The `OWNER/REPO` repository.",
        label="'target.repository'",
    )
    base_branch: str = described(
        "base-branch",
        "nonempty_str",
        required=True,
        description="The Base Revision branch.",
        label="'target.base-branch'",
    )
    token_env: str = described(
        "token-env",
        "nonempty_str",
        required=True,
        description="The environment-variable name holding the GitHub token.",
        label="'target.token-env'",
    )
    api_url: str | None = described(
        "api-url",
        "custom",
        required=False,
        description=(
            "The GitHub REST API base URL (for a fake sidecar). "
            "Where both this and 'api-url-env' are absent the public API "
            "is used."
        ),
        label="'target.api-url'",
        schema={"type": "string", "minLength": 1},
        default=None,
    )
    api_url_env: str | None = described(
        "api-url-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the GitHub REST API "
            "base URL (resolved at `run` startup)."
        ),
        label="'target.api-url-env'",
        default=None,
    )
    profile: str | None = described(
        "profile",
        "nonempty_str",
        required=False,
        description=(
            "The instance-supplied Project Profile: a path relative to the "
            "configuration file's directory, resolved like a `prompt:` "
            "locator. Where present it is the Validation Contract's source "
            "and the Target Repository's own profile is never read; where "
            "absent the profile comes from the Target Repository."
        ),
        label="'target.profile'",
        default=None,
    )


@dataclass(frozen=True)
class TargetCodeHost:
    """The ``version: 5`` Code Host block (§2.1, ADR 0038).

    ``github`` carries ``repository`` (``OWNER/REPO``) plus the optional
    ``api-url``/``api-url-env`` pair; ``gitlab`` carries ``repository`` (the
    full namespace/project path, subgroups allowed) plus exactly one of
    ``instance-url``/``instance-url-env``. The two URL families are
    mutually exclusive across kinds.
    """

    kind: str = described(
        "kind",
        "custom",
        required=True,
        description="The Code Host kind.",
        label="'target.code-host.kind'",
        schema={"enum": sorted(TARGET_KINDS)},
    )
    repository: str = described(
        "repository",
        "nonempty_str",
        required=True,
        description="The `OWNER/REPO` repository.",
        label="'target.code-host.repository'",
    )
    token_env: str = described(
        "token-env",
        "nonempty_str",
        required=True,
        description="The environment-variable name holding the Code Host credential.",
        label="'target.code-host.token-env'",
    )
    api_url: str | None = described(
        "api-url",
        "custom",
        required=False,
        description=(
            "The GitHub REST API base URL (for a fake sidecar). "
            "Where both this and 'api-url-env' are absent the public API "
            "is used. GitHub Code Hosts only."
        ),
        label="'target.code-host.api-url'",
        schema={"type": "string", "minLength": 1},
        default=None,
    )
    api_url_env: str | None = described(
        "api-url-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the GitHub REST API "
            "base URL (resolved at `run` startup). GitHub Code Hosts only."
        ),
        label="'target.code-host.api-url-env'",
        default=None,
    )
    instance_url: str | None = described(
        "instance-url",
        "custom",
        required=False,
        description=(
            "The GitLab instance root URL (https, or http only with "
            "'allow-insecure-http'; no userinfo, query or fragment). "
            "GitLab Code Hosts only: exactly one of 'instance-url' or "
            "'instance-url-env' is required."
        ),
        label="'target.code-host.instance-url'",
        schema={"type": "string", "minLength": 1},
        default=None,
    )
    instance_url_env: str | None = described(
        "instance-url-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the GitLab instance "
            "root URL (resolved at `run` startup). GitLab Code Hosts only."
        ),
        label="'target.code-host.instance-url-env'",
        default=None,
    )
    allow_insecure_http: bool | None = described(
        "allow-insecure-http",
        "bool",
        required=False,
        description=(
            "Allow a GitLab instance URL over plain HTTP. The token then "
            "travels in clear text, so this is acceptable only on a "
            "private network with a bot token limited to one project. "
            "With a plain HTTP instance, the Worker refuses API and Git "
            "redirects at startup and during later operations. "
            "GitLab Code Hosts only. Off by default."
        ),
        label="'target.code-host.allow-insecure-http'",
        default=None,
    )


@dataclass(frozen=True)
class TargetTracker:
    """The ``version: 5`` Issue Tracker block (§2.1, ADR 0038).

    ``github`` and ``gitlab`` carry only ``kind`` and share the Code Host
    repository, credential and Agent Identity; ``jira`` pins one Jira Cloud
    project (``site-url``, ``cloud-id``, ``project-key``) plus distinct
    ``email-env`` and ``token-env`` credential references, and pairs only
    with a ``gitlab`` Code Host.
    """

    kind: str = described(
        "kind",
        "custom",
        required=True,
        description="The Issue Tracker kind.",
        label="'target.tracker.kind'",
        schema={"enum": sorted(TRACKER_KINDS)},
    )
    site_url: str | None = described(
        "site-url",
        "custom",
        required=False,
        description=(
            "The Jira Cloud site root URL (https, no userinfo, query or "
            "fragment). Jira trackers only."
        ),
        label="'target.tracker.site-url'",
        schema={"type": "string", "minLength": 1},
        default=None,
    )
    cloud_id: str | None = described(
        "cloud-id",
        "nonempty_str",
        required=False,
        description="The Jira Cloud site id. Jira trackers only.",
        label="'target.tracker.cloud-id'",
        default=None,
    )
    project_key: str | None = described(
        "project-key",
        "nonempty_str",
        required=False,
        description="The pinned Jira project key. Jira trackers only.",
        label="'target.tracker.project-key'",
        default=None,
    )
    email_env: str | None = described(
        "email-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the Jira account email "
            "(Basic authentication). Jira trackers only."
        ),
        label="'target.tracker.email-env'",
        default=None,
    )
    token_env: str | None = described(
        "token-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the Jira API token. "
            "Jira trackers only; must differ from the Code Host token."
        ),
        label="'target.tracker.token-env'",
        default=None,
    )


@dataclass(frozen=True)
class TargetV5:
    """The ``version: 5`` target block (§2.1, ADR 0038)."""

    code_host: TargetCodeHost = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "code-host",
        "custom",
        required=True,
        description="The Code Host binding.",
    )
    base_branch: str = described(
        "base-branch",
        "nonempty_str",
        required=True,
        description="The Base Revision branch.",
        label="'target.base-branch'",
    )
    tracker: TargetTracker | None = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "tracker",
        "custom",
        required=False,
        description=(
            "The Issue Tracker binding. Omitted means issues come from the "
            "Code Host; an explicit `{kind: github}` or `{kind: gitlab}` "
            "tracker (carrying only `kind`) uses the Code Host repository, "
            "token reference and Agent Identity."
        ),
        default=None,
    )
    profile: str | None = described(
        "profile",
        "nonempty_str",
        required=False,
        description=(
            "The instance-supplied Project Profile: a path relative to the "
            "configuration file's directory, resolved like a `prompt:` "
            "locator."
        ),
        label="'target.profile'",
        default=None,
    )

    @property
    def kind(self) -> str:
        """Compat: the Code Host kind, so v4 runtime reads keep working."""
        return self.code_host.kind

    @property
    def repository(self) -> str:
        """Compat: the Code Host repository."""
        return self.code_host.repository

    @property
    def token_env(self) -> str:
        """Compat: the Code Host credential reference."""
        return self.code_host.token_env

    @property
    def api_url(self) -> str | None:
        """Compat: the Code Host literal API base URL."""
        return self.code_host.api_url

    @property
    def api_url_env(self) -> str | None:
        """Compat: the Code Host API base URL env reference."""
        return self.code_host.api_url_env


@dataclass(frozen=True)
class WorkerSettings:
    """The file-level `worker` settings with the §2.1 defaults applied."""

    poll_interval_seconds: float = described(
        "poll-interval-seconds",
        "positive_number",
        required=False,
        description="Idle sleep between selection sweeps.",
        default=DEFAULT_POLL_INTERVAL_SECONDS,
    )
    shutdown_grace_seconds: float = described(
        "shutdown-grace-seconds",
        "positive_number",
        required=False,
        description="SIGTERM grace for the live Attempt.",
        default=DEFAULT_SHUTDOWN_GRACE_SECONDS,
    )
    command_timeout_seconds: float = described(
        "command-timeout-seconds",
        "command_timeout",
        required=False,
        description=(
            "Per-command timeout in seconds: every workspace command "
            "(readiness bootstrap, run-validation, the tests tools and "
            "shell) runs in its own process group with "
            "min(configured, remaining step / pool / reserve time). "
            "Raise it on a slow or shared host where the fixed 600 s bound "
            "times out a correct tree."
        ),
        default=DEFAULT_COMMAND_TIMEOUT_SECONDS,
    )
    trusted_comment_max_chars: int = described(
        "trusted-comment-max-chars",
        "positive_int",
        required=False,
        description=(
            "Per-comment cap, in characters, on one Trusted Comment's "
            "framed text as a declaring step receives it (§7.4; ADR 0051). "
            "A comment over the cap is truncated with an omission marker. "
            "Must not exceed `trusted-comments-max-chars`."
        ),
        default=DEFAULT_TRUSTED_COMMENT_MAX_CHARS,
    )
    trusted_comments_max_chars: int = described(
        "trusted-comments-max-chars",
        "positive_int",
        required=False,
        description=(
            "Aggregate cap, in characters, on a whole pinned Trusted "
            "Comment set as a declaring step receives it (§7.4; ADR 0051). "
            "Where the capped set exceeds it the oldest comments are "
            "dropped whole and an omission line says how many."
        ),
        default=DEFAULT_TRUSTED_COMMENTS_MAX_CHARS,
    )


@dataclass(frozen=True)
class TracingSettings:
    """The optional file-level `tracing` section (ADR 0047, ADR 0048).

    One Attempt Trace per Attempt exported to LangSmith. By default
    (`content: metadata`, or its original spelling `none`) it carries
    no Attempt content; `content: redacted` exports Attempt content
    after the redaction registry has been applied to the whole record.
    The credential is only ever named here (`api-key-env`); an inline
    key is refused. Exactly one of `url` / `url-env` gives the
    LangSmith address.
    """

    kind: str = described(
        "kind",
        "custom",
        required=True,
        description="The tracing export kind. Only `langsmith` exists.",
        label="'tracing.kind'",
        schema={"enum": sorted(TRACING_KINDS)},
    )
    content: str = described(
        "content",
        "custom",
        required=False,
        description=(
            "What Attempt content the export may carry. `metadata` "
            "(the default; `none` is the same content-free mode) "
            "exports structure only: no prompts, responses, tool "
            "arguments, tool results, tool schemas or exception texts "
            "leave the Worker. `redacted` exports prompts, responses, "
            "tool arguments and results, tool schemas and exception "
            "texts after the redaction registry has been applied to "
            "the whole record; that mode sends Target Project source "
            "code to the configured service, and redaction removes "
            "registered secrets only."
        ),
        label="'tracing.content'",
        schema={"enum": sorted(TRACING_CONTENTS)},
        default="metadata",
    )
    api_key_env: str = described(
        "api-key-env",
        "nonempty_str",
        required=True,
        description=(
            "The environment-variable name holding the LangSmith API "
            "key (read once at `run` startup, then cleared). An inline "
            "key is refused."
        ),
        label="'tracing.api-key-env'",
        default="",
    )
    url: str | None = described(
        "url",
        "custom",
        required=False,
        description=(
            "The LangSmith API base URL (http or https, with a host; no "
            "userinfo, query or fragment). Exactly one of `url` and "
            "`url-env` is required."
        ),
        label="'tracing.url'",
        schema={"type": "string", "minLength": 1},
        default=None,
    )
    url_env: str | None = described(
        "url-env",
        "nonempty_str",
        required=False,
        description=(
            "The environment-variable name holding the LangSmith API "
            "base URL (read once at `run` startup, then cleared). "
            "Exactly one of `url` and `url-env` is required."
        ),
        label="'tracing.url-env'",
        default=None,
    )
    project: str = described(
        "project",
        "nonempty_str",
        required=False,
        description=(
            "The LangSmith project name every exported run is posted "
            "under. Defaults to `coding-agent`; set a distinct value "
            "to keep several deployments apart in one LangSmith "
            "workspace."
        ),
        label="'tracing.project'",
        default="coding-agent",
    )


@dataclass(frozen=True)
class InputDecl:
    """A Workflow's input selector (§2.2, §5)."""

    type: str = described(
        "type",
        "custom",
        required=True,
        description="Exactly one input type per Workflow.",
        schema={"enum": sorted(INPUT_TYPES)},
    )
    label: str = described(
        "label",
        "nonempty_str",
        required=True,
        description="The Selection Label.",
        label="'input.label'",
    )
    require_all: tuple[str, ...] = described(
        "require-all",
        "str_list",
        required=False,
        description="Narrowing filter: all of these labels.",
        default=(),
        schema_default=False,
    )
    require_any: tuple[str, ...] = described(
        "require-any",
        "str_list",
        required=False,
        description="Narrowing filter: any of these labels.",
        default=(),
        schema_default=False,
    )
    exclude: tuple[str, ...] = described(
        "exclude",
        "str_list",
        required=False,
        description="Excluded labels.",
        default=(),
        schema_default=False,
    )
    drafts: str | None = described(
        "drafts",
        "custom",
        required=False,
        description="Draft eligibility (pull-request inputs only).",
        schema={"enum": sorted(INPUT_DRAFTS)},
        default=None,
    )
    skip_open_agent_pr: bool | None = described(
        "skip-open-agent-pr",
        "bool",
        required=False,
        description=(
            "Skip an issue with an open agent pull request "
            "(issue inputs only)."
        ),
        default=None,
    )
    description_blockers: bool | None = described(
        "description-blockers",
        "bool",
        required=False,
        description=(
            "Count blockers declared in the issue description "
            "(`Blocked by:` line or `Blocked by` heading) as open "
            "blockers (§5.3; issue inputs on a GitLab tracker only)."
        ),
        default=None,
    )
    relay_label: str | None = described(
        "relay-label",
        "nonempty_str",
        required=False,
        description=(
            "The Relay Label: opts the Workflow in to receive Relays from "
            "other Workflows of the file (issue or pull-request inputs; "
            "only an issue Workflow sends). It has no default."
        ),
        label="'input.relay-label'",
        default=None,
    )
    ci_status: tuple[str, ...] | None = described(
        "ci-status",
        "custom",
        required=False,
        description=(
            "CI Status eligibility (pull-request inputs only, ADR 0040): "
            "the candidate is eligible only when the CI Status of its "
            "Input Head is in this list."
        ),
        schema={"type": "array", "minItems": 1, "items": {"type": "string", "enum": sorted(CI_RESULTS)}},
        default=None,
    )


@dataclass(frozen=True)
class AttemptCeiling:
    """A Workflow's Attempt Ceiling: all four meters, all required (§2.2)."""

    cost_usd: float = described(
        "cost-usd",
        "positive_number",
        required=True,
        description="The `cost-usd` ceiling.",
    )
    effective_tokens: float = described(
        "effective-tokens",
        "positive_number",
        required=True,
        description="The `effective-tokens` ceiling.",
    )
    tool_calls: float = described(
        "tool-calls",
        "positive_number",
        required=True,
        description="The `tool-calls` ceiling.",
    )
    wall_clock_minutes: float = described(
        "wall-clock-minutes",
        "positive_number",
        required=True,
        description="The `wall-clock-minutes` ceiling.",
    )

    def by_meter(self) -> dict[str, float]:
        """The ceiling as meter name to allowance."""
        return {
            "cost-usd": self.cost_usd,
            "effective-tokens": self.effective_tokens,
            "tool-calls": self.tool_calls,
            "wall-clock-minutes": self.wall_clock_minutes,
        }


@dataclass(frozen=True)
class ListType:
    """A `{list: T}` payload field type (§2.4)."""

    item: str


@dataclass(frozen=True)
class EnumType:
    """An `{enum: [...]}` payload field type (§2.4)."""

    values: tuple[str, ...]


FieldType = str | ListType | EnumType
"""A payload field type: a scalar name, `{list: T}` or `{enum: [...]}`."""


@dataclass(frozen=True)
class Instruction:
    """One `instructions` entry: exactly one of `skill` or `prompt` (§9.3)."""

    skill: str | None = None
    prompt: str | None = None


@dataclass(frozen=True)
class InputRef:
    """One declared step input: a reference, optionally optional (§2.5)."""

    reference: str
    optional: bool = False


@dataclass(frozen=True)
class Advisor:
    """A step's `agent.advisor` declaration: its Advisor's prompt and pin (§9).

    `prompt` is the one operator prompt file the Advisor opens with, under
    the §2.8 trust and path rules. `model` names a `models` entry answering
    the Advisor; `None` means the Advisor uses the Workflow's Pinned Model.
    """

    prompt: str = ""
    model: str | None = None


@dataclass(frozen=True)
class Agent:
    """An `agent` executor block (§2.3, §9)."""

    instructions: tuple[Instruction, ...] = ()
    tools: tuple[str, ...] = ()
    inputs: tuple[InputRef, ...] = ()
    results: dict[str, dict[str, FieldType]] = field(default_factory=dict)
    advisor: Advisor | None = None
    """The step's Advisor declaration (§9): present exactly where the step
    declares the `advisor` tool group, else `None`."""


@dataclass(frozen=True)
class RoundHandoffAnnotation:
    """A step-local `round-handoff` annotation on a publishing Route (§8).

    Carried only on an `unfinished` Workflow End Route for `pushed` or
    `no-changes` from a `commit-and-push` step of an issue Workflow. With
    Round Handoff enablement omitted the annotation validates but the Route
    keeps ordinary `unfinished` semantics. The annotation never appears in
    pull-request Workflows or in `defaults.routes`.
    """

    kind: str
    """How the round publishes: `ai-assisted` or `hard`."""

    note: str | None = None
    """The published note reference (`<step>.<result>.<field>`).

    Required for `ai-assisted` (a declared `document` field proven available
    on every path to the publishing step); absent for `hard`.
    """


@dataclass(frozen=True)
class ContextThresholds:
    """An agent step's own Hard Context Threshold policy (§2.3).

    ``hard_tokens`` bounds the step's main conversation: crossing its Hard
    Usable Threshold ends the Step Execution with the
    ``hard-context-threshold`` Step Result. It is validated against the
    code-owned safety margin and request overhead and the Pinned Model's
    output cap and Model Context Window (contract §3).

    ``soft_tokens``, where present, is the step's Soft Context Threshold:
    strictly between the safety margin plus request overhead and
    ``hard_tokens``. Crossing its Soft Usable Threshold without crossing the
    hard one reports ``soft-context-threshold`` onto the step-local
    inheriting Route to the Reserved receiver step.
    """

    hard_tokens: int
    soft_tokens: int | None = None


@dataclass(frozen=True)
class RouteTarget:
    """One Route target: a step id or a `{end: <category>}` Workflow End (§8)."""

    step: str | None = None
    end: str | None = None
    inherit_conversation: bool = False
    """Whether this step Route inherits the source conversation (§8).

    Only ``True`` opts in; scalar step ids, omitted flags and explicit
    ``False`` all mean a fresh entry. Set only on step-local Routes
    between agent steps; end targets never carry it and ``defaults.routes``
    never names it.
    """
    round_handoff: RoundHandoffAnnotation | None = None
    """The step-local Round Handoff annotation, if the Route publishes one.

    Set only on an `unfinished` end target of a `pushed`/`no-changes` Route
    from `commit-and-push`. Step targets and `defaults.routes` never carry
    it; while enablement is omitted it keeps ordinary `unfinished` behavior.
    """


def threshold_results_for_policy(policy: ContextThresholds | None) -> tuple[str, ...]:
    """The threshold Step Results a ``context-thresholds`` policy selects (§3).

    The single spelling of the soft-tokens rule: the hard spelling wherever
    a policy is present, plus the soft spelling where the policy configures
    ``soft-tokens``; no policy selects none. Steps without the policy keep
    both spellings as ordinary business result spellings.
    """
    if policy is None:
        return ()
    if policy.soft_tokens is not None:
        return (HARD_CONTEXT_RESULT, SOFT_CONTEXT_RESULT)
    return (HARD_CONTEXT_RESULT,)


def result_names_for_step(
    agent: Agent | None,
    thresholds: ContextThresholds | None,
    operation: str | None,
    with_requires: tuple[tuple[str, str], ...],
    input_type: str | None,
    with_report_inherited_work: bool = False,
) -> list[str]:
    """Every result name a step can produce: business plus reserved (§3).

    The single implementation the static validator and the workflow-graph
    builder share: an ``agent`` step's declared results, plus the threshold
    spellings wherever the step carries a ``context-thresholds`` policy
    (via :func:`threshold_results_for_policy`); an ``operation`` step's
    catalog results (with the conditional ``stale-head`` and
    ``requirement-unmet`` where they apply, the inherited-work pair
    ``no-changes-with-handoff``/``unavailable-revision`` where the
    ``commit-and-push`` step opts in with ``report-inherited-work``, and
    the ``open-pull-request`` ``unavailable-revision`` always); then the
    runtime-reserved ``error`` and ``limit-exceeded`` every step can
    produce.
    """
    if agent is not None:
        names = list(agent.results)
        names.extend(threshold_results_for_policy(thresholds))
    else:
        spec = OPERATIONS.get(operation or "")
        names = list(spec.business) if spec is not None else []
        if operation == "commit-and-push" and input_type == "pull-request":
            names.append("stale-head")
        if with_requires:
            names.append("requirement-unmet")
        if operation == "commit-and-push" and with_report_inherited_work:
            names.append("no-changes-with-handoff")
            names.append("unavailable-revision")
        if operation == "open-pull-request":
            names.append("unavailable-revision")
    names.extend(RESERVED_RESULTS)
    return names


def default_routes_for_step(
    defaults_routes: dict[str, RouteTarget],
    names: list[str],
) -> dict[str, RouteTarget]:
    """The ``defaults.routes`` entries applying to one step's results (§8.1).

    ``defaults.routes`` names only runtime-reserved results (enforced here as
    well as by validation, so directly-constructed Workflows agree): only
    the entries naming a reserved result the step can itself produce apply;
    the step's own Route for a result always wins over its default.
    """
    return {
        key: target
        for key, target in defaults_routes.items()
        if key in names and key in RESERVED_RESULTS
    }


@dataclass(frozen=True)
class WorkflowStep:
    """One Workflow Step: exactly one executor plus the control keys (§2.3)."""

    id: str
    agent: Agent | None = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "agent",
        "custom",
        required=False,
        description="An `agent` executor block.",
        default=None,
    )
    operation: str | None = described(
        "operation",
        "custom",
        required=False,
        description=(
            "A catalog Runtime Operation "
            f"({', '.join(sorted(OPERATIONS))}). See {GUIDE}."
        ),
        schema={"enum": sorted(OPERATIONS)},
        default=None,
    )
    with_body: str | None = None
    with_draft: bool | None = None
    with_method: str | None = None
    with_requires: tuple[tuple[str, str], ...] = ()
    with_report_inherited_work: bool = False
    max_executions: int = described(
        "max-executions",
        "positive_int",
        required=False,
        description=(
            "The Execution Ceiling (default from `defaults`, else 1). "
            f"See {GUIDE}."
        ),
        default=1,
    )
    limits: dict[str, float] = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "limits",
        "custom",
        required=False,
        description="The Step Allowance (agent steps only).",
        factory=dict,
    )
    reserved: bool = described(
        "reserved",
        "custom",
        required=False,
        description=(
            "A Reserved Step (agent steps only): declares all four meters. "
            f"See {GUIDE}."
        ),
        schema={"type": "boolean"},
        default=False,
    )
    context_thresholds: ContextThresholds | None = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "context-thresholds",
        "custom",
        required=False,
        description=(
            "The step's own Hard Context Threshold policy (agent steps only): "
            "required `hard-tokens`. "
            f"See {GUIDE}."
        ),
        default=None,
    )
    routes: dict[str, RouteTarget] = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "routes",
        "custom",
        required=True,
        description="Routes by result name.",
        factory=dict,
    )

    def result_names(self, input_type: str | None) -> list[str]:
        """Every result name this step can produce (§3).

        The step's business results plus the runtime-reserved pair, via the
        shared :func:`result_names_for_step` implementation.
        """
        return result_names_for_step(
            self.agent,
            self.context_thresholds,
            self.operation,
            self.with_requires,
            input_type,
            self.with_report_inherited_work,
        )


@dataclass(frozen=True)
class RoundHandoffConfig:
    """An issue Workflow's Round Handoff enablement (§8).

    Present only when the Workflow opts into publication and automatic pickup.
    ``pickup_label`` is the resolved Pickup Label (explicit or the default
    ``round-finished``); ``max_automatic_pickups`` is the positive limit fixed
    by the human-authorised Attempt for the series.
    """

    max_automatic_pickups: int = described(
        "round-handoff.max-automatic-pickups",
        "positive_int",
        required=True,
        description=(
            "The positive limit on automatic round pickups per "
            f"human-authorised series. See {GUIDE}."
        ),
        label="'round-handoff.max-automatic-pickups'",
    )
    pickup_label: str = described(
        "round-handoff.pickup-label",
        "nonempty_str",
        required=False,
        description=(
            "The Pickup Label for automatic pickup "
            f"(default `{DEFAULT_ROUND_HANDOFF_PICKUP_LABEL}`). See {GUIDE}."
        ),
        label="'round-handoff.pickup-label'",
        default=DEFAULT_ROUND_HANDOFF_PICKUP_LABEL,
    )


@dataclass(frozen=True)
class CiResumeConfig:
    """A pull-request Workflow's CI Resume enablement (§23, ADR 0041).

    Present only when the Workflow opts into resuming once CI settles on
    its own push. ``max_resumes`` is the Automatic CI Resume Limit fixed
    by the human-authorised Attempt for the series; ``label`` is the
    Resume Label (no default); ``entry`` is the id of the ``read-ci-status``
    or ``read-base-conflict`` step a CI Resume starts at (ADR 0043).
    """

    max_resumes: int = described(
        "ci-resume.max-resumes",
        "positive_int",
        required=True,
        description=(
            "The positive limit on CI Resumes per "
            f"human-authorised series. See {GUIDE}."
        ),
        label="'ci-resume.max-resumes'",
    )
    label: str = described(
        "ci-resume.label",
        "nonempty_str",
        required=True,
        description=(
            "The Resume Label for CI Resume offers "
            f"(no default). See {GUIDE}."
        ),
        label="'ci-resume.label'",
    )
    entry: str = described(
        "ci-resume.entry",
        "custom",
        required=True,
        description=(
            "The id of the `read-ci-status` or `read-base-conflict` step "
            f"a CI Resume starts at. See {GUIDE}."
        ),
        label="'ci-resume.entry'",
        schema={"type": "string", "pattern": ID_PATTERN},
    )


@dataclass(frozen=True)
class Workflow:
    """One `workflows.<id>` entry (§2.2)."""

    id: str
    model: str = described(
        "model",
        "custom",
        required=True,
        description=(
            "The id of one `models` entry: the Attempt's one Pinned Model. "
            f"See {GUIDE}."
        ),
        schema={"type": "string", "pattern": ID_PATTERN},
    )
    input: InputDecl = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "input",
        "custom",
        required=True,
        description="Which Workflow Inputs the Worker selects.",
    )
    ceiling: AttemptCeiling = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "limits",
        "custom",
        required=True,
        description="The Attempt Ceiling: all four meters are required.",
    )
    max_parallel_subagents: int = described(
        "max-parallel-subagents",
        "int_ge_1",
        required=False,
        description=(
            "How many Sub-agents of one group may run at once. "
            f"See {GUIDE}."
        ),
        default=DEFAULT_MAX_PARALLEL_SUBAGENTS,
    )
    outcomes: dict[str, tuple[str, ...]] = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "outcomes",
        "custom",
        required=False,
        description="End labels per Terminal Outcome.",
        factory=dict,
    )
    relays: dict[str, str] = field(default_factory=dict)
    """Outcome → receiving Workflow id for each ``outcomes.<o>.relay`` (§22)."""
    relay_max_rounds: dict[str, int] = field(default_factory=dict)
    """Outcome → declared Relay bound for each ``relay.max-rounds`` (§22)."""
    relay_notes: dict[str, str] = field(default_factory=dict)
    """Outcome → ``document`` reference carried by that Relay (§22).

    One ``<step>.<result>.<field>`` reference per outcome whose ``relay``
    mapping declares ``note``; only a `pull-request` sender may declare
    one (#895)."""
    start: str = described(
        "start",
        "custom",
        required=True,
        description=f"The id of the first step. See {GUIDE}.",
        schema={"type": "string", "pattern": ID_PATTERN},
        default="",
    )
    defaults_max_executions: int = described(
        "defaults.max-executions",
        "positive_int",
        required=False,
        description="The default Execution Ceiling.",
        default=1,
    )
    defaults_routes: dict[str, RouteTarget] = field(default_factory=dict)
    round_handoff: RoundHandoffConfig | None = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "round-handoff",
        "custom",
        required=False,
        description=(
            "Round Handoff enablement for an issue Workflow: publication and "
            "automatic pickup under a Pickup Label with a positive pickup "
            f"limit. Omitted disables both. See {GUIDE}."
        ),
        default=None,
    )
    ci_exclude: tuple[str, ...] = described(
        "ci",
        "custom",
        required=False,
        description=(
            "CI Status selection shared by the `ci-status` filter and the "
            "`read-ci-status` operation (pull-request inputs only, ADR 0040): "
            "check names excluded from the CI Status judgement."
        ),
        default=(),
    )
    ci_resume: CiResumeConfig | None = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "ci-resume",
        "custom",
        required=False,
        description=(
            "CI Resume enablement for a pull-request Workflow: resume once "
            "CI settles on its own push under a Resume Label with a positive "
            f"resume limit. Omitted disables both. See {GUIDE}."
        ),
        default=None,
    )
    steps: dict[str, WorkflowStep] = described(  # noqa: RUF009 -- described() returns dataclasses.field(); the descriptor is per-class by design
        "steps",
        "custom",
        required=True,
        description="A map from step id to step.",
        factory=dict,
    )

    @property
    def referenced_pins(self) -> tuple[str, ...]:
        """The ids of every pin this Workflow references, in assertion order.

        Contract: ``docs/contract/step-workflow-runtime-contract.md`` §4.1
        (the Provider Capability Assertion runs for every distinct pin the
        selected Workflow references). The single source the startup
        sequence and the Advisor slice use: the Workflow's own pin first,
        then any other referenced pin by id. Each step's Advisor pin joins
        the set where it names one; a step without an Advisor, or one whose
        Advisor uses the Pinned Model, references no other pin.
        """
        extra: list[str] = []
        for step in self.steps.values():
            if step.agent is not None and step.agent.advisor is not None:
                pin = step.agent.advisor.model
                if pin is not None and pin != self.model and pin not in extra:
                    extra.append(pin)
        return (self.model, *sorted(extra))

    @property
    def needs_validation_contract(self) -> bool:
        """Whether an Attempt of this Workflow needs a Validation Contract.

        True iff any agent step declares the ``tests`` tool group, or any
        operation step is ``check-readiness`` or ``run-validation``. Nothing
        else makes it true: ``shell``, ``subagents``, ``advisor``,
        ``commit-and-push``, ``update-from-base`` and the publishing
        operations never bind against the contract. Startup, the Attempt's
        start and ``config validate`` all read this one property, so a
        Workflow that never validates runs without a Project Profile.
        """
        for step in self.steps.values():
            if step.operation in ("check-readiness", "run-validation"):
                return True
            if step.agent is not None and "tests" in step.agent.tools:
                return True
        return False

    def result_names(self, step_id: str) -> list[str]:
        """Every result name one step can produce: business plus reserved (§3).

        The single implementation the static validator and the
        workflow-graph builder share, via :func:`result_names_for_step`.
        """
        step = self.steps[step_id]
        return step.result_names(self.input.type)

    def effective_routes(self, step_id: str) -> dict[str, RouteTarget]:
        """The step's Routes after applying ``defaults.routes`` (§8.1).

        The single implementation the static validator and the
        workflow-graph builder share: the step's own Route wins over the
        default, and ``defaults.routes`` entries naming no result of the step
        never apply.
        """
        step = self.steps[step_id]
        merged = default_routes_for_step(
            self.defaults_routes, self.result_names(step_id)
        )
        merged.update(step.routes)
        return merged



# --- `skills` declaration (`version: 4`) -------------------------------------

@dataclass(frozen=True)
class SkillBundleRequirement:
    """One ``skills`` entry: where its members come from (§2.1, SKV3-02).

    ``source`` is the normalised installer Source Identity (always the
    ``git+https://`` spelling): both spellings of one URL normalise to it,
    and there is no equivalence by redirect, ``.git`` suffix or case.
    ``include`` names the exact member skills (case, spaces and underscores
    preserved — never trimmed, folded or matched against a Workflow-id
    regex). ``ref`` pins the entry (a branch, tag or commit); ``None`` floats
    on the source's default.
    """

    source: str = described(
        "source",
        "nonempty_str",
        required=True,
        description=(
            "The skill source: an HTTPS Git URL in `https://` or "
            "`git+https://` spelling."
        ),
    )
    include: tuple[str, ...] = described(
        "include",
        "custom",
        required=True,
        description=(
            "The source's exact member skill names (case, spaces and "
            "underscores preserved)."
        ),
        schema={
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "string",
                "minLength": 1,
                "description": "One exact member skill name.",
            },
        },
    )
    ref: str | None = described(
        "ref",
        "nonempty_str",
        required=False,
        description=(
            "The entry's pin (a branch, tag or commit); absent floats on "
            "the source's default."
        ),
        default=None,
    )


@dataclass(frozen=True)
class WorkflowConfiguration:
    """A validated Workflow Configuration file (§2.1–§2.3).

    Structural shape only at the type level; reference, trust, environment
    and graph checks live in `coding_agent.workflow._checks` and run
    before one of these is returned. A missing ``skills`` field and
    ``skills: []`` both mean an empty Skill Bundle: there is no implicit
    four-skill default (SKV3-04, static part).
    """

    version: int
    target: TargetRepository | TargetV5
    models: dict[str, ModelDecl]
    worker: WorkerSettings
    workflows: dict[str, Workflow]
    skills: tuple[SkillBundleRequirement, ...]
    source: Path
    tracing: TracingSettings | None = None
    """The optional `tracing` section; absent in files that predate it.

    Absent means no export and no change to any pinned digest (ADR
    0047); present, its non-secret fields are pinned in the Effective
    Configuration without the key.
    """


def skill_membership(config: WorkflowConfiguration) -> dict[str, tuple[str, str | None]]:
    """The normalised membership: exact skill name -> (source, ref).

    This is what static ``instructions`` and on-demand availability consume:
    the exact declared name maps to its source entry's normalised Source
    Identity and optional ref. Names are exact strings — lookup never trims,
    folds or pattern-matches them.
    """
    membership: dict[str, tuple[str, str | None]] = {}
    for entry in config.skills:
        for name in entry.include:
            membership[name] = (entry.source, entry.ref)
    return membership


def normalize_skill_source(raw: str) -> str:
    """Normalise a ``skills`` entry's ``source`` to its Source Identity.

    Accepts HTTPS Git only, in the ``https://`` or ``git+https://`` spelling;
    the normalised form always carries the ``git+`` prefix (the installer's
    Source Identity). Anything else — SSH, local directories, other schemes —
    and any user-info, query or fragment component is refused with
    ``ValueError``.

    Static and offline: no subprocess runs and nothing is logged. Diagnostics
    never echo the raw value, so a credential-bearing component (user-info)
    cannot leak through an error message.
    """
    from urllib.parse import urlsplit

    if not isinstance(raw, str) or not raw:
        raise ValueError("skill source must be a non-empty string")
    if raw.startswith("git+https://"):
        https_part = raw[len("git+") :]
    elif raw.startswith("https://"):
        https_part = raw
    else:
        raise ValueError(
            "skill source must use 'https://' or 'git+https://' (HTTPS Git only)"
        )
    # Presence, not truthiness: an empty but present component
    # (`https://host/repo?`, `https://host/repo#`, `https://@host/repo`)
    # is still a query, fragment or user-info component (SKV3-03).
    if "#" in https_part:
        raise ValueError("skill source must not include a fragment component")
    if "?" in https_part:
        raise ValueError("skill source must not include a query component")
    try:
        parts = urlsplit(https_part)
    except ValueError as exc:
        raise ValueError("skill source does not parse") from exc
    if "@" in parts.netloc:
        raise ValueError("skill source must not include userinfo")
    host = parts.hostname or ""
    if not host:
        raise ValueError("skill source must include a host")
    if parts.path in ("", "/"):
        raise ValueError("skill source must include a repository path")
    return f"git+{https_part}"
