"""Worker startup phases: order and one direct test per phase (issue #739).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §4. Each
``start()`` phase is a named function with explicit inputs; this module
calls every one directly and asserts ``start()`` runs them in contract
order. Port-level order (``skill-bundle``, ``github``, ``provider``) and
the refusal plumbing stay covered by :mod:`tests.test_worker_run`.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from support.fake_step_tracker import FakeStepTracker
from support.scripted_model import ScriptedModel
from worker_fakes import WorkerFakes, make_worker_ports

from coding_agent.ledger.store import RunLedger
from coding_agent.runtime.redaction import SecretRegistry
from coding_agent.worker import startup as startup_module
from coding_agent.worker.startup import (
    Ready,
    SkillDeploymentCheck,
    StartupRefusal,
    StartupRefused,
    _startup_phase_archive_repair,
    _startup_phase_configuration,
    _startup_phase_credentials,
    _startup_phase_finalize_ready,
    _startup_phase_finalize_ready_assemble,
    _startup_phase_github_checks,
    _startup_phase_operator_store,
    _startup_phase_project_profile,
    _startup_phase_project_profile_deferred,
    _startup_phase_provider_capability,
    _startup_phase_redaction_registry,
    _startup_phase_run_ledger,
    _startup_phase_skill_bundle,
    _startup_phase_startup_recovery,
    _startup_phase_toolchain_matrix,
    _startup_phase_volume_lock,
    _StartupState,
    start,
)

_CONFIG_TEXT = """\
version: 4

target:
  kind: github
  repository: example-owner/example-repo
  base-branch: main
  token-env: GITHUB_TOKEN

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

worker:
  poll-interval-seconds: 5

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

_PHASE_ORDER = (
    "configuration",
    "redaction_registry",
    "tracing",
    "volume_lock",
    "operator_store",
    "toolchain_matrix",
    "project_profile",
    "skill_bundle",
    "credentials",
    "github_checks",
    "project_profile_deferred",
    "provider_capability",
    "run_ledger",
    "archive_repair",
    "startup_recovery",
    "finalize_ready_assemble",
    "finalize_ready",
)


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "workflows.yaml"
    path.write_text(_CONFIG_TEXT)
    return path


def _write_matrix(tmp_path: Path) -> Path:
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
        )
    )
    return path


def _deployment(tmp_path: Path) -> SkillDeploymentCheck:
    return SkillDeploymentCheck(
        policy=tmp_path / "skill-policy.json",
        bundle_dir=tmp_path / "bundle",
        home=tmp_path / "home",
    )


@contextmanager
def _open_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[_StartupState, WorkerFakes, Path]]:
    """A fresh startup state with credential env set and fakes attached."""
    monkeypatch.setenv("GITHUB_TOKEN", "github_pat_testtoken")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    config = _write_config(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    fakes = make_worker_ports(model=ScriptedModel([]), tracker=FakeStepTracker())
    stack = ExitStack()
    try:
        state = _StartupState(
            config=config,
            workflow="implement",
            state_dir=state_dir,
            skill_deployment=_deployment(tmp_path),
            toolchain_matrix_path=None,
            ports=fakes.ports,
            stack=stack,
        )
        state.startup_started = time.monotonic()
        yield state, fakes, config
    finally:
        stack.close()


def _run_prefix_through_operator_store(state: _StartupState, config: Path) -> None:
    _startup_phase_configuration(state, config=config, workflow="implement")
    _startup_phase_redaction_registry(state, config=config)
    _startup_phase_volume_lock(state, state_dir=state.state_dir, stack=state.stack)
    _startup_phase_operator_store(
        state, state_dir=state.state_dir, stack=state.stack
    )


def test_startup_runs_phases_in_contract_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``start()`` calls the seventeen phases in §4 order on one state."""
    order: list[str] = []
    seen: list[int] = []

    def _recorder(name: str) -> Any:
        def _stub(state: _StartupState, *args: Any, **kwargs: Any) -> Any:
            order.append(name)
            seen.append(id(state))
            if name == "finalize_ready":
                return Mock(spec=Ready)
            return None

        return _stub

    for name in _PHASE_ORDER:
        monkeypatch.setattr(
            startup_module, f"_startup_phase_{name}", _recorder(name)
        )
    config = _write_config(tmp_path)
    fakes = make_worker_ports(model=ScriptedModel([]), tracker=FakeStepTracker())
    start(
        config=config,
        workflow="implement",
        state_dir=tmp_path / "state",
        skill_deployment=_deployment(tmp_path),
        ports=fakes.ports,
    )
    short = [name.removeprefix("_startup_phase_") for name in order]
    assert short == list(_PHASE_ORDER)
    assert len(set(seen)) == 1


def test_startup_refusal_keeps_the_refusing_phase_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A phase refusal still returns the phase name, unchanged."""

    def _refuse(state: _StartupState, *args: Any, **kwargs: Any) -> None:
        raise StartupRefused("configuration", "boom")

    monkeypatch.setattr(startup_module, "_startup_phase_configuration", _refuse)
    config = _write_config(tmp_path)
    fakes = make_worker_ports(model=ScriptedModel([]), tracker=FakeStepTracker())
    refused = start(
        config=config,
        workflow="implement",
        state_dir=tmp_path / "state",
        skill_deployment=_deployment(tmp_path),
        ports=fakes.ports,
    )
    assert isinstance(refused, StartupRefusal)
    assert refused.phase == "configuration"
    assert refused.message == "boom"


def test_configuration_validates_the_selected_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 1 validates the configuration before anything else runs."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _startup_phase_configuration(state, config=config, workflow="implement")
        assert state.selected.id == "implement"
        assert (state.owner, state.repo) == ("example-owner", "example-repo")


def test_configuration_refuses_an_unknown_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 1 names ``configuration`` where the workflow is unknown."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_configuration(state, config=config, workflow="nope")
        assert excinfo.value.phase == "configuration"


def test_redaction_registry_covers_the_declared_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The registry redacts every declared credential from the first event."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _startup_phase_configuration(state, config=config, workflow="implement")
        _startup_phase_redaction_registry(state, config=config)
        assert isinstance(state.early_registry, SecretRegistry)
        assert "sk-ant-test" not in state.early_registry.redact("key sk-ant-test")
        assert "testtoken" not in state.early_registry.redact("tok github_pat_testtoken")


def test_volume_lock_refuses_a_second_holder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 2 takes the lock, and names ``volume-lock`` where held."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _startup_phase_configuration(state, config=config, workflow="implement")
        _startup_phase_redaction_registry(state, config=config)
        _startup_phase_volume_lock(
            state, state_dir=state.state_dir, stack=state.stack
        )
        assert state.volume_lock is not None
        with ExitStack() as second:
            with pytest.raises(StartupRefused) as excinfo:
                _startup_phase_volume_lock(
                    state, state_dir=state.state_dir, stack=second
                )
            assert excinfo.value.phase == "volume-lock"


def test_operator_store_opens_before_any_live_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 2b opens the store, the live view and the listener."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        assert state.ledger_path == state.state_dir / "run-ledger.sqlite3"
        assert state.store is not None
        assert state.live is not None
        assert state.operator_listener is not None
        assert state.operator_started_at is not None


def test_toolchain_matrix_loads_and_names_a_bad_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The matrix loads explicitly, and names ``toolchain-matrix`` if not."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        matrix_path = _write_matrix(tmp_path)
        _startup_phase_toolchain_matrix(state, toolchain_matrix_path=matrix_path)
        assert state.matrix is not None
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_toolchain_matrix(
                state, toolchain_matrix_path=tmp_path / "missing.json"
            )
        assert excinfo.value.phase == "toolchain-matrix"


def test_project_profile_skips_a_contract_free_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workflow needing no Validation Contract keeps the skipped line."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        assert state.profile_deferred is False


def test_skill_bundle_verifies_and_refuses_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 3 builds run inputs, or names ``skill-bundle`` on refusal."""
    from coding_agent.skillbundle.deployment import RunVerificationRefusal

    with _open_state(tmp_path, monkeypatch) as (state, fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        assert state.run_inputs is not None
        assert fakes.order == ["skill-bundle"]
        refused_fakes = make_worker_ports(
            model=ScriptedModel([]),
            tracker=FakeStepTracker(),
            skill_refusal=RunVerificationRefusal(error="boom"),
        )
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_skill_bundle(
                state,
                skill_deployment=state.skill_deployment,
                ports=refused_fakes.ports,
            )
        assert excinfo.value.phase == "skill-bundle"


def test_credentials_require_the_selected_keys_before_any_live_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The credentials phase names itself while a selected key is missing."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        assert state.token_env == "GITHUB_TOKEN"
        assert state.api_key_env == "ANTHROPIC_API_KEY"
        monkeypatch.delenv("GITHUB_TOKEN")
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_credentials(state, config=config)
        assert excinfo.value.phase == "credentials"


def test_github_checks_build_the_tracker_and_guard_the_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 4 checks GitHub without mutating, or names ``github-checks``."""
    with _open_state(tmp_path, monkeypatch) as (state, fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(
            state, config=config, ports=state.ports
        )
        assert state.tracker is fakes.github.tracker
        assert state.identity.login == "coding-agent"
        assert fakes.github.tracker_calls != []
        monkeypatch.delenv("GITHUB_TOKEN")
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_github_checks(
                state, config=config, ports=state.ports
            )
        assert excinfo.value.phase == "github-checks"


def test_deferred_project_profile_is_a_no_op_without_a_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a deferred read the phase touches no collaborator."""
    with _open_state(tmp_path, monkeypatch) as (state, fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=state.ports)
        calls_before = list(fakes.github.tracker_calls)
        assert state.profile_deferred is False
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        assert fakes.github.tracker_calls == calls_before


def test_provider_capability_pins_the_selected_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 5 pins the selected model, or names ``provider-capability``."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=state.ports)
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        _startup_phase_provider_capability(
            state, config=config, ports=state.ports
        )
        assert state.pins["sonnet"] is not None
        assert state.model is not None
        assert state.context_window is not None
        assert state.output_cap is not None
        monkeypatch.delenv("ANTHROPIC_API_KEY")
        with pytest.raises(StartupRefused) as excinfo:
            _startup_phase_provider_capability(
                state, config=config, ports=state.ports
            )
        assert excinfo.value.phase == "provider-capability"


def test_run_ledger_opens_and_pins_the_effective_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Step 6 opens the ledger and pins prompts, registry and config."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=state.ports)
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        _startup_phase_provider_capability(state, config=config, ports=state.ports)
        _startup_phase_run_ledger(
            state, state_dir=state.state_dir, stack=state.stack
        )
        assert isinstance(state.ledger, RunLedger)
        assert list(state.unfinished) == []
        assert state.registry is state.early_registry
        assert state.pinned_configuration is not None
        assert state.activation_registry is state.run_inputs.registry


def test_archive_repair_sweeps_an_empty_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Archive repair is best-effort and never refuses startup."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_archive_repair(state, state_dir=state.state_dir)
        assert state.repair_summary["scanned"] == 0
        assert state.repair_summary["repaired"] == 0


def test_startup_recovery_marks_ready_with_no_unfinished_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With an empty ledger recovery marks readiness, not recovery."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=state.ports)
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        _startup_phase_provider_capability(state, config=config, ports=state.ports)
        _startup_phase_run_ledger(
            state, state_dir=state.state_dir, stack=state.stack
        )
        _startup_phase_archive_repair(state, state_dir=state.state_dir)
        _startup_phase_startup_recovery(state)
        assert state.live is not None
        assert state.live.is_ready()
        assert not state.live.is_recovering()


def test_finalize_ready_assemble_builds_intake_configs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Assembly wires claim, pickup and relay configs without selecting."""
    with _open_state(tmp_path, monkeypatch) as (state, _fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=state.ports)
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        _startup_phase_provider_capability(state, config=config, ports=state.ports)
        _startup_phase_run_ledger(
            state, state_dir=state.state_dir, stack=state.stack
        )
        _startup_phase_archive_repair(state, state_dir=state.state_dir)
        _startup_phase_startup_recovery(state)
        _startup_phase_finalize_ready_assemble(
            state,
            state_dir=state.state_dir,
            ports=state.ports,
            stack=state.stack,
        )
        assert state.claim_config.workflow_id == "implement"
        assert state.pickup_config is None
        assert state.relay_config is None
        assert state.mirror_dir.name == "example-repo.git"
        assert state.command_runner is not None


def test_finalize_ready_hands_over_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last phase returns the Ready handover for the poll loop."""
    with _open_state(tmp_path, monkeypatch) as (state, fakes, config):
        _run_prefix_through_operator_store(state, config)
        _startup_phase_toolchain_matrix(
            state, toolchain_matrix_path=_write_matrix(tmp_path)
        )
        _startup_phase_project_profile(state, config=config)
        _startup_phase_skill_bundle(
            state, skill_deployment=state.skill_deployment, ports=state.ports
        )
        _startup_phase_credentials(state, config=config)
        _startup_phase_github_checks(state, config=config, ports=state.ports)
        _startup_phase_project_profile_deferred(state, ports=state.ports)
        _startup_phase_provider_capability(state, config=config, ports=state.ports)
        _startup_phase_run_ledger(
            state, state_dir=state.state_dir, stack=state.stack
        )
        _startup_phase_archive_repair(state, state_dir=state.state_dir)
        _startup_phase_startup_recovery(state)
        _startup_phase_finalize_ready_assemble(
            state,
            state_dir=state.state_dir,
            ports=state.ports,
            stack=state.stack,
        )
        ready = _startup_phase_finalize_ready(
            state,
            state_dir=state.state_dir,
            ports=state.ports,
            stack=state.stack,
        )
        assert isinstance(ready, Ready)
        assert ready.workflow.id == "implement"
        assert ready.tracker is fakes.github.tracker
        assert ready.code_host is fakes.github.tracker
        assert len(fakes.github.tracker_calls) == 2
        first, second = fakes.github.tracker_calls
        assert first == second
        assert first["owner"] == second["owner"]
        assert first["token"] == second["token"]
        assert ready.ledger is state.ledger
