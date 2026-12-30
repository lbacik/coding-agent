---
status: accepted
---

# Trusted Comments on the linked issue reach a declaring pull-request step

An agent step of a `pull-request` Workflow may declare
`{optional: input.linked-issue.comments}`: the Trusted Comments on the issue the
input pull request is for (ADR 0046), read once at the Claim read-back through the
Issue Tracker port and pinned exactly as `input.comments` pins an issue's own
comments ([ADR 0035](0035-a-comment-reaches-a-step-only-by-its-authors-identity-pinned-at-claim-never-as-drift.md)):
selected by numeric author id against the linked issue's author, the Target
Repository owner and the Agent Identity — on a GitLab tracker, no owner — with a
Worker `post-comment` publication kept reduced to its `document` and labelled with
its publishing Workflow, and the Worker's Claim and terminal records filtered out.
The pinned set is archived digest-addressed and recorded in the Run Ledger
atomically and first-wins as a whole, separately from the pull request's own
pinned comments and outside the Fingerprint: a later post or edit is neither seen
nor Drift, and no late-comment disclosure is made on the pull-request terminal
comment. The comments reach only declaring steps, framed as data, redacted as
`input.comments` is, at the same caps (8,000 characters per comment, 64,000 for
the set, oldest dropped whole). Where no linked issue was pinned the input is
unavailable with the resolution's reason; where the comment list cannot be read it
is unavailable as `comments-unreadable`; on a Jira tracker, which has no numeric
identity to trust by, it is unavailable as `identity-unavailable` and the list is
not read at all. An available pin with no Trusted Comments is an empty list. No
failure here fails the Claim. This extends
[ADR 0046](0046-a-pull-request-step-reads-the-linked-issue-only-as-declared-data-pinned-at-claim.md),
whose "the issue's comments are not supplied" is superseded (§2.5, §7.2 and §7.4 of
the step-workflow runtime contract, #952).

## Why

- **The brief lives in the issue discussion.** A `triage` Workflow posts its agent
  brief as a `post-comment` publication on the issue, and an `implement` worker
  reads it through `input.comments`. The pull request it opens then goes to a
  separate `review` worker, which under ADR 0046 sees only the linked issue's
  title and body — it judges the work against a different spec from the one
  implementation used, unless the discussion happens to be only the body.
- **The linked issue is already resolved and pinned.** ADR 0046 resolves the
  issue once at Claim from a trusted source (Relay record, trusted marker, or the
  sole closing reference) and retains its author. The comments are one more read
  of that same pinned issue, under the trust rule ADR 0035 already settled.
- **Absence with a reason beats a false empty list.** A missing, unreadable or
  untrustworthy comment list is reported to the step with its reason, so a
  reviewer can tell "nobody trusted commented" from "the comments could not be
  read" — and never judges on a silently empty discussion it should have seen.

## Considered options

- **Let `review` re-read the issue discussion itself.** Rejected: nothing in a
  step re-reads the tracker as declared data, and a live re-read would see
  comments posted after the Claim — the Drift and authority problems ADR 0035
  settled by pinning at Claim.
- **Reuse the issue's `input.comments` pin tables.** Rejected: finalisation
  reads `pinned_comment_sets` to disclose late Trusted Comments on the input;
  linked-issue comments folded in there would be misread as late comments on the
  pull request, and no late disclosure is wanted here.
- **Trust Jira comments by login.** Rejected: ADR 0035 trusts numeric ids only;
  a Jira account id is an opaque string, so the comments are unavailable with
  reason `identity-unavailable` rather than trusted by a comparable login.

## Consequences

- **Only the optional form validates,** only on agent steps of a `pull-request`
  Workflow, independently of `input.linked-issue`: declaring the comments alone
  resolves and pins the issue; declaring only `input.linked-issue` reads no
  comments. The required form, an `issue` Workflow, and any operation `with.body`
  use are refused at `config validate` (§2.5, §3), and the reference is excluded
  from the required-input proof since its value is always present.
- **Workflows that do not declare the input make no extra read,** and their
  records are unchanged: no archive blob, no ledger rows, no Fingerprint change.
- **A `pull-request` Workflow still never writes to the issue.** Supplying the
  comments is a read of pinned discussion, not a writing channel.
- **The Advisor sees the block only where the calling step declares it,** under
  the same rule as the other declared-input blocks.
