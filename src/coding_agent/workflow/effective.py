"""The Attempt's Effective Configuration: the full record pinned at Claim.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.10 (the
Attempt records its Effective Configuration in full: the canonical compiled
Workflow, the file-level settings, every operator prompt file's bytes, every
available Skill Bundle member's provenance, inventory and selected review,
the exact activation deliveries with their framing version, and the Pinned
Model with its price table, context window and output cap — one SHA-256
digest covers all of it; environment-variable values are never part of it
except the resolved gateway URL, which is not a secret and carries no
userinfo by rule) and §16 (recovery uses pinned values only).

Matrix row ids: CFG-41, CFG-42, SKV3-26, SKV3-27.

The record shape is ``version: 4`` (separate from Workflow Configuration
``version: 4``). Its identity core has the sections ``workflow``, ``file``,
``prompts``, ``skill_bundle``, ``activations`` and ``pinned_model`` — plus
an optional ``advisor_pins`` section where a step's Advisor answers on
another pin, each entry that pin's full record — and covers every available
member — not just the statically named skills' texts. Canonical in the
activation and identity resolution (issue #376).

Strict vs tolerant reads: :func:`is_full_effective_configuration` and
:func:`require_full_effective_configuration` are the strict gate — ``True``
only for the full current-version shape, and recovery refuses anything
else. Every other reader in this module (the "Typed record reads" section
below) is independently tolerant: each takes the record itself
(``Mapping | None``), walks it defensively, applies the legacy-shape rules
(``ceiling`` vs older ``limits``, ``effective_tokens`` vs older ``tokens``,
older ``max_parallel_subagents`` placement) and returns a best-effort
value, so display and operator code keeps reading records written by older
releases (ADR 0017). No code outside this module walks ``workflow.*``,
``pinned_model.*``, ``project_profile`` or ``round_handoff`` keys directly.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from coding_agent.skillbundle.deployment import VerifiedRunInputs

from coding_agent.provider.config import PinPolicy, policy_for_pin
from coding_agent.provider.pinned_model import (
    MAX_ROUNDS_CAP,
    PinnedModel,
)
from coding_agent.provider.price_table import TokenPrices
from coding_agent.skillbundle.activation import ActivationRegistry
from coding_agent.skillbundle.member_identity import (
    BundleMember as BundleMember,  # noqa: PLC0414 -- re-exported for tests.support.effective_config
)
from coding_agent.skillbundle.member_identity import (
    InventoryFile as InventoryFile,  # noqa: PLC0414 -- re-exported for tests.support.effective_config
)
from coding_agent.skillbundle.member_identity import (
    MemberOverlay as MemberOverlay,  # noqa: PLC0414 -- re-exported for tests.test_effective_configuration_v2
)
from coding_agent.skillbundle.policy import PolicyReview
from coding_agent.workflow.schema import (
    Agent,
    EnumType,
    FieldType,
    Instruction,
    ListType,
    Workflow,
    WorkflowConfiguration,
    WorkflowStep,
)

EFFECTIVE_CONFIGURATION_VERSION = 4
"""The shape version of the pinned Effective Configuration record (CFG-41).

``version: 4`` (separate from Workflow Configuration ``version: 4``) covers
every available Skill Bundle member — provenance, inventory, selected
review and exact activation delivery — not just the static skills' texts.
Startup recovery refuses an unfinished Attempt whose record carries another
version instead of guessing (CFG-42).
"""

TOP_LEVEL_KEYS: tuple[str, ...] = (
    "version",
    "workflow",
    "file",
    "prompts",
    "skill_bundle",
    "activations",
    "pinned_model",
)
"""Every top-level key a full Effective Configuration record carries."""

BINDING_ROLES: tuple[str, ...] = ("tracker", "code_host")
"""The two verified bindings a ``version: 5`` record pins (ADR 0038)."""

BINDING_FIELDS: tuple[str, ...] = (
    "provider",
    "endpoint",
    "repository",
    "repository_id",
    "owner_id",
    "account_id",
    "account_login",
    "base_branch",
    "token_env",
    "write_address",
)
"""Every field one verified binding carries in the digested identity core."""

BINDING_OPTIONAL_FIELDS: tuple[str, ...] = ("allow_insecure_http",)
"""Optional binding fields, present only where the option is set (#941).

Records pinned before the plain HTTP option carry none of these keys, so
their digests are unchanged. Where configured, the boolean is recorded on
the GitLab Code Host binding (both roles of the GitLab-only arrangement,
which share the one instance).
"""


class PinnedConfigurationRefused(Exception):
    """An unfinished Attempt's pinned record cannot be recovered from (§16).

    Raised where the record is missing, unreadable or lacks the full
    CFG-41 shape — for example an Attempt opened by a build with the
    minimal record. The caller turns this into a startup refusal naming
    the Attempt (CFG-42); recovery never guesses from the current
    configuration.
    """


def skill_names_for_workflow(workflow: Workflow) -> list[str]:
    """Every skill a Workflow's steps name statically, in first-use order."""
    names: list[str] = []
    for step in workflow.steps.values():
        if step.agent is None:
            continue
        for instruction in step.agent.instructions:
            if instruction.skill is not None and instruction.skill not in names:
                names.append(instruction.skill)
    return names


def skill_texts_from_registry(
    registry: ActivationRegistry, names: list[str]
) -> dict[str, str]:
    """The activation text of every statically named skill, verbatim.

    Reads from the Worker's startup activation snapshot, so a skill owning
    Companion Files pins those too, and no skill file is read again. A name
    the registry does not hold raises ``OSError``; the caller turns that
    into a startup refusal before any Attempt opens.
    """
    try:
        return {name: registry.bodies[name] for name in names}
    except KeyError as exc:
        raise OSError(f"skill {exc.args[0]!r} is not in the activation registry") from exc


def dumps_effective_canonical(value: object) -> bytes:
    """Encode the identity core as canonical JSON bytes (SKV3-26/27).

    Sorted keys, compact separators, ``ensure_ascii=True``,
    ``allow_nan=False``, UTF-8 with no BOM and no trailing newline. Model
    numbers stay numbers (finite floats allowed for the price table;
    non-finite values refuse via ``allow_nan=False``).
    """
    text = json.dumps(
        value,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return text.encode("utf-8")


def sha256_effective_core(core: Mapping[str, object]) -> str:
    """SHA-256 of the canonical identity core bytes (the digest)."""
    return hashlib.sha256(dumps_effective_canonical(core)).hexdigest()


def _field_type_record(field_type: FieldType) -> object:
    """The canonical record of one Step Result payload field type."""
    if isinstance(field_type, ListType):
        return {"list": field_type.item}
    if isinstance(field_type, EnumType):
        return {"enum": list(field_type.values)}
    return str(field_type)


def _instruction_record(instruction: Instruction) -> dict[str, object]:
    """The canonical record of one ``instructions`` entry."""
    return {"skill": instruction.skill, "prompt": instruction.prompt}


def _advisor_record(advisor: object) -> dict[str, object] | None:
    """The canonical record of one step's ``agent.advisor`` declaration, if any.

    ``None`` where the step declares no Advisor: steps without one record
    byte-identical bytes without the key. Where present it carries the one
    operator prompt locator and the ``models`` id answering the Advisor —
    ``None`` where the Advisor uses the Workflow's Pinned Model.
    """
    from coding_agent.workflow.schema import Advisor as _Advisor

    if advisor is None:
        return None
    assert isinstance(advisor, _Advisor)
    return {"prompt": advisor.prompt, "model": advisor.model}


def _agent_record(agent: Agent) -> dict[str, object]:
    """The canonical record of one ``agent`` executor block."""
    record: dict[str, object] = {
        "instructions": [_instruction_record(item) for item in agent.instructions],
        "tools": list(agent.tools),
        "inputs": [
            {"reference": item.reference, "optional": item.optional}
            for item in agent.inputs
        ],
        "results": {
            name: {
                field: _field_type_record(field_type)
                for field, field_type in sorted(schema.items())
            }
            for name, schema in sorted(agent.results.items())
        },
    }
    advisor = _advisor_record(agent.advisor)
    if advisor is not None:
        record["advisor"] = advisor
    return record


def _step_record(step: WorkflowStep) -> dict[str, object]:
    """The canonical record of one Workflow Step.

    ``context_thresholds`` rides only on steps that configure the policy —
    legacy steps record byte-identical bytes without it — as ``hard_tokens``.
    """

    def _route_record(target: object) -> dict[str, object]:
        from coding_agent.workflow.schema import RouteTarget as _RouteTarget

        assert isinstance(target, _RouteTarget)
        if target.step is not None:
            route: dict[str, object] = {"step": target.step}
            if target.inherit_conversation:
                route["inherit_conversation"] = True
            return route
        end_record: dict[str, object] = {"end": target.end}
        if target.round_handoff is not None:
            annotation: dict[str, object] = {"kind": target.round_handoff.kind}
            if target.round_handoff.note is not None:
                annotation["note"] = target.round_handoff.note
            end_record["round_handoff"] = annotation
        return end_record

    record: dict[str, object] = {
        "id": step.id,
        "agent": _agent_record(step.agent) if step.agent is not None else None,
        "operation": step.operation,
        "with_body": step.with_body,
        "with_draft": step.with_draft,
        "with_method": step.with_method,
        "with_requires": [list(pair) for pair in step.with_requires],
        "max_executions": step.max_executions,
        "limits": dict(sorted(step.limits.items())),
        "reserved": step.reserved,
        "context_thresholds": _thresholds_record(step),
        "routes": {
            result: _route_record(target)
            for result, target in sorted(step.routes.items())
        },
    }
    if record["context_thresholds"] is None:
        del record["context_thresholds"]
    return record


def _thresholds_record(step: WorkflowStep) -> dict[str, object] | None:
    """The canonical record of one step's Hard Context Threshold policy, if any."""
    policy = step.context_thresholds
    if policy is None:
        return None
    if policy.soft_tokens is not None:
        return {"hard_tokens": policy.hard_tokens, "soft_tokens": policy.soft_tokens}
    return {"hard_tokens": policy.hard_tokens}


def _workflow_record(
    workflow: Workflow, config: WorkflowConfiguration
) -> dict[str, object]:
    """The canonical record of the compiled Workflow (§2.2, §2.10).

    ``round_handoff`` rides only on Workflows that enable Round Handoff —
    legacy Workflows record byte-identical bytes without it — as the resolved
    ``pickup_label`` (explicit or the ``round-finished`` default) and the
    integer ``max_automatic_pickups`` limit.
    """
    record: dict[str, object] = {
        "id": workflow.id,
        "model": workflow.model,
        "input": {
            "type": workflow.input.type,
            "label": workflow.input.label,
            "require_all": list(workflow.input.require_all),
            "require_any": list(workflow.input.require_any),
            "exclude": list(workflow.input.exclude),
            "drafts": workflow.input.drafts,
            "skip_open_agent_pr": workflow.input.skip_open_agent_pr,
        },
        "ceiling": {
            "cost_usd": workflow.ceiling.cost_usd,
            "effective_tokens": workflow.ceiling.effective_tokens,
            "tool_calls": workflow.ceiling.tool_calls,
            "wall_clock_minutes": workflow.ceiling.wall_clock_minutes,
        },
        "max_parallel_subagents": workflow.max_parallel_subagents,
        "outcomes": {
            outcome: list(labels)
            for outcome, labels in sorted(workflow.outcomes.items())
        },
        "start": workflow.start,
        "defaults_max_executions": workflow.defaults_max_executions,
        "defaults_routes": {
            result: ({"step": target.step} if target.step is not None else {"end": target.end})
            for result, target in sorted(workflow.defaults_routes.items())
        },
        "steps": {
            step_id: _step_record(step)
            for step_id, step in sorted(workflow.steps.items())
        },
    }
    if workflow.round_handoff is not None:
        record["round_handoff"] = {
            "pickup_label": workflow.round_handoff.pickup_label,
            "max_automatic_pickups": workflow.round_handoff.max_automatic_pickups,
        }
    # CI keys ride only where declared, so Workflows without CI Status
    # record byte-identical bytes (ADR 0040).
    if workflow.input.ci_status is not None:
        assert isinstance(record["input"], dict)
        record["input"]["ci_status"] = list(workflow.input.ci_status)
    if workflow.input.description_blockers is True:
        # Declared-only, like ``ci_status``: Workflows that never declare
        # the setting record byte-identical bytes (ADR 0040 pattern).
        # Absent and explicit ``false`` are the same behaviour (§5.3), so
        # they record the same bytes too (#967): only ``true`` rides.
        assert isinstance(record["input"], dict)
        record["input"]["description_blockers"] = True
    if workflow.ci_exclude:
        record["ci"] = {"exclude": list(workflow.ci_exclude)}
    # CI Resume rides only where declared, so Workflows without it record
    # byte-identical bytes (§23, ADR 0041).
    if workflow.ci_resume is not None:
        record["ci_resume"] = {
            "label": workflow.ci_resume.label,
            "max_resumes": workflow.ci_resume.max_resumes,
            "entry": workflow.ci_resume.entry,
        }
    # Relay keys ride only where declared, so Workflows without a Relay
    # record byte-identical bytes (§22).
    if workflow.input.relay_label is not None:
        assert isinstance(record["input"], dict)
        record["input"]["relay_label"] = workflow.input.relay_label
    if workflow.relays and config is not None and all(
        target in config.workflows for target in workflow.relays.values()
    ):
        # Each entry names the receiving Workflow, its Relay Label and its
        # input type, so the terminal writes apply the receiver's label
        # from the pinned record and route a pull-request Relay to the
        # delivery pull request.
        record["relays"] = {
            outcome: {
                "workflow": target,
                "label": config.workflows[target].input.relay_label,
                "input_type": config.workflows[target].input.type,
                **(
                    {"max_rounds": workflow.relay_max_rounds[outcome]}
                    if outcome in workflow.relay_max_rounds
                    else {}
                ),
                **(
                    {"note": workflow.relay_notes[outcome]}
                    if outcome in workflow.relay_notes
                    else {}
                ),
            }
            for outcome, target in sorted(workflow.relays.items())
        }
    if config is not None and workflow.input.relay_label is not None:
        sources: dict[str, list[str]] = {}
        for source_id, source in sorted(config.workflows.items()):
            outcomes = sorted(
                outcome
                for outcome, target in source.relays.items()
                if target == workflow.id
            )
            if outcomes:
                sources[source_id] = outcomes
        if sources:
            record["relay_sources"] = sources
        bounds: dict[str, dict[str, int]] = {}
        for source_id, source in sorted(config.workflows.items()):
            declared = {
                outcome: source.relay_max_rounds[outcome]
                for outcome, target in sorted(source.relays.items())
                if target == workflow.id and outcome in source.relay_max_rounds
            }
            if declared:
                bounds[source_id] = declared
        if bounds:
            record["relay_round_bounds"] = bounds
    return record


def probe_effective_configuration(
    workflow: Workflow, config: WorkflowConfiguration
) -> dict[str, object]:
    """The Effective Configuration a read-only Probe reasons under (§22, §23).

    The same ``workflow`` section the pinned record would carry — the Relay
    ``relay_sources`` derived from every Workflow's ``relays`` edges and the
    CI Resume ``ci_resume`` enablement — derived from the validated Workflow
    Configuration, without the content-pinned blobs (prompts, Skill Bundle,
    activations, pin, prices) a Probe never reads. A Probe pins nothing and
    archives nothing; the guards that vouch the Relay and CI Resume
    declarations read only this section, so the Probe and the running
    Worker agree.
    """
    return {"workflow": _workflow_record(workflow, config)}


def _requirements_record(config: WorkflowConfiguration) -> list[dict[str, object]]:
    """The normalized configuration-wide Skill Bundle Requirements (§2.10).

    Declaration order is preserved: it is the operator's stated intent the
    preparation binds. A ``version: 2``-shaped config carries none.
    """
    entries: list[dict[str, object]] = []
    for entry in getattr(config, "skills", ()):
        record: dict[str, object] = {
            "sourceIdentity": entry.source,
            "include": list(entry.include),
        }
        if entry.ref is not None:
            record["ref"] = entry.ref
        entries.append(record)
    return entries


def _file_record(config: WorkflowConfiguration, workflow: Workflow) -> dict[str, object]:
    """The canonical record of the file-level settings (§2.1, §2.10).

    Environment-variable names appear here; their values never do. The
    normalized configuration-wide Skill Bundle Requirements ride here, so
    a membership or revision-constraint change moves the digest while
    absolute roots, image tags and producer versions stay out of it.
    """
    target_record: dict[str, object] = {
        "kind": config.target.kind,
        "repository": config.target.repository,
        "base_branch": config.target.base_branch,
        "token_env": config.target.token_env,
    }
    if config.target.api_url is not None:
        target_record["api_url"] = config.target.api_url
    if config.target.api_url_env is not None:
        target_record["api_url_env"] = config.target.api_url_env
    record: dict[str, object] = {
        "target": target_record,
        "model": workflow.model,
        "worker": {
            "poll_interval_seconds": config.worker.poll_interval_seconds,
            "shutdown_grace_seconds": config.worker.shutdown_grace_seconds,
            "command_timeout_seconds": config.worker.command_timeout_seconds,
            "trusted_comment_max_chars": config.worker.trusted_comment_max_chars,
            "trusted_comments_max_chars": config.worker.trusted_comments_max_chars,
        },
        "skills": _requirements_record(config),
    }
    if config.tracing is not None:
        # ADR 0047: pinned without the key (only its env-var name); the
        # section's absence keeps every existing digest unchanged.
        tracing_record: dict[str, object] = {
            "kind": config.tracing.kind,
            "content": config.tracing.content,
            "api_key_env": config.tracing.api_key_env,
            "project": config.tracing.project,
        }
        if config.tracing.url is not None:
            tracing_record["url"] = config.tracing.url
        if config.tracing.url_env is not None:
            tracing_record["url_env"] = config.tracing.url_env
        record["tracing"] = tracing_record
    return record


def _prompts_record(prompt_texts: Mapping[str, str]) -> dict[str, object]:
    """The canonical prompts section: digest and size per locator (SKV3-26).

    Keyed by the exact configured reference; the digest is over the raw
    UTF-8 bytes (re-encoded from the strictly decoded startup text, which
    round-trips), so a prompt byte change moves the digest. Blob bytes
    themselves live digest-addressed in the Attempt Archive.
    """
    record: dict[str, object] = {}
    for locator in sorted(prompt_texts.keys()):
        raw = prompt_texts[locator].encode("utf-8")
        record[locator] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        }
    return record


def _review_record(review: PolicyReview) -> dict[str, object]:
    """The canonical selected policy review, order preserved (SKV3-26).

    ``files`` and ``references`` keep policy order: companion order and
    notice order changes move the digest. Inventory digests of
    ``not-delivered`` files are pinned here.
    """
    return {
        "sourceIdentity": review.source_identity,
        "name": review.name,
        "skillSha256": review.skill_sha256,
        "requires": list(review.requires),
        "files": [
            {
                "path": item.path,
                "sha256": item.sha256,
                "executable": item.executable,
                "disposition": item.disposition,
                "reason": item.reason,
            }
            for item in review.files
        ],
        "references": [
            {
                "origin": item.origin,
                "text": item.text,
                "classification": item.classification,
                "target": item.target,
                "reason": item.reason,
                "notice": item.notice,
            }
            for item in review.references
        ],
        "reason": review.reason,
    }


def _member_record(member: BundleMember) -> dict[str, object]:
    """The canonical record of one available member (SKV3-26).

    Inventory is sorted by UTF-8 path bytes (a set); overlays keep their
    recorded order. Verification mode, producer versions, absolute paths,
    image tags, timestamps, unused reviews and unrelated artifacts are
    never part of it.
    """
    files = sorted(member.files, key=lambda item: item.path.encode("utf-8"))
    return {
        "sourceIdentity": member.source_identity,
        "resolvedCommit": member.resolved_commit,
        "declaredRef": member.declared_ref,
        "relativeSourcePath": member.relative_source_path,
        "storeRelativePath": member.store_relative_path,
        "files": [
            {"path": item.path, "sha256": item.sha256, "executable": item.executable}
            for item in files
        ],
        "overlays": [
            {"id": item.id, "version": item.version, "paths": list(item.paths)}
            for item in member.overlays
        ],
        "review": _review_record(member.review),
    }


def _skill_bundle_record(members: Sequence[BundleMember]) -> dict[str, object]:
    """The canonical skill-bundle section: every available member (SKV3-26)."""
    return {
        "members": {
            member.name: _member_record(member) for member in sorted(members, key=lambda m: m.name)
        }
    }


def _activations_record(
    deliveries: Mapping[str, str], framing_version: int
) -> dict[str, object]:
    """The canonical activations section (SKV3-26).

    Per member: the operator-authored framing version plus the exact
    delivery's size and SHA-256. Component order, companion bytes and
    notices change the delivery digest, so framing and ordering stay
    accounted for without archiving upstream bytes in the core.
    """
    record: dict[str, object] = {}
    for name in sorted(deliveries.keys()):
        raw = deliveries[name].encode("utf-8")
        record[name] = {
            "framing_version": framing_version,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        }
    return record


def _pinned_model_record(
    pin: PinnedModel,
    prices: TokenPrices,
    policy: PinPolicy,
    api_key_env: str,
    gateway_url_source: str | None = None,
) -> dict[str, object]:
    """The canonical record of the Attempt's Pinned Model (§2.1, §2.10).

    Direct and gateway pins alike record their identity, their price table
    and their resolved per-pin policy: the Model Context Window, the output
    cap and the full context-window config. Every pin keeps its full
    identity (provider or gateway kind, canonical URL, model, endpoint,
    effort, window, output cap, threshold). Only the ``api_key_env`` name
    is recorded, never its value.

    ``gateway_url_source`` (``env:<NAME>``) is recorded only for a pin whose
    address came from the environment at startup: a literal pin's record is
    byte-identical to the shape without it, and the digest covers the
    resolved URL either way. The resolved gateway URL is the single
    exception to "environment-variable values are never part of it"
    (§2.10): it is not a secret and carries no userinfo by rule.
    """
    context_window = policy.context_window
    record: dict[str, object] = {
        "key": pin.key,
        "provider": pin.provider,
        "gateway_kind": pin.provider if pin.is_gateway else None,
        "gateway_url": pin.gateway_url,
        "model": pin.model,
        "endpoint": pin.endpoint,
        "effort": pin.effort,
        "max_rounds": pin.max_rounds,
        "api_key_env": api_key_env,
        "prices": {
            "input": prices.input,
            "output": prices.output,
            "cache_read": prices.cache_read,
            "cache_write": prices.cache_write,
        },
        "model_context_window_tokens": policy.model_context_window_tokens,
        "output_cap_tokens": policy.output_cap,
        "context_threshold_tokens": (
            context_window.threshold_tokens if context_window is not None else None
        ),
        "context_window": (
            {
                "threshold_tokens": context_window.threshold_tokens,
                "safety_margin_tokens": context_window.safety_margin_tokens,
                "request_overhead_tokens": context_window.request_overhead_tokens,
            }
            if context_window is not None
            else None
        ),
    }
    if gateway_url_source is not None:
        record["gateway_url_source"] = gateway_url_source
    return record


def prompt_texts_from_run_inputs(
    run_inputs: VerifiedRunInputs, workflow: Workflow
) -> dict[str, str]:
    """The selected Workflow's prompt texts decoded from the verified bytes.

    Run verification hashed every prompt locator's raw bytes in a single
    read; the selected Workflow's texts are those bytes decoded as UTF-8
    strictly. A locator the verification never saw, or bytes that no
    longer decode, cannot happen for a verified value and propagate as an
    error instead of refusing: verification already refused those cases.
    """
    texts: dict[str, str] = {}
    for step in workflow.steps.values():
        if step.agent is None:
            continue
        for instruction in step.agent.instructions:
            locator = instruction.prompt
            if locator is None or locator in texts:
                continue
            texts[locator] = run_inputs.prompt_raws[locator].decode("utf-8")
        advisor = step.agent.advisor
        if advisor is not None and advisor.prompt not in texts:
            texts[advisor.prompt] = run_inputs.prompt_raws[advisor.prompt].decode(
                "utf-8"
            )
    return texts


def build_effective_configuration(
    run_inputs: VerifiedRunInputs,
    *,
    workflow: Workflow,
    pin: PinnedModel,
    prices: TokenPrices,
    advisor_pins: Mapping[str, PinnedModel] | None = None,
    advisor_prices: Mapping[str, TokenPrices] | None = None,
    bindings: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """The full Effective Configuration record the Claim pins (§2.10, CFG-41).

    Built from the verified run inputs plus the pin: the validated
    configuration, the selected Workflow's prompt texts decoded from the
    verified prompt bytes, every available Skill Bundle member's
    provenance, inventory and selected review, the exact activation
    deliveries with their framing version, and :func:`policy_for_pin` for
    the pin. The pin policy, the API-key env name and the gateway URL
    source are derived inside from the pin and the configuration, so the
    only real inputs are the run inputs, the selected Workflow, the Pinned
    Model and the prices. A change to any of them — including a code-owned
    table entry for a direct pin — changes the record, and so the one
    SHA-256 digest the Run Ledger stores beside it.

    Raises ``ValueError`` where ``policy`` carries no output cap or no
    context-window config: such a record could never pass the full-shape
    check, and the supervisor refuses the pin before the Attempt opens
    instead of pinning a half-shaped record. ``advisor_pins`` /
    ``advisor_prices`` carry every referenced Advisor pin that differs from
    the Workflow's Pinned Model (``agent.advisor.model`` where set and
    different, in full as the Pinned Model is recorded, each with its own
    ``api_key_env`` and gateway source from the configuration); pins equal
    to the Workflow's pin record nothing. An Advisor pin without prices, or
    with no output cap or context-window config, raises ``ValueError`` the
    same way. A change to any Advisor pin — or to an ``advisor.prompt``'s
    bytes — changes the record, and so the digest.
    """
    config = run_inputs.loaded_config.config
    try:
        model_decl = config.models[workflow.model]
    except KeyError:
        raise ValueError(
            f"workflows.{workflow.id}.model: unknown model {workflow.model!r}"
        ) from None
    gateway_url_source = (
        f"env:{model_decl.gateway_url_env}"
        if model_decl.gateway_url_env is not None
        else None
    )
    advisor_records: dict[str, dict[str, object]] = {}
    for pin_id in sorted((advisor_pins or {}).keys()):
        if pin_id == workflow.model:
            continue
        advisor_pin = (advisor_pins or {})[pin_id]
        try:
            advisor_price = (advisor_prices or {})[pin_id]
        except KeyError:
            raise ValueError(
                f"workflows.{workflow.id}: no prices for Advisor pin {pin_id!r}"
            ) from None
        try:
            advisor_decl = config.models[pin_id]
        except KeyError:
            raise ValueError(
                f"workflows.{workflow.id}: unknown Advisor pin {pin_id!r}"
            ) from None
        advisor_policy = policy_for_pin(advisor_pin)
        if (
            advisor_policy.output_cap is None
            or advisor_policy.context_window is None
        ):
            raise ValueError(
                f"workflows.{workflow.id}: Advisor pin {pin_id!r} resolves "
                "no output cap or context-window config; refuse the pin "
                "instead of pinning a half-shaped record"
            )
        advisor_records[pin_id] = _pinned_model_record(
            advisor_pin,
            advisor_price,
            advisor_policy,
            advisor_decl.api_key_env,
            (
                f"env:{advisor_decl.gateway_url_env}"
                if advisor_decl.gateway_url_env is not None
                else None
            ),
        )
    profile_locator = config.target.profile
    profile_text = run_inputs.loaded_config.profile_text
    project_profile: dict[str, object] | None = None
    if profile_locator is not None and profile_text is not None:
        raw = profile_text.encode("utf-8")
        project_profile = {
            "locator": profile_locator,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        }
    return _effective_configuration_record(
        config=config,
        workflow=workflow,
        prompt_texts=prompt_texts_from_run_inputs(run_inputs, workflow),
        bundle_members=run_inputs.members,
        activations=run_inputs.registry.bodies,
        framing_version=run_inputs.framing_version,
        pin=pin,
        prices=prices,
        policy=policy_for_pin(pin),
        api_key_env=model_decl.api_key_env,
        gateway_url_source=gateway_url_source,
        project_profile=project_profile,
        advisor_pins=advisor_records or None,
        bindings=dict(bindings) if bindings is not None else None,
        config_version=config.version,
    )


def _effective_configuration_record(
    *,
    config: WorkflowConfiguration,
    workflow: Workflow,
    prompt_texts: Mapping[str, str],
    bundle_members: Sequence[BundleMember],
    activations: Mapping[str, str],
    framing_version: int,
    pin: PinnedModel,
    prices: TokenPrices,
    policy: PinPolicy,
    api_key_env: str,
    gateway_url_source: str | None = None,
    project_profile: dict[str, object] | None = None,
    advisor_pins: Mapping[str, dict[str, object]] | None = None,
    bindings: Mapping[str, Mapping[str, object]] | None = None,
    config_version: int | None = None,
) -> dict[str, object]:
    """The record itself, from already-derived identity inputs (CFG-41).

    The only caller is :func:`build_effective_configuration`, which derives
    every input but the pin and prices from the verified run inputs. Kept
    separate so the byte-identical shape stays reviewable in one place.
    Where the Workflow Configuration supplies the Project Profile (ADR 0030)
    the record carries an optional top-level ``project_profile`` section
    (``locator``, ``sha256``, ``size_bytes``); records pinned before that
    change carry no such key and still read as "profile from the Target
    Repository". The key joins the identity core, so the digest covers the
    contract that was used. Likewise ``advisor_pins`` rides only where at
    least one step's Advisor answers on another pin: each entry is that
    pin's full ``_pinned_model_record`` (§2.10), keyed by pin id, and the
    section joins the identity core, so the digest covers every Advisor pin.
    Records pinned before the Advisor slice carry no such key and still
    recover.
    """
    if policy.output_cap is None or policy.context_window is None:
        raise ValueError(
            "policy_for_pin resolved no output cap or context-window config; "
            "refuse the pin instead of pinning a half-shaped record"
        )
    member_names = {member.name for member in bundle_members}
    activation_names = set(activations.keys())
    if member_names != activation_names:
        missing = sorted(member_names - activation_names)
        extra = sorted(activation_names - member_names)
        detail = "; ".join(
            part
            for part in (
                f"missing activations for {missing}" if missing else "",
                f"activations without members for {extra}" if extra else "",
            )
            if part
        )
        raise ValueError(f"activations must cover every available member: {detail}")
    record: dict[str, object] = {
        "version": EFFECTIVE_CONFIGURATION_VERSION,
        "workflow": _workflow_record(workflow, config),
        "file": _file_record(config, workflow),
        "prompts": _prompts_record(prompt_texts),
        "skill_bundle": _skill_bundle_record(bundle_members),
        "activations": _activations_record(activations, framing_version),
        "pinned_model": _pinned_model_record(
            pin, prices, policy, api_key_env, gateway_url_source
        ),
    }
    if project_profile is not None:
        record["project_profile"] = dict(project_profile)
    if advisor_pins:
        record["advisor_pins"] = {
            pin_id: dict(section) for pin_id, section in sorted(advisor_pins.items())
        }
    if bindings is not None:
        record["bindings"] = {
            role: dict(section) for role, section in sorted(bindings.items())
        }
    if config_version is not None:
        record["config_version"] = config_version
    return record


def build_verified_bindings(
    *,
    provider: str,
    endpoint: str,
    repository: str,
    repository_id: int | None,
    owner_id: int | None,
    account_id: int,
    account_login: str,
    base_branch: str,
    token_env: str,
    tracker_write_address: str,
    code_host_write_address: str,
    allow_insecure_http: bool | None = None,
) -> dict[str, dict[str, object]]:
    """Build the verified bindings when one system serves both roles.

    Both roles share one repository, credential and Agent Identity (ADR
    0038); only the write addresses differ (tracker issues API vs Code Host
    credential-free remote). ``repository_id``/``owner_id`` are ``None``
    where the startup probe carried no numeric id; the record still pins the
    remaining identity and recovery compares what is pinned.
    An explicitly supplied ``allow_insecure_http`` joins the shared
    GitLab binding, including when it is false.
    """
    shared: dict[str, object] = {
        "provider": provider,
        "endpoint": endpoint,
        "repository": repository,
        "repository_id": repository_id,
        "owner_id": owner_id,
        "account_id": account_id,
        "account_login": account_login,
        "base_branch": base_branch,
        "token_env": token_env,
    }
    if provider == "gitlab" and allow_insecure_http is not None:
        shared["allow_insecure_http"] = allow_insecure_http
    tracker = dict(shared)
    tracker["write_address"] = tracker_write_address
    code_host = dict(shared)
    code_host["write_address"] = code_host_write_address
    return {"tracker": tracker, "code_host": code_host}


def build_verified_jira_gitlab_bindings(
    *,
    tracker_endpoint: str,
    tracker_project_key: str,
    tracker_project_id: int | str | None,
    tracker_cloud_id: str,
    tracker_account_id: str,
    tracker_account_login: str,
    tracker_token_env: str,
    tracker_write_address: str,
    code_host_endpoint: str,
    code_host_repository: str,
    code_host_repository_id: int | None,
    code_host_account_id: int,
    code_host_account_login: str,
    code_host_token_env: str,
    code_host_write_address: str,
    base_branch: str,
    code_host_allow_insecure_http: bool | None = None,
) -> dict[str, dict[str, object]]:
    """Build the verified Jira tracker and GitLab Code Host bindings.

    The Jira/GitLab arrangement (ADR 0038): the tracker pins the Jira Cloud
    site (endpoint), the canonical project key, the stable numeric project
    id and cloud id, and the opaque Agent Identity; the Code Host pins the
    GitLab instance endpoint, the full namespace/project path, its numeric
    project id and the numeric Agent Identity. Credentials never enter the
    record (only their env names); a rotated credential proving the same
    binding recovers while any change in provider, endpoint, account,
    target id or write address refuses before any recovery lookup.
    """
    tracker: dict[str, object] = {
        "provider": "jira",
        "endpoint": tracker_endpoint,
        "repository": tracker_project_key,
        "repository_id": tracker_project_id,
        "owner_id": tracker_cloud_id,
        "account_id": tracker_account_id,
        "account_login": tracker_account_login,
        "base_branch": base_branch,
        "token_env": tracker_token_env,
        "write_address": tracker_write_address,
    }
    code_host: dict[str, object] = {
        "provider": "gitlab",
        "endpoint": code_host_endpoint,
        "repository": code_host_repository,
        "repository_id": code_host_repository_id,
        "owner_id": None,
        "account_id": code_host_account_id,
        "account_login": code_host_account_login,
        "base_branch": base_branch,
        "token_env": code_host_token_env,
        "write_address": code_host_write_address,
    }
    if code_host_allow_insecure_http is not None:
        code_host["allow_insecure_http"] = code_host_allow_insecure_http
    return {"tracker": tracker, "code_host": code_host}


def build_verified_gitlab_bindings(
    *,
    endpoint: str,
    repository: str,
    repository_id: int,
    account_id: int,
    account_login: str,
    base_branch: str,
    token_env: str,
    tracker_write_address: str,
    code_host_write_address: str,
    allow_insecure_http: bool | None = None,
) -> dict[str, dict[str, object]]:
    """Build the verified GitLab-only bindings for a ``version: 5`` record.

    The GitLab-only arrangement (#883, ADR 0038): both roles are provider
    ``gitlab`` on the one GitLab project — the instance endpoint, the full
    namespace/project path, its numeric project id and the numeric Agent
    Identity — differing only in each role's write address (the project
    issues API vs the verified credential-free Git remote). A rotated
    token proving the same bot user recovers; a changed project, instance
    or account refuses before any recovery read or write
    (:func:`find_binding_mismatch`).
    """
    return build_verified_bindings(
        provider="gitlab",
        endpoint=endpoint,
        repository=repository,
        repository_id=repository_id,
        owner_id=None,
        account_id=account_id,
        account_login=account_login,
        base_branch=base_branch,
        token_env=token_env,
        tracker_write_address=tracker_write_address,
        code_host_write_address=code_host_write_address,
        allow_insecure_http=allow_insecure_http,
    )


def effective_config_version(record: Mapping[str, Any]) -> int:
    """The Workflow Configuration version the record was pinned from.

    ``4`` where the record carries no ``config_version`` (every record
    pinned before the ``version: 5`` slice); otherwise the pinned integer.
    """
    version = record.get("config_version")
    if type(version) is int and version in (4, 5):
        return version
    return 4


def effective_bindings(record: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The pinned verified bindings, or ``None`` where the record pins none."""
    bindings = record.get("bindings")
    return bindings if isinstance(bindings, Mapping) else None


def find_binding_mismatch(
    archived: Mapping[str, Any],
    current: Mapping[str, Any],
) -> tuple[str, str, object, object] | None:
    """The first binding difference, or ``None`` where bindings agree.

    Compares role by role (``tracker``, ``code_host``), field by field in
    :data:`BINDING_FIELDS` order. A rotated credential proving the same
    binding agrees (the secret value is never pinned); a changed binding
    returns ``(role, field, archived_value, current_value)`` for the refusal
    naming the Attempt, role and field.
    """
    for role in BINDING_ROLES:
        old_role = archived.get(role)
        new_role = current.get(role)
        if not isinstance(old_role, Mapping) or not isinstance(new_role, Mapping):
            return (role, "binding", old_role, new_role)
        for field in BINDING_FIELDS + BINDING_OPTIONAL_FIELDS:
            old_value = old_role.get(field)
            new_value = new_role.get(field)
            if old_value != new_value:
                return (role, field, old_value, new_value)
    return None


def _is_valid_thresholds_section(value: object) -> bool:
    """Whether an optional step ``context_thresholds`` record is well shaped.

    Absent is valid (legacy steps record none); where present it carries a
    positive integer ``hard_tokens`` and an optional positive integer
    ``soft_tokens`` — nothing else. Anything else reads ``False`` and
    recovery refuses it.
    """
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    hard = value.get("hard_tokens")
    if not isinstance(hard, int) or isinstance(hard, bool) or hard < 1:
        return False
    soft = value.get("soft_tokens")
    if soft is not None and (
        not isinstance(soft, int) or isinstance(soft, bool) or soft < 1
    ):
        return False
    return not set(value.keys()) - {"hard_tokens", "soft_tokens"}


def _is_valid_advisor_declaration(value: object) -> bool:
    """Whether an optional step ``agent.advisor`` declaration is well shaped.

    Absent is valid (steps without an Advisor record none, and records
    pinned before the Advisor slice carry none); where present it carries
    the one operator prompt locator (a non-empty string) and the answering
    ``models`` id (``None`` where the Advisor uses the Pinned Model) —
    nothing else.
    """
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    prompt = value.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        return False
    model = value.get("model")
    if model is not None and (not isinstance(model, str) or not model):
        return False
    return not set(value.keys()) - {"prompt", "model"}


def _is_valid_steps_section(value: object) -> bool:
    """Whether an optional workflow ``steps`` record keeps its shape.

    Absent is valid (older readers accept a record without it); where present
    every step is a mapping whose optional ``context_thresholds`` record is
    well shaped and whose optional ``agent.advisor`` declaration is well
    shaped, so legacy steps without either keep recovering.
    """
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    for step_id, entry in value.items():
        if not isinstance(step_id, str) or not step_id:
            return False
        if not isinstance(entry, Mapping):
            return False
        if not _is_valid_thresholds_section(entry.get("context_thresholds")):
            return False
        agent = entry.get("agent")
        if isinstance(agent, Mapping) and not _is_valid_advisor_declaration(
            agent.get("advisor")
        ):
            return False
    return True


def _is_valid_round_handoff_section(value: object) -> bool:
    """Whether an optional workflow ``round_handoff`` record is well shaped.

    Absent is valid (records pinned before Round Handoff carry none and keep
    recovering); where present it carries the resolved ``pickup_label``
    (a non-empty string) and the positive integer
    ``max_automatic_pickups`` — nothing else. Anything else reads
    ``False`` and recovery refuses it instead of guessing the series
    limit.
    """
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    pickup_label = value.get("pickup_label")
    if not isinstance(pickup_label, str) or not pickup_label:
        return False
    limit = value.get("max_automatic_pickups")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return False
    return not set(value.keys()) - {"pickup_label", "max_automatic_pickups"}


def _is_valid_ci_resume_section(value: object) -> bool:
    """Whether an optional workflow ``ci_resume`` record is well shaped (§23).

    Absent is valid (records pinned before CI Resume carry none); where
    present it carries the ``label`` (non-empty string), the positive
    integer ``max_resumes`` and the ``entry`` step id — nothing else.
    """
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    label = value.get("label")
    if not isinstance(label, str) or not label:
        return False
    limit = value.get("max_resumes")
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        return False
    entry = value.get("entry")
    if not isinstance(entry, str) or not entry:
        return False
    return not set(value.keys()) - {"label", "max_resumes", "entry"}


def _is_hex_digest(value: object, length: int) -> bool:
    """Whether ``value`` is a lowercase hex digest of ``length`` characters."""
    return (
        isinstance(value, str)
        and len(value) == length
        and all(char in "0123456789abcdef" for char in value)
    )


def _is_non_empty_string(value: object) -> bool:
    """Whether ``value`` is a non-empty string."""
    return isinstance(value, str) and bool(value)


def _is_non_negative_int(value: object) -> bool:
    """Whether ``value`` is an int (not bool) ``>= 0``."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_valid_workflow_section(value: object) -> bool:
    """Whether the ``workflow`` section keeps its full shape."""
    if not isinstance(value, Mapping):
        return False
    if not isinstance(value.get("id"), str):
        return False
    workflow_input = value.get("input")
    if not isinstance(workflow_input, Mapping):
        return False
    if not isinstance(workflow_input.get("label"), str):
        return False
    if not isinstance(value.get("outcomes"), Mapping):
        return False
    if not _is_valid_round_handoff_section(value.get("round_handoff")):
        return False
    if not _is_valid_ci_resume_section(value.get("ci_resume")):
        return False
    return _is_valid_steps_section(value.get("steps"))


def _is_valid_file_section(value: object) -> bool:
    """Whether the ``file`` section keeps its full shape."""
    if not isinstance(value, Mapping):
        return False
    target = value.get("target")
    if not isinstance(target, Mapping):
        return False
    return isinstance(target.get("base_branch"), str)


def _is_valid_prompt_entry(entry: object) -> bool:
    """Whether one ``prompts`` entry is ``{sha256: hex64, size_bytes: uint}``."""
    if not isinstance(entry, Mapping):
        return False
    if not _is_hex_digest(entry.get("sha256"), 64):
        return False
    return _is_non_negative_int(entry.get("size_bytes"))


def _is_valid_prompts_section(value: object) -> bool:
    """Whether the ``prompts`` section keeps its full shape."""
    if not isinstance(value, Mapping):
        return False
    for locator, entry in value.items():
        if not _is_non_empty_string(locator):
            return False
        if not _is_valid_prompt_entry(entry):
            return False
    return True


def _is_valid_member_files(value: object) -> bool:
    """Whether a member ``files`` inventory keeps its shape."""
    if not isinstance(value, list):
        return False
    for item in value:
        if not isinstance(item, Mapping):
            return False
        if not isinstance(item.get("path"), str):
            return False
        if not _is_hex_digest(item.get("sha256"), 64):
            return False
        if type(item.get("executable")) is not bool:
            return False
    return True


def _is_valid_member_review(value: object) -> bool:
    """Whether a member ``review`` keeps its shape."""
    if not isinstance(value, Mapping):
        return False
    if not isinstance(value.get("sourceIdentity"), str):
        return False
    if not isinstance(value.get("name"), str):
        return False
    if not _is_hex_digest(value.get("skillSha256"), 64):
        return False
    if not isinstance(value.get("requires"), list):
        return False
    if not isinstance(value.get("files"), list):
        return False
    return isinstance(value.get("references"), list)


def _is_valid_member_entry(value: object) -> bool:
    """Whether one skill-bundle member keeps its full shape."""
    if not isinstance(value, Mapping):
        return False
    if not isinstance(value.get("sourceIdentity"), str):
        return False
    if not _is_hex_digest(value.get("resolvedCommit"), 40):
        return False
    declared_ref = value.get("declaredRef")
    if declared_ref is not None and not isinstance(declared_ref, str):
        return False
    if not _is_valid_member_files(value.get("files")):
        return False
    if not isinstance(value.get("overlays"), list):
        return False
    return _is_valid_member_review(value.get("review"))


def _is_valid_skill_bundle_section(value: object) -> bool:
    """Whether the ``skill_bundle`` section keeps its full shape."""
    if not isinstance(value, Mapping):
        return False
    members = value.get("members")
    if not isinstance(members, Mapping):
        return False
    for name, member in members.items():
        if not _is_non_empty_string(name):
            return False
        if not _is_valid_member_entry(member):
            return False
    return True


def _is_valid_activation_entry(entry: object) -> bool:
    """Whether one ``activations`` entry keeps its full shape."""
    if not isinstance(entry, Mapping):
        return False
    if type(entry.get("framing_version")) is not int:
        return False
    if not _is_hex_digest(entry.get("sha256"), 64):
        return False
    return _is_non_negative_int(entry.get("size_bytes"))


def _is_valid_activations_section(value: object) -> bool:
    """Whether the ``activations`` section keeps its full shape."""
    if not isinstance(value, Mapping):
        return False
    for name, entry in value.items():
        if not _is_non_empty_string(name):
            return False
        if not _is_valid_activation_entry(entry):
            return False
    return True


def _activations_cover_members(record: Mapping[str, object]) -> bool:
    """Name the ``activations cover every member`` cross-field rule."""
    members = record.get("skill_bundle")
    activations = record.get("activations")
    if not isinstance(members, Mapping) or not isinstance(activations, Mapping):
        return False
    inner = members.get("members")
    if not isinstance(inner, Mapping):
        return False
    return set(activations.keys()) == set(inner.keys())


def _is_valid_advisor_pins_section(value: object) -> bool:
    """Whether the optional ``advisor_pins`` section keeps its shape."""
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    for _pin_id, section in value.items():
        if not isinstance(_pin_id, str) or not _pin_id:
            return False
        if not _is_valid_pin_section(section):
            return False
    return True


def _is_valid_project_profile_section(value: object) -> bool:
    """Whether the optional ``project_profile`` section keeps its shape."""
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    if not _is_non_empty_string(value.get("locator")):
        return False
    if not _is_hex_digest(value.get("sha256"), 64):
        return False
    return _is_non_negative_int(value.get("size_bytes"))


def _is_valid_binding_entry(value: object) -> bool:
    """Whether one verified binding keeps its ``version: 5`` shape."""
    if not isinstance(value, Mapping):
        return False
    if value.get("provider") not in ("github", "jira", "gitlab"):
        return False
    if not _is_non_empty_string(value.get("endpoint")):
        return False
    if not _is_non_empty_string(value.get("repository")):
        return False
    repo_id = value.get("repository_id")
    if repo_id is not None and not (
        _is_non_negative_int(repo_id) or _is_non_empty_string(repo_id)
    ):
        return False
    owner_id = value.get("owner_id")
    if owner_id is not None and not (
        _is_non_negative_int(owner_id) or _is_non_empty_string(owner_id)
    ):
        return False
    account_id = value.get("account_id")
    if not (_is_non_negative_int(account_id) or _is_non_empty_string(account_id)):
        return False
    if not _is_non_empty_string(value.get("account_login")):
        return False
    if not _is_non_empty_string(value.get("base_branch")):
        return False
    if not _is_non_empty_string(value.get("token_env")):
        return False
    if not _is_non_empty_string(value.get("write_address")):
        return False
    keys = set(value.keys())
    if keys == set(BINDING_FIELDS):
        return True
    return (
        keys == set(BINDING_FIELDS) | set(BINDING_OPTIONAL_FIELDS)
        and value.get("provider") == "gitlab"
        and isinstance(value.get("allow_insecure_http"), bool)
    )


def _is_valid_bindings_section(value: object) -> bool:
    """Whether the optional ``bindings`` section keeps its ``version: 5`` shape."""
    if value is None:
        return True
    if not isinstance(value, Mapping):
        return False
    if set(value.keys()) != set(BINDING_ROLES):
        return False
    return _is_valid_binding_entry(value.get("tracker")) and _is_valid_binding_entry(
        value.get("code_host")
    )


def _is_valid_config_version(value: object) -> bool:
    """Whether the optional ``config_version`` keeps its shape."""
    if value is None:
        return True
    return type(value) is int and value in (4, 5)


def is_full_effective_configuration(record: object) -> bool:
    """Whether ``record`` has the full CFG-41 shape (CFG-42).

    ``True`` only where every top-level section is present with the
    expected ``version: 4`` shape, including every available member's
    provenance and review, the activation framing version with delivery
    digests, the prompt digests, the pinned model's prices, output cap and
    full context-window config, activation coverage of every member, and —
    where present — the well-shaped ``round_handoff`` enablement section
    (absent stays valid for legacy records), the well-shaped optional
    ``advisor_pins`` section (absent stays valid for records pinned before
    the Advisor slice) and the well-shaped optional ``advisor``
    declaration on steps (absent stays valid for legacy steps).
    Anything else — a missing record, JSON that decoded to another shape,
    or an Attempt opened by a build with the minimal or ``version: 1``
    record — reads ``False`` and recovery refuses it.

    Structural checks run from ``_EFFECTIVE_REQUIRED_CHECKS`` and
    ``_EFFECTIVE_OPTIONAL_CHECKS``; only ``activations_cover_members``
    spans several fields and keeps its name. ``version: 5`` Workflow
    Configurations pin ``config_version: 5`` plus both verified bindings;
    ``version: 4`` records pin neither.
    """
    if not isinstance(record, Mapping):
        return False
    if record.get("version") != EFFECTIVE_CONFIGURATION_VERSION:
        return False
    for key in TOP_LEVEL_KEYS:
        if key not in record:
            return False
    typed: Mapping[str, object] = record
    for key, check in _EFFECTIVE_REQUIRED_CHECKS:
        if not check(typed.get(key)):
            return False
    for key, check in _EFFECTIVE_OPTIONAL_CHECKS:
        if not check(typed.get(key)):
            return False
    if not _activations_cover_members(typed):
        return False
    config_version = typed.get("config_version")
    bindings = typed.get("bindings")
    if config_version is None:
        return bindings is None
    if config_version == 5:
        return isinstance(bindings, Mapping)
    if config_version == 4:
        return bindings is None
    return False


def _is_valid_pin_section(value: object) -> bool:
    """Whether one pin's record keeps its full §2.10 shape.

    Every pin — the Pinned Model and each Advisor pin — carries its price
    table, the Model Context Window, the output cap and the full
    context-window config. The gateway source marker stays optional:
    records pinned by older builds carry none and still recover; where
    present it is ``env:<NAME>``.
    """
    if not isinstance(value, Mapping):
        return False
    prices = value.get("prices")
    if not isinstance(prices, Mapping):
        return False
    for bucket in ("input", "output", "cache_read", "cache_write"):
        if not isinstance(prices.get(bucket), (int, float)):
            return False
    if not isinstance(value.get("model_context_window_tokens"), int):
        return False
    if not isinstance(value.get("output_cap_tokens"), int):
        return False
    context_window = value.get("context_window")
    if not isinstance(context_window, Mapping):
        return False
    for key in (
        "threshold_tokens",
        "safety_margin_tokens",
        "request_overhead_tokens",
    ):
        if not isinstance(context_window.get(key), int):
            return False
    gateway_url_source = value.get("gateway_url_source")
    if gateway_url_source is not None and (
        not isinstance(gateway_url_source, str)
        or not gateway_url_source.startswith("env:")
        or not gateway_url_source[len("env:") :]
    ):
        return False
    if "max_rounds" not in value:
        return True
    max_rounds = value.get("max_rounds")
    return type(max_rounds) is int and 1 <= max_rounds <= MAX_ROUNDS_CAP


_EFFECTIVE_REQUIRED_CHECKS: tuple[tuple[str, Callable[[object], bool]], ...] = (
    ("workflow", _is_valid_workflow_section),
    ("file", _is_valid_file_section),
    ("prompts", _is_valid_prompts_section),
    ("skill_bundle", _is_valid_skill_bundle_section),
    ("activations", _is_valid_activations_section),
    ("pinned_model", _is_valid_pin_section),
)
"""One declarative row per required Effective Configuration section."""


_EFFECTIVE_OPTIONAL_CHECKS: tuple[tuple[str, Callable[[object], bool]], ...] = (
    ("advisor_pins", _is_valid_advisor_pins_section),
    ("project_profile", _is_valid_project_profile_section),
    ("bindings", _is_valid_bindings_section),
    ("config_version", _is_valid_config_version),
)
"""One declarative row per optional Effective Configuration section."""


def require_full_effective_configuration(
    record: object, attempt_id: str
) -> dict[str, Any]:
    """The pinned record for ``attempt_id``, or a startup refusal (CFG-42).

    Raises :class:`PinnedConfigurationRefused` naming the Attempt and
    telling the operator to drain it with the release that opened it —
    mirroring the legacy-Attempt rule in §16.4 — where the record is
    missing, unreadable or lacks the full shape.
    """
    if not is_full_effective_configuration(record):
        raise PinnedConfigurationRefused(
            f"the state volume holds unfinished Attempt {attempt_id} whose "
            "Effective Configuration is missing, unreadable or from an older "
            "release; drain it with the release that opened it before "
            "upgrading (step-workflow contract §2.10, §16.4)"
        )
    assert isinstance(record, Mapping)
    return dict(record)


def effective_workflow_id(record: Mapping[str, Any]) -> str:
    """The running Workflow's id from its pinned record."""
    workflow = record["workflow"]
    assert isinstance(workflow, Mapping)
    workflow_id = workflow["id"]
    assert isinstance(workflow_id, str)
    return workflow_id


def effective_input_type(record: Mapping[str, Any]) -> str:
    """The Attempt's input type from its pinned record."""
    workflow = record["workflow"]
    assert isinstance(workflow, Mapping)
    workflow_input = workflow["input"]
    assert isinstance(workflow_input, Mapping)
    input_type = workflow_input["type"]
    assert isinstance(input_type, str)
    return input_type


def effective_selection_label(record: Mapping[str, Any]) -> str:
    """The Selection Label recovery applies, from the pinned record."""
    workflow = record["workflow"]
    assert isinstance(workflow, Mapping)
    workflow_input = workflow["input"]
    assert isinstance(workflow_input, Mapping)
    label = workflow_input["label"]
    assert isinstance(label, str)
    return label


def effective_end_labels_for_all(
    record: Mapping[str, Any],
) -> dict[str, tuple[str, ...]]:
    """The Workflow's outcome → end-labels mapping, pinned at Claim.

    Attempt finalisation applies the labels of the outcome it actually
    records or replays, never of a decision it discarded.
    """
    workflow = record["workflow"]
    assert isinstance(workflow, Mapping)
    outcomes = workflow["outcomes"]
    assert isinstance(outcomes, Mapping)
    mapping: dict[str, tuple[str, ...]] = {}
    for outcome, labels in outcomes.items():
        assert isinstance(labels, (list, tuple))
        mapping[str(outcome)] = tuple(str(label) for label in labels)
    return mapping


@dataclass(frozen=True)
class RelayEntry:
    """One declared Relay target: the receiving Workflow and its Relay Label (§22).

    The typed view of a ``relays`` mapping entry after defensive validation;
    the serialised record keeps the plain ``{workflow, label, input_type}``
    mapping shape (``input_type`` absent on legacy records reads as
    ``"issue"``).
    """

    workflow: str
    label: str
    input_type: str = "issue"
    max_rounds: int | None = None
    note: str | None = None
    """The declared ``document`` reference this Relay carries, if any (§22)."""


def effective_relay_label(record: Mapping[str, Any]) -> str | None:
    """The pinned Relay Label the Workflow receives Relays under, if any (§22)."""
    workflow_input = _workflow_section(record).get("input")
    if not isinstance(workflow_input, Mapping):
        return None
    label = workflow_input.get("relay_label")
    return label if isinstance(label, str) and label else None


def effective_relay_entries(record: Mapping[str, Any]) -> dict[str, RelayEntry]:
    """The declared Relay targets by Terminal Outcome (§22).

    Parses the untrusted pinned ``relays`` mapping defensively: malformed
    entries (a non-mapping, a missing or empty Workflow id or Relay Label)
    read as absent, never as a guess. ``{}`` where the Workflow declares no
    Relay, so Workflows without a Relay keep byte-identical records.
    """
    found: dict[str, RelayEntry] = {}
    relays = _workflow_section(record).get("relays")
    if not isinstance(relays, Mapping):
        return found
    for outcome, entry in relays.items():
        if not isinstance(outcome, str):
            continue
        if not isinstance(entry, Mapping):
            continue
        workflow = entry.get("workflow")
        label = entry.get("label")
        if not isinstance(workflow, str) or not workflow:
            continue
        if not isinstance(label, str) or not label:
            continue
        raw_type = entry.get("input_type", "issue")
        input_type = raw_type if raw_type in ("issue", "pull-request") else "issue"
        raw_rounds = entry.get("max_rounds")
        max_rounds = (
            raw_rounds
            if isinstance(raw_rounds, int)
            and not isinstance(raw_rounds, bool)
            and raw_rounds >= 1
            else None
        )
        raw_note = entry.get("note")
        note = (
            raw_note
            if isinstance(raw_note, str)
            and len(raw_note.split(".")) == 3
            and all(raw_note.split("."))
            else None
        )
        found[outcome] = RelayEntry(
            workflow=workflow,
            label=label,
            input_type=input_type,
            max_rounds=max_rounds,
            note=note,
        )
    return found


def effective_relay_target(
    record: Mapping[str, Any], outcome: str
) -> tuple[str, str] | None:
    """The ``(Workflow id, Relay Label)`` a Terminal Outcome relays to (§22).

    Read from the pinned record, never the loaded file. ``None`` where the
    outcome declares no Relay or the entry is malformed.
    """
    entry = effective_relay_entries(record).get(outcome)
    if entry is None:
        return None
    return entry.workflow, entry.label


def effective_relay_target_entry(
    record: Mapping[str, Any], outcome: str
) -> RelayEntry | None:
    """The declared Relay entry a Terminal Outcome relays to (§22).

    The full entry including the receiver's input type; ``None`` where the
    outcome declares no Relay or the entry is malformed. Legacy records
    without ``input_type`` read as ``"issue"``.
    """
    return effective_relay_entries(record).get(outcome)


def effective_relay_declared(
    record: Mapping[str, Any], source_workflow: str, outcome: str
) -> bool:
    """Whether the pinned record declares a Relay ``source`` → this Workflow (§22).

    The receiver's own configuration vouches for the Relay: the record names
    every ``(source Workflow, outcome)`` pair that relays into it.
    """
    sources = _workflow_section(record).get("relay_sources")
    if not isinstance(sources, Mapping):
        return False
    outcomes = sources.get(source_workflow)
    return isinstance(outcomes, (list, tuple)) and outcome in outcomes


def effective_relay_bound(
    record: Mapping[str, Any], source_workflow: str, outcome: str
) -> int | None:
    """The bound the receiver's record declares for a Relay edge (§22).

    Reads ``relay_round_bounds`` defensively: ``None`` where the edge
    declares no bound or the pinned value is malformed.
    """
    bounds = _workflow_section(record).get("relay_round_bounds")
    if not isinstance(bounds, Mapping):
        return None
    declared = bounds.get(source_workflow)
    if not isinstance(declared, Mapping):
        return None
    value = declared.get(outcome)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return int(value)


@dataclass(frozen=True)
class CiResumePolicy:
    """The pinned CI Resume enablement (§23)."""

    label: str
    max_resumes: int
    entry: str


def effective_ci_resume(record: Mapping[str, Any]) -> CiResumePolicy | None:
    """The pinned CI Resume enablement, if any (§23, ADR 0041)."""
    section = _workflow_section(record)
    raw = section.get("ci_resume")
    if not isinstance(raw, Mapping):
        return None
    label = raw.get("label")
    limit = raw.get("max_resumes")
    entry = raw.get("entry")
    if not isinstance(label, str) or not label:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return None
    if not isinstance(entry, str) or not entry:
        return None
    return CiResumePolicy(label=label, max_resumes=limit, entry=entry)


def effective_ci_exclude(record: Mapping[str, Any]) -> tuple[str, ...]:
    """The pinned CI exclude list shared by the filter and the operation (ADR 0040)."""
    section = _workflow_section(record)
    ci = section.get("ci")
    if not isinstance(ci, Mapping):
        return ()
    raw = ci.get("exclude")
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(entry) for entry in raw if isinstance(entry, str))


def effective_ci_status_filter(record: Mapping[str, Any]) -> tuple[str, ...] | None:
    """The pinned ``input.ci-status`` filter, if any (ADR 0040)."""
    section = _workflow_section(record)
    workflow_input = section.get("input")
    if not isinstance(workflow_input, Mapping):
        return None
    raw = workflow_input.get("ci_status")
    if raw is None:
        return None
    if not isinstance(raw, (list, tuple)):
        return None
    return tuple(str(entry) for entry in raw if isinstance(entry, str))


def effective_base_branch(record: Mapping[str, Any]) -> str:
    """The configured base branch, from the pinned file-level record."""
    file_section = record["file"]
    assert isinstance(file_section, Mapping)
    target = file_section["target"]
    assert isinstance(target, Mapping)
    base_branch = target["base_branch"]
    assert isinstance(base_branch, str)
    return base_branch


def _prompt_index_for_record(prompts: object) -> dict[str, object]:
    """Index prompt blobs; tolerant over partial records."""
    index: dict[str, object] = {}
    if not isinstance(prompts, Mapping):
        return index
    for locator, entry in prompts.items():
        if not isinstance(locator, str) or not isinstance(entry, Mapping):
            continue
        digest = entry.get("sha256")
        size = entry.get("size_bytes")
        if not isinstance(digest, str) or not digest:
            continue
        descriptor: dict[str, object] = {"sha256": digest, "archived": True}
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            descriptor["size_bytes"] = size
        index[locator] = descriptor
    return index


def _not_delivered_paths_for_review(review: object) -> set[str]:
    """Paths whose review disposition is ``not-delivered``."""
    paths: set[str] = set()
    if not isinstance(review, Mapping):
        return paths
    files = review.get("files")
    if not isinstance(files, list):
        return paths
    for item in files:
        if not isinstance(item, Mapping):
            continue
        if item.get("disposition") != "not-delivered":
            continue
        path = item.get("path")
        if isinstance(path, str) and path:
            paths.add(path)
    return paths


def _component_index_for_bundle(bundle: object) -> dict[str, object]:
    """Index member component blobs with their archived flags."""
    index: dict[str, object] = {}
    if not isinstance(bundle, Mapping):
        return index
    members = bundle.get("members")
    if not isinstance(members, Mapping):
        return index
    for name, member in members.items():
        if not isinstance(name, str) or not isinstance(member, Mapping):
            continue
        files = member.get("files")
        if not isinstance(files, list):
            continue
        per_member = _member_components(member, files)
        index[name] = per_member
    return index


def _member_components(member: Mapping[str, object], files: list[object]) -> dict[str, object]:
    """Component entries for one member with ``not-delivered`` flags."""
    review = member.get("review")
    not_delivered = _not_delivered_paths_for_review(review)
    skill_digest: str | None = None
    if isinstance(review, Mapping):
        candidate = review.get("skillSha256")
        if isinstance(candidate, str) and candidate:
            skill_digest = candidate
    per_member: dict[str, object] = {}
    if skill_digest is not None:
        per_member["SKILL.md"] = {"sha256": skill_digest, "archived": True}
    for item in files:
        if not isinstance(item, Mapping):
            continue
        path = item.get("path")
        digest = item.get("sha256")
        if not isinstance(path, str) or not path:
            continue
        if not isinstance(digest, str) or not digest:
            continue
        if path == "SKILL.md" and skill_digest == digest:
            continue
        per_member[path] = {"sha256": digest, "archived": path not in not_delivered}
    return per_member


def _activation_index_for_record(activations: object) -> dict[str, object]:
    """Index activation delivery blobs; tolerant over partial records."""
    index: dict[str, object] = {}
    if not isinstance(activations, Mapping):
        return index
    for name, entry in activations.items():
        if not isinstance(name, str) or not isinstance(entry, Mapping):
            continue
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not digest:
            continue
        descriptor: dict[str, object] = {"sha256": digest, "archived": True}
        size = entry.get("size_bytes")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            descriptor["size_bytes"] = size
        framing = entry.get("framing_version")
        if isinstance(framing, int) and not isinstance(framing, bool):
            descriptor["framing_version"] = framing
        index[name] = descriptor
    return index


def content_index_for_record(record: Mapping[str, object]) -> dict[str, object]:
    """The content-reference index for one pinned Effective Configuration.

    The Claim boundary pins the full record (the identity core) and its
    SHA-256 digest in the Run Ledger; this index names every digest-addressed
    blob the Attempt Archive must hold before the ledger transaction the
    Claim depends on: every prompt the Workflow needs, every available
    activation's delivery, and every available member's delivered components.
    ``not-delivered`` inventory digests are pinned here with
    ``archived: False`` — their bodies appear in no blob and no delivery.

    Shape: ``{"prompts": {locator: {...}}, "activations": {name: {...}},
    "components": {name: {path: {"sha256": ..., "archived": bool}}}}``.
    Best-effort over partial records: unknown sections read as empty, so a
    legacy or minimal record indexes nothing instead of refusing.
    """
    return {
        "prompts": _prompt_index_for_record(record.get("prompts")),
        "activations": _activation_index_for_record(record.get("activations")),
        "components": _component_index_for_bundle(record.get("skill_bundle")),
    }


def collect_claim_blobs(
    *,
    prompt_texts: Mapping[str, str],
    activation_deliveries: Mapping[str, str],
    activation_components: Mapping[str, Mapping[str, bytes]],
    profile_text: str | None = None,
) -> dict[str, bytes]:
    """Every digest-addressed blob the Claim must archive, by digest.

    Prompt blobs are the strictly-decoded startup texts re-encoded as UTF-8
    (which round-trips); delivery blobs are the exact activation bytes;
    component blobs are the delivered ``SKILL.md`` and ``inject`` companion
    bytes the deployment verified — never ``not-delivered`` bodies. Where the
    Workflow Configuration supplies the Project Profile (ADR 0030) its bytes
    join the blobs like prompt bytes, so the Attempt Archive pins the
    contract that was used. Duplicate
    bytes share one digest; the archive file is content-addressed so the
    duplicates collapse there too.
    """
    blobs: dict[str, bytes] = {}
    for locator in sorted(prompt_texts.keys()):
        raw = prompt_texts[locator].encode("utf-8")
        blobs[hashlib.sha256(raw).hexdigest()] = raw
    for name in sorted(activation_deliveries.keys()):
        raw = activation_deliveries[name].encode("utf-8")
        blobs[hashlib.sha256(raw).hexdigest()] = raw
    for name in sorted(activation_components.keys()):
        members = activation_components[name]
        for path in sorted(members.keys()):
            raw = bytes(members[path])
            blobs[hashlib.sha256(raw).hexdigest()] = raw
    if profile_text is not None:
        raw = profile_text.encode("utf-8")
        blobs[hashlib.sha256(raw).hexdigest()] = raw
    return blobs


# --- Typed record reads (tolerant): single implementation ---
#
# The canonical tolerant readers live in
# :mod:`coding_agent.workflow.effective_reads` — the light module the
# operator read path imports directly, without the provider adapters, the
# Skill Bundle or ``langchain``. They are re-exported here so existing
# importers keep working against the one implementation.

from coding_agent.workflow.effective_reads import (
    _workflow_section,
    effective_ceiling,
    effective_step_entry,
    effective_steps,
    is_operation_step,
    max_parallel_subagents,
    model_context_window_tokens,
    pin_default_usable_threshold,
    pinned_context_threshold_tokens,
    pinned_context_window,
    pinned_model_section,
    pinned_trusted_comment_limits,
    project_profile_section,
    record_context_margins,
    round_handoff_policy,
    round_handoff_section,
    route_round_handoff_kind,
    selected_usable_thresholds,
    step_context_policy,
)

__all__ = [
    "effective_ceiling",
    "effective_step_entry",
    "effective_steps",
    "is_operation_step",
    "max_parallel_subagents",
    "model_context_window_tokens",
    "pin_default_usable_threshold",
    "pinned_context_threshold_tokens",
    "pinned_context_window",
    "pinned_model_section",
    "pinned_trusted_comment_limits",
    "project_profile_section",
    "record_context_margins",
    "round_handoff_policy",
    "round_handoff_section",
    "route_round_handoff_kind",
    "selected_usable_thresholds",
    "step_context_policy",
]
