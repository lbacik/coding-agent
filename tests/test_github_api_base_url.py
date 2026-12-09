"""Configurable GitHub REST API base URL (issue #815).

Seams: the Workflow Configuration validation (``target.api-url`` /
``target.api-url-env``), the adapter URL resolution and transport
(``GitHubClient`` base URL, the step-tracker / file-read / startup-check /
probe factories), the Worker startup port threading, and the operator
``preflight`` / ``startup-check`` flag resolution.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from coding_agent.github.client import (
    DEFAULT_BASE_URL,
    GitHubClient,
    canonical_github_api_url,
    resolve_github_api_url,
)
from coding_agent.inputs.github import (
    fetch_repository_file,
    github_step_tracker,
    make_probe_transport,
    probe_ci_status_permissions,
    read_text_at_revision,
    resolve_target_api_base_url,
    run_startup_checks,
)
from coding_agent.workflow.checks.config import validate_configuration_text
from coding_agent.workflow.schema import TargetRepository


def _target(**overrides: Any) -> TargetRepository:
    base: dict[str, Any] = {
        "kind": "github",
        "repository": "o/r",
        "base_branch": "main",
        "token_env": "GITHUB_TOKEN",
    }
    base.update(overrides)
    return TargetRepository(**base)


# --- Canonicalisation ------------------------------------------------------


def test_canonical_api_url_lowercases_and_strips_trailing_slash() -> None:
    assert canonical_github_api_url("HTTPS://Example.COM:8443/v3/") == "https://example.com:8443/v3"


def test_canonical_api_url_refuses_userinfo_query_and_scheme() -> None:
    with pytest.raises(ValueError, match="must not include userinfo"):
        canonical_github_api_url("https://user@example.com")
    with pytest.raises(ValueError, match="must not include a query"):
        canonical_github_api_url("https://example.com?x=1")
    with pytest.raises(ValueError, match="must use 'http' or 'https'"):
        canonical_github_api_url("ftp://example.com")


def test_resolve_github_api_url_names_variable_never_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_API_URL", "https://user@example.com")
    with pytest.raises(ValueError, match="GH_API_URL") as excinfo:
        resolve_github_api_url("GH_API_URL", os.environ)
    assert "user@" not in str(excinfo.value)
    monkeypatch.delenv("GH_API_URL")
    with pytest.raises(ValueError, match="is not set"):
        resolve_github_api_url("GH_API_URL", os.environ)


def test_resolve_target_defaults_to_public_api() -> None:
    assert resolve_target_api_base_url(_target(), {}) == DEFAULT_BASE_URL


def test_resolve_target_prefers_literal_over_default() -> None:
    target = _target(api_url="http://localhost:9999/")
    assert resolve_target_api_base_url(target, {}) == "http://localhost:9999"


def test_resolve_target_reads_env_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GH_API_URL", "http://localhost:9999/api/")
    target = _target(api_url=None, api_url_env="GH_API_URL")
    assert resolve_target_api_base_url(target, os.environ) == "http://localhost:9999/api"


# --- Configuration validation ----------------------------------------------


def _minimal_text(target_block: str) -> str:
    return (
        "version: 4\n"
        f"{target_block}"
        "models:\n"
        "  sonnet:\n"
        "    provider: anthropic\n"
        "    model: claude-sonnet-5\n"
        "    endpoint: messages\n"
        "    effort: medium\n"
        "    api-key-env: ANTHROPIC_API_KEY\n"
        "    prices-usd-per-mtok: {input: 2.0, output: 10.0, cache-read: 0.2, cache-write: 2.5}\n"
        "    context-window-tokens: 1000000\n"
        "    context-threshold-tokens: 80000\n"
        "    output-cap-tokens: 32000\n"
        "workflows:\n"
        "  review:\n"
        "    model: sonnet\n"
        "    input: {type: pull-request, label: agent:review}\n"
        "    limits: {cost-usd: 6, effective-tokens: 1500000, tool-calls: 300, wall-clock-minutes: 30}\n"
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
    )


def _validate_text(text: str, tmp_path: Path) -> tuple[Any | None, list[Any]]:
    source = tmp_path / "workflows.yaml"
    source.write_text(text, encoding="utf-8")
    return validate_configuration_text(text, source)


def test_config_accepts_literal_api_url(tmp_path: Path) -> None:
    block = (
        "target:\n"
        "  kind: github\n"
        "  repository: o/r\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "  api-url: http://localhost:9999/\n"
    )
    config, faults = _validate_text(_minimal_text(block), tmp_path)
    assert faults == []
    assert config is not None
    assert config.target.api_url == "http://localhost:9999"


def test_config_accepts_env_api_url(tmp_path: Path) -> None:
    block = (
        "target:\n"
        "  kind: github\n"
        "  repository: o/r\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "  api-url-env: GH_API_URL\n"
    )
    config, faults = _validate_text(_minimal_text(block), tmp_path)
    assert faults == []
    assert config is not None
    assert config.target.api_url_env == "GH_API_URL"


def test_config_refuses_both_api_url_forms(tmp_path: Path) -> None:
    block = (
        "target:\n"
        "  kind: github\n"
        "  repository: o/r\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "  api-url: http://localhost:9999\n"
        "  api-url-env: GH_API_URL\n"
    )
    config, faults = _validate_text(_minimal_text(block), tmp_path)
    assert config is None
    assert any("only one of" in f.detail for f in faults)


def test_config_refuses_bad_api_url(tmp_path: Path) -> None:
    block = (
        "target:\n"
        "  kind: github\n"
        "  repository: o/r\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "  api-url: https://user@localhost:9999\n"
    )
    config, faults = _validate_text(_minimal_text(block), tmp_path)
    assert config is None
    assert any("userinfo" in f.detail for f in faults)


def test_config_refuses_secret_shaped_env_name(tmp_path: Path) -> None:
    block = (
        "target:\n"
        "  kind: github\n"
        "  repository: o/r\n"
        "  base-branch: main\n"
        "  token-env: GITHUB_TOKEN\n"
        "  api-url-env: not-a-name\n"
    )
    config, _faults = _validate_text(_minimal_text(block), tmp_path)
    assert config is None


# --- Transport uses the base URL -------------------------------------------


def test_github_client_builds_urls_from_base_url(requests_mock: Any) -> None:
    requests_mock.get("http://localhost:9999/user", json={"id": 1, "login": "bot"})
    client = GitHubClient("t", base_url="http://localhost:9999/")
    response = client.get("/user")
    assert response.status_code == 200


def test_step_tracker_and_file_read_use_base_url(requests_mock: Any) -> None:
    requests_mock.get("http://localhost:9999/user", json={"id": 1, "login": "bot"})
    requests_mock.get(
        "http://localhost:9999/repos/o/r/actions/runs",
        json={"total_count": 0, "workflow_runs": []},
    )
    requests_mock.get("http://localhost:9999/repos/o/r", json={"permissions": {"push": True}})
    tracker = github_step_tracker(
        owner="o", repo="r", token="t", agent_login="bot", base_url="http://localhost:9999"
    )
    assert tracker.client._base_url == "http://localhost:9999"
    transport = make_probe_transport("t", base_url="http://localhost:9999")
    assert transport._base_url == "http://localhost:9999"
    requests_mock.get(
        "http://localhost:9999/repos/o/r/contents/f?ref=abc",
        text="{}",
    )
    response = fetch_repository_file(
        token="t", owner="o", repo="r", rev="abc", path="f", base_url="http://localhost:9999"
    )
    assert response.request.url is not None
    assert str(response.request.url).startswith("http://localhost:9999/")


def test_run_startup_checks_use_base_url(requests_mock: Any) -> None:
    requests_mock.get(
        "http://localhost:9999/user",
        json={"id": 7, "login": "bot"},
        headers={"x-ratelimit-remaining": "4999", "x-ratelimit-limit": "5000"},
    )
    requests_mock.get(
        "http://localhost:9999/repos/o/r", json={"permissions": {"push": True}}
    )
    result = run_startup_checks("github_pat_abc", "o", "r", base_url="http://localhost:9999")
    assert result.identity.login == "bot"


def test_probe_ci_permissions_use_base_url(requests_mock: Any) -> None:
    requests_mock.get(
        "http://localhost:8888/repos/o/r/actions/runs",
        json={"total_count": 0, "workflow_runs": []},
    )
    requests_mock.get(
        "http://localhost:8888/repos/o/r/commits/main/status",
        json={"state": "success"},
    )
    probe_ci_status_permissions(
        owner="o", repo="r", token="t", base_branch="main", base_url="http://localhost:8888"
    )
    assert requests_mock.called


def test_read_text_at_revision_uses_base_url(requests_mock: Any) -> None:
    import base64

    body = base64.b64encode(b"hello").decode()
    requests_mock.get(
        "http://localhost:9999/repos/o/r/contents/f",
        json={"content": body},
    )
    text = read_text_at_revision(
        token="t", owner="o", repo="r", path="f", ref="abc", base_url="http://localhost:9999"
    )
    assert text == "hello"


# --- CLI flag resolution ----------------------------------------------------


def test_cli_resolve_defaults_to_public() -> None:
    from coding_agent.cli import resolve_cli_api_base_url

    assert resolve_cli_api_base_url(None, None) == DEFAULT_BASE_URL


def test_cli_resolve_refuses_both() -> None:
    from coding_agent.cli import resolve_cli_api_base_url

    with pytest.raises(SystemExit, match="only one"):
        resolve_cli_api_base_url("http://a", "ENV")


def test_cli_resolve_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from coding_agent.cli import resolve_cli_api_base_url

    monkeypatch.setenv("GH_API_URL", "http://localhost:9999/")
    assert resolve_cli_api_base_url(None, "GH_API_URL") == "http://localhost:9999"
