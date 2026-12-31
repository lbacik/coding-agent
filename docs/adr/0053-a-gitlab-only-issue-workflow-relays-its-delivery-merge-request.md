---
status: accepted
---

# A GitLab-only issue Workflow relays its delivery merge request

Under #997, lifting the receiver side of ADR 0045's Relay for the
`issue` -> `pull-request` edge on the GitLab-only pairing only. #940
left Relays out of the GitLab merge-request facet on purpose; #948 and
#949 since landed there the `pull-request` inputs, `drafts`, `ci-status`
filter and CI Resume lane a `merge` Workflow needs, so `implement` can
now hand its delivery merge request to `merge` with no human relabelling,
exactly as on GitHub. Pull-request -> pull-request Relay (ADR 0045,
bounded by ADR 0049) and `publish-review` stay out on this pairing.

## Decision

1. **Pairing.** `config validate` accepts `input.relay-label` on a
   `pull-request` Workflow and an `issue` Workflow relaying to it on the
   GitLab-only pairing (tracker omitted or `{kind: gitlab}`). It still
   refuses `outcomes.<x>.relay` declared **on** a `pull-request`
   Workflow there, naming `workflows.<id>.outcomes.<x>.relay`. The
   Jira/GitLab pairing keeps every refusal, including `pull-request`
   inputs, with no new relay-path faults. Generic Relay cross-checks
   (target exists, not self, declares the Relay Label, label
   disjointness, cycle bounds) apply unchanged.
2. **Typed numbers.** GitLab issue and merge-request numbers are
   separate sequences: issue `#12` and merge request `!12` are different
   objects. Every read of a Relay number is paired with its input type
   in the record, the Claim, the ledger and recovery.
3. **Sender shape by fence version.** The Relay record retains its
   fence version: v1 is an `issue` sender (its terminal marker names the
   source issue), v2 a `pull-request` sender (its marker names the
   handed-over pull request). The receiver's marker check and recovery's
   stored-record routing read the version, never number equality, so
   issue `#N` with delivery merge request `!N` cannot be misread as a
   pull-request sender. Legacy v1/v2 records still parse and claim.
4. **Sender writes go to the merge request.** The `issue` sender's
   pull-request Relay writes run through the Code Host's pull-request
   facet, never the issue-only GitLab tracker: the Relay Label is
   applied as a delta (other merge-request labels survive), the record
   plus terminal marker is posted on the merge request, and nothing is
   written to the source issue beyond its terminal comment's audit copy.
5. **Settlement.** The writes read the merge request's comments first:
   an equal trusted record returns with no writes even if the label was
   since consumed by a Claim; a newest trusted terminal carrying a
   different or no record writes nothing; otherwise the label is added
   where absent, then the comment posted — the happy-path order is
   unchanged. On a GitLab host a failed write propagates and leaves the
   Attempt unfinished so restart recovery replays the recorded terminal
   row; GitHub's call-site behaviour is unchanged.
6. **Receiver trust is §22 unchanged.** The receiver claims only a
   record that is the newest terminal comment on that merge request,
   authored by the Agent Identity's numeric id, carrying the canonical
   marker of its exact source Attempt (naming the input its fence
   version says), naming this Workflow, label and merge request, and
   declared by the receiver's pinned configuration. The originating
   human authorisation is carried unchanged, including through a CI
   Resume in the relayed series. A human-applied Relay Label, a forged,
   mismatched or superseded record claims nothing and writes nothing,
   and the label stays. `input.ci-status: [red, none]` gates a relayed
   merge request as on GitHub: green or pending waits untouched.

## Consequences

A GitLab-only `implement` -> `merge` file validates, delivers, hands
over and claims with no human in the loop; parallel deliveries that
conflict now reach `merge` on their own. GitHub Relay behaviour is
unchanged apart from the tightened marker check (which only rejects
records whose marker names the wrong object for their fence version)
and the read-first settlement order, which only ever suppresses a
write the old label-first order would have repeated or resurrected.
The Jira/GitLab pairing and pull-request -> pull-request Relay on
GitLab are untouched.
