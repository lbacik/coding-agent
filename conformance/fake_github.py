"""The fake GitHub API sidecar for the verb-protocol harness (#816).

The containerised Worker talks to its Target Repository host through
``target.api-url`` (configurable since #815); the harness points it at
this sidecar, which serves the GitHub REST subset the Worker and the
Probe touch:

- startup checks: ``GET /user`` (fine-grained identity, rate-limit
  headroom) and ``GET /repos/{o}/{r}`` (push permission, owner id);
- queue selection: the labeled open-issues sweep and the empty pulls list;
- the Claim's reads and writes: issue fetch, labeled events, assignment,
  the Claim Comment and its marker lookup, label add/remove, comment
  delete and the base-branch tip;
- the harness-driven tracker states: ``ok`` serves every read while
  ``unavailable`` fails them, which the queue maps to
  ``tracker_unreachable`` (like a real transport failure), except
  ``reason: rate_limited`` which answers the GitHub rate-limit response
  (``403`` with zero ``x-ratelimit-remaining``) the queue and the Probe map
  to ``unavailable``/``rate_limited``.

State lives in a JSON file the harness edits between invocations (one
document, written atomically); the server re-reads it per request, so no
admin endpoint or restart is needed. Only the standard library is used,
so the sidecar runs from the base image with no install.

Run: ``python3 fake_github.py --state /tmp/fake-github.json --port 8080``.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

STATE_SCHEMA_VERSION = 1
"""The state-file schema this server and the harness agree on."""

BASE_TIP = "b" * 40
"""The base-branch tip the fake reports at Claim."""

RATE_LIMIT_HEADERS = {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "4999"}
"""The headroom headers every ``GET /user`` answer carries (no OAuth scopes)."""

HUMAN_LABELER_LOGIN = "conformance-labeler"
HUMAN_LABELER_ID = 424243
"""The human actor the fake records on its synthesized ``labeled`` events."""


def default_state(
    repository: str,
    *,
    selection_label: str,
    agent_login: str,
    agent_id: int,
    base_tip: str | None = None,
) -> dict[str, Any]:
    """A fresh fake-tracker state: whole reads, no issues.

    The owner carries the Agent Identity's numeric id, so the Worker
    detects the shared identity mode and the synthesized label
    applications authorise.
    """
    owner = repository.split("/")[0]
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "repository": repository,
        "selection_label": selection_label,
        "agent": {"login": agent_login, "id": agent_id},
        "owner": {"login": owner, "id": agent_id},
        "tracker": {"state": "ok"},
        "issues": {},
        "next_comment_id": 1000,
        "base_tip": base_tip if base_tip is not None else BASE_TIP,
    }


def init_state_file(
    repository: str,
    *,
    selection_label: str,
    agent_login: str,
    agent_id: int,
    path: Path | None = None,
    base_tip: str | None = None,
) -> Path:
    """Write a fresh state file and return its path (a temp file by default)."""
    target = path if path is not None else Path(tempfile.mkstemp(prefix="fake-github-")[1])
    target.write_text(
        json.dumps(
            default_state(
                repository,
                selection_label=selection_label,
                agent_login=agent_login,
                agent_id=agent_id,
                base_tip=base_tip,
            ),
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )
    # The host harness (one UID) and the sidecar (the image agent UID) share
    # this bind-mounted file across a UID boundary: leave it world-writable
    # so either side can atomically replace it through the directory.
    os.chmod(target, 0o666)
    return target


def load_state(path: Path) -> dict[str, Any]:
    """Read and parse the state file."""
    return dict(json.loads(path.read_text(encoding="utf-8")))


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Write the state file atomically, so readers never see a torn document."""
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1) + "\n", encoding="utf-8")
    # The replacement needs directory write permission, not file permission,
    # but the fresh file must stay world-writable so the other UID can
    # replace it next: the harness and the sidecar run as different users.
    os.chmod(tmp, 0o666)
    tmp.replace(path)
    os.chmod(path, 0o666)


def apply_set_issue(
    path: Path,
    issue: int,
    eligible: bool,
    label: str,
    *,
    title: str | None = None,
) -> dict[str, Any]:
    """Plant (or drop) issue ``issue`` and return the stored issue.

    Eligible means open and carrying ``label``, with a human ``labeled``
    event the Claim's authorisation accepts; ineligible removes the label.
    """
    state = load_state(path)
    issues = dict(state.get("issues") or {})
    stored = dict(issues.get(str(issue)) or {})
    if not stored:
        stored = {
            "number": issue,
            "title": title or f"Conformance issue {issue}",
            "body": f"Conformance issue {issue}.",
            "state": "open",
            "labels": [],
            "assignees": [],
            "comments": [],
            "events": [],
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
    if title is not None:
        stored["title"] = title
    labels = [str(name) for name in stored.get("labels") or []]
    if eligible:
        stored["state"] = "open"
        if label not in labels:
            labels.append(label)
            stored["labels"] = labels
            events = list(stored.get("events") or [])
            events.append(
                {
                    "event": "labeled",
                    "label": {"name": label},
                    "actor": {
                        "login": HUMAN_LABELER_LOGIN,
                        "id": HUMAN_LABELER_ID,
                        "type": "User",
                    },
                    "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                }
            )
            stored["events"] = events
    else:
        stored["labels"] = [name for name in labels if name != label]
    stored["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    issues[str(issue)] = stored
    state["issues"] = issues
    save_state(path, state)
    return stored


def apply_set_tracker(path: Path, tracker_state: str, reason: str | None = None) -> None:
    """Switch the fake tracker between whole (``ok``) and failing reads."""
    state = load_state(path)
    if tracker_state == "unavailable":
        state["tracker"] = {"state": "unavailable", "reason": reason or "tracker_unreachable"}
    else:
        state["tracker"] = {"state": "ok"}
    save_state(path, state)


def _issue_payload(issue: dict[str, Any], owner: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": issue["number"],
        "title": issue.get("title", ""),
        "body": issue.get("body", ""),
        "state": issue.get("state", "open"),
        "labels": [{"name": name} for name in issue.get("labels") or []],
        "assignees": [
            {"login": entry.get("login", ""), "id": entry.get("id"), "type": "User"}
            for entry in issue.get("assignees") or []
        ],
        "user": {"login": owner.get("login", ""), "id": owner.get("id"), "type": "User"},
        "created_at": issue.get("created_at", ""),
        "updated_at": issue.get("updated_at", ""),
        "draft": False,
    }


def _comment_payload(comment: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": comment["id"],
        "body": comment.get("body", ""),
        "user": {
            "login": comment.get("author_login", ""),
            "id": comment.get("author_id"),
            "type": "User",
        },
        "created_at": comment.get("created_at", ""),
        "updated_at": comment.get("updated_at", ""),
    }


def _is_startup_check(segments: list[str]) -> bool:
    """Whether ``segments`` is a Worker startup check that stays whole (#861).

    ``GET /user`` is the Probe and startup identity read; the bare
    ``GET /repos/{owner}/{repo}`` is the startup push-permission and
    owner-id read. Both must still answer 200 while the tracker is
    simulated unavailable so a stopped Worker restarts and serves
    ``identity``; every deeper tracker read (issues, pulls, comments,
    events, branches) still answers the simulated failure.
    """
    if segments == ["user"]:
        return True
    return len(segments) == 3 and segments[0] == "repos"


class _Handler(BaseHTTPRequestHandler):
    """Serve the tracker's REST subset from the state file on every request."""

    server_version = "ConformanceFakeGitHub/1"
    state_path: Path = Path("/tmp/fake-github.json")

    def log_message(self, format: str, *args: object) -> None:
        pass

    # -- framing ------------------------------------------------------

    def _send_json(
        self, status: int, body: Any, *, extra_headers: dict[str, str] | None = None
    ) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _read_json(self) -> Any:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return None

    def _state(self) -> dict[str, Any] | None:
        try:
            return load_state(self.state_path)
        except (OSError, ValueError):
            self._send_json(500, {"message": "fake tracker state is unreadable"})
            return None

    # -- routing ------------------------------------------------------

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        segments = [seg for seg in parsed.path.split("/") if seg]
        query = parse_qs(parsed.query)
        if segments == ["healthz"]:
            self._send_json(200, {"status": "ok"})
            return
        state = self._state()
        if state is None:
            return
        if self._unavailable(state, segments):
            return
        if segments == ["user"]:
            agent = state["agent"]
            self._send_json(
                200,
                {"login": agent["login"], "id": agent["id"], "type": "User"},
                extra_headers=RATE_LIMIT_HEADERS,
            )
            return
        if len(segments) == 3 and segments[0] == "repos":
            self._send_json(200, self._repo_payload(state))
            return
        if len(segments) == 4 and segments[0] == "repos" and segments[3] == "issues":
            self._send_json(200, self._list_issues(state, query))
            return
        if len(segments) == 4 and segments[0] == "repos" and segments[3] == "pulls":
            self._send_json(200, [])
            return
        if len(segments) == 5 and segments[0] == "repos" and segments[3] == "issues":
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            self._send_json(200, _issue_payload(issue, state["owner"]))
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "events"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            self._send_json(200, list(issue.get("events") or []))
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "comments"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            comments = [_comment_payload(entry) for entry in issue.get("comments") or []]
            self._send_json(200, self._paginate(comments, query))
            return
        if (
            len(segments) == 5
            and segments[0] == "repos"
            and segments[3] == "branches"
        ):
            self._send_json(
                200,
                {
                    "name": segments[4],
                    "commit": {"sha": state.get("base_tip", BASE_TIP)},
                },
            )
            return
        if (
            len(segments) == 4
            and segments[0] == "repos"
            and segments[3] == "actions"
        ):
            self._send_json(200, {"total_count": 0, "workflow_runs": []})
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "commits"
            and segments[5] == "status"
        ):
            self._send_json(200, {"state": "success", "statuses": []})
            return
        self._send_json(404, {"message": "Not Found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        segments = [seg for seg in parsed.path.split("/") if seg]
        state = self._state()
        if state is None:
            return
        if self._unavailable(state, segments):
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "comments"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            body = self._read_json()
            text = body.get("body", "") if isinstance(body, dict) else ""
            comment = {
                "id": int(state.get("next_comment_id", 1000)),
                "body": text if isinstance(text, str) else "",
                "author_login": state["agent"]["login"],
                "author_id": state["agent"]["id"],
                "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            }
            state["next_comment_id"] = int(state.get("next_comment_id", 1000)) + 1
            issues = dict(state["issues"])
            stored = dict(issue)
            stored["comments"] = [*stored.get("comments", []), comment]
            issues[str(stored["number"])] = stored
            state["issues"] = issues
            save_state(self.state_path, state)
            self._send_json(201, _comment_payload(comment))
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "assignees"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            body = self._read_json()
            wanted = body.get("assignees", []) if isinstance(body, dict) else []
            assignees = [
                {"login": state["agent"]["login"], "id": state["agent"]["id"]}
                for name in wanted
                if isinstance(name, str) and name == state["agent"]["login"]
            ]
            issues = dict(state["issues"])
            stored = dict(issue)
            stored["assignees"] = assignees
            issues[str(stored["number"])] = stored
            state["issues"] = issues
            save_state(self.state_path, state)
            self._send_json(201, {"assignees": assignees})
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "labels"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            body = self._read_json()
            wanted = body.get("labels", []) if isinstance(body, dict) else []
            labels = [str(name) for name in issue.get("labels") or []]
            for name in wanted:
                if isinstance(name, str) and name not in labels:
                    labels.append(name)
            issues = dict(state["issues"])
            stored = dict(issue)
            stored["labels"] = labels
            issues[str(stored["number"])] = stored
            state["issues"] = issues
            save_state(self.state_path, state)
            self._send_json(200, [{"name": name} for name in labels])
            return
        self._send_json(404, {"message": "Not Found"})

    def do_DELETE(self) -> None:
        from urllib.parse import unquote

        parsed = urlparse(self.path)
        segments = [seg for seg in parsed.path.split("/") if seg]
        state = self._state()
        if state is None:
            return
        if self._unavailable(state, segments):
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[4] == "comments"
        ):
            removed = self._delete_comment(state, segments[5])
            if removed:
                save_state(self.state_path, state)
                self.send_response(204)
                self.end_headers()
                return
            self._send_json(404, {"message": "Not Found"})
            return
        if (
            len(segments) == 6
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "assignees"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            issues = dict(state["issues"])
            stored = dict(issue)
            stored["assignees"] = []
            issues[str(stored["number"])] = stored
            state["issues"] = issues
            save_state(self.state_path, state)
            self._send_json(200, {"assignees": []})
            return
        if (
            len(segments) == 7
            and segments[0] == "repos"
            and segments[3] == "issues"
            and segments[5] == "labels"
        ):
            issue = self._find_issue(state, segments[4])
            if issue is None:
                self._send_json(404, {"message": "Not Found"})
                return
            name = unquote(segments[6])
            issues = dict(state["issues"])
            stored = dict(issue)
            stored["labels"] = [entry for entry in stored.get("labels") or [] if entry != name]
            issues[str(stored["number"])] = stored
            state["issues"] = issues
            save_state(self.state_path, state)
            self._send_json(200, [{"name": entry} for entry in stored["labels"]])
            return
        self._send_json(404, {"message": "Not Found"})

    # -- helpers ------------------------------------------------------

    def _unavailable(self, state: dict[str, Any], segments: list[str]) -> bool:
        tracker = state.get("tracker") or {}
        if tracker.get("state") != "unavailable":
            return False
        reason = tracker.get("reason") or "tracker_unreachable"
        if _is_startup_check(segments):
            # The startup identity and repository reads stay whole while the
            # tracker is simulated unavailable (#861): the stopped Worker must
            # still restart and serve ``identity`` while the queue sweep
            # (``issues?labels=``, pulls, comments, branches) still answers
            # the simulated failure. ``GET /user`` already stayed whole for
            # ``rate_limited`` so the Probe identity read succeeds; the bare
            # repository read is the startup push-permission and owner-id
            # check the restart needs.
            return False
        if reason == "rate_limited":
            # A real GitHub rate-limit answer: 403 with zero remaining headroom
            # retried in place (§14.4) until ``RateLimitExhausted``, which the
            # queue maps to ``unavailable``/``rate_limited``. A zero reset keeps
            # the in-place retry within the suite timeout. Every other reason
            # stays an immediate 404.
            if not segments or segments[0] in ("repos", "user"):
                reset = str(int(time.time()))
                self._send_json(
                    403,
                    {"message": "API rate limit exceeded"},
                    extra_headers={
                        "x-ratelimit-limit": "5000",
                        "x-ratelimit-remaining": "0",
                        "x-ratelimit-reset": reset,
                    },
                )
                return True
            return False
        if not segments or segments[0] in ("repos", "user"):
            # An immediate, non-transient failure: 5xx would be retried
            # in place as a transient (§14.4) and surface as rate-limited,
            # while this must answer ``unavailable``/``tracker_unreachable``.
            self._send_json(404, {"message": reason})
            return True
        return False

    def _repo_payload(self, state: dict[str, Any]) -> dict[str, Any]:
        owner = state["owner"]
        return {
            "full_name": state["repository"],
            "owner": {"login": owner["login"], "id": owner["id"], "type": "User"},
            "permissions": {"admin": False, "push": True, "pull": True},
            "default_branch": "main",
        }

    def _find_issue(self, state: dict[str, Any], raw: str) -> dict[str, Any] | None:
        try:
            number = int(raw)
        except ValueError:
            return None
        issues = state.get("issues") or {}
        stored = issues.get(str(number))
        return dict(stored) if isinstance(stored, dict) else None

    def _list_issues(
        self, state: dict[str, Any], query: dict[str, list[str]]
    ) -> list[dict[str, Any]]:
        wanted = [
            name.strip()
            for name in (query.get("labels", [""])[0].split(","))
            if name.strip()
        ]
        wanted_state = query.get("state", ["open"])[0]
        matched = []
        for raw in (state.get("issues") or {}).values():
            if not isinstance(raw, dict):
                continue
            if wanted_state != "all" and raw.get("state", "open") != wanted_state:
                continue
            labels = [str(name) for name in raw.get("labels") or []]
            if any(name not in labels for name in wanted):
                continue
            matched.append(raw)
        if query.get("sort", [""])[0] == "created":
            matched.sort(
                key=lambda entry: (str(entry.get("created_at", "")), int(entry.get("number", 0))),
                reverse=query.get("direction", ["asc"])[0] == "desc",
            )
        listed = [_issue_payload(entry, state["owner"]) for entry in matched]
        return self._paginate(listed, query)

    def _paginate(
        self, entries: list[dict[str, Any]], query: dict[str, list[str]]
    ) -> list[dict[str, Any]]:
        try:
            per_page = int(query.get("per_page", ["30"])[0])
        except ValueError:
            per_page = 30
        try:
            page = int(query.get("page", ["1"])[0])
        except ValueError:
            page = 1
        per_page = max(1, min(per_page, 100))
        page = max(1, page)
        return entries[(page - 1) * per_page : page * per_page]

    def _delete_comment(self, state: dict[str, Any], raw: str) -> bool:
        try:
            wanted = int(raw)
        except ValueError:
            return False
        issues = dict(state.get("issues") or {})
        for key, stored in issues.items():
            if not isinstance(stored, dict):
                continue
            comments = [entry for entry in stored.get("comments") or [] if entry.get("id") != wanted]
            if len(comments) != len(stored.get("comments") or []):
                updated = dict(stored)
                updated["comments"] = comments
                issues[key] = updated
                state["issues"] = issues
                return True
        return False


class FakeGitHubServer:
    """A running fake tracker; ``port`` is the bound port, ``url`` its base URL."""

    def __init__(self, server: ThreadingHTTPServer) -> None:
        self._server = server

    @property
    def port(self) -> int:
        address = self._server.server_address
        return int(address[1])

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


@contextmanager
def serve(
    *, port: int, state_path: Path | str, host: str = "127.0.0.1"
) -> Iterator[FakeGitHubServer]:
    """Serve the fake tracker in a background thread until the block ends."""
    import threading

    path = Path(state_path)
    handler = type("_StateHandler", (_Handler,), {"state_path": path})
    server = ThreadingHTTPServer((host, port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield FakeGitHubServer(server)
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fake GitHub API sidecar (#816).")
    parser.add_argument("--state", required=True, help="the JSON state file to serve")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="0.0.0.0")
    args = parser.parse_args(argv)
    handler = type("_StateHandler", (_Handler,), {"state_path": Path(args.state)})
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"fake github on {args.host}:{server.server_address[1]}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
