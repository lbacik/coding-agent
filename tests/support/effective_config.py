"""A full-shape Effective Configuration record for tests (CFG-41).

Tests that seed unfinished Attempts recovered by
``recover_unfinished_step_attempts`` must pin the full record: recovery
refuses a missing, unreadable or old-shape record (CFG-42) instead of
guessing from the current configuration.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path

from coding_agent.provider.pinned_model import DEFAULT_MAX_ROUNDS, PinnedModel
from coding_agent.provider.price_table import TokenPrices
from coding_agent.skillbundle.delivery import DELIVERY_FRAMING_VERSION
from coding_agent.skillbundle.policy import PolicyReview
from coding_agent.workflow.configuration import LoadedWorkflowConfiguration
from coding_agent.workflow.effective import (
    EFFECTIVE_CONFIGURATION_VERSION,
    BundleMember,
    InventoryFile,
    build_effective_configuration,
)
from coding_agent.workflow.schema import (
    ModelDecl,
    ModelPrices,
    TargetRepository,
    WorkerSettings,
    Workflow,
    WorkflowConfiguration,
)
from support.run_inputs import make_run_inputs

TEST_PIN = PinnedModel(
    provider="anthropic",
    model="claude-sonnet-5",
    endpoint="messages",
    effort="medium",
    output_cap_tokens=32000,
    context_threshold_tokens=80000,
    context_window_tokens=1000000,
)
"""The direct pin test records use (present in the code-owned pair table)."""

TEST_PRICES = TokenPrices(input=2.00, output=10.00, cache_read=0.20, cache_write=2.50)
"""The prices test records pin beside the pin."""


def _synthetic_review(name: str, body: str, source: str = "git+https://example.com/org/skills-a.git") -> PolicyReview:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return PolicyReview(
        source_identity=source,
        name=name,
        skill_sha256=digest,
        requires=(),
        files=(),
        references=(),
        reason="synthetic review",
    )


def _model_decl(
    *,
    model_id: str,
    pin: PinnedModel,
    prices: TokenPrices,
    api_key_env: str,
    gateway_url_env: str | None,
) -> ModelDecl:
    """The ``models`` entry ``workflow.model`` resolves to at startup.

    Mirrors the validated shape: a direct pin names ``provider`` while a
    gateway pin names ``gateway_kind`` with exactly one of ``gateway_url``
    (literal) or ``gateway_url_env`` (resolved from the environment). The
    prices ride the declaration as validated ``ModelPrices``.
    """
    v2_prices = ModelPrices(
        input=prices.input,
        output=prices.output,
        cache_read=prices.cache_read,
        cache_write=prices.cache_write,
    )
    if pin.is_gateway:
        return ModelDecl(
            id=model_id,
            provider=None,
            model=pin.model,
            endpoint=pin.endpoint,
            effort=pin.effort,
            api_key_env=api_key_env,
            prices=v2_prices,
            gateway_kind=pin.provider,
            gateway_url=None if gateway_url_env is not None else pin.gateway_url,
            gateway_url_env=gateway_url_env,
            output_cap_tokens=pin.output_cap_tokens,
            context_threshold_tokens=pin.context_threshold_tokens,
            context_window_tokens=pin.context_window_tokens,
        )
    return ModelDecl(
        id=model_id,
        provider=pin.provider,
        model=pin.model,
        endpoint=pin.endpoint,
        effort=pin.effort,
        api_key_env=api_key_env,
        prices=v2_prices,
        output_cap_tokens=pin.output_cap_tokens,
        context_threshold_tokens=pin.context_threshold_tokens,
        context_window_tokens=pin.context_window_tokens,
    )


def full_effective_configuration(
    workflow: Workflow,
    *,
    base_branch: str = "main",
    prompt_texts: dict[str, str] | None = None,
    skill_texts: dict[str, str] | None = None,
    bundle_members: list[BundleMember] | None = None,
    activations: dict[str, str] | None = None,
    pin: PinnedModel = TEST_PIN,
    prices: TokenPrices = TEST_PRICES,
    api_key_env: str = "ANTHROPIC_API_KEY",
    gateway_url_env: str | None = None,
    gateway_url_source: str | None = None,
    other_workflows: Sequence[Workflow] = (),
) -> dict[str, object]:
    """A full-shape pinned record for ``workflow`` (CFG-41, v4).

    The file-level settings come from a synthetic configuration whose
    target repository is ``example-owner/example-repo`` on
    ``base_branch``; the Pinned Model resolves through
    :func:`policy_for_pin` inside the builder, so the record carries the
    code-owned output cap and context-window config exactly as production
    pins them. The synthetic configuration is a genuine validated-shape
    ``WorkflowConfiguration`` wrapped in a ``LoadedWorkflowConfiguration``, so the
    record runs the same 4-argument build production runs.

    ``skill_texts`` is the legacy static-texts spelling: each entry
    becomes one available member with synthetic provenance/review and an
    activation delivery of the same bytes. Prefer ``bundle_members`` plus
    ``activations`` for on-demand members.

    ``gateway_url_source`` is the legacy ``env:<NAME>`` spelling, kept
    while callers migrate; ``gateway_url_env`` (the bare variable name)
    wins where both are given.
    """
    if gateway_url_env is None and gateway_url_source is not None:
        gateway_url_env = (
            gateway_url_source.removeprefix("env:")
        )
    config = WorkflowConfiguration(
        version=4,
        target=TargetRepository(
            kind="github",
            repository="example-owner/example-repo",
            base_branch=base_branch,
            token_env="GITHUB_TOKEN",
        ),
        models={
            workflow.model: _model_decl(
                model_id=workflow.model,
                pin=pin,
                prices=prices,
                api_key_env=api_key_env,
                gateway_url_env=gateway_url_env,
            )
        },
        worker=WorkerSettings(),
        workflows={
            workflow.id: workflow,
            **{other.id: other for other in other_workflows},
        },
        skills=(),
        source=Path("workflows.yaml"),
    )
    texts = dict(skill_texts or {})
    if bundle_members is None:
        members = []
        for name in sorted(texts.keys()):
            body = texts[name]
            members.append(
                BundleMember(
                    name=name,
                    source_identity="git+https://example.com/org/skills-a.git",
                    resolved_commit="a" * 40,
                    declared_ref=None,
                    relative_source_path="",
                    store_relative_path=name,
                    files=(
                        InventoryFile(
                            path="SKILL.md",
                            sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
                            executable=False,
                        ),
                    ),
                    overlays=(),
                    review=_synthetic_review(name, body),
                )
            )
    else:
        members = list(bundle_members)
    deliveries = dict(activations) if activations is not None else dict(texts)
    if activations is None and bundle_members is not None:
        deliveries = {member.name: texts.get(member.name, "") for member in members}
    loaded = LoadedWorkflowConfiguration(
        path=Path("workflows.yaml"), raw=b"", config=config
    )
    run_inputs = make_run_inputs(
        loaded,
        prompt_raws={
            locator: text.encode("utf-8") for locator, text in (prompt_texts or {}).items()
        },
        members=members,
        bodies=deliveries,
        framing_version=DELIVERY_FRAMING_VERSION,
    )
    return build_effective_configuration(
        run_inputs, workflow=workflow, pin=pin, prices=prices
    )


def make_test_record(
    *,
    workflow_id: str = "test",
    model: str = "test-model",
    ceiling: Mapping[str, object] | None = None,
    steps: Mapping[str, Mapping[str, object]] | None = None,
    max_parallel_subagents_value: int = 2,
    round_handoff: Mapping[str, object] | None = None,
    relay_label: str | None = None,
    relays: Mapping[str, Mapping[str, str]] | None = None,
    relay_sources: Mapping[str, Sequence[str]] | None = None,
    project_profile: Mapping[str, object] | None = None,
    pin: Mapping[str, object] | None = None,
    base_branch: str = "main",
    prompt_texts: Mapping[str, str] | None = None,
    member_name: str = "test-skill",
) -> dict[str, object]:
    """A full-shape Effective Configuration record for tests (CFG-41, v4).

    Test support (not production): scripted tests build current-shape intent
    through here so partial records stop being possible. Kept explicit — no
    ``**kwargs`` — so new record sections arrive as named parameters.

    Starts from a minimal record that passes
    :func:`is_full_effective_configuration` — one workflow step, one
    prompt, one Skill Bundle member with synthetic provenance/review and
    its exact activation delivery, and the pinned model with its price
    table, Model Context Window, output cap and full context-window
    config — then applies the overrides. ``ceiling`` merges over the
    default four-meter ceiling, ``steps`` replaces the default steps,
    ``pin`` merges over the default pinned-model section, and
    ``round_handoff`` / ``project_profile`` ride only where given, so
    records that predate either section stay expressible by omitting
    them. Tests that need legacy shapes (``limits``, ``tokens``) keep
    hand-building partial mappings and assert through the tolerant
    readers; everything with current-shape intent builds through here
    so partial records stop being possible.
    """
    texts = dict(prompt_texts) if prompt_texts is not None else {"prompt:main": "test prompt"}
    member_body = "test skill"
    member_digest = hashlib.sha256(member_body.encode("utf-8")).hexdigest()
    default_ceiling: dict[str, object] = {
        "cost_usd": 5.0,
        "effective_tokens": 100_000,
        "tool_calls": 200,
        "wall_clock_minutes": 60,
    }
    if ceiling is not None:
        default_ceiling.update(ceiling)
    default_steps: dict[str, object] = {
        "build": {
            "id": "build",
            "agent": {
                "instructions": [{"skill": None, "prompt": "prompt:main"}],
                "tools": [],
                "inputs": [],
                "results": {},
            },
            "operation": None,
            "with_body": False,
            "with_draft": False,
            "with_requires": [],
            "max_executions": 1,
            "limits": {},
            "reserved": False,
            "routes": {"done": {"end": "done"}},
        }
    }
    workflow_section: dict[str, object] = {
        "id": workflow_id,
        "model": model,
        "input": {
            "type": "cli",
            "label": "test",
            "require_all": [],
            "require_any": [],
            "exclude": [],
            "drafts": False,
            "skip_open_agent_pr": False,
        },
        "ceiling": default_ceiling,
        "max_parallel_subagents": max_parallel_subagents_value,
        "outcomes": {"done": ["done"]},
        "start": "build",
        "defaults_max_executions": 1,
        "defaults_routes": {},
        "steps": dict(steps) if steps is not None else default_steps,
    }
    if round_handoff is not None:
        workflow_section["round_handoff"] = dict(round_handoff)
    if relay_label is not None:
        workflow_section["input"]["relay_label"] = relay_label  # type: ignore[index]
    if relays:
        workflow_section["relays"] = {
            outcome: dict(entry) for outcome, entry in relays.items()
        }
    if relay_sources:
        workflow_section["relay_sources"] = {
            source: list(outcomes) for source, outcomes in relay_sources.items()
        }
    prompts_section: dict[str, object] = {}
    for locator in sorted(texts.keys()):
        raw = texts[locator].encode("utf-8")
        prompts_section[locator] = {
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw),
        }
    default_pin: dict[str, object] = {
        "key": "test:test-model",
        "provider": "test",
        "gateway_kind": None,
        "gateway_url": None,
        "model": model,
        "endpoint": "test",
        "effort": "medium",
        "max_rounds": DEFAULT_MAX_ROUNDS,
        "api_key_env": "TEST_API_KEY",
        "prices": {
            "input": 2.00,
            "output": 10.00,
            "cache_read": 0.20,
            "cache_write": 2.50,
        },
        "model_context_window_tokens": 200_000,
        "output_cap_tokens": 32_000,
        "context_threshold_tokens": 80_000,
        "context_window": {
            "threshold_tokens": 80_000,
            "safety_margin_tokens": 1_000,
            "request_overhead_tokens": 500,
        },
    }
    if pin is not None:
        for key, value in pin.items():
            if key == "prices" and isinstance(value, Mapping):
                base_prices = default_pin["prices"]
                assert isinstance(base_prices, dict)
                merged_prices = dict(base_prices)
                merged_prices.update(value)
                default_pin["prices"] = merged_prices
            elif key == "context_window" and isinstance(value, Mapping):
                base_window = default_pin["context_window"]
                assert isinstance(base_window, dict)
                merged_window = dict(base_window)
                merged_window.update(value)
                default_pin["context_window"] = merged_window
            else:
                default_pin[key] = value
    delivery_raw = member_body.encode("utf-8")
    member_section: dict[str, object] = {
        "sourceIdentity": "git+https://example.com/org/skills-a.git",
        "resolvedCommit": "a" * 40,
        "declaredRef": None,
        "relativeSourcePath": "",
        "storeRelativePath": member_name,
        "files": [
            {
                "path": "SKILL.md",
                "sha256": member_digest,
                "executable": False,
            }
        ],
        "overlays": [],
        "review": {
            "sourceIdentity": "git+https://example.com/org/skills-a.git",
            "name": member_name,
            "skillSha256": member_digest,
            "requires": [],
            "files": [],
            "references": [],
            "reason": "synthetic review",
        },
    }
    record: dict[str, object] = {
        "version": EFFECTIVE_CONFIGURATION_VERSION,
        "workflow": workflow_section,
        "file": {
            "target": {
                "kind": "github",
                "repository": "example-owner/example-repo",
                "base_branch": base_branch,
                "token_env": "GITHUB_TOKEN",
            },
            "model": model,
            "worker": {
                "poll_interval_seconds": 5,
                "shutdown_grace_seconds": 30,
                "command_timeout_seconds": 600.0,
                "trusted_comment_max_chars": 8000,
                "trusted_comments_max_chars": 64000,
            },
            "skills": [],
        },
        "prompts": prompts_section,
        "skill_bundle": {"members": {member_name: member_section}},
        "activations": {
            member_name: {
                "framing_version": 1,
                "sha256": hashlib.sha256(delivery_raw).hexdigest(),
                "size_bytes": len(delivery_raw),
            }
        },
        "pinned_model": default_pin,
    }
    if project_profile is not None:
        record["project_profile"] = dict(project_profile)
    return record
