"""Plain-HTTP GitLab Self-Managed instances as an explicit opt-in (#941).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §2.1 (the v5
target block), §2.10 (Effective Configuration bindings) and §18 (startup
checks and the git credential helper). ``allow-insecure-http`` on a GitLab
Code Host is the only way an ``http`` instance validates; off by default
every rule is exactly as before.
"""

from __future__ import annotations

import base64
import os
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from support.effective_config import make_test_record
from support.workflow_config import load_config

from coding_agent.gitlab.client import (
    GitLabClient,
    canonical_gitlab_instance_url,
    resolve_gitlab_instance_url,
)
from coding_agent.gitlab.errors import request_with_retry
from coding_agent.gitlab.startup import (
    StartupCheckFailed,
    resolve_instance_url,
    run_gitlab_startup_checks,
    verify_git_remote_against_instance,
)
from coding_agent.inputs.errors import HostFailure
from coding_agent.runtime.git import GitFailure
from coding_agent.runtime.redaction import (
    SecretRegistry,
    temporary_git_credential_helper,
)
from coding_agent.runtime.target_mirror import TargetMirror
from coding_agent.runtime.workspace_git import GitHubRemote
from coding_agent.workflow.effective import (
    BINDING_FIELDS,
    build_verified_gitlab_bindings,
    build_verified_jira_gitlab_bindings,
    find_binding_mismatch,
    is_full_effective_configuration,
)
from coding_agent.workflow.schema import TargetCodeHost, TargetV5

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

_WORKFLOWS = """\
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

_TOKEN = "gitlab-secret-value"


def _write(tmp_path: Path, target_yaml: str) -> Path:
    path = tmp_path / "workflows.yaml"
    path.write_text(
        "version: 5\n" + target_yaml + _MODELS + _WORKFLOWS, encoding="utf-8"
    )
    return path


def _gitlab_target(
    *,
    instance_line: str = "    instance-url: http://gitlab.internal.example",
    extra_code_host: str = "",
    tracker: str = "",
) -> str:
    return (
        "target:\n"
        "  code-host:\n"
        "    kind: gitlab\n"
        "    repository: group/subgroup/project\n"
        "    token-env: GITLAB_TOKEN\n"
        f"{instance_line}\n"
        f"{extra_code_host}"
        f"{tracker}"
        "  base-branch: main\n"
    )


def _set_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "model-key")
    monkeypatch.setenv("GITLAB_TOKEN", _TOKEN)
    monkeypatch.setenv("JIRA_TOKEN", "jira-secret")
    monkeypatch.setenv("JIRA_EMAIL", "agent@example.com")
    monkeypatch.setenv("GITHUB_TOKEN", "github-secret")


def test_config_validate_refuses_http_without_the_opt_in_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without ``allow-insecure-http`` an http instance refuses, naming it."""
    _set_env(monkeypatch)
    cfg, faults = load_config(_write(tmp_path, _gitlab_target()))
    assert cfg is None
    matching = [f for f in faults if "instance-url" in f.path]
    assert matching
    assert any("allow-insecure-http" in f.detail for f in matching)


def test_config_validate_accepts_http_with_the_opt_in_port_and_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the opt-in http validates, canonicalised like https before."""
    _set_env(monkeypatch)
    target = _gitlab_target(
        instance_line="    instance-url: http://gitlab.internal.example:8080/gitlab/",
        extra_code_host="    allow-insecure-http: true\n",
    )
    cfg, faults = load_config(_write(tmp_path, target))
    assert faults == []
    assert cfg is not None
    assert isinstance(cfg.target, TargetV5)
    code_host = cfg.target.code_host
    assert code_host.instance_url == "http://gitlab.internal.example:8080/gitlab"
    assert code_host.allow_insecure_http is True


def test_config_validate_accepts_instance_url_env_with_the_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The env spelling validates with the opt-in (scheme checked later)."""
    _set_env(monkeypatch)
    target = _gitlab_target(
        instance_line="    instance-url-env: GITLAB_INSTANCE_URL",
        extra_code_host="    allow-insecure-http: true\n",
    )
    cfg, faults = load_config(_write(tmp_path, target))
    assert faults == []
    assert cfg is not None
    assert isinstance(cfg.target, TargetV5)
    assert cfg.target.code_host.instance_url_env == "GITLAB_INSTANCE_URL"
    assert cfg.target.code_host.allow_insecure_http is True


def test_allow_insecure_http_is_refused_on_a_github_code_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The opt-in is a GitLab capability; GitHub refuses the key."""
    _set_env(monkeypatch)
    target = (
        "target:\n"
        "  code-host:\n"
        "    kind: github\n"
        "    repository: OWNER/REPO\n"
        "    token-env: GITHUB_TOKEN\n"
        "    allow-insecure-http: true\n"
        "  base-branch: main\n"
    )
    cfg, faults = load_config(_write(tmp_path, target))
    assert cfg is None
    assert any("allow-insecure-http" in f.path or "allow-insecure-http" in f.detail for f in faults)


def test_jira_site_url_stays_https_only_with_the_gitlab_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The GitLab side may opt into http; the Jira side never does."""
    _set_env(monkeypatch)
    tracker = (
        "  tracker:\n"
        "    kind: jira\n"
        "    site-url: http://example.atlassian.net\n"
        '    cloud-id: "00000000-0000-0000-0000-000000000000"\n'
        "    project-key: PROJ\n"
        "    email-env: JIRA_EMAIL\n"
        "    token-env: JIRA_TOKEN\n"
    )
    target = _gitlab_target(
        extra_code_host="    allow-insecure-http: true\n", tracker=tracker
    )
    cfg, faults = load_config(_write(tmp_path, target))
    assert cfg is None
    assert any("site-url" in f.path for f in faults)


def test_env_instance_url_scheme_checked_at_startup_without_leaking_value() -> None:
    """Resolved at startup: http refuses naming the variable, never its value."""
    target = TargetCodeHost(
        kind="gitlab",
        repository="group/project",
        token_env="GITLAB_TOKEN",
        instance_url_env="GITLAB_INSTANCE_URL",
    )
    env = {"GITLAB_INSTANCE_URL": "http://secret-host.internal.example"}
    with pytest.raises(ValueError) as excinfo:
        resolve_instance_url(target, env)
    message = str(excinfo.value)
    assert "GITLAB_INSTANCE_URL" in message
    assert "allow-insecure-http" in message
    assert "secret-host" not in message

    opted = TargetCodeHost(
        kind="gitlab",
        repository="group/project",
        token_env="GITLAB_TOKEN",
        instance_url_env="GITLAB_INSTANCE_URL",
        allow_insecure_http=True,
    )
    assert resolve_instance_url(opted, env) == "http://secret-host.internal.example"
    assert (
        resolve_gitlab_instance_url(
            "GITLAB_INSTANCE_URL", env, allow_insecure_http=True
        )
        == "http://secret-host.internal.example"
    )
    assert (
        canonical_gitlab_instance_url(
            "http://gitlab.internal.example:8080/gitlab/",
            allow_insecure_http=True,
        )
        == "http://gitlab.internal.example:8080/gitlab"
    )
    with pytest.raises(ValueError, match="must use 'https'"):
        canonical_gitlab_instance_url("http://gitlab.internal.example")


@pytest.mark.parametrize(
    ("instance_url", "remote"),
    [
        ("http://gitlab.example.com", "https://gitlab.example.com/group/project.git"),
        ("https://gitlab.example.com", "http://gitlab.example.com/group/project.git"),
    ],
)
def test_remote_scheme_must_equal_instance_scheme(instance_url: str, remote: str) -> None:
    """A scheme mismatch in either direction refuses, naming both schemes."""
    with pytest.raises(StartupCheckFailed) as excinfo:
        verify_git_remote_against_instance(
            http_url_to_repo=remote,
            instance_url=instance_url,
            project_path="group/project",
        )
    message = str(excinfo.value)
    assert "'http'" in message
    assert "'https'" in message


def test_remote_verification_http_port_and_prefix() -> None:
    """An http remote with a port and path prefix verifies as http."""
    assert (
        verify_git_remote_against_instance(
            http_url_to_repo="http://gitlab.example.com:8080/gitlab/group/project.git",
            instance_url="http://gitlab.example.com:8080/gitlab",
            project_path="group/project",
        )
        == "http://gitlab.example.com:8080/gitlab/group/project.git"
    )
    assert (
        verify_git_remote_against_instance(
            http_url_to_repo="https://gitlab.example.com/group/project.git",
            instance_url="https://gitlab.example.com",
            project_path="group/project",
        )
        == "https://gitlab.example.com/group/project.git"
    )


def test_credential_helper_carries_the_remote_scheme() -> None:
    """Git matches credentials by protocol: the entry carries the scheme."""
    with temporary_git_credential_helper(
        _TOKEN, remote_url="http://gitlab.example.com:8080/group/project.git"
    ) as helper:
        http_entry = helper.store_file.read_text(encoding="utf-8")
    assert http_entry == f"http://x-access-token:{_TOKEN}@gitlab.example.com:8080\n"
    with temporary_git_credential_helper(
        _TOKEN, remote_url="https://gitlab.example.com/group/project.git"
    ) as helper:
        https_entry = helper.store_file.read_text(encoding="utf-8")
    assert https_entry == f"https://x-access-token:{_TOKEN}@gitlab.example.com\n"


def _gitlab_bindings(
    *, allow_insecure_http: bool | None = None
) -> dict[str, dict[str, object]]:
    return build_verified_gitlab_bindings(
        endpoint="https://gitlab.example.com",
        repository="group/project",
        repository_id=42,
        account_id=7,
        account_login="agent",
        base_branch="main",
        token_env="GITLAB_TOKEN",
        tracker_write_address="https://gitlab.example.com/api/v4/projects/42/issues",
        code_host_write_address="https://gitlab.example.com/group/project.git",
        allow_insecure_http=allow_insecure_http,
    )


@pytest.mark.parametrize("configured", [True, False])
def test_effective_bindings_pin_an_explicit_boolean(configured: bool) -> None:
    """Absent: no key (existing digests unchanged). Set: the code-host key."""
    plain = _gitlab_bindings()
    assert set(plain["code_host"].keys()) == set(BINDING_FIELDS)
    assert set(plain["tracker"].keys()) == set(BINDING_FIELDS)

    opted = _gitlab_bindings(allow_insecure_http=configured)
    assert opted["code_host"]["allow_insecure_http"] is configured

    jira = build_verified_jira_gitlab_bindings(
        tracker_endpoint="https://example.atlassian.net",
        tracker_project_key="PROJ",
        tracker_project_id=10001,
        tracker_cloud_id="cloud-1",
        tracker_account_id="jira-account",
        tracker_account_login="Agent",
        tracker_token_env="JIRA_TOKEN",
        tracker_write_address="https://example.atlassian.net/rest/api/3/issue",
        code_host_endpoint="https://gitlab.example.com",
        code_host_repository="group/project",
        code_host_repository_id=42,
        code_host_account_id=7,
        code_host_account_login="agent",
        code_host_token_env="GITLAB_TOKEN",
        code_host_write_address="https://gitlab.example.com/group/project.git",
        base_branch="main",
        code_host_allow_insecure_http=configured,
    )
    assert jira["code_host"]["allow_insecure_http"] is configured
    assert "allow_insecure_http" not in jira["tracker"]

    mismatch = find_binding_mismatch(plain, opted)
    assert mismatch is not None
    assert mismatch[1] == "allow_insecure_http"


def test_archived_http_option_requires_a_gitlab_binding() -> None:
    record = make_test_record()
    record["config_version"] = 5
    bindings = _gitlab_bindings()
    record["bindings"] = bindings
    assert is_full_effective_configuration(record)

    bindings["code_host"]["allow_insecure_http"] = False
    assert is_full_effective_configuration(record)

    bindings["code_host"]["allow_insecure_http"] = True
    for provider in ("github", "jira"):
        bindings["code_host"]["provider"] = provider
        assert not is_full_effective_configuration(record)


def _mock_gitlab_api(requests_mock: Any, instance: str, remote: str) -> GitLabClient:
    api_base = f"{instance}/api/v4"
    requests_mock.get(f"{api_base}/user", json={"id": 7, "username": "agent"})
    requests_mock.get(
        f"{api_base}/projects/group%2Fproject",
        json={
            "id": 42,
            "path_with_namespace": "group/project",
            "http_url_to_repo": remote,
            "default_branch": "main",
            "issues_enabled": True,
            "permissions": {
                "project_access": {"access_level": 30},
                "group_access": None,
            },
        },
    )
    requests_mock.get(f"{api_base}/projects/42", json={"id": 42})
    requests_mock.get(
        f"{api_base}/projects/42/merge_requests?per_page=1&state=opened", json=[]
    )
    requests_mock.get(
        f"{api_base}/projects/42/repository/branches/main",
        json={"name": "main", "commit": {"id": "abc"}},
    )
    requests_mock.get(f"{api_base}/projects/42/issues?per_page=1", json=[])
    return GitLabClient(_TOKEN, base_url=api_base)


def test_startup_over_http_prints_one_clear_text_notice(
    requests_mock: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Startup names the clear-text risk once, with no credential in it."""
    instance = "http://gitlab.example.com:8080/gitlab"
    remote = f"{instance}/group/project.git"
    client = _mock_gitlab_api(requests_mock, instance, remote)
    result = run_gitlab_startup_checks(
        client,
        instance_url=instance,
        project_path="group/project",
        base_branch="main",
    )
    assert result.project.http_url_to_repo == remote
    captured = capsys.readouterr()
    assert captured.err.count("clear text") == 1
    assert _TOKEN not in captured.err
    assert _TOKEN not in captured.out


def test_startup_refuses_an_http_redirect_naming_target_scheme_and_host(
    requests_mock: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """An http instance redirecting elsewhere refuses instead of following."""
    instance = "http://gitlab.example.com:8080"
    api_base = f"{instance}/api/v4"
    requests_mock.get(
        f"{api_base}/user",
        status_code=302,
        headers={"Location": "https://gitlab.elsewhere.example/api/v4/user"},
    )
    client = GitLabClient(_TOKEN, base_url=api_base)
    with pytest.raises(StartupCheckFailed) as excinfo:
        run_gitlab_startup_checks(
            client,
            instance_url=instance,
            project_path="group/project",
            base_branch="main",
        )
    message = str(excinfo.value)
    assert "https" in message
    assert "gitlab.elsewhere.example" in message
    assert _TOKEN not in message
    assert capsys.readouterr().err.count("clear text") == 1


def test_http_api_reports_a_redirect_during_the_credential_probe(requests_mock: Any) -> None:
    api_base = "http://gitlab.example.com/api/v4"
    requests_mock.get(f"{api_base}/projects/42", status_code=401)
    requests_mock.get(
        f"{api_base}/user", status_code=302,
        headers={"Location": "https://gitlab.example.com/account?private=example"},
    )
    with pytest.raises(HostFailure, match="redirected.*https://gitlab.example.com") as excinfo:
        request_with_retry(GitLabClient(_TOKEN, base_url=api_base), "GET", "/projects/42")
    assert "/account" not in str(excinfo.value)
    assert [request.url for request in requests_mock.request_history] == [
        f"{api_base}/projects/42", f"{api_base}/user",
    ]


@contextmanager
def _serve_http(handler: type[BaseHTTPRequestHandler]) -> Iterator[str]:
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join()


def test_http_api_refuses_a_same_origin_redirect_on_a_write() -> None:
    requests_seen: list[tuple[str, str | None]] = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_DELETE(self) -> None:
            requests_seen.append((self.path, self.headers.get("PRIVATE-TOKEN")))
            self.send_response(300)
            self.send_header("Location", "/elsewhere?private=example")
            self.end_headers()

        def do_GET(self) -> None:
            requests_seen.append((self.path, self.headers.get("PRIVATE-TOKEN")))
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with _serve_http(RedirectHandler) as instance:
        client = GitLabClient(_TOKEN, base_url=f"{instance}/api/v4")
        with pytest.raises(HostFailure, match="redirected.*http://127.0.0.1") as excinfo:
            client.request("DELETE", "/projects/42/merge_requests/notes/5")

    assert requests_seen == [("/api/v4/projects/42/merge_requests/notes/5", _TOKEN)]
    assert "/elsewhere" not in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)


# --- git over plain http with authentication --------------------------------


@pytest.mark.parametrize(
    ("operation", "location", "destination"),
    [
        ("clone", "/elsewhere?private=example", "http://127.0.0.1"),
        ("fetch", "https://127.0.0.1:{port}/elsewhere?private=example", "https://127.0.0.1"),
        ("push", "http://localhost:{port}/elsewhere?private=example", "http://localhost"),
    ],
)
def test_http_git_refuses_redirects(
    tmp_path: Path, operation: str, location: str, destination: str,
) -> None:
    requests_seen: list[tuple[str, str | None]] = []
    authorization = "Basic " + base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()
    repository_path = "/git=lab/group/project.git"

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            auth = self.headers.get("Authorization")
            requests_seen.append((self.path, auth))
            if not self.path.startswith(f"{repository_path}/"):
                self.send_response(404)
            elif auth != authorization:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="GitLab"')
            else:
                self.send_response(302)
                self.send_header("Location", redirect_location)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            pass

    with _serve_http(RedirectHandler) as instance:
        redirect_location = location.format(port=urlsplit(instance).port)
        remote = f"{instance}{repository_path}"
        registry = SecretRegistry({"gitlab-token": _TOKEN})
        with pytest.raises(GitFailure) as excinfo:
            if operation == "clone":
                mirror = TargetMirror(tmp_path / "mirror", remote, _TOKEN, registry)
                mirror.open_workspace(tmp_path / "work", branch="main", at_revision="HEAD")
            else:
                _git("init", cwd=tmp_path)
                _git("config", f"http.{remote}.followRedirects", "true", cwd=tmp_path)
                _git("-c", "user.name=Agent", "-c", "user.email=agent@example.com", "commit",
                     "--allow-empty", "-qm", "Initial commit", cwd=tmp_path)
                revision = _git("rev-parse", "HEAD", cwd=tmp_path)
                with temporary_git_credential_helper(_TOKEN, remote_url=remote) as helper:
                    attempt_remote = GitHubRemote(tmp_path, remote, helper=helper, redact=registry)
                    if operation == "fetch":
                        attempt_remote.fetch_revision(revision)
                    else:
                        attempt_remote.push_ref(revision, "agent/work")

    service = "receive" if operation == "push" else "upload"
    request_path = f"{repository_path}/info/refs?service=git-{service}-pack"
    assert requests_seen == [(request_path, None), (request_path, authorization)]
    assert f"redirected to {destination};" in str(excinfo.value)
    assert "/elsewhere" not in str(excinfo.value)
    assert _TOKEN not in str(excinfo.value)


def _git(*args: str, cwd: Path) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


class _GitHttpHandler(BaseHTTPRequestHandler):
    """Serve one bare repository through ``git http-backend``, with auth."""

    project_root = ""
    backend = ""
    expected_auth = ""

    def log_message(self, format: str, *args: Any) -> None:
        _ = (format, args)

    def _handle(self, method: str) -> None:
        if self.headers.get("Authorization") != self.expected_auth:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        parsed = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        env = {
            "GIT_PROJECT_ROOT": self.project_root,
            "PATH_INFO": parsed.path,
            "QUERY_STRING": parsed.query,
            "REQUEST_METHOD": method,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "REMOTE_USER": "x-access-token",
            "GIT_HTTP_EXPORT_ALL": "1",
            "PATH": os.environ.get("PATH", ""),
        }
        completed = subprocess.run(
            [self.backend],
            input=body,
            capture_output=True,
            env=env,
            check=False,
        )
        raw = completed.stdout
        head, sep, payload = raw.partition(b"\r\n\r\n")
        if not sep:
            head, sep, payload = raw.partition(b"\n\n")
        status = 200
        headers: list[tuple[str, str]] = []
        for line in head.decode("utf-8", "replace").splitlines():
            name, _, value = line.partition(":")
            if name.strip().lower() == "status":
                status = int(value.strip().split()[0])
            elif name.strip():
                headers.append((name.strip(), value.strip()))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


def test_http_remote_clone_fetch_and_push_with_credential_helper(
    tmp_path: Path,
) -> None:
    """Over an authenticated http remote the mirror clones, fetches, pushes.

    The token appears in no argv (the helper file is the only carrier), in
    no remote URL and in no ``.git/config``.
    """
    exec_path = subprocess.run(
        ["git", "--exec-path"], capture_output=True, text=True, check=True
    ).stdout.strip()
    backend = str(Path(exec_path) / "git-http-backend")
    if not Path(backend).exists():
        pytest.skip("git http-backend is not available")

    root = tmp_path / "srv"
    bare = root / "group" / "project.git"
    bare.mkdir(parents=True)
    _git("init", "--bare", cwd=bare)
    _git("config", "http.receivepack", "true", cwd=bare)

    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", cwd=seed)
    _git("config", "user.email", "agent@example.com", cwd=seed)
    _git("config", "user.name", "agent", cwd=seed)
    (seed / "README.md").write_text("hello\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("commit", "-qm", "initial", cwd=seed)
    _git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)
    _git("symbolic-ref", "HEAD", "refs/heads/main", cwd=bare)
    base = _git("rev-parse", "HEAD", cwd=seed)

    _GitHttpHandler.project_root = str(root)
    _GitHttpHandler.backend = backend
    expected = "Basic " + base64.b64encode(
        f"x-access-token:{_TOKEN}".encode()
    ).decode()
    _GitHttpHandler.expected_auth = expected
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GitHttpHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        remote = f"http://127.0.0.1:{port}/group/project.git"
        registry = SecretRegistry({"gitlab-token": _TOKEN})
        mirror = TargetMirror(tmp_path / "mirror", remote, _TOKEN, registry)

        workspace = mirror.open_workspace(
            tmp_path / "work", branch="main", at_revision=base
        )
        assert workspace.base_revision == base
        assert _TOKEN not in remote

        # Fetch: the upstream advances; a fresh workspace sees the new tip.
        (seed / "advanced.txt").write_text("advanced\n", encoding="utf-8")
        _git("add", "-A", cwd=seed)
        _git("commit", "-qm", "advanced", cwd=seed)
        advanced = _git("rev-parse", "HEAD", cwd=seed)
        _git("push", "-q", str(bare), "HEAD:refs/heads/main", cwd=seed)
        refreshed = mirror.open_workspace(
            tmp_path / "work-two", branch="main", at_revision=advanced
        )
        assert refreshed.base_revision == advanced

        # Push: commit in the workspace, hand the object to the mirror and
        # push it over http through the mirror's credential helper.
        (tmp_path / "work-two" / "pushed.txt").write_text(
            "pushed\n", encoding="utf-8"
        )
        _git("add", "-A", cwd=tmp_path / "work-two")
        _git("config", "user.email", "agent@example.com", cwd=tmp_path / "work-two")
        _git("config", "user.name", "agent", cwd=tmp_path / "work-two")
        _git("commit", "-qm", "pushed", cwd=tmp_path / "work-two")
        pushed = _git("rev-parse", "HEAD", cwd=tmp_path / "work-two")
        mirror_dir = tmp_path / "mirror"
        _git("fetch", "-q", str(tmp_path / "work-two"), pushed, cwd=mirror_dir)
        _remote_sha, push_ref = mirror.push_settlement_probes()
        push_ref(pushed, "refs/heads/agent-work")
        assert _git("rev-parse", "refs/heads/agent-work", cwd=bare) == pushed

        for config_path in (
            mirror_dir / "config",
            tmp_path / "work" / ".git" / "config",
        ):
            assert _TOKEN not in config_path.read_text(encoding="utf-8")
    finally:
        server.shutdown()
        server.server_close()
