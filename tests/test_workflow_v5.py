"""GitHub Workflow Configuration v4 and v5 on one Worker release (issue #829).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2 (both
supported configurations) and §4/§16 (startup and recovery), plus ADR 0038.

``version: 4`` keeps the flat GitHub ``target``; ``version: 5`` splits it
into ``code-host`` plus an omitted or explicit ``{kind: github}`` tracker
sharing the Code Host repository, credential and Agent Identity. Both
versions resolve into the same Worker runtime, pin into the same Run
Ledger, and recover under their recorded version: a version switch with
unfinished work refuses before the first Claim, and a ``version: 5``
recovery refuses a changed binding before any lookup, replay or Claim
cleanup.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import ExitStack
from pathlib import Path

import pytest
from support.effective_config import TEST_PIN, TEST_PRICES, full_effective_configuration
from support.fake_step_tracker import FakeStepTracker
from support.run_inputs import make_run_inputs
from support.scripted_model import ScriptedModel
from support.workflow_config import load_config
from worker_fakes import WorkerFakes, make_worker_ports

from coding_agent.inputs.claim import ClaimConfig, ConfirmedClaim, sweep_and_claim
from coding_agent.inputs.github import DEFAULT_BASE_URL
from coding_agent.inputs.port import LabeledEvent, TrackedInput
from coding_agent.ledger.store import RunLedger, digest_effective_configuration
from coding_agent.runtime.git import target_repository_url
from coding_agent.worker.run import (
    BindingMismatchRefused,
    recover_unfinished_step_attempts,
)
from coding_agent.worker.startup import (
    SkillDeploymentCheck,
    StartupRefused,
    _startup_phase_configuration,
    _startup_phase_credentials,
    _startup_phase_github_checks,
    _startup_phase_operator_store,
    _startup_phase_project_profile,
    _startup_phase_project_profile_deferred,
    _startup_phase_provider_capability,
    _startup_phase_redaction_registry,
    _startup_phase_run_ledger,
    _startup_phase_skill_bundle,
    _startup_phase_toolchain_matrix,
    _startup_phase_volume_lock,
    _StartupState,
)
from coding_agent.workflow.configuration import LoadedWorkflowConfiguration
from coding_agent.workflow.effective import (
    build_effective_configuration,
    build_verified_bindings,
    effective_base_branch,
    effective_bindings,
    effective_config_version,
    effective_selection_label,
    find_binding_mismatch,
    is_full_effective_configuration,
)
from coding_agent.workflow.schema import (
    AttemptCeiling,
    InputDecl,
    ModelDecl,
    ModelPrices,
    RouteTarget,
    TargetCodeHost,
    TargetTracker,
    TargetV5,
    WorkerSettings,
    Workflow,
    WorkflowConfiguration,
    WorkflowStep,
)

LABEL = "agent:implement"
REPO = "example-owner/example-repo"

_V4_TARGET = """\
target:
  kind: github
  repository: example-owner/example-repo
  base-branch: main
  token-env: GITHUB_TOKEN
"""

_V5_TARGET = """\
target:
  code-host:
    kind: github
    repository: example-owner/example-repo
    token-env: GITHUB_TOKEN
  base-branch: main
"""

_V5_EXPLICIT_TARGET = """\
target:
  code-host:
    kind: github
    repository: example-owner/example-repo
    token-env: GITHUB_TOKEN
  tracker:
    kind: github
  base-branch: main
"""

_MODELS = """\
models:
  sonnet:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
    context-threshold-tokens: 80000
    output-cap-tokens: 32000
"""

_ISSUE_WORKFLOWS = """\
workflows:
  implement:
    model: sonnet
    input: {type: issue, label: agent:implement}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: work
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      work:
        agent:
          tools: [workspace-read]
          results:
            done: {}
        routes: {done: {end: completed}}
"""

_PR_WORKFLOWS = """\
workflows:
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: ci
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      ci:
        operation: read-ci-status
        routes: {red: {end: failed}, green: {end: completed}, pending: {end: unfinished}, none: {end: unfinished}}
"""


def _write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "workflows.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _write_run_matrix(tmp_path: Path) -> Path:
    """A minimal toolchain matrix the startup toolchain phase accepts."""
    path = tmp_path / "toolchain-matrix.json"
    path.write_text(
        json.dumps(
            {
                "schema": 2,
                "toolchains": {
                    "python": {
                        "version": "3.13.9",
                        "package_managers": {"uv": {"version": "0.12.8"}},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _v4_text(workflows: str = _ISSUE_WORKFLOWS) -> str:
    return "version: 4\n" + _V4_TARGET + _MODELS + workflows


def _v5_text(workflows: str = _ISSUE_WORKFLOWS, *, explicit_tracker: bool = False) -> str:
    target = _V5_EXPLICIT_TARGET if explicit_tracker else _V5_TARGET
    return "version: 5\n" + target + _MODELS + workflows


def _without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("LITELLM_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("LITELLM_PROXY_URL", raising=False)


def _with_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_testtoken")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")


def _workflow(
    workflow_id: str = "implement",
    label: str = LABEL,
    end_labels: tuple[str, ...] = ("pinned-done",),
) -> Workflow:
    return Workflow(
        id=workflow_id,
        model="sonnet",
        input=InputDecl(type="issue", label=label),
        ceiling=AttemptCeiling(
            cost_usd=20,
            effective_tokens=1000,
            tool_calls=10,
            wall_clock_minutes=5,
        ),
        outcomes={"completed": end_labels},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=None,
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )


def _issue_input(number: int, created_at: str, label: str = LABEL) -> TrackedInput:
    return TrackedInput(
        number=number,
        input_type="issue",
        title=f"Add a greeting {number}",
        body="## Acceptance criteria\n- [ ] `greet` returns a greeting\n",
        is_open=True,
        labels=(label,),
        assignees=(),
        created_at=created_at,
        author_login="human",
        author_id=7,
    )


def _tracker_with_issue(number: int, label: str = LABEL) -> FakeStepTracker:
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    tracker.inputs[number] = _issue_input(number, "2026-10-01T00:00:00Z", label)
    tracker.labeled_events[(number, label)] = LabeledEvent(
        label=label,
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )
    return tracker


def _test_bindings(**overrides: object) -> dict[str, dict[str, object]]:
    """The verified bindings the fake startup probes report (ADR 0038)."""
    endpoint = DEFAULT_BASE_URL
    repository = REPO
    bindings = build_verified_bindings(
        provider="github",
        endpoint=endpoint,
        repository=repository,
        repository_id=123456,
        owner_id=789,
        account_id=999,
        account_login="coding-agent",
        base_branch="main",
        token_env="GITHUB_TOKEN",
        tracker_write_address=f"{endpoint}/repos/{REPO}/issues",
        code_host_write_address=target_repository_url("example-owner", "example-repo"),
    )
    for key, value in overrides.items():
        role, _, field = key.partition(".")
        assert role in bindings, f"unknown binding role {role!r}"
        bindings[role][field] = value
    return bindings


def _v5_record(
    workflow: Workflow,
    *,
    bindings: Mapping[str, Mapping[str, object]] | None = None,
    base_branch: str = "main",
    tracker: TargetTracker | None = None,
) -> dict[str, object]:
    """A full-shape ``version: 5`` Effective Configuration record."""
    config = WorkflowConfiguration(
        version=5,
        target=TargetV5(
            code_host=TargetCodeHost(
                kind="github",
                repository=REPO,
                token_env="GITHUB_TOKEN",
            ),
            tracker=tracker,
            base_branch=base_branch,
        ),
        models={
            "sonnet": ModelDecl(
                id="sonnet",
                provider="anthropic",
                model="claude-sonnet-5",
                endpoint="messages",
                effort="medium",
                api_key_env="ANTHROPIC_API_KEY",
                prices=ModelPrices(
                    input=2.00, output=10.00, cache_read=0.20, cache_write=2.50
                ),
                output_cap_tokens=32000,
                context_threshold_tokens=80000,
                context_window_tokens=1000000,
            )
        },
        worker=WorkerSettings(),
        workflows={workflow.id: workflow},
        skills=(),
        source=Path("workflows.yaml"),
    )
    loaded = LoadedWorkflowConfiguration(
        path=Path("workflows.yaml"), raw=b"", config=config
    )
    run_inputs = make_run_inputs(loaded)
    pinned = dict(bindings) if bindings is not None else dict(_test_bindings())
    return build_effective_configuration(
        run_inputs, workflow=workflow, pin=TEST_PIN, prices=TEST_PRICES,
        bindings={role: dict(section) for role, section in pinned.items()},
    )


def _claim_config(
    workflow: Workflow, record: Mapping[str, object]
) -> ClaimConfig:
    return ClaimConfig(
        workflow_id=workflow.id,
        input_type="issue",
        selection_label=workflow.input.label,
        base_branch="main",
        agent_login="coding-agent",
        agent_id=1001,
        effective_configuration=record,
    )


def _deployment(tmp_path: Path) -> SkillDeploymentCheck:
    return SkillDeploymentCheck(
        policy=tmp_path / "skill-policy.json",
        bundle_dir=tmp_path / "bundle",
        home=tmp_path / "home",
    )


def _open_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    text: str,
    *,
    tracker: FakeStepTracker | None = None,
) -> tuple[_StartupState, WorkerFakes, Path, ExitStack]:
    """A fresh startup state for ``text`` with credential env set and fakes."""
    _with_env(monkeypatch)
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = _write_config(tmp_path, text)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    fakes = make_worker_ports(
        model=ScriptedModel([]),
        tracker=tracker if tracker is not None else FakeStepTracker(),
    )
    stack = ExitStack()
    state = _StartupState(
        config=config,
        workflow="implement",
        state_dir=state_dir,
        skill_deployment=_deployment(tmp_path),
        toolchain_matrix_path=_write_run_matrix(tmp_path),
        ports=fakes.ports,
        stack=stack,
    )
    return state, fakes, config, stack


def _run_prefix_through_provider(
    state: _StartupState, config: Path
) -> None:
    _startup_phase_configuration(state, config=config, workflow="implement")
    _startup_phase_redaction_registry(state, config=config)
    _startup_phase_volume_lock(state, state_dir=state.state_dir, stack=state.stack)
    _startup_phase_operator_store(
        state, state_dir=state.state_dir, stack=state.stack
    )
    _startup_phase_toolchain_matrix(state, toolchain_matrix_path=state.toolchain_matrix_path)
    _startup_phase_project_profile(state, config=config)
    _startup_phase_skill_bundle(
        state, skill_deployment=state.skill_deployment, ports=state.ports
    )
    _startup_phase_credentials(state, config=config)
    _startup_phase_github_checks(state, config=config, ports=state.ports)
    _startup_phase_project_profile_deferred(state, ports=state.ports)
    _startup_phase_provider_capability(state, config=config, ports=state.ports)


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[RunLedger]:
    handle = RunLedger(tmp_path / "state" / "run-ledger.sqlite3")
    yield handle
    handle.close()


# --- §2.1: the v5 schema alongside v4 ------------------------------------------


def test_v5_omitted_tracker_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``version: 5`` accepts an omitted tracker and pins target-level fields."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _v5_text())

    cfg, faults = load_config(config)

    assert faults == []
    assert cfg is not None
    assert cfg.version == 5
    assert cfg.target.repository == REPO
    assert cfg.target.base_branch == "main"


def test_v5_explicit_github_tracker_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``version: 5`` accepts ``tracker: {kind: github}`` on the Code Host."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _v5_text(explicit_tracker=True))

    cfg, faults = load_config(config)

    assert faults == []
    assert cfg is not None
    assert cfg.version == 5
    assert cfg.target.repository == REPO
    assert cfg.target.token_env == "GITHUB_TOKEN"
    assert cfg.target.base_branch == "main"


def test_v4_flat_target_still_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``version: 4`` keeps the existing flat GitHub target."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _v4_text())

    cfg, faults = load_config(config)

    assert faults == []
    assert cfg is not None
    assert cfg.version == 4
    assert cfg.target.repository == REPO


def test_v5_with_flat_target_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``version: 5`` with a flat ``target`` names the target path."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _v4_text().replace("version: 4", "version: 5"))

    cfg, faults = load_config(config)

    assert cfg is None
    assert faults != []
    assert any("target" in fault.path for fault in faults)


def test_v5_rejects_non_github_tracker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``version: 5`` only accepts the GitHub tracker: ``jira`` is refused."""
    _without_env(monkeypatch)
    text = _v5_text().replace(
        "  base-branch: main\n",
        "  tracker:\n    kind: jira\n  base-branch: main\n",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert cfg is None
    assert faults != []
    assert any("tracker" in fault.path for fault in faults)


def test_v5_rejects_both_api_url_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``api-url`` and ``api-url-env`` stay mutually exclusive on v5."""
    _without_env(monkeypatch)
    text = _v5_text().replace(
        "    token-env: GITHUB_TOKEN\n",
        "    token-env: GITHUB_TOKEN\n    api-url: https://example.invalid\n"
        "    api-url-env: GITHUB_API_URL\n",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert cfg is None
    assert faults != []
    assert any("code-host" in fault.path for fault in faults)


def test_v5_requires_code_host_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``version: 5`` requires the Code Host repository."""
    _without_env(monkeypatch)
    text = _v5_text().replace("    repository: example-owner/example-repo\n", "")
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert cfg is None
    assert faults != []
    assert any("code-host" in fault.path for fault in faults)


# --- §2.1: both versions resolve into the same runtime ------------------------


def test_v4_and_v5_resolve_into_the_same_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v4, v5-omitted and v5-explicit read the same repo, credential and branch."""
    _without_env(monkeypatch)
    v4_path = tmp_path / "v4.yaml"
    v4_path.write_text(_v4_text(), encoding="utf-8")
    omitted_path = tmp_path / "v5.yaml"
    omitted_path.write_text(_v5_text(), encoding="utf-8")
    explicit_path = tmp_path / "v5-explicit.yaml"
    explicit_path.write_text(_v5_text(explicit_tracker=True), encoding="utf-8")

    v4, v4_faults = load_config(v4_path)
    omitted, omitted_faults = load_config(omitted_path)
    explicit, explicit_faults = load_config(explicit_path)

    assert v4_faults == [] and omitted_faults == [] and explicit_faults == []
    assert v4 is not None and omitted is not None and explicit is not None
    for cfg in (v4, omitted, explicit):
        assert cfg.target.repository == REPO
        assert cfg.target.token_env == "GITHUB_TOKEN"
        assert cfg.target.api_url is None
        assert cfg.target.api_url_env is None
        assert cfg.target.base_branch == "main"
        assert cfg.target.profile is None
        owner, separator, repo = cfg.target.repository.partition("/")
        assert separator == "/" and owner == "example-owner" and repo == "example-repo"
    assert v4.version == 4
    assert omitted.version == 5
    assert explicit.version == 5


def test_v5_explicit_tracker_shares_the_code_host_binding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The explicit tracker carries only ``kind``: repo and token stay shared."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _v5_text(explicit_tracker=True))

    cfg, faults = load_config(config)

    assert faults == []
    assert cfg is not None
    target = cfg.target
    assert isinstance(target, TargetV5)
    assert target.tracker == TargetTracker(kind="github")
    assert target.code_host.repository == REPO
    assert target.code_host.token_env == "GITHUB_TOKEN"
    assert target.kind == "github"
    assert target.repository == REPO
    assert target.token_env == "GITHUB_TOKEN"


def test_v5_issue_claim_pins_the_v5_record(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Issue delivery and Claim work under v5 exactly as under v4."""
    workflow = _workflow()
    record = _v5_record(workflow)
    tracker = _tracker_with_issue(7)

    claimed = sweep_and_claim(tracker, tracker, ledger, _claim_config(workflow, record))

    assert isinstance(claimed, ConfirmedClaim)
    assert (claimed.attempt_id, claimed.n) == ("implement#7/1", 1)
    stored = ledger.get_attempt("implement#7/1")
    assert stored.effective_configuration_digest == digest_effective_configuration(
        record
    )
    assert effective_config_version(stored.effective_configuration) == 5
    assert effective_selection_label(stored.effective_configuration) == LABEL
    assert effective_base_branch(stored.effective_configuration) == "main"


def test_v5_pull_request_input_claims_like_v4(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """Pull-request input Claims under a v5 record."""
    workflow = Workflow(
        id="implement",
        model="sonnet",
        input=InputDecl(type="pull-request", label="agent:review"),
        ceiling=AttemptCeiling(
            cost_usd=20,
            effective_tokens=1000,
            tool_calls=10,
            wall_clock_minutes=5,
        ),
        outcomes={"completed": ("pinned-done",)},
        start="work",
        defaults_routes={
            "error": RouteTarget(end="failed"),
            "limit-exceeded": RouteTarget(end="unfinished"),
        },
        steps={
            "work": WorkflowStep(
                id="work",
                agent=None,
                max_executions=1,
                routes={"done": RouteTarget(end="completed")},
            ),
        },
    )
    record = _v5_record(workflow)
    tracker = FakeStepTracker(agent_login="coding-agent", agent_id=1001)
    tracker.inputs[11] = TrackedInput(
        number=11,
        input_type="pull-request",
        title="Review me 11",
        body="body",
        is_open=True,
        labels=("agent:review",),
        assignees=(),
        created_at="2026-10-01T00:00:00Z",
        author_login="human",
        author_id=7,
        draft=False,
        merged=False,
        head_sha="h" * 40,
        head_branch="feature",
        head_repo="octocat/sandbox",
        base_branch="main",
    )
    tracker.labeled_events[(11, "agent:review")] = LabeledEvent(
        label="agent:review",
        actor_login="human",
        actor_id=7,
        actor_type="User",
        created_at="2026-10-01T00:00:00Z",
    )
    config = ClaimConfig(
        workflow_id=workflow.id,
        input_type="pull-request",
        selection_label="agent:review",
        base_branch="main",
        agent_login="coding-agent",
        agent_id=1001,
        effective_configuration=record,
    )

    claimed = sweep_and_claim(
        tracker,
        tracker,
        ledger,
        config,
        merge_base_resolver=lambda head, tip: "m" * 40,
    )

    assert isinstance(claimed, ConfirmedClaim)
    assert claimed.attempt_id == "implement#11/1"


def test_v5_ci_status_declared_on_both_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``read-ci-status`` Workflow validates on v4 and on v5 alike."""
    from coding_agent.runtime.ci_status import config_uses_ci_status

    _without_env(monkeypatch)
    v4_path = tmp_path / "v4-ci.yaml"
    v4_path.write_text(_v4_text(_PR_WORKFLOWS), encoding="utf-8")
    v5_path = tmp_path / "v5-ci.yaml"
    v5_path.write_text(_v5_text(_PR_WORKFLOWS), encoding="utf-8")

    v4, v4_faults = load_config(v4_path)
    v5, v5_faults = load_config(v5_path)

    assert v4_faults == [] and v5_faults == []
    assert v4 is not None and v5 is not None
    assert config_uses_ci_status(v4) is True
    assert config_uses_ci_status(v5) is True


# --- §2.10: the v5 Effective Configuration pins both verified bindings -------


def test_build_verified_bindings_pins_the_identity_core() -> None:
    """Both roles share one repo, credential and identity; only writes differ."""
    bindings = _test_bindings()

    assert set(bindings) == {"tracker", "code_host"}
    tracker = bindings["tracker"]
    code_host = bindings["code_host"]
    for role in ("tracker", "code_host"):
        assert set(bindings[role]) == {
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
        }
    shared = {key: tracker[key] for key in tracker if key != "write_address"}
    assert shared == {
        "provider": "github",
        "endpoint": DEFAULT_BASE_URL,
        "repository": REPO,
        "repository_id": 123456,
        "owner_id": 789,
        "account_id": 999,
        "account_login": "coding-agent",
        "base_branch": "main",
        "token_env": "GITHUB_TOKEN",
    }
    assert shared == {key: code_host[key] for key in code_host if key != "write_address"}
    assert tracker["write_address"] == f"{DEFAULT_BASE_URL}/repos/{REPO}/issues"
    assert code_host["write_address"] == target_repository_url(
        "example-owner", "example-repo"
    )
    assert tracker["write_address"] != code_host["write_address"]


def test_v5_effective_record_pins_bindings_and_config_version() -> None:
    """The v5 record pins both bindings and ``config_version: 5`` in the core."""
    workflow = _workflow()
    record = _v5_record(workflow)

    assert is_full_effective_configuration(record) is True
    assert effective_config_version(record) == 5
    assert effective_bindings(record) == _test_bindings()
    assert record["config_version"] == 5


def test_bindings_join_the_covered_digest() -> None:
    """Pinning bindings moves the digest the ledger stores beside the record."""
    workflow = _workflow()
    record = _v5_record(workflow)
    unpinned = dict(record)
    del unpinned["bindings"]
    del unpinned["config_version"]

    assert digest_effective_configuration(record) != digest_effective_configuration(
        unpinned
    )


def test_v4_record_pins_neither_bindings_nor_v5_version() -> None:
    """A v4 record pins ``config_version: 4`` and no bindings, and stays full."""
    record = full_effective_configuration(_workflow())

    assert is_full_effective_configuration(record) is True
    assert effective_config_version(record) == 4
    assert effective_bindings(record) is None


def test_full_accepts_the_pre_v5_record_shape() -> None:
    """Records pinned before the v5 slice keep reading as full."""
    record = full_effective_configuration(_workflow())
    legacy = {
        key: value for key, value in record.items() if key != "config_version"
    }

    assert "config_version" not in legacy
    assert "bindings" not in legacy
    assert is_full_effective_configuration(legacy) is True
    assert effective_config_version(legacy) == 4


def test_v5_record_without_bindings_is_not_full() -> None:
    """A ``config_version: 5`` record without bindings refuses the strict gate."""
    record = _v5_record(_workflow())
    record.pop("bindings")

    assert is_full_effective_configuration(record) is False


def test_v4_record_with_bindings_is_not_full() -> None:
    """A ``version: 4`` record must not pin bindings."""
    record = full_effective_configuration(_workflow())
    record["bindings"] = _test_bindings()

    assert is_full_effective_configuration(record) is False


def test_find_binding_mismatch_reports_role_and_field() -> None:
    """The comparison names the first differing role and field."""
    current = _test_bindings()
    assert find_binding_mismatch(current, dict(current)) is None

    rotated = _test_bindings()
    assert find_binding_mismatch(current, rotated) is None

    changed = _test_bindings()
    changed["code_host"]["repository_id"] = 654321
    mismatch = find_binding_mismatch(current, changed)
    assert mismatch is not None
    role, field, old_value, new_value = mismatch
    assert (role, field, old_value, new_value) == (
        "code_host",
        "repository_id",
        123456,
        654321,
    )


# --- §4: startup pins the verified bindings before the first Claim -----------


def test_startup_v5_pins_both_verified_bindings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v5 startup pins endpoint, numeric ids, writes, branch and names."""
    state, fakes, config, stack = _open_state(tmp_path, monkeypatch, _v5_text())
    try:
        _run_prefix_through_provider(state, config)
        _startup_phase_run_ledger(
            state, state_dir=state.state_dir, stack=state.stack
        )
        assert state.pinned_configuration["config_version"] == 5
        assert state.pinned_configuration["bindings"] == _test_bindings()
        assert state.identity.login == "coding-agent"
        assert state.identity.account_id == 999
        assert state.startup.repository_id == 123456
        assert state.startup.owner_id == 789
        assert len(fakes.github.tracker_calls) == 2
        first, second = fakes.github.tracker_calls
        assert first == second
        assert first["base_url"] == DEFAULT_BASE_URL
    finally:
        stack.close()


def test_startup_v5_explicit_tracker_matches_omitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Omitted and explicit GitHub trackers pin the same v5 bindings."""
    omitted_state, _omitted, omitted_config, omitted_stack = _open_state(
        tmp_path / "omitted", monkeypatch, _v5_text()
    )
    explicit_state, _explicit, explicit_config, explicit_stack = _open_state(
        tmp_path / "explicit", monkeypatch, _v5_text(explicit_tracker=True)
    )
    try:
        _run_prefix_through_provider(omitted_state, omitted_config)
        _startup_phase_run_ledger(
            omitted_state,
            state_dir=omitted_state.state_dir,
            stack=omitted_state.stack,
        )
        _run_prefix_through_provider(explicit_state, explicit_config)
        _startup_phase_run_ledger(
            explicit_state,
            state_dir=explicit_state.state_dir,
            stack=explicit_state.stack,
        )
        assert (
            omitted_state.pinned_configuration["bindings"]
            == explicit_state.pinned_configuration["bindings"]
        )
    finally:
        omitted_stack.close()
        explicit_stack.close()


def test_startup_v4_and_v5_share_repo_credential_and_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both GitHub roles share one repository, credential and Agent Identity."""
    v4_state, v4_fakes, v4_config, v4_stack = _open_state(
        tmp_path / "v4", monkeypatch, _v4_text()
    )
    v5_state, v5_fakes, v5_config, v5_stack = _open_state(
        tmp_path / "v5", monkeypatch, _v5_text()
    )
    try:
        _run_prefix_through_provider(v4_state, v4_config)
        _run_prefix_through_provider(v5_state, v5_config)
        for state, fakes in ((v4_state, v4_fakes), (v5_state, v5_fakes)):
            assert (state.owner, state.repo) == ("example-owner", "example-repo")
            assert state.token_env == "GITHUB_TOKEN"
            assert state.identity.login == "coding-agent"
            assert state.identity.account_id == 999
            assert state.tracker is fakes.github.tracker
            assert state.code_host is fakes.github.tracker
        assert v4_state.identity_mode == v5_state.identity_mode
        assert v4_state.canonical_remote == v5_state.canonical_remote
    finally:
        v4_stack.close()
        v5_stack.close()


def test_startup_v5_shared_identity_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Where the owner id equals the Agent Identity, v5 reports a shared identity."""
    state, fakes, config, stack = _open_state(
        tmp_path,
        monkeypatch,
        _v5_text(),
        tracker=FakeStepTracker(
            agent_login="coding-agent", agent_id=999, owner_id=999
        ),
    )
    assert fakes.github.tracker is not None
    try:
        _run_prefix_through_provider(state, config)
        assert state.identity_mode == "shared-identity"
    finally:
        stack.close()


# --- §16.4: a version switch with unfinished work refuses ---------------------


def _seed_unfinished(state_dir: Path, record: Mapping[str, object]) -> None:
    ledger = RunLedger(state_dir / "run-ledger.sqlite3")
    try:
        ledger.open_attempt("implement#7/1", effective_configuration=record)
    finally:
        ledger.close()


def test_v5_startup_with_open_v4_attempt_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open v4 Attempt refuses a v5 start, directing back to the v4 YAML."""
    v4_state, _v4, v4_config, v4_stack = _open_state(
        tmp_path / "switch", monkeypatch, _v4_text()
    )
    try:
        _run_prefix_through_provider(v4_state, v4_config)
        _startup_phase_run_ledger(
            v4_state, state_dir=v4_state.state_dir, stack=v4_state.stack
        )
        v4_record = dict(v4_state.pinned_configuration)
    finally:
        v4_stack.close()
    _seed_unfinished(tmp_path / "switch" / "state", v4_record)

    v5_state, _v5, v5_config, v5_stack = _open_state(
        tmp_path / "switch", monkeypatch, _v5_text()
    )
    try:
        _run_prefix_through_provider(v5_state, v5_config)
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_run_ledger(
                v5_state, state_dir=v5_state.state_dir, stack=v5_state.stack
            )
        assert excinfo.value.phase == "run-ledger"
        assert "implement#7/1" in excinfo.value.message
        assert "version 4" in excinfo.value.message
        assert "existing version 4 YAML" in excinfo.value.message
    finally:
        v5_stack.close()


def test_v4_startup_with_open_v5_attempt_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An open v5 Attempt refuses a v4 start, directing back to the v5 YAML."""
    v5_state, _v5, v5_config, v5_stack = _open_state(
        tmp_path / "switch", monkeypatch, _v5_text()
    )
    try:
        _run_prefix_through_provider(v5_state, v5_config)
        _startup_phase_run_ledger(
            v5_state, state_dir=v5_state.state_dir, stack=v5_state.stack
        )
        v5_record = dict(v5_state.pinned_configuration)
    finally:
        v5_stack.close()
    assert v5_record["config_version"] == 5
    _seed_unfinished(tmp_path / "switch" / "state", v5_record)

    v4_state, _v4, v4_config, v4_stack = _open_state(
        tmp_path / "switch", monkeypatch, _v4_text()
    )
    try:
        _run_prefix_through_provider(v4_state, v4_config)
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_run_ledger(
                v4_state, state_dir=v4_state.state_dir, stack=v4_state.stack
            )
        assert excinfo.value.phase == "run-ledger"
        assert "implement#7/1" in excinfo.value.message
        assert "version 5" in excinfo.value.message
        assert "existing version 5 YAML" in excinfo.value.message
    finally:
        v4_stack.close()


def test_recovery_succeeds_under_the_recorded_v4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: RunLedger
) -> None:
    """After a refused switch, the recorded v4 YAML still recovers the Attempt."""
    workflow = _workflow()
    ledger.open_attempt(
        "implement#7/1", effective_configuration=full_effective_configuration(workflow)
    )
    tracker = _tracker_with_issue(7)

    summary = recover_unfinished_step_attempts(
        inputs=tracker, code_host=tracker, ledger=ledger, workflow=workflow
    )

    assert summary.settled == ("implement#7/1",)
    assert ledger.get_attempt("implement#7/1").state == "released"


# --- §16.1: v5 recovery uses the archived record and exact intent -------------


def test_v5_recovery_uses_the_archived_record_after_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: RunLedger
) -> None:
    """A changed Workflow still settles from the archived v5 record."""
    del tmp_path, monkeypatch
    archived = _v5_record(_workflow())
    ledger.open_attempt("implement#7/1", effective_configuration=archived)
    tracker = _tracker_with_issue(7)

    edited = _workflow(end_labels=("edited-done",))
    summary = recover_unfinished_step_attempts(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        workflow=edited,
        current_bindings=_test_bindings(),
    )

    assert summary.settled == ("implement#7/1",)
    assert ledger.get_attempt("implement#7/1").state == "released"


def test_v5_recovery_with_a_rotated_credential_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ledger: RunLedger
) -> None:
    """A rotated token proving the same binding recovers: no value is pinned."""
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_rotated-value")
    archived = _v5_record(_workflow())
    ledger.open_attempt("implement#7/1", effective_configuration=archived)
    tracker = _tracker_with_issue(7)

    summary = recover_unfinished_step_attempts(
        inputs=tracker,
        code_host=tracker,
        ledger=ledger,
        workflow=_workflow(),
        current_bindings=_test_bindings(),
    )

    assert summary.settled == ("implement#7/1",)
    assert ledger.get_attempt("implement#7/1").state == "released"


def test_v5_recovery_with_a_changed_binding_refuses_before_lookups(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A changed binding refuses before lookups, replay or Claim cleanup."""
    del tmp_path
    archived = _v5_record(_workflow())
    ledger.open_attempt("implement#7/1", effective_configuration=archived)
    tracker = _tracker_with_issue(7)
    before = list(tracker.call_names())
    changed = _test_bindings()
    changed["code_host"]["repository_id"] = 654321

    with pytest.raises(BindingMismatchRefused) as excinfo:
        recover_unfinished_step_attempts(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            workflow=_workflow(),
            current_bindings=changed,
        )

    assert "implement#7/1" in str(excinfo.value)
    assert "code_host" in str(excinfo.value)
    assert "repository_id" in str(excinfo.value)
    assert tracker.call_names() == before
    assert ledger.get_attempt("implement#7/1").state == "open"


def test_v5_recovery_without_current_bindings_refuses(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A pinned v5 Attempt refuses where the running Worker pins no bindings."""
    del tmp_path
    archived = _v5_record(_workflow())
    ledger.open_attempt("implement#7/1", effective_configuration=archived)
    tracker = _tracker_with_issue(7)

    with pytest.raises(BindingMismatchRefused) as excinfo:
        recover_unfinished_step_attempts(
            inputs=tracker,
            code_host=tracker,
            ledger=ledger,
            workflow=_workflow(),
            current_bindings=None,
        )

    assert "implement#7/1" in str(excinfo.value)
    assert ledger.get_attempt("implement#7/1").state == "open"


def test_v4_recovery_ignores_bindings(
    tmp_path: Path, ledger: RunLedger
) -> None:
    """A v4 Attempt carries no bindings and recovers with or without current."""
    del tmp_path
    workflow = _workflow()
    ledger.open_attempt(
        "implement#7/1", effective_configuration=full_effective_configuration(workflow)
    )

    summary = recover_unfinished_step_attempts(
        inputs=_tracker_with_issue(7),
        code_host=_tracker_with_issue(7),
        ledger=ledger,
        workflow=workflow,
        current_bindings=_test_bindings(),
    )

    assert summary.settled == ("implement#7/1",)


# --- §4.6: closed history across versions --------------------------------------


def test_closed_history_across_versions_lists_views_and_exports(
    tmp_path: Path,
) -> None:
    """Finished v4 and released v5 Attempts list, show and export together."""
    import io

    from coding_agent.operator.attempts import (
        export_manifest_document,
        list_attempts_page,
        show_attempt,
        write_export_tar,
    )

    ledger_path = tmp_path / "state" / "run-ledger.sqlite3"
    run_ledger = RunLedger(ledger_path)
    try:
        run_ledger.open_attempt(
            "implement#7/1",
            effective_configuration=full_effective_configuration(_workflow()),
        )
        run_ledger.set_attempt_state("implement#7/1", "finished")
        run_ledger.open_attempt(
            "implement#8/1", effective_configuration=_v5_record(_workflow())
        )
        run_ledger.set_attempt_state("implement#8/1", "released")
    finally:
        run_ledger.close()
    state_dir = tmp_path / "state"

    attempts, cursor = list_attempts_page(ledger_path)
    assert [entry["attempt_id"] for entry in attempts] == [
        "implement#8/1",
        "implement#7/1",
    ]
    assert cursor is None
    for attempt_id in ("implement#7/1", "implement#8/1"):
        shown = show_attempt(
            ledger_path=ledger_path, state_dir=state_dir, attempt_id=attempt_id
        )
        assert shown is not None
        assert shown["attempt"]["attempt_id"] == attempt_id
        document = export_manifest_document(
            attempt=dict(shown["attempt"]),
            files=list(shown["manifest"]),
        )
        from agent_operator_contract import documents as contract_documents

        assert contract_documents.validate_export_manifest(document) == []
        buffer = io.BytesIO()
        write_export_tar(
            archive_dir=None,
            document=document,
            entries=list(shown["manifest"]),
            fileobj=buffer,
        )
        assert len(buffer.getvalue()) > 0


def test_cli_schema_and_validate_cover_both_versions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``config schema`` dumps v4 and v5; ``validate`` accepts equivalent YAML."""
    from coding_agent import cli

    _without_env(monkeypatch)
    assert cli.main(["config", "schema", "--version", "4"]) == 0
    assert cli.main(["config", "schema", "--version", "5"]) == 0
    for text in (_v4_text(), _v5_text(), _v5_text(explicit_tracker=True)):
        path = _write_config(tmp_path, text)
        assert cli.main(["config", "validate", "--config", str(path)]) == 0
