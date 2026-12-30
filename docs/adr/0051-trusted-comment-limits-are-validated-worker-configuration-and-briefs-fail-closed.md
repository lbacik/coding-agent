---
status: accepted
---

# Trusted Comment limits are validated worker configuration, and briefs fail closed

The Trusted Comment size caps of [ADR 0035](0035-a-comment-reaches-a-step-only-by-its-authors-identity-pinned-at-claim-never-as-drift.md),
extended to linked-issue comments by [ADR 0050](0050-trusted-comments-on-the-linked-issue-reach-a-declaring-pull-request-step.md),
move from code-owned constants to validated `worker:` configuration:
`worker.trusted-comment-max-chars` (per comment, default 8,000) and
`worker.trusted-comments-max-chars` (whole pinned set, default 64,000),
with the per-comment cap no greater than the aggregate. Both keys are
recorded in the Effective Configuration at Claim and read from the
pinned record thereafter — never the live file — with the defaults for
a legacy record predating the keys. They apply identically to
`input.comments` and to linked-issue comments, preserving ADR 0035's
trust rules and the oldest-first omission rule. Counts are Python
`len()` characters: capped text including the truncation marker counts
toward the aggregate, the block heading does not, and the newest
comment is kept even where it alone exceeds the aggregate.

A Step Result payload field may also declare the new scalar type
`trusted-document` (and `{list: trusted-document}`): a `document` with
one added length rule. Its stripped text — the text a receiving step
recovers from the published comment once the provenance footer and
Attempt Marker are stripped by publication pinning, so a disclaimer or
`Supersedes` line counts and surrounding whitespace does not — must fit
the Attempt's pinned per-comment limit. The rule is enforced twice,
fail-closed: report validation refuses an over-limit field naming the
measured count, limit and excess, so the bounded correction loop asks
the authoring step to shorten the draft (exhaustion ends the step
`error`); and the publication operations (`post-comment`,
`open-pull-request`, `publish-review`) recheck the resolved body
before any Effect Intent — an over-limit trusted document, or one host-fit
truncation would cut even within the limit, ends the operation `error`
with a `not-performed` record and no write, so a brief handoff never
silently proceeds with an incomplete brief. The authoring step's
Result Contract states the effective limit on `trusted-document`
fields only. A plain `document` is unchanged in every particular,
host truncation included. This amends §2.1, §2.4, §7.4, §9.5 and
§10.5–§10.7 of the step-workflow runtime contract (#962).

## Why

- **Prompt-only limits did not hold.** A `triage` brief over the cap
  reached `implement` cut at the render boundary — in one observed set,
  all seven briefs for a batch of sub-issues — losing acceptance
  criteria and checks, silently: the truncation marker points at the
  Attempt Archive, which the receiving step cannot open. Raising the
  number alone would only move the cut.
- **The limit is deployment policy, not runtime mechanics.** Brief
  length needs differ by installation and by workflow pairing, while
  the defaults keep every existing configuration byte-for-byte at the
  ADR 0035 sizes. Validated `worker:` keys sit beside the other caps
  the operator already owns.
- **The receiving cap is the wrong place to discover a cut.** The
  authoring step is the only actor that can shorten its own draft, so
  enforcement belongs at its report and at its publication, where a
  bounded correction loop and a fail-closed `error` already exist.
- **Opt-in keeps the blast radius zero.** Workflows that do not declare
  `trusted-document` keep today's behaviour exactly, including silent
  truncation of oversized plain documents; the new type changes only
  the workflows that ask for guaranteed-complete handoffs.

## Considered options

- **Raise the hardcoded caps.** Rejected: it moves the silent cut
  rather than removing it, and one global number still cannot fit
  every deployment.
- **Enforce at the receiver** (refuse a Claim whose pinned set was
  truncated). Rejected for now: the brief is already posted and the
  authoring Attempt is gone; recourse would be a re-triage round trip
  rather than a shortening correction at the source. Receiver-side
  expected-publication enforcement remains a possible follow-up.
- **Prompt guidance with the effective number but no enforcement.**
  Rejected: that is the status quo that produced the observed cuts.

## Consequences

- **Publisher success is not a receipt guarantee.** It holds only where
  both Workers pin matching limits and identity and the brief is still
  trusted and retained at the receiving Claim; later comments,
  aggregate eviction of older comments, edits, withdrawal or
  mismatched configuration can still defeat it.
- **A brief-handoff `error` ends the Attempt** failed or unfinished on
  its ordinary routes; workflow authors route it that way and never
  onward as posted. External workflow repositories adopt
  `trusted-document` and drop fixed character-count prompt wording in
  their own time.
- **Effective Configuration digests move** for records pinned under
  this release, because the file-level worker record now carries both
  caps; no other semantics change.
