"""Unit tests for ``scripts/release_labels.py``.

The helper derives which categorising labels a pull request gains from the
issues its body closes (``Closes #N`` / ``Fixes #N``) and from a ``docs/``
head branch. Both the ``release-labels`` GitHub Actions workflow and
``scripts/backfill_releases.py`` import this one rule.
"""

from __future__ import annotations

import io
import json
import types

import pytest
from support.scripts import load_script


@pytest.fixture(scope="module")
def release_labels() -> types.ModuleType:
    return load_script("release_labels.py")


@pytest.mark.parametrize("keyword", ["Closes", "Fixes"])
@pytest.mark.parametrize("label", ["bug", "enhancement", "documentation"])
def test_copies_a_categorising_label_from_the_linked_issue(
    release_labels: types.ModuleType, keyword: str, label: str
) -> None:
    labels = release_labels.labels_to_add(f"Body.\n\n{keyword} #12", "agent/implement/12/1-x", {12: [label]})

    assert labels == {label}


def test_keyword_matching_is_case_insensitive(release_labels: types.ModuleType) -> None:
    body = "closes #1\nFIXES #2\nFixes: #3"
    issue_labels = {1: ["bug"], 2: ["enhancement"], 3: ["documentation"]}

    assert release_labels.labels_to_add(body, "feat/x", issue_labels) == {"bug", "enhancement", "documentation"}


def test_several_linked_issues_in_one_body_are_all_copied(release_labels: types.ModuleType) -> None:
    body = "Closes #10, closes #11\n\nAlso Fixes #12."
    issue_labels = {10: ["enhancement"], 11: ["ready-for-agent"], 12: ["bug"]}

    assert release_labels.labels_to_add(body, "feat/x", issue_labels) == {"enhancement", "bug"}


def test_other_issue_labels_are_ignored(release_labels: types.ModuleType) -> None:
    issue_labels = {5: ["ready-for-agent", "needs-triage", "wayfinder:task"]}

    assert release_labels.labels_to_add("Closes #5", "feat/x", issue_labels) == set()


def test_labels_of_issues_the_body_does_not_close_are_ignored(release_labels: types.ModuleType) -> None:
    # A bare mention or a "see #N" is not a closing reference.
    issue_labels = {7: ["bug"], 8: ["enhancement"]}

    assert release_labels.labels_to_add("See #7, related to #8.", "feat/x", issue_labels) == set()


def test_docs_branch_without_a_linked_issue_gets_documentation(release_labels: types.ModuleType) -> None:
    assert release_labels.labels_to_add("Refresh the runbook.", "docs/runbook-refresh", {}) == {"documentation"}


def test_branch_prefix_must_be_exactly_docs(release_labels: types.ModuleType) -> None:
    assert release_labels.labels_to_add("", "feat/docs/x", {}) == set()
    assert release_labels.labels_to_add("", "documentation-x", {}) == set()


@pytest.mark.parametrize("body", ["", None, "No references here.\n"])
def test_a_body_without_references_returns_nothing(release_labels: types.ModuleType, body: str | None) -> None:
    assert release_labels.labels_to_add(body, "feat/x", {1: ["bug"]}) == set()


def test_labels_the_pr_already_has_are_not_returned(release_labels: types.ModuleType) -> None:
    issue_labels = {3: ["bug", "enhancement"]}

    assert release_labels.labels_to_add("Closes #3", "docs/x", issue_labels, pr_labels=["bug", "documentation"]) == {
        "enhancement"
    }
    assert (
        release_labels.labels_to_add("Closes #3", "feat/x", issue_labels, pr_labels=["bug", "enhancement"]) == set()
    )


def test_linked_issue_numbers_are_unique_and_in_body_order(release_labels: types.ModuleType) -> None:
    body = "Fixes #9\nCloses #4\ncloses #9\nCloses #12345"

    assert release_labels.linked_issue_numbers(body) == (9, 4, 12345)


def test_linked_issue_numbers_ignore_other_repositories_and_partial_words(release_labels: types.ModuleType) -> None:
    body = "Closes other/repo#4\nencloses #5\nprefixes #6"

    assert release_labels.linked_issue_numbers(body) == ()


def test_cli_linked_issues_prints_one_number_per_line(
    release_labels: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("Closes #2\nFixes #3"))

    assert release_labels.main(["linked-issues"]) == 0
    assert capsys.readouterr().out == "2\n3\n"


def test_cli_labels_to_add_prints_sorted_comma_separated_labels(
    release_labels: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("Closes #2\nFixes #3"))

    status = release_labels.main(
        [
            "labels-to-add",
            "--head-branch",
            "docs/x",
            "--issue-labels",
            json.dumps({"2": ["enhancement", "ready-for-agent"], "3": ["bug"]}),
            "--pr-labels",
            json.dumps(["bug"]),
        ]
    )

    assert status == 0
    assert capsys.readouterr().out == "documentation,enhancement\n"


def test_cli_labels_to_add_prints_an_empty_line_when_nothing_is_new(
    release_labels: types.ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("No references."))

    assert release_labels.main(["labels-to-add", "--head-branch", "feat/x"]) == 0
    assert capsys.readouterr().out == "\n"
