"""One Effect module per marker-looked-up write kind (§14, §14.2).

Contract: ``docs/contract/step-workflow-runtime-contract.md`` §10.5
(``open-pull-request``), §10.6 (``publish-review``), §10.7
(``post-comment``), §10.9 (``enable-auto-merge``), §14.1 (the Effect Intent
key travels in the write's Attempt Marker; expected target state) and §15.3
(the terminal comment).

Each module owns its typed intent target — which serialises to and from
today's ``expected_target`` dict, so the stored format never changes — the
existing-effect lookup by Attempt Marker, the optional precondition, the
write itself and the remote-id extraction:

- ``post-comment`` and the terminal comment share the comment lookup and
  write; only their marker kind and target shape differ.
- The review precondition is the head compare-and-swap: the recorded Input
  Head must still equal the live head, so settlement refuses to publish
  against a moved head (ADR 0028) exactly like the forward path does.
- The pull-request lookup finds an open or human-closed own pull request by
  marker, so a human-closed own pull request is a receipt and is never
  re-created.
- The auto-merge lookup reads the pull request's native auto-merge state
  (or its merged state), so an enabled or merged pull request is a receipt;
  a human-disabled auto-merge is a reversal and is never re-created
  (ADR 0028 / §14.3).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from coding_agent.inputs.errors import StepTrackerError
from coding_agent.inputs.marker import AttemptMarker
from coding_agent.inputs.port import (
    AutoMergeState,
    CodeHostPort,
    InputPort,
    InputType,
)
from coding_agent.runtime.effects.driver import EffectContext, PerformAlreadyLanded

__all__ = [
    "PerformAlreadyLanded",
]


def _is_gitlab_code_host(code_host: CodeHostPort) -> bool:
    """Whether ``code_host`` is the GitLab adapter (or a GitLab fake).

    Local to this module: the canonical helper lives in
    ``step_publication``, which imports this module (a cycle). The real
    adapter carries the marker; the name/module sniff only recognises
    GitLab test doubles that lack it.
    """
    if getattr(code_host, "is_gitlab_code_host", False) is True:
        return True
    cls = type(code_host)
    return "gitlab" in cls.__name__.lower() or "gitlab" in cls.__module__.lower()


@dataclass(frozen=True)
class CommentTarget:
    """The ``post-comment`` expected target (§10.7, §14.1)."""

    input_number: int
    input_type: InputType

    def to_dict(self) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return {
            "operation": "post-comment",
            "input_number": self.input_number,
            "input_type": self.input_type,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> CommentTarget:
        """Parse today's ``expected_target`` dict; never raises on old rows."""
        number = data.get("input_number")
        input_type = data.get("input_type")
        return cls(
            input_number=number if isinstance(number, int) else 0,
            input_type=input_type
            if input_type in ("issue", "pull-request")
            else "issue",
        )


@dataclass(frozen=True)
class TerminalCommentTarget:
    """The terminal-comment expected target (§15.3): no fields.

    Intent rows carry ``{"terminal-write": "terminal"}``; the input the
    comment lands on travels in the :class:`EffectContext`, never here.
    """

    def to_dict(self) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§15.3)."""
        return {"terminal-write": "terminal"}

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> TerminalCommentTarget:
        """Parse any terminal-shaped ``expected_target`` dict, ignoring it."""
        _ = data
        return cls()


@dataclass(frozen=True)
class ReviewTarget:
    """The ``publish-review`` expected target (§10.6, §14.1)."""

    input_number: int
    commit_id: str

    def to_dict(self) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return {
            "operation": "publish-review",
            "input_number": self.input_number,
            "commit_id": self.commit_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> ReviewTarget:
        """Parse today's ``expected_target`` dict; never raises on old rows."""
        number = data.get("input_number")
        commit = data.get("commit_id")
        return cls(
            input_number=number if isinstance(number, int) else 0,
            commit_id=commit if isinstance(commit, str) else "",
        )


@dataclass(frozen=True)
class PullRequestTarget:
    """The ``open-pull-request`` expected target (§10.5, §14.1)."""

    head_branch: str
    base_branch: str
    title: str
    draft: bool
    revision: str = ""
    claimed_ref: str = ""
    claimed_work_commit: str = ""
    claimed_base_revision: str = ""
    inherited: bool = False
    project_id: int | None = None
    project_path: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        base: dict[str, object] = {
            "operation": "open-pull-request",
            "base_branch": self.base_branch,
            "head_branch": self.head_branch,
            "revision": self.revision,
            "draft": self.draft,
            "title": self.title,
        }
        if self.inherited:
            base["claimed_ref"] = self.claimed_ref
            base["claimed_work_commit"] = self.claimed_work_commit
            base["claimed_base_revision"] = self.claimed_base_revision
            base["inherited"] = True
        if self.project_id is not None:
            base["project_id"] = self.project_id
        if self.project_path:
            base["project_path"] = self.project_path
        if self.description:
            base["description"] = self.description
        return base

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> PullRequestTarget:
        """Parse today's ``expected_target`` dict; never raises on old rows."""
        head = data.get("head_branch")
        base = data.get("base_branch")
        title = data.get("title")
        draft = data.get("draft")
        revision = data.get("revision")
        claimed_ref = data.get("claimed_ref")
        claimed_work_commit = data.get("claimed_work_commit")
        claimed_base_revision = data.get("claimed_base_revision")
        inherited = data.get("inherited")
        project_id = data.get("project_id")
        project_path = data.get("project_path")
        description = data.get("description")
        return cls(
            head_branch=head if isinstance(head, str) else "",
            base_branch=base if isinstance(base, str) else "main",
            title=title if isinstance(title, str) else "",
            draft=draft if isinstance(draft, bool) else False,
            revision=revision if isinstance(revision, str) else "",
            claimed_ref=claimed_ref if isinstance(claimed_ref, str) else "",
            claimed_work_commit=(
                claimed_work_commit if isinstance(claimed_work_commit, str) else ""
            ),
            claimed_base_revision=(
                claimed_base_revision
                if isinstance(claimed_base_revision, str)
                else ""
            ),
            inherited=inherited if isinstance(inherited, bool) else False,
            project_id=project_id if isinstance(project_id, int) else None,
            project_path=project_path if isinstance(project_path, str) else "",
            description=description if isinstance(description, str) else "",
        )


TargetT = TypeVar("TargetT")
"""One module's typed intent target."""


class EffectModule(Protocol[TargetT]):
    """One marker-looked-up write kind: target shape, lookup, write, receipt."""

    @property
    def operation(self) -> str:
        """The operation or terminal-write kind this module settles."""
        ...

    @property
    def marker_kind(self) -> str:
        """The Attempt Marker kind keying this module's writes (§14.1)."""
        ...

    def target_to_dict(self, target: TargetT) -> dict[str, object]:
        """Serialise the typed target to the stored ``expected_target``."""
        ...

    def target_from_dict(self, data: Mapping[str, object]) -> TargetT:
        """Parse the stored ``expected_target``; total over old rows."""
        ...

    def find(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: TargetT,
        marker: AttemptMarker,
    ) -> Any | None:
        """Find our write by Attempt Marker (§14); ``None`` where absent."""
        ...

    def check(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: TargetT,
    ) -> str | None:
        """The kind's precondition; the ``not-performed`` reason, or ``None``."""
        ...

    def perform(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: TargetT,
        body: str,
        marker: AttemptMarker,
    ) -> Any:
        """Perform the write once, body already rendered; the tracker result."""
        ...

    def remote_id(self, result: Any) -> str | None:
        """The receipt's remote id: comment, review or pull-request number."""
        ...


def _comment_remote_id(result: Any) -> str | None:
    comment_id = getattr(result, "comment_id", None)
    return str(comment_id) if isinstance(comment_id, int) else None


class CommentEffect:
    """The ``post-comment`` write kind (§10.7, §14)."""

    operation = "post-comment"
    marker_kind = "post-comment"

    def target_to_dict(self, target: CommentTarget) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return target.to_dict()

    def target_from_dict(self, data: Mapping[str, object]) -> CommentTarget:
        """Parse today's ``expected_target`` dict."""
        return CommentTarget.from_dict(data)

    def find(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: CommentTarget,
        marker: AttemptMarker,
    ) -> Any | None:
        """Find our comment by Attempt Marker (§14)."""
        _ = (code_host, target)
        return inputs.find_comment_by_marker(ctx.number, ctx.input_type, marker)

    def check(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: CommentTarget,
    ) -> str | None:
        """A comment has no precondition: it posts on any input state."""
        _ = (inputs, code_host, ctx, target)
        return None

    def perform(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: CommentTarget,
        body: str,
        marker: AttemptMarker,
    ) -> Any:
        """Post one comment on the input, body already rendered (§10.7)."""
        _ = (code_host, target)
        return inputs.post_comment(ctx.number, ctx.input_type, body, marker)

    def remote_id(self, result: Any) -> str | None:
        """The comment id the receipt carries (§14.1)."""
        return _comment_remote_id(result)


class TerminalCommentEffect:
    """The terminal comment write kind (§15.3).

    The same marker lookup and write as a comment; only the marker kind and
    the target shape differ.
    """

    operation = "terminal-comment"
    marker_kind = "terminal"

    def target_to_dict(self, target: TerminalCommentTarget) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§15.3)."""
        return target.to_dict()

    def target_from_dict(self, data: Mapping[str, object]) -> TerminalCommentTarget:
        """Parse any terminal-shaped ``expected_target`` dict."""
        return TerminalCommentTarget.from_dict(data)

    def find(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: TerminalCommentTarget,
        marker: AttemptMarker,
    ) -> Any | None:
        """Find our terminal comment by Attempt Marker (§14, §15.3)."""
        _ = (code_host, target)
        return inputs.find_comment_by_marker(ctx.number, ctx.input_type, marker)

    def check(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: TerminalCommentTarget,
    ) -> str | None:
        """The terminal comment posts even on a closed or merged input."""
        _ = (inputs, code_host, ctx, target)
        return None

    def perform(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: TerminalCommentTarget,
        body: str,
        marker: AttemptMarker,
    ) -> Any:
        """Post the terminal comment, body already rendered (§15.3)."""
        _ = (code_host, target)
        return inputs.post_comment(ctx.number, ctx.input_type, body, marker)

    def remote_id(self, result: Any) -> str | None:
        """The comment id the receipt carries (§14.1)."""
        return _comment_remote_id(result)


class ReviewEffect:
    """The ``publish-review`` write kind (§10.6, §14)."""

    operation = "publish-review"
    marker_kind = "publish-review"

    def target_to_dict(self, target: ReviewTarget) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return target.to_dict()

    def target_from_dict(self, data: Mapping[str, object]) -> ReviewTarget:
        """Parse today's ``expected_target`` dict."""
        return ReviewTarget.from_dict(data)

    def find(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: ReviewTarget,
        marker: AttemptMarker,
    ) -> Any | None:
        """Find our review by Attempt Marker (§14)."""
        _ = (inputs, target)
        return code_host.find_review_by_marker(ctx.number, marker)

    def check(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: ReviewTarget,
    ) -> str | None:
        """The head compare-and-swap: refuse to publish on a moved head (§10.6).

        The recorded Input Head must still equal the live head; settlement
        re-checks this exactly like the forward path (ADR 0028), even where
        no Gate is supplied.
        """
        _ = code_host
        if not target.commit_id:
            return "error: no commit id in the recorded intent"
        live = inputs.fetch_input(ctx.number, "pull-request")
        head = live.head_sha
        if head is None:
            return "error: the pull request reports no head sha"
        if head != target.commit_id:
            return "stale-head: the remote head moved"
        return None

    def perform(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: ReviewTarget,
        body: str,
        marker: AttemptMarker,
    ) -> Any:
        """Publish a COMMENT-event review against the recorded head (§10.6)."""
        _ = inputs
        return code_host.publish_review(
            ctx.number, commit_id=target.commit_id, body=body, marker=marker
        )

    def remote_id(self, result: Any) -> str | None:
        """The review id the receipt carries (§14.1)."""
        review_id = getattr(result, "review_id", None)
        return str(review_id) if isinstance(review_id, int) else None


class PullRequestEffect:
    """The ``open-pull-request`` write kind (§10.5, §14)."""

    operation = "open-pull-request"
    marker_kind = "open-pull-request"

    def target_to_dict(self, target: PullRequestTarget) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return target.to_dict()

    def target_from_dict(self, data: Mapping[str, object]) -> PullRequestTarget:
        """Parse today's ``expected_target`` dict."""
        return PullRequestTarget.from_dict(data)

    def find(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: PullRequestTarget,
        marker: AttemptMarker,
    ) -> Any | None:
        """Find our pull request by head branch and Attempt Marker (§14).

        Open preferred where both states match; a human-closed own pull
        request is found too, so it is a receipt and is never re-created.
        """
        _ = (inputs, ctx)
        return code_host.find_pull_request(target.head_branch, marker)

    def check(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: PullRequestTarget,
    ) -> str | None:
        """The inherited pin check, else no precondition (§10.5, §14.2).

        An ordinary pull request has no precondition beyond the lookup: a
        closed own PR is a receipt. An inherited pull request (published
        from a verified claimed ref without a manufactured commit) must
        carry its Claim-pinned coordinates in the persisted target: the
        recorded revision must equal the claimed work commit and the
        claimed ref must be present. A target that lost its pin refuses
        with ``unavailable-revision`` instead of publishing from an
        unverifiable head. Live ref re-resolution (the remote still
        serving the claimed ref at the validated HEAD) runs on the
        forward path and on every in-place retry through the caller's
        re-verification, which the wire ports cannot perform; this check
        is what settlement replays from the persisted target.
        """
        _ = (inputs, ctx)
        if target.project_id is not None:
            live_project = getattr(code_host, "project_id", None)
            if isinstance(live_project, int) and live_project != target.project_id:
                return (
                    "not-performed: the persisted intent project "
                    f"{target.project_id!r} differs from the pinned project "
                    f"{live_project!r}"
                )
        if target.project_path:
            live_path = getattr(code_host, "project_path", None)
            if isinstance(live_path, str) and live_path and live_path != target.project_path:
                return (
                    "not-performed: the persisted intent project "
                    f"{target.project_path!r} differs from the pinned project "
                    f"{live_path!r}"
                )
        is_gitlab_target = target.project_id is not None or bool(target.project_path)
        if is_gitlab_target and target.head_branch and target.revision:
            fetch = getattr(code_host, "fetch_branch_sha", None)
            if callable(fetch):
                live_sha = fetch(target.head_branch)
                if live_sha is None:
                    return (
                        "unavailable-revision: the source ref is missing; "
                        "the intent stays durable as not-performed"
                    )
                if live_sha != target.revision:
                    return (
                        "unavailable-revision: the source ref moved; "
                        "the intent stays durable as not-performed"
                    )
        if is_gitlab_target and target.head_branch and target.base_branch:
            find_any = getattr(code_host, "find_open_on_branch_pair", None)
            if callable(find_any):
                foreign = find_any(target.head_branch, target.base_branch)
                if foreign is not None:
                    number = getattr(foreign, "number", "?")
                    url = getattr(foreign, "url", "")
                    return (
                        f"error: an open merge request !{number} ({url}) already "
                        f"exists for {target.head_branch!r} -> "
                        f"{target.base_branch!r}; the foreign merge request "
                        "is preserved"
                    )
        if not target.inherited:
            return None
        if not target.claimed_ref:
            return "unavailable-revision: the persisted intent names no claimed ref"
        if not target.revision or target.revision != target.claimed_work_commit:
            return (
                "unavailable-revision: the persisted intent revision "
                f"{target.revision!r} is not the claimed work commit "
                f"{target.claimed_work_commit!r}"
            )
        return None

    def perform(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: PullRequestTarget,
        body: str,
        marker: AttemptMarker,
    ) -> Any:
        """Open one pull request from the recorded branch (§10.5)."""
        _ = (inputs, ctx)
        return code_host.open_pull_request(
            title=target.title,
            head_branch=target.head_branch,
            base_branch=target.base_branch,
            body=body,
            draft=target.draft,
            marker=marker,
        )

    def remote_id(self, result: Any) -> str | None:
        """The pull-request number the receipt carries (§14.1)."""
        number = getattr(result, "number", None)
        return str(number) if isinstance(number, int) else None


@dataclass(frozen=True)
class AutoMergeTarget:
    """The ``enable-auto-merge`` expected target (§10.9, §14.1)."""

    pull_number: int
    merge_method: str = "squash"
    revision: str = ""
    head_branch: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return {
            "operation": "enable-auto-merge",
            "pull_number": self.pull_number,
            "merge_method": self.merge_method,
            "revision": self.revision,
            "head_branch": self.head_branch,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AutoMergeTarget:
        """Parse today's ``expected_target`` dict; never raises on old rows."""
        number = data.get("pull_number")
        method = data.get("merge_method")
        revision = data.get("revision")
        head_branch = data.get("head_branch")
        return cls(
            pull_number=number if isinstance(number, int) else 0,
            merge_method=method if method in ("merge", "squash", "rebase") else "squash",
            revision=revision if isinstance(revision, str) else "",
            head_branch=head_branch if isinstance(head_branch, str) else "",
        )


class AutoMergeEffect:
    """The ``enable-auto-merge`` write kind (§10.9, §14).

    The lookup reads the pull request's native auto-merge state: an
    enabled request or an already-merged pull request is a receipt. The
    precondition replays the persisted pin from the intent: the pull
    request must still be open and ready, and its head must still equal
    the recorded revision. A human-disabled auto-merge is a reversal and
    is never re-created: the forward path reports it `already-enabled`
    without a new write.
    """

    operation = "enable-auto-merge"
    marker_kind = "enable-auto-merge"

    @staticmethod
    def _check_settling_method(
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: AutoMergeTarget,
        state: AutoMergeState,
    ) -> None:
        """Refuse a GitLab settlement receipt for the other method (#1017).

        Settlement only: an enabled (not merged) GitLab merge request armed
        with a different method than the persisted intent is not the write
        the intent recorded, so it is left unsettled (a non-ambiguous
        error, never a receipt and never a second write). A merged merge
        request still settles: its method is not asserted.
        """
        if not ctx.settling or not _is_gitlab_code_host(code_host):
            return
        if not state.enabled or state.merged:
            return
        if state.merge_method != target.merge_method:
            raise StepTrackerError(
                f"merge request #{target.pull_number} auto-merge is enabled "
                f"with method {state.merge_method!r}, not "
                f"{target.merge_method!r}: settlement does not receipt the "
                "other method",
                failure_class="gitlab",
                ambiguous_write=False,
            )

    def target_to_dict(self, target: AutoMergeTarget) -> dict[str, object]:
        """Serialise to today's ``expected_target`` dict (§14.1)."""
        return target.to_dict()

    def target_from_dict(self, data: Mapping[str, object]) -> AutoMergeTarget:
        """Parse today's ``expected_target`` dict."""
        return AutoMergeTarget.from_dict(data)

    def find(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: AutoMergeTarget,
        marker: AttemptMarker,
    ) -> Any | None:
        """Find the enabled auto-merge request, or the merged PR (§14.2).

        Either is a receipt and is never written twice: the returned pull
        request carries the receipt's remote id. ``None`` covers both the
        never-enabled pull request and the human-disabled reversal — the
        forward path tells them apart through the ledger.
        """
        _ = (inputs, marker)
        state = code_host.fetch_auto_merge(target.pull_number)
        if state is None:
            return None
        if not (state.enabled or state.merged):
            return None
        self._check_settling_method(code_host, ctx, target, state)
        pull = code_host.fetch_pull_request(target.pull_number)
        if pull is None and _is_gitlab_code_host(code_host):
            raise StepTrackerError(
                f"merge request #{target.pull_number} reports auto-merge "
                "enabled or merged but its receipt read failed",
                failure_class="gitlab",
            )
        return pull

    def check(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: AutoMergeTarget,
    ) -> str | None:
        """Replay the persisted pin before enabling (§10.9, §14.2).

        The pull request must still exist, stay open and ready, and its
        head must still equal the recorded revision — the compare-and-swap
        the forward path enforces live. A miss refuses with
        ``unavailable`` and no write is attempted.
        """
        _ = (inputs, ctx)
        if target.pull_number <= 0:
            return "unavailable: the persisted intent names no pull request"
        pull = code_host.fetch_pull_request(target.pull_number)
        if pull is None:
            return (
                "unavailable: pull request "
                f"#{target.pull_number} no longer exists"
            )
        if pull.merged:
            return None
        if pull.state == "closed":
            return (
                "unavailable: pull request "
                f"#{target.pull_number} is closed"
            )
        if pull.draft:
            return (
                "unavailable: pull request "
                f"#{target.pull_number} is a draft"
            )
        if target.revision and pull.head_sha is not None and pull.head_sha != target.revision:
            return (
                "unavailable: pull request "
                f"#{target.pull_number} head {pull.head_sha!r} "
                f"is not the pushed revision {target.revision!r}"
            )
        return None

    def perform(
        self,
        inputs: InputPort,
        code_host: CodeHostPort,
        ctx: EffectContext,
        target: AutoMergeTarget,
        body: str,
        marker: AttemptMarker,
    ) -> Any:
        """Turn on native auto-merge for the recorded pull request (§10.9).

        The returned pull request carries the receipt's remote id. The
        write is idempotent: an already-enabled (or merged) pull request
        found at write time is returned without a second write.
        """
        _ = (inputs, body, marker)
        is_gitlab = _is_gitlab_code_host(code_host)
        state = code_host.fetch_auto_merge(target.pull_number)
        if state is not None and (state.enabled or state.merged):
            self._check_settling_method(code_host, ctx, target, state)
            pull = code_host.fetch_pull_request(target.pull_number)
            if pull is not None:
                return PerformAlreadyLanded(pull) if is_gitlab else pull
            if is_gitlab:
                raise StepTrackerError(
                    f"merge request #{target.pull_number} reports auto-merge "
                    "enabled or merged but its receipt read failed",
                    failure_class="gitlab",
                )
            return state
        result = code_host.enable_auto_merge(
            target.pull_number,
            target.merge_method,
            sha=target.revision or None,
        )
        if getattr(result, "already_enabled", False):
            self._check_settling_method(code_host, ctx, target, result)
            pull = code_host.fetch_pull_request(target.pull_number)
            if pull is not None:
                return PerformAlreadyLanded(pull)
            if is_gitlab:
                raise StepTrackerError(
                    f"merge request #{target.pull_number} reports auto-merge "
                    "enabled or merged but its receipt read failed",
                    failure_class="gitlab",
                )
            return PerformAlreadyLanded(result)
        pull = code_host.fetch_pull_request(target.pull_number)
        if pull is not None:
            return pull
        if is_gitlab:
            raise StepTrackerError(
                f"merge request #{target.pull_number} reports auto-merge "
                "enabled but its receipt read failed",
                failure_class="gitlab",
                ambiguous_write=True,
            )
        return state

    def remote_id(self, result: Any) -> str | None:
        """The pull-request number the receipt carries (§14.1)."""
        number = getattr(result, "number", None)
        return str(number) if isinstance(number, int) else None
