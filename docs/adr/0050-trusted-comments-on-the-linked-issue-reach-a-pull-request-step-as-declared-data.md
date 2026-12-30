---
status: accepted
---

# Trusted comments on the linked issue reach a pull-request step as declared data

An agent step of a `pull-request` Workflow may declare
`{optional: input.linked-issue.comments}` — independently of
`input.linked-issue` — to receive the Trusted Comments (ADR 0035) of the
issue found by the existing linked-issue resolution (ADR 0046: Relay
record, trusted Attempt Marker, then the Code Host's single closing
reference), pinned once at Claim through the Issue Tracker port. This
amends ADR 0046, whose "the issue's comments are not supplied" consequence
no longer holds for declaring steps.

## Decisions

- **Same trust, same framing.** Selection, ordering, redaction and size
  limits (8,000 characters per comment, 64,000 total, oldest dropped
  whole) match `input.comments` exactly: trust by numeric account id
  against the *linked issue's* author (retained from the same fetch that
  pinned the issue), the Target Repository owner (none on a GitLab
  tracker), and the *issue tracker's* Agent Identity. A Worker's
  `post-comment` publication is kept, reduced to its `document`, with
  its publishing Workflow identified; its Claim and terminal comments
  are filtered out by Attempt Marker. Bodies are framed as data.
- **Unavailable beats empty beats absent.** A resolved issue with no
  trusted comments yields a present empty list. No resolved issue
  propagates the linked-issue absent reason (`none`, `several`,
  `another-repository`, `unreadable`, `not-an-issue`); a readable issue
  whose comment list cannot be read is `comments-unreadable`. None of
  these fails the Claim — absence with a reason, never failure, as in
  ADR 0046 (contrast `input.comments`, whose unreadable pin fails an
  issue Claim).
- **Jira reports `identity-unavailable`.** ADR 0035 rejects login-based
  trust, and Jira records carry no numeric id, so no new login trust is
  invented here either: a Jira issue tracker pins the input unavailable
  with reason `identity-unavailable` rather than an empty list that
  would falsely claim "no trusted comments". (On an issue Workflow Jira
  `input.comments` already fails its Claim at the owner lookup.)
- **Separate snapshot, never Drift.** The set lives in its own ledger
  tables, recorded atomically and first-wins: re-pinning the same
  Attempt reuses the stored snapshot, and a new Attempt (including a
  Continuation) pins afresh. It is outside the Fingerprint, archived
  digest-addressed, and later posts or edits are simply unseen — no
  late-comment disclosure is added to the pull request's terminal
  comment, whose subject is the pull request, not the issue.
- **Only the optional form validates**, only on agent steps of a
  `pull-request` Workflow, independently of `input.linked-issue`;
  refused required, in `issue` Workflows, and as an operation
  `with.body`. Workflows that omit it make no comment read.

## Why

The triage brief a `triage` workflow posts on an issue is the spec the
`implement` worker builds from; the `review` worker on the resulting
pull request previously saw only the issue's title and body, so it
could judge against a different spec. The issue discussion remains the
source for the brief throughout (#952, extending #896 and #676).
