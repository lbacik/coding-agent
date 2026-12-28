---
status: accepted
---

# A pull-request step reads the linked issue only as declared data, pinned at Claim

An agent step of a `pull-request` Workflow may declare `{optional: input.linked-issue}`:
the issue the input pull request is for, read once at the Claim read-back through the
Issue Tracker port, with closing references read through the Code Host port
([ADR 0038](0038-the-issue-tracker-and-the-code-host-are-reached-only-through-their-ports.md)).
The pinned title and body are archived digest-addressed and reach only declaring steps,
framed as data like the pull request's own title and body: redacted as they are, and
size-capped (8,000 characters per text) with a visible marker pointing at the Attempt
Archive. The resolution is recorded in the Run Ledger separately from the Fingerprint,
a later edit is neither seen nor Drift, and a failed or ambiguous resolution pins the
input absent with its reason (`none`, `several`, `another-repository`, `unreadable`,
`not-an-issue`) — it never fails the Claim or ends the Attempt. This amends
[ADR 0035](0035-a-comment-reaches-a-step-only-by-its-authors-identity-pinned-at-claim-never-as-drift.md):
the pin-at-Claim, archive, never-Drift rule it set for Trusted Comments now also covers
the issue behind a pull request (§7.2 and §7.4 of the step-workflow runtime contract,
#896).

## Why

- **A review should judge against what was asked.** A pull request `implement` opens
  carries `Closes #N` and the model's own summary, never the issue's text. Without the
  linked issue a review can only judge the change against its author's summary of it.
- **The marker is the Worker's own record, not free text.** The Attempt Marker in a
  pull request the Agent Identity opened names the `issue` Workflow's Attempt that
  produced it. Trusted only by numeric account id — a marker pasted into a human's pull
  request selects nothing — it is structural evidence, not a number found by searching
  prose. The runtime never searches free text for numbers.
- **An edit must not end the work.** If the linked issue were part of the Fingerprint,
  editing it mid-Attempt would end the Attempt `drift`. Pinned at Claim it is the same
  content every step sees, and the Archive shows exactly what the model was given.
- **Absence with a reason beats failure.** The linked issue is supporting data for a
  judgement, not the Claim's credential. A failed read leaving the step told *why*
  keeps the review useful without losing the Attempt.

## Considered options

- **Parse `Closes #N` from the pull-request body.** Rejected: free-text number search
  would select whatever a body happens to mention, including a human's pasted marker.
  The Code Host's closing references are the host's own structured record of the same
  fact.
- **Supply the issue's comments too.** Rejected: `implement` does not declare
  `input.comments` in `lbacik/agent-workflows`, so a review would judge against more
  than the implementer saw.
- **Make the input required.** Rejected: resolution can legitimately fail (no closing
  reference, an unreadable issue), and that must not fail a Claim that is otherwise
  valid. The optional form always yields a value — the pin or its absent reason.
- **Fall through to a later source after a failed read.** Rejected: a source that
  selected a number has answered; falling through would let a weaker source override
  a Relay record's unreadable issue with a guess.

## Consequences

- **Sources are tried in order, first that applies:** the source issue in the Relay
  record the Attempt was claimed with (already trusted by the Relay lane's numeric-id
  check); a trusted Attempt Marker naming an `issue` Workflow's Attempt in a pull
  request whose author is, by numeric id, the Agent Identity; the Code Host's closing
  references where there is exactly one and it is in the Target Repository. A number
  that is a pull request, not an issue, is absent with reason `not-an-issue`.
- **Only the optional form validates,** only on agent steps of a `pull-request`
  Workflow; the required form, an `issue` Workflow, and any operation `with.body` use
  are refused at `config validate` (§2.5, §3).
- **Workflows that do not declare the input make no extra read,** and their records are
  unchanged: no archive blob, no ledger row, no Fingerprint change.
- **The issue's comments are not supplied,** and a `pull-request` Workflow never writes
  to the issue. Both need their own decision.
- **Another tracker can support this later** through the same ports: the issue read
  goes through the Issue Tracker port and closing references through the Code Host
  port (ADR 0038), so neither names a concrete host.
