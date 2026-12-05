"""The baked v3 reference-deployment inputs stay coherent offline.

Contract: the test-only reference deployment image
(`docker/deployment/Dockerfile`, built `FROM` the locally built base)
bakes `docker/deployment/` (a `version: 4` Workflow Configuration, its
prompt files, and the reviewed skill-policy.json) and the build runs
`agent config validate` secret-free (SKV3-20, image),
`prepare-skill-bundle --mode install` as the runtime user, and
`verify-skill-bundle` against the final roots after the last relevant copy.
These tests pin the baked inputs' offline half: the committed files validate
with no Worker GitHub/model secrets set, declare exactly the four reviewed
members at the pinned commit, name only prompt files that exist beside the
configuration, and match the policy reviews.
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest
from support.workflow_config import load_config

from coding_agent import cli
from coding_agent.skillbundle.policy import load_policy_file
from coding_agent.workflow.schema import Workflow

REPO_ROOT = Path(__file__).resolve().parent.parent
BAKED_DIR = REPO_ROOT / "docker" / "deployment"
BAKED_CONFIG = BAKED_DIR / "workflow.yml"
BAKED_POLICY = BAKED_DIR / "skill-policy.json"

PINNED_SOURCE = "git+https://github.com/mattpocock/skills.git"
PINNED_REF = "3cca18b368ae95cdbdebbff572ccafa662551015"
DECLARED_MEMBERS = ("implement", "tdd", "code-review", "codebase-design")


def _without_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run with the credential names unset, isolated from the ambient env.

    A bare ``delenv`` on an already-unset variable records nothing to
    restore, leaking later ``setenv`` calls into other tests; setting a
    placeholder first keeps the isolation hermetic either way.
    """
    for var in (
        "GITHUB_TOKEN",
        "SANDBOX_TOKEN",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "LITELLM_PROXY_API_KEY",
    ):
        monkeypatch.setenv(var, "test-placeholder")
        monkeypatch.delenv(var)


def test_baked_config_validates_secret_free_and_offline(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_secrets(monkeypatch)

    def _refused(*args: object, **kwargs: object) -> object:
        raise AssertionError("no network call is allowed during config validation")

    monkeypatch.setattr(socket, "socket", _refused)
    monkeypatch.setattr(socket, "create_connection", _refused)

    assert cli.main(["config", "validate", "--config", str(BAKED_CONFIG)]) == 0
    assert "config validate: OK" in capsys.readouterr().out


def test_baked_config_declares_the_pinned_four_member_bundle() -> None:
    cfg, faults = load_config(BAKED_CONFIG)
    assert not faults, [f"{f.path}: {f.detail}" for f in faults]
    assert cfg is not None
    assert cfg.version == 4

    ordered: list[tuple[str, str, str | None]] = []
    for entry in cfg.skills:
        for name in entry.include:
            ref = entry.ref if entry.ref is not None else None
            ordered.append((name, entry.source, ref))
    assert [name for name, _, _ in ordered] == list(DECLARED_MEMBERS)
    assert {source for _, source, _ in ordered} == {PINNED_SOURCE}
    assert {ref for _, _, ref in ordered} == {PINNED_REF}


def test_baked_prompts_exist_beside_the_configuration() -> None:
    cfg, faults = load_config(BAKED_CONFIG)
    assert not faults
    assert cfg is not None
    base = BAKED_CONFIG.parent.resolve()
    seen: list[str] = []
    for workflow in cfg.workflows.values():
        for step in workflow.steps.values():
            agent = step.agent
            if agent is None:
                continue
            for instruction in agent.instructions:
                locator = instruction.prompt
                if locator is None or locator in seen:
                    continue
                seen.append(locator)
                candidate = (base / locator).resolve()
                assert candidate.is_file(), f"prompt {locator!r} is missing"
                assert candidate.read_bytes(), f"prompt {locator!r} is empty"
    assert seen == ["prompts/implement-policy.md", "prompts/review-policy.md"]


def test_baked_policy_reviews_match_the_declared_membership() -> None:
    cfg, faults = load_config(BAKED_CONFIG)
    assert not faults
    assert cfg is not None
    declared = {name for entry in cfg.skills for name in entry.include}

    _, policy, policy_faults = load_policy_file(BAKED_POLICY)
    assert not policy_faults, [f"{f.path}: {f.detail}" for f in policy_faults]
    assert policy is not None
    assert policy.schema_version == 1
    assert sorted(review.name for review in policy.reviews) == sorted(declared)
    for review in policy.reviews:
        assert review.source_identity == PINNED_SOURCE
        assert set(review.requires) <= declared, (
            f"skill {review.name!r} requires an undeclared member"
        )


def _implement_workflow() -> Workflow:
    cfg, faults = load_config(BAKED_CONFIG)
    assert not faults
    assert cfg is not None
    return cfg.workflows["implement"]


def _reachable_ends(
    workflow: Workflow, removed_edges: frozenset[tuple[str, str]] = frozenset()
) -> set[tuple[str, str]]:
    """`(step, end-category)` pairs reachable from the start, minus removed Routes."""
    seen, frontier = {workflow.start}, [workflow.start]
    ends: set[tuple[str, str]] = set()
    while frontier:
        step_id = frontier.pop()
        for result, target in workflow.effective_routes(step_id).items():
            if (step_id, result) in removed_edges:
                continue
            if target.end is not None:
                ends.add((step_id, target.end))
            elif target.step is not None and target.step not in seen:
                seen.add(target.step)
                frontier.append(target.step)
    return ends


def test_implement_declares_the_delivery_steps_and_no_auto_merge() -> None:
    workflow = _implement_workflow()
    assert workflow.start == "preflight"
    ops = {sid: step.operation for sid, step in workflow.steps.items()}
    assert ops["preflight"] == "check-readiness"
    assert ops["validate"] == "run-validation"
    assert ops["push"] == "commit-and-push"
    assert ops["open-pr"] == "open-pull-request"
    assert "enable-auto-merge" not in ops.values()


def test_implement_completes_only_through_open_pr_after_validation() -> None:
    workflow = _implement_workflow()

    # `completed` is ended only by `open-pr`, on `opened` / `already-open`.
    completing = {
        (sid, result)
        for sid in workflow.steps
        for result, target in workflow.effective_routes(sid).items()
        if target.end == "completed"
    }
    assert completing == {("open-pr", "opened"), ("open-pr", "already-open")}

    # Without the `validate.passed` edge, `completed` is unreachable.
    ends = _reachable_ends(workflow, frozenset({("validate", "passed")}))
    assert not any(end == "completed" for _, end in ends)
    assert any(end == "completed" for _, end in _reachable_ends(workflow))

    # `open-pr` is entered only from `push`, so a pushed revision comes first.
    entering_open_pr = {
        sid
        for sid in workflow.steps
        for target in workflow.effective_routes(sid).values()
        if target.step == "open-pr"
    }
    assert entering_open_pr == {"push"}


def test_implement_routes_and_bounds_the_validation_loop() -> None:
    workflow = _implement_workflow()
    routes = workflow.effective_routes
    assert routes("process")["done"].step == "validate"
    assert routes("validate")["passed"].step == "push"
    assert routes("validate")["failed"].step == "process"
    assert workflow.steps["validate"].max_executions == 3
    assert workflow.steps["process"].max_executions == 3
    assert routes("push")["pushed"].step == "open-pr"
    assert routes("open-pr")["requirement-unmet"].step == "hard-handoff"
    assert routes("preflight")["not-ready"].end == "blocked"
    assert routes("process")["blocked"].end == "blocked"
