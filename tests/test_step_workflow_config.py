"""Static validation of `version: 4` step-workflow configuration files.

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.7 (strict
parsing), §2.8 (trust and paths), §2.9 (``agent config validate`` is static
and offline; every refusal names the YAML path of every fault) and §3
(static validation).

Slice S1 of ``docs/plan/step-workflow-implementation-plan.md``, ported to
`version: 4` (issue #388): every invalid fixture carries a valid v4
envelope and still fails for its original defect, never via the version
refusal (SKV3-35 covers the `version: 2` refusal separately).

Matrix row ids: CFG-1 … CFG-39, CFG-43, CFG-44, CFG-45, CFG-46, SKV3-01,
SKV3-05, SKV3-35. The 35 prototype cases
(``tests/fixtures/workflows/invalid/01-…-35-…``) plus the S1 additions
(``36-…``–``41-…``) are the table-driven acceptance; each file carries its
``# expect:`` line. ``examples/workflows.yaml`` is the shipped valid case
(CFG-36).
"""

from __future__ import annotations

import re
import socket
from pathlib import Path

import pytest
from support.workflow_config import load_config

from coding_agent import cli
from coding_agent.workflow import WorkflowConfiguration
from coding_agent.workflow.parser import WorkflowConfigError

FIXTURES = Path(__file__).parent / "fixtures" / "workflows" / "invalid"
EXAMPLES = Path(__file__).parent.parent / "examples" / "workflows.yaml"


def _write_config(tmp_path: Path, text: str) -> Path:
    config = tmp_path / "workflows.yaml"
    config.write_text(text, encoding="utf-8")
    return config


def _minimal_config(**overrides: str) -> str:
    """A minimal valid `version: 4` file; ``overrides`` replaces whole blocks."""
    blocks = {
        "version": "version: 4\n",
        "target": (
            "target:\n"
            "  kind: github\n"
            "  repository: OWNER/REPO\n"
            "  base-branch: main\n"
            "  token-env: GITHUB_TOKEN\n"
        ),
        "models": (
            "models:\n"
            "  sonnet:\n"
            "    provider: anthropic\n"
            "    model: claude-sonnet-5\n"
            "    endpoint: messages\n"
            "    effort: medium\n"
            "    api-key-env: ANTHROPIC_API_KEY\n"
            "    prices-usd-per-mtok: {input: 2.00, output: 10.00,"
            " cache-read: 0.20, cache-write: 2.50}\n"
            "    context-window-tokens: 1000000\n"
            "    context-threshold-tokens: 80000\n"
            "    output-cap-tokens: 32000\n"
        ),
        "workflows": (
            "workflows:\n"
            "  review:\n"
            "    model: sonnet\n"
            "    input: {type: pull-request, label: agent:review}\n"
            "    limits: {cost-usd: 6, effective-tokens: 1500000,"
            " tool-calls: 300, wall-clock-minutes: 30}\n"
            "    start: review\n"
            "    defaults:\n"
            "      max-executions: 1\n"
            "      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}\n"
            "    steps:\n"
            "      review:\n"
            "        agent:\n"
            "          tools: [workspace-read]\n"
            "          results:\n"
            "            reviewed: {body: document}\n"
            "        routes: {reviewed: publish}\n"
            "      publish:\n"
            "        operation: publish-review\n"
            "        with: {body: review.reviewed.body}\n"
            "        routes: {published: {end: completed}, stale-head: {end: failed}}\n"
        ),
    }
    blocks.update(overrides)
    return "".join(blocks[key] for key in ("version", "target", "models", "workflows"))


def _without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Build validation reads no secrets: run with the credential names unset."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LITELLM_PROXY_API_KEY", raising=False)
    monkeypatch.delenv("LITELLM_PROXY_URL", raising=False)


def _with_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run with dummy credential values set: validation reads names only."""
    monkeypatch.setenv("GITHUB_TOKEN", "test-github-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")


def _expect_of(fixture: Path) -> str:
    match = re.search(r"^# expect: (.+)$", fixture.read_text(encoding="utf-8"), re.MULTILINE)
    assert match is not None, f"{fixture.name} carries no '# expect:' line"
    return match.group(1)


# --- CFG-1 … CFG-35, CFG-39, CFG-43, CFG-44: one fixture per refusal ---------


def _invalid_fixtures() -> list[Path]:
    return sorted(FIXTURES.glob("*.yaml"))


@pytest.mark.parametrize("fixture", _invalid_fixtures(), ids=lambda p: p.name)
def test_invalid_fixture_is_refused_naming_its_expect(
    fixture: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every `tests/fixtures/workflows/invalid/` case is refused, and the
    refusal names the fixture's `# expect:` line."""
    _without_env(monkeypatch)
    expect = _expect_of(fixture)

    _, faults = load_config(fixture)

    assert faults, f"{fixture.name} validated but must be refused"
    assert any(expect in str(fault) for fault in faults), (
        f"{fixture.name}: expected {expect!r} in {[str(f) for f in faults]}"
    )


# --- CFG-36: the shipped example is valid --------------------------------------


def test_examples_workflows_yaml_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_env(monkeypatch)

    cfg, faults = load_config(EXAMPLES)

    assert not faults
    assert cfg is not None
    assert set(cfg.workflows) == {"implement", "review"}


def test_examples_workflows_validates_through_the_cli(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)

    assert cli.main(["config", "validate", "--config", str(EXAMPLES)]) == 0
    assert "config validate: OK" in capsys.readouterr().out


def test_examples_review_workflow_validates_through_the_cli(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)

    assert (
        cli.main(
            ["config", "validate", "--config", str(EXAMPLES), "--workflow", "review"]
        )
        == 0
    )
    assert "workflow 'review'" in capsys.readouterr().out


# --- CFG-37: the refusal edge proves availability -------------------------------


REFUSAL_EDGE_CONFIG = """\
version: 4
target:
  kind: github
  repository: OWNER/REPO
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
workflows:
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: process
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      process:
        agent:
          tools: [workspace-read]
          results:
            done: {summary: document}
        max-executions: 2
        routes: {done: {end: completed}, limit-exceeded: ai-handoff}
      ai-handoff:
        agent:
          tools: [workspace-read]
          inputs: [process.facts]
          results:
            handoff: {note: document}
        reserved: true
        limits: {cost-usd: 1, effective-tokens: 150000, tool-calls: 30, wall-clock-minutes: 5}
        routes: {handoff: process}
"""


def test_reserved_step_reading_facts_through_limit_exceeded_is_valid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal edge implies the refused step has already run, so the
    must-analysis never treats its latest result as absent on that edge."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, REFUSAL_EDGE_CONFIG)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


# --- CFG-38: `agent config validate` --------------------------------------------


def test_cli_refusal_names_the_yaml_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)
    # ``version: 5`` is supported: the flat v4 body is refused at the
    # target path, naming the v5 ``code-host`` split.
    config = _write_config(tmp_path, _minimal_config(version="version: 5\n"))

    assert cli.main(["config", "validate", "--config", str(config)]) == 1
    assert "target" in capsys.readouterr().err


def test_cli_refusal_of_a_v2_fault_names_the_yaml_path(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)

    assert (
        cli.main(
            [
                "config",
                "validate",
                "--config",
                str(FIXTURES / "04-unknown-target.yaml"),
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "unknown target" in err
    assert "workflows.review.steps.publish.routes" in err


def test_cli_unknown_workflow_lists_the_available_ids(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)

    assert (
        cli.main(
            [
                "config",
                "validate",
                "--config",
                str(EXAMPLES),
                "--workflow",
                "does-not-exist",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "does-not-exist" in err
    assert "implement" in err
    assert "review" in err


def test_cli_validate_without_workflow_lists_the_available_ids(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)

    assert cli.main(["config", "validate", "--config", str(EXAMPLES)]) == 0
    out = capsys.readouterr().out
    assert "implement" in out
    assert "review" in out


def test_cli_validate_passes_with_no_runtime_secrets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Build validation checks no secrets: a valid file passes with an
    empty environment."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _minimal_config())

    assert cli.main(["config", "validate", "--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "static only; no secrets checked" in out


def test_cli_validate_prints_names_never_values(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "probe-github-secret-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "probe-anthropic-secret-value")

    assert cli.main(["config", "validate", "--config", str(EXAMPLES)]) == 0
    out = capsys.readouterr().out
    assert "probe-github-secret-value" not in out
    assert "probe-anthropic-secret-value" not in out


def test_validate_makes_no_network_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`agent config validate` on a `version: 4` file is static and offline:
    with every socket refused, the shipped example still validates."""
    _without_env(monkeypatch)

    def _refused(*args: object, **kwargs: object) -> object:
        raise AssertionError("no network call is allowed during config validation")

    monkeypatch.setattr(socket, "socket", _refused)
    monkeypatch.setattr(socket, "create_connection", _refused)

    assert cli.main(["config", "validate", "--config", str(EXAMPLES)]) == 0
    assert "config validate: OK" in capsys.readouterr().out


def test_validate_refusal_makes_no_network_call(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)

    def _refused(*args: object, **kwargs: object) -> object:
        raise AssertionError("no network call is allowed during config validation")

    monkeypatch.setattr(socket, "socket", _refused)

    assert (
        cli.main(
            ["config", "validate", "--config", str(FIXTURES / "04-unknown-target.yaml")]
        )
        == 1
    )
    assert "unknown target" in capsys.readouterr().err


def test_validate_compiles_every_workflow_graph_without_invoking_anything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inert graph compilation runs for every Workflow and invokes no
    operation, model, tool or credential."""
    _without_env(monkeypatch)
    calls: list[str] = []

    def _no_model(*args: object, **kwargs: object) -> object:
        calls.append("model")
        raise AssertionError("no model may be built during validation")

    import coding_agent.provider.pinned_model as _pinned

    monkeypatch.setattr(_pinned, "build_chat_model", _no_model)

    cfg, faults = load_config(EXAMPLES)

    assert not faults
    assert cfg is not None
    assert set(cfg.workflows) == {"implement", "review"}
    assert calls == []


# --- CFG-39: trust and paths ------------------------------------------------------


def test_inline_secret_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _minimal_config(
            target=(
                "target:\n"
                "  kind: github\n"
                "  repository: OWNER/REPO\n"
                "  base-branch: main\n"
                "  token-env: sk-ant-secret-value\n"
            )
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert any("secret value" in str(fault) for fault in faults)


def test_prompt_path_escaping_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_env(monkeypatch)

    _, faults = load_config(FIXTURES / "37-prompt-escapes-directory.yaml")

    assert faults
    assert any("escapes the configuration directory" in str(fault) for fault in faults)


def test_skill_outside_the_bundle_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_env(monkeypatch)

    _, faults = load_config(FIXTURES / "38-skill-outside-bundle.yaml")

    assert faults
    assert any("not declared in `skills`" in str(fault) for fault in faults)


# --- CFG-43, CFG-44: end labels and outcomes ----------------------------------------


def test_end_label_equal_to_own_selection_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_env(monkeypatch)

    _, faults = load_config(FIXTURES / "39-end-label-equals-own-selection.yaml")

    assert faults
    assert any("never applies a Selection Label" in str(fault) for fault in faults)


def test_end_label_equal_to_another_selection_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _without_env(monkeypatch)

    _, faults = load_config(FIXTURES / "40-end-label-equals-other-selection.yaml")

    assert faults
    assert any("never applies a Selection Label" in str(fault) for fault in faults)


def test_canceled_outcome_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_env(monkeypatch)

    _, faults = load_config(FIXTURES / "41-canceled-outcome.yaml")

    assert faults
    assert any(
        "canceled" in str(fault) and "unknown Terminal Outcome" in str(fault)
        for fault in faults
    )


# --- CFG-45: the worker and fan-out defaults -----------------------------------------


def test_missing_worker_block_and_fan_out_take_the_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _minimal_config())

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
    assert cfg.worker.poll_interval_seconds == 60
    assert cfg.worker.shutdown_grace_seconds == 30
    assert cfg.worker.command_timeout_seconds == 600.0
    assert cfg.workflows["review"].max_parallel_subagents == 2


def test_explicit_worker_and_fan_out_values_are_used_as_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)
    text = (
        _minimal_config()
        + "worker:\n  poll-interval-seconds: 10\n  shutdown-grace-seconds: 5\n  command-timeout-seconds: 900\n"
    )
    text = text.replace("label: agent:review}", "label: agent:review}\n    max-parallel-subagents: 3")
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
    assert cfg.worker.poll_interval_seconds == 10
    assert cfg.worker.shutdown_grace_seconds == 5
    assert cfg.worker.command_timeout_seconds == 900.0
    assert cfg.workflows["review"].max_parallel_subagents == 3


# --- CFG-46: max-parallel-subagents ----------------------------------------------------


@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"2"'])
def test_bad_max_parallel_subagents_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "label: agent:review}",
        "label: agent:review}\n    max-parallel-subagents: " + value,
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert any("max-parallel-subagents" in str(fault) for fault in faults)


# --- The typed shape -------------------------------------------------------------------


def test_minimal_file_loads_a_version_4_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _minimal_config())

    cfg, faults = load_config(config)

    assert not faults
    assert isinstance(cfg, WorkflowConfiguration)
    assert cfg is not None
    assert cfg.version == 4
    assert cfg.target.kind == "github"
    assert set(cfg.models) == {"sonnet"}
    assert cfg.workflows["review"].start == "review"
    assert set(cfg.workflows["review"].steps) == {"review", "publish"}


# --- S1 is not reachable from `agent run` -------------------------------------------------


GATEWAY_MODELS = """\
models:
  muse:
    gateway: {kind: litellm, url: http://pi.lan:4000}
    model: muse-spark-1.3-contributor
    endpoint: responses
    effort: medium
    api-key-env: LITELLM_PROXY_API_KEY
    output-cap-tokens: 32000
    context-threshold-tokens: 100000
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
"""

GATEWAY_WORKFLOWS = """\
workflows:
  review:
    model: muse
    input: {type: pull-request, label: agent:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: review
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      review:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {body: document}
        routes: {reviewed: publish}
      publish:
        operation: publish-review
        with: {body: review.reviewed.body}
        routes: {published: {end: completed}, stale-head: {end: failed}}
"""


def _with_gateway_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_env(monkeypatch)


def _gateway_config(models_block: str = GATEWAY_MODELS) -> str:
    return _minimal_config(models=models_block, workflows=GATEWAY_WORKFLOWS)


def test_gateway_pin_from_the_ticket_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1: the ticket's gateway pin validates offline."""
    _with_gateway_env(monkeypatch)
    config = _write_config(tmp_path, _gateway_config())

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
    decl = cfg.models["muse"]
    assert decl.provider is None
    assert decl.gateway_kind == "litellm"
    assert decl.gateway_url == "http://pi.lan:4000"
    assert decl.output_cap_tokens == 32000
    assert decl.context_threshold_tokens == 100000


def test_two_spellings_of_one_gateway_url_canonicalise_to_one_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1: scheme/host case and a trailing slash do not change the record."""
    _with_gateway_env(monkeypatch)
    upper = _write_config(
        tmp_path,
        _gateway_config(
            GATEWAY_MODELS.replace("http://pi.lan:4000", "HTTP://PI.LAN:4000/")
        ),
    )

    cfg, faults = load_config(upper)

    assert not faults
    assert cfg is not None
    assert cfg.models["muse"].gateway_url == "http://pi.lan:4000"


GATEWAY_URL_ENV_MODELS = """\
models:
  muse:
    gateway: {kind: litellm, url-env: LITELLM_PROXY_URL}
    model: muse-spark-1.3-contributor
    endpoint: responses
    effort: medium
    api-key-env: LITELLM_PROXY_API_KEY
    output-cap-tokens: 32000
    context-threshold-tokens: 100000
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}
    context-window-tokens: 1000000
"""


def test_gateway_url_env_validates_with_the_variable_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1: a ``url-env`` pin validates offline with the variable unset —
    validation checks the name, never the value."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _gateway_config(GATEWAY_URL_ENV_MODELS))

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
    decl = cfg.models["muse"]
    assert decl.gateway_kind == "litellm"
    assert decl.gateway_url is None
    assert decl.gateway_url_env == "LITELLM_PROXY_URL"


@pytest.mark.parametrize(
    ("models_block", "expect"),
    [
        # Exactly one of url or url-env: both together is refused.
        (
            GATEWAY_URL_ENV_MODELS.replace(
                "gateway: {kind: litellm, url-env: LITELLM_PROXY_URL}",
                "gateway: {kind: litellm, url: http://pi.lan:4000,"
                " url-env: LITELLM_PROXY_URL}",
            ),
            "models.muse.gateway",
        ),
        # Neither key is refused.
        (
            GATEWAY_URL_ENV_MODELS.replace(
                "gateway: {kind: litellm, url-env: LITELLM_PROXY_URL}",
                "gateway: {kind: litellm}",
            ),
            "models.muse.gateway",
        ),
        # A value-shaped name is refused, never looked up.
        (
            GATEWAY_URL_ENV_MODELS.replace(
                "url-env: LITELLM_PROXY_URL", "url-env: http://pi.lan:4000"
            ),
            "models.muse.gateway.url-env",
        ),
        (
            GATEWAY_URL_ENV_MODELS.replace(
                "url-env: LITELLM_PROXY_URL", "url-env: sk-ant-secret-value"
            ),
            "models.muse.gateway.url-env",
        ),
        (
            GATEWAY_URL_ENV_MODELS.replace(
                "url-env: LITELLM_PROXY_URL", "url-env: lower-case-name"
            ),
            "models.muse.gateway.url-env",
        ),
        (
            GATEWAY_URL_ENV_MODELS.replace(
                "url-env: LITELLM_PROXY_URL", "url-env: ''"
            ),
            "models.muse.gateway.url-env",
        ),
    ],
)
def test_gateway_url_env_refusals_name_the_gateway_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    models_block: str,
    expect: str,
) -> None:
    """§3: the ``url``/``url-env`` one-of refuses offline, naming its path."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _gateway_config(models_block))

    _, faults = load_config(config)

    assert faults
    assert any(expect in str(fault) for fault in faults), (
        f"expected {expect!r} in {[str(f) for f in faults]}"
    )


@pytest.mark.parametrize(
    ("models_block", "expect"),
    [
        # Exactly one of provider or gateway.
        (
            GATEWAY_MODELS.replace(
                "    gateway: {kind: litellm, url: http://pi.lan:4000}\n",
                "    provider: anthropic\n    gateway: {kind: litellm, url: http://pi.lan:4000}\n",
            ),
            "models.muse",
        ),
        (
            GATEWAY_MODELS.replace(
                "    gateway: {kind: litellm, url: http://pi.lan:4000}\n", ""
            ),
            "models.muse",
        ),
        # Closed gateway-kind list.
        (
            GATEWAY_MODELS.replace("kind: litellm", "kind: openrouter"),
            "models.muse.gateway.kind",
        ),
        # Literal URL checks.
        (
            GATEWAY_MODELS.replace("http://pi.lan:4000", "ftp://pi.lan:4000"),
            "models.muse.gateway.url",
        ),
        (
            GATEWAY_MODELS.replace(
                "http://pi.lan:4000", "http://user:pass@pi.lan:4000"
            ),
            "models.muse.gateway.url",
        ),
        (
            GATEWAY_MODELS.replace(
                "http://pi.lan:4000", '"http://pi.lan:4000?k=v"'
            ),
            "models.muse.gateway.url",
        ),
        (
            GATEWAY_MODELS.replace(
                "http://pi.lan:4000", '"http://pi.lan:4000#frag"'
            ),
            "models.muse.gateway.url",
        ),
        # Endpoint admissibility per gateway kind.
        (
            GATEWAY_MODELS.replace("endpoint: responses", "endpoint: messages"),
            "models.muse.endpoint",
        ),
        # Free-form but non-empty model name.
        (
            GATEWAY_MODELS.replace(
                "model: muse-spark-1.3-contributor", "model: ''"
            ),
            "models.muse.model",
        ),
        # api-key-env is a required name, never a value.
        (
            GATEWAY_MODELS.replace(
                "api-key-env: LITELLM_PROXY_API_KEY", "api-key-env: sk-ant-secret-value"
            ),
            "models.muse.api-key-env",
        ),
        # Effort and prices validate as for a direct pin.
        (
            GATEWAY_MODELS.replace("effort: medium", "effort: turbo"),
            "models.muse.effort",
        ),
        (
            GATEWAY_MODELS.replace("input: 2.00", "input: 0"),
            "models.muse.prices-usd-per-mtok.input",
        ),
        # Token caps are present positive integers.
        (
            GATEWAY_MODELS.replace("    output-cap-tokens: 32000\n", ""),
            "models.muse.output-cap-tokens",
        ),
        (
            GATEWAY_MODELS.replace("    context-threshold-tokens: 100000\n", ""),
            "models.muse.context-threshold-tokens",
        ),
        (
            GATEWAY_MODELS.replace("output-cap-tokens: 32000", "output-cap-tokens: 0"),
            "models.muse.output-cap-tokens",
        ),
        # Threshold must exceed safety margin plus request overhead.
        (
            GATEWAY_MODELS.replace(
                "context-threshold-tokens: 100000", "context-threshold-tokens: 2000\n"
            ),
            "models.muse.context-threshold-tokens",
        ),
    ],
)
def test_gateway_pin_refusals_name_the_field(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    models_block: str,
    expect: str,
) -> None:
    """§3: every gateway-pin check refuses offline, naming its field."""
    _with_gateway_env(monkeypatch)
    config = _write_config(tmp_path, _gateway_config(models_block))

    _, faults = load_config(config)

    assert faults
    assert any(expect in str(fault) for fault in faults), (
        f"expected {expect!r} in {[str(f) for f in faults]}"
    )


def test_direct_pin_missing_a_token_key_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1: every pin names all three token keys; a missing key fails exactly
    like a bad value, naming the pin's key path."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "    output-cap-tokens: 32000\n",
        "",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert any("models.sonnet.output-cap-tokens" in str(fault) for fault in faults)


def test_direct_pin_naming_a_non_positive_token_key_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1: every token key is a positive integer."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "    output-cap-tokens: 32000\n",
        "    output-cap-tokens: 0\n",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert any("models.sonnet.output-cap-tokens" in str(fault) for fault in faults)


def test_direct_pin_exceeding_its_window_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§2.1: threshold plus output cap must not exceed the window."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "    context-window-tokens: 1000000\n",
        "    context-window-tokens: 100000\n",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert any(
        "models.sonnet.context-threshold-tokens" in str(fault) for fault in faults
    )


def test_direct_pins_validate_and_record_their_token_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every pin carries its own Model Context Window, threshold and cap."""
    _without_env(monkeypatch)
    config = _write_config(tmp_path, _minimal_config())

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None
    decl = cfg.models["sonnet"]
    assert decl.provider == "anthropic"
    assert decl.gateway_kind is None
    assert decl.gateway_url is None
    assert decl.output_cap_tokens == 32000
    assert decl.context_threshold_tokens == 80000
    assert decl.context_window_tokens == 1000000


def test_agent_run_passes_version_parsing_for_a_version_4_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Worker runs the step runtime: a `version: 4` file passes version
    parsing (the refusal, if any, is a later startup step — here the missing
    toolchain matrix)."""
    _with_env(monkeypatch)
    config = _write_config(tmp_path, _minimal_config())

    assert (
        cli.main(
            [
                "run",
                "--config",
                str(config),
                "--workflow",
                "review",
                "--state-dir",
                str(tmp_path / "state"),
                "--policy",
                str(tmp_path / "skill-policy.json"),
                "--bundle-dir",
                str(tmp_path / "bundle"),
                "--skill-home",
                str(tmp_path / "home"),
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "unsupported version" not in err
    assert "toolchain-matrix" in err


# --- SKV3-35: `version: 2` is refused with a migration diagnostic --------------


_VERSION_2_MINIMAL = """\
version: 2
target:
  kind: github
  repository: OWNER/REPO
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
workflows:
  review:
    model: sonnet
    input: {type: pull-request, label: agent:review}
    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}
    start: review
    defaults:
      max-executions: 1
      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}
    steps:
      review:
        agent:
          tools: [workspace-read]
          results:
            reviewed: {body: document}
        routes: {reviewed: publish}
      publish:
        operation: publish-review
        with: {body: review.reviewed.body}
        routes: {published: {end: completed}, stale-head: {end: failed}}
"""


def test_version_2_file_is_refused_with_a_migration_diagnostic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SKV3-01/SKV3-35: `validate_config_file` refuses `version: 2` before
    anything else, naming the `version` path and leaving the file untouched."""
    _with_env(monkeypatch)
    config = _write_config(tmp_path, _VERSION_2_MINIMAL)
    before = config.read_text(encoding="utf-8")

    cfg, faults = load_config(config)

    assert cfg is None
    assert faults
    assert any(
        fault.path == "version"
        and "unsupported version 2" in str(fault)
        and "must be 4" in str(fault)
        for fault in faults
    ), [str(fault) for fault in faults]
    assert config.read_text(encoding="utf-8") == before


def test_version_2_refusal_through_the_cli_names_version_and_leaves_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_env(monkeypatch)
    config = _write_config(tmp_path, _VERSION_2_MINIMAL)
    before = config.read_text(encoding="utf-8")

    assert cli.main(["config", "validate", "--config", str(config)]) == 1
    err = capsys.readouterr().err
    assert "version" in err
    assert "unsupported version 2" in err
    assert config.read_text(encoding="utf-8") == before


def test_version_2_run_refuses_before_skill_bundle_or_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`agent run` on a `version: 2` file refuses at step 1 with the migration
    diagnostic, before installation, live calls, Claim or GitHub writes."""
    _with_env(monkeypatch)
    config = _write_config(tmp_path, _VERSION_2_MINIMAL)
    before = config.read_text(encoding="utf-8")

    assert (
        cli.main(
            [
                "run",
                "--config",
                str(config),
                "--workflow",
                "review",
                "--state-dir",
                str(tmp_path / "state"),
                "--policy",
                str(tmp_path / "skill-policy.json"),
                "--bundle-dir",
                str(tmp_path / "bundle"),
                "--skill-home",
                str(tmp_path / "home"),
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "unsupported version 2" in err
    assert config.read_text(encoding="utf-8") == before


# --- Issue #575: one maximal Admission hold is the static floor ---------------

# The standard pin of `_minimal_config` (threshold 80,000, output cap 32,000,
# prices input 2.0 / output 10.0) admits a maximal hold of Usable Threshold
# 78,000 + output cap 32,000: 110,000 effective-tokens and
# 78,000 * 2.0/MTok + 32,000 * 10.0/MTok = 0.476 USD.
_FLOOR_USABLE = 78000
_FLOOR_CAP = 32000
_FLOOR_TOKENS = 110000
_FLOOR_COST = 0.476


def _floor_workflows(
    *,
    ceiling: str = "limits: {cost-usd: 6, effective-tokens: 1500000,"
    " tool-calls: 300, wall-clock-minutes: 30}",
    review_limits: str | None = None,
    reserved_limits: str = "limits: {cost-usd: 1, effective-tokens: 150000,"
    " tool-calls: 30, wall-clock-minutes: 5}",
) -> str:
    """A `review` Workflow with a plain `review` step and a Reserved Step.

    `review_limits` is the plain Step Allowance (absent means none);
    `reserved_limits` is the Reserved Step's complete allowance.
    """
    review_block = ""
    if review_limits is not None:
        review_block = f"\n        limits: {review_limits}"
    return (
        "workflows:\n"
        "  review:\n"
        "    model: sonnet\n"
        "    input: {type: pull-request, label: agent:review}\n"
        f"    {ceiling}\n"
        "    start: review\n"
        "    defaults:\n"
        "      max-executions: 1\n"
        "      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}\n"
        "    steps:\n"
        "      review:\n"
        "        agent:\n"
        "          tools: [workspace-read]\n"
        "          results:\n"
        "            reviewed: {body: document}\n"
        f"{review_block}\n"
        "        routes: {reviewed: publish, limit-exceeded: handoff}\n"
        "      publish:\n"
        "        operation: publish-review\n"
        "        with: {body: review.reviewed.body}\n"
        "        routes: {published: {end: completed}, stale-head: {end: failed}}\n"
        "      handoff:\n"
        "        agent:\n"
        "          tools: [workspace-read]\n"
        "          inputs: [review.facts]\n"
        "          results:\n"
        "            partial: {note: document}\n"
        "        reserved: true\n"
        f"        {reserved_limits}\n"
        "        routes: {partial: {end: unfinished}}\n"
    )


def _floor_config(
    *,
    ceiling: str = "limits: {cost-usd: 6, effective-tokens: 1500000,"
    " tool-calls: 300, wall-clock-minutes: 30}",
    review_limits: str | None = None,
    reserved_limits: str = "limits: {cost-usd: 1, effective-tokens: 150000,"
    " tool-calls: 30, wall-clock-minutes: 5}",
) -> str:
    """A minimal valid file whose `review` Workflow has a Reserved Step."""
    return _minimal_config(
        workflows=_floor_workflows(
            ceiling=ceiling,
            review_limits=review_limits,
            reserved_limits=reserved_limits,
        )
    )


def _faults_matching(
    faults: list[WorkflowConfigError], *, path: str, fragments: list[str]
) -> bool:
    """One fault at `path` whose text carries every fragment."""
    return any(
        fault.path == path and all(fragment in str(fault) for fragment in fragments)
        for fault in faults
    )


def test_whole_file_is_validated_when_selecting_one_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SKV3-05: `--workflow` only selects; faults in any workflow still refuse."""
    _with_env(monkeypatch)
    (tmp_path / "good.md").write_text("good", encoding="utf-8")
    text = _minimal_config()
    text += (
        "  badflow:\n"
        "    model: sonnet\n"
        "    input: {type: pull-request, label: agent:other}\n"
        "    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300,"
        " wall-clock-minutes: 30}\n"
        "    start: missing\n"
        "    defaults:\n"
        "      max-executions: 1\n"
        "      routes: {error: {end: failed}, limit-exceeded: {end: unfinished}}\n"
        "    steps:\n"
        "      review:\n"
        "        agent:\n"
        "          tools: [workspace-read]\n"
        "          results:\n"
        "            reviewed: {body: document}\n"
        "        routes: {reviewed: publish}\n"
        "      publish:\n"
        "        operation: publish-review\n"
        "        with: {body: review.reviewed.body}\n"
        "        routes: {published: {end: completed}, stale-head: {end: failed}}\n"
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config, "review")

    assert cfg is None
    assert faults
    assert any("badflow" in fault.path for fault in faults), [
        str(fault) for fault in faults
    ]


def test_attempt_ceiling_below_token_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: an Attempt Ceiling below one maximal Admission hold is refused,
    naming the Workflow, the limit, the meter, the minimum and its parts."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
        "limits: {cost-usd: 6, effective-tokens: 109999,"
        " tool-calls: 300, wall-clock-minutes: 30}",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.limits.effective-tokens",
        fragments=[
            "Attempt Ceiling",
            "109999.0",
            "maximal Admission hold",
            "workflow 'review'",
            "'effective-tokens'",
            "minimum 110000",
            "Usable Threshold 78000",
            "output-cap-tokens 32000",
        ],
    ), [str(fault) for fault in faults]


def test_attempt_ceiling_at_token_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: an Attempt Ceiling exactly at the floor holds one maximal hold."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
        "limits: {cost-usd: 6, effective-tokens: 110000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_attempt_ceiling_below_cost_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: the `cost-usd` floor prices the hold at the pin's prices."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
        "limits: {cost-usd: 0.475, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.limits.cost-usd",
        fragments=[
            "Attempt Ceiling",
            "maximal Admission hold",
            "workflow 'review'",
            "'cost-usd'",
            "minimum 0.476",
            "Usable Threshold 78000",
            "input price 2.0",
            "output-cap-tokens 32000",
            "output price 10.0",
        ],
    ), [str(fault) for fault in faults]


def test_attempt_ceiling_at_cost_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a `cost-usd` ceiling exactly at the floor validates."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
        "limits: {cost-usd: 0.476, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_work_pool_below_token_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Work Pool below one maximal hold is refused even when the
    Attempt Ceiling and the reserve each clear the floor on their own."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            ceiling="limits: {cost-usd: 6, effective-tokens: 200000,"
            " tool-calls: 300, wall-clock-minutes: 30}",
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.limits.effective-tokens",
        fragments=[
            "Work Pool",
            "50000.0",
            "maximal Admission hold",
            "workflow 'review'",
            "minimum 110000",
        ],
    ), [str(fault) for fault in faults]


def test_work_pool_at_token_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Work Pool exactly at the floor validates."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            ceiling="limits: {cost-usd: 6, effective-tokens: 260000,"
            " tool-calls: 300, wall-clock-minutes: 30}",
        ),
    )

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_work_pool_below_cost_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Work Pool below the `cost-usd` floor is refused."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            ceiling="limits: {cost-usd: 0.6, effective-tokens: 1500000,"
            " tool-calls: 300, wall-clock-minutes: 30}",
            reserved_limits="limits: {cost-usd: 0.5, effective-tokens: 150000,"
            " tool-calls: 30, wall-clock-minutes: 5}",
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.limits.cost-usd",
        fragments=[
            "Work Pool",
            "maximal Admission hold",
            "workflow 'review'",
            "'cost-usd'",
            "minimum 0.476",
        ],
    ), [str(fault) for fault in faults]


def test_work_pool_at_cost_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Work Pool exactly at the `cost-usd` floor validates."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            ceiling="limits: {cost-usd: 0.976, effective-tokens: 1500000,"
            " tool-calls: 300, wall-clock-minutes: 30}",
            reserved_limits="limits: {cost-usd: 0.5, effective-tokens: 150000,"
            " tool-calls: 30, wall-clock-minutes: 5}",
        ),
    )

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_reserved_allowance_below_token_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Reserved Step allowance below the floor is refused, naming the step."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            reserved_limits="limits: {cost-usd: 1, effective-tokens: 109999,"
            " tool-calls: 30, wall-clock-minutes: 5}",
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.steps.handoff.limits.effective-tokens",
        fragments=[
            "Reserved Step",
            "'handoff'",
            "109999.0",
            "maximal Admission hold",
            "workflow 'review'",
            "minimum 110000",
            "Usable Threshold 78000",
            "output-cap-tokens 32000",
        ],
    ), [str(fault) for fault in faults]


def test_reserved_allowance_at_token_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Reserved Step allowance exactly at the floor validates."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            reserved_limits="limits: {cost-usd: 1, effective-tokens: 110000,"
            " tool-calls: 30, wall-clock-minutes: 5}",
        ),
    )

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_reserved_allowance_below_cost_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Reserved Step allowance below the `cost-usd` floor is refused."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            reserved_limits="limits: {cost-usd: 0.475, effective-tokens: 150000,"
            " tool-calls: 30, wall-clock-minutes: 5}",
        ),
    )

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.steps.handoff.limits.cost-usd",
        fragments=[
            "Reserved Step",
            "'handoff'",
            "maximal Admission hold",
            "minimum 0.476",
        ],
    ), [str(fault) for fault in faults]


def test_reserved_allowance_at_cost_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a Reserved Step allowance exactly at the `cost-usd` floor validates."""
    _without_env(monkeypatch)
    config = _write_config(
        tmp_path,
        _floor_config(
            reserved_limits="limits: {cost-usd: 0.476, effective-tokens: 150000,"
            " tool-calls: 30, wall-clock-minutes: 5}",
        ),
    )

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_step_allowance_below_token_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a non-reserved Step Allowance below the floor is refused."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "        routes: {reviewed: publish}",
        "        limits: {effective-tokens: 109999}\n        routes: {reviewed: publish}",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.steps.review.limits.effective-tokens",
        fragments=[
            "Step Allowance",
            "'review'",
            "maximal Admission hold",
            "minimum 110000",
        ],
    ), [str(fault) for fault in faults]


def test_step_allowance_at_token_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a non-reserved Step Allowance exactly at the floor validates."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "        routes: {reviewed: publish}",
        "        limits: {effective-tokens: 110000}\n        routes: {reviewed: publish}",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_step_allowance_below_cost_floor_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a non-reserved `cost-usd` allowance below the floor is refused."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "        routes: {reviewed: publish}",
        "        limits: {cost-usd: 0.475}\n        routes: {reviewed: publish}",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.steps.review.limits.cost-usd",
        fragments=[
            "Step Allowance",
            "'review'",
            "maximal Admission hold",
            "minimum 0.476",
        ],
    ), [str(fault) for fault in faults]


def test_step_allowance_at_cost_floor_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a non-reserved `cost-usd` allowance exactly at the floor validates."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "        routes: {reviewed: publish}",
        "        limits: {cost-usd: 0.476}\n        routes: {reviewed: publish}",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_step_allowance_without_a_token_meter_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a limit that does not declare the meter is not checked for it."""
    _without_env(monkeypatch)
    text = _minimal_config().replace(
        "        routes: {reviewed: publish}",
        "        limits: {tool-calls: 1, wall-clock-minutes: 1}\n"
        "        routes: {reviewed: publish}",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


def test_gateway_cost_floor_uses_max_of_input_and_cache_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a gateway pin prices the hold at max(`input`, `cache-write`).

    The gateway pin (threshold 100,000, output cap 32,000, input 2.0,
    cache-write 2.5, output 10.0) holds 98,000 * 2.5 + 32,000 * 10.0 per
    MTok = 0.565 USD: a 0.55 ceiling clears the direct-pin rate but not the
    gateway rate.
    """
    _without_env(monkeypatch)
    text = _gateway_config().replace(
        "limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
        "limits: {cost-usd: 0.55, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
    )
    config = _write_config(tmp_path, text)

    _, faults = load_config(config)

    assert faults
    assert _faults_matching(
        faults,
        path="workflows.review.limits.cost-usd",
        fragments=[
            "Attempt Ceiling",
            "maximal Admission hold",
            "workflow 'review'",
            "minimum 0.565",
            "Usable Threshold 98000",
            "input price 2.5",
            "max of input 2.0 and cache-write 2.5",
            "output price 10.0",
        ],
    ), [str(fault) for fault in faults]


def test_gateway_cost_floor_at_minimum_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§3: a gateway-pin ceiling exactly at its `cost-usd` floor validates."""
    _without_env(monkeypatch)
    text = _gateway_config().replace(
        "limits: {cost-usd: 6, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
        "limits: {cost-usd: 0.565, effective-tokens: 1500000,"
        " tool-calls: 300, wall-clock-minutes: 30}",
    )
    config = _write_config(tmp_path, text)

    cfg, faults = load_config(config)

    assert not faults
    assert cfg is not None


# --- Free-form direct models: any model of a known provider pins --------


def _direct_models_block(*entries: tuple[str, str, str, str, str]) -> str:
    """A `models:` block with one direct pin per
    ``(id, provider, model, endpoint, api-key-env)`` entry."""
    lines = ["models:\n"]
    for model_id, provider, model, endpoint, api_key_env in entries:
        lines.append(
            f"  {model_id}:\n"
            f"    provider: {provider}\n"
            f"    model: {model}\n"
            f"    endpoint: {endpoint}\n"
            "    effort: medium\n"
            f"    api-key-env: {api_key_env}\n"
            "    prices-usd-per-mtok: {input: 2.00, output: 10.00,"
            " cache-read: 0.20, cache-write: 2.50}\n"
            "    context-window-tokens: 1000000\n"
            "    context-threshold-tokens: 80000\n"
            "    output-cap-tokens: 32000\n"
        )
    return "".join(lines)


def test_direct_pin_accepts_a_new_anthropic_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A direct pin may name any model of a known provider (§2.1)."""
    _without_env(monkeypatch)
    models = _direct_models_block(
        ("sonnet", "anthropic", "claude-sonnet-5-5", "messages", "ANTHROPIC_API_KEY")
    )
    config = _write_config(tmp_path, _minimal_config(models=models))

    cfg, faults = load_config(config)

    assert not faults, [str(fault) for fault in faults]
    assert cfg is not None
    assert cfg.models["sonnet"].model == "claude-sonnet-5-5"


def test_direct_pin_accepts_a_new_openai_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second OpenAI model on `responses` validates like the first (§2.1)."""
    _without_env(monkeypatch)
    models = _direct_models_block(
        ("sonnet", "openai", "gpt-5.6-nova", "responses", "OPENAI_API_KEY")
    )
    config = _write_config(tmp_path, _minimal_config(models=models))

    cfg, faults = load_config(config)

    assert not faults, [str(fault) for fault in faults]
    assert cfg is not None
    assert cfg.models["sonnet"].model == "gpt-5.6-nova"


def test_direct_pin_with_unknown_provider_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unknown provider is still refused (§2.1)."""
    _without_env(monkeypatch)
    models = _direct_models_block(
        ("sonnet", "acme", "acme-model", "messages", "ACME_API_KEY")
    )
    config = _write_config(tmp_path, _minimal_config(models=models))

    _, faults = load_config(config)

    assert faults
    assert any(
        fault.path == "models.sonnet.provider" and "unknown provider" in str(fault)
        for fault in faults
    ), [str(fault) for fault in faults]


def test_direct_pin_with_wrong_endpoint_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A known provider with the wrong endpoint is still refused (§2.1)."""
    _without_env(monkeypatch)
    models = _direct_models_block(
        ("sonnet", "anthropic", "claude-sonnet-5-5", "responses", "ANTHROPIC_API_KEY")
    )
    config = _write_config(tmp_path, _minimal_config(models=models))

    _, faults = load_config(config)

    assert faults
    assert any(
        fault.path == "models.sonnet.endpoint" and "unknown endpoint" in str(fault)
        for fault in faults
    ), [str(fault) for fault in faults]


def test_two_pins_of_the_same_provider_with_different_models_validate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step pin and an Advisor pin may share a provider (§2.1, §9)."""
    _without_env(monkeypatch)
    models = _direct_models_block(
        ("sonnet", "anthropic", "claude-sonnet-5", "messages", "ANTHROPIC_API_KEY"),
        ("sage", "anthropic", "claude-opus-5-5", "messages", "ANTHROPIC_API_KEY"),
    )
    config = _write_config(tmp_path, _minimal_config(models=models))

    cfg, faults = load_config(config)

    assert not faults, [str(fault) for fault in faults]
    assert cfg is not None
    assert cfg.models["sonnet"].model == "claude-sonnet-5"
    assert cfg.models["sage"].model == "claude-opus-5-5"
