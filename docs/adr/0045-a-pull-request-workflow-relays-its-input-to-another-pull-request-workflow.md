---
status: accepted
---

# A `pull-request` Workflow relays its input pull request to another `pull-request` Workflow

Part of [#892](https://github.com/lbacik/coding-agent/issues/892), decided in
[#893](https://github.com/lbacik/coding-agent/issues/893). Relay (#716) lets
an `issue` Workflow hand its Target Issue — or, to a `pull-request`
receiver, its delivery pull request (#780) — to another Workflow of the
same file. The sender had to be an `issue` Workflow, so a chain such as
`review` -> `merge` needed a human to relabel the pull request between
the two pull-request Workflows even though both already ran on it.

## Decision

1. **Pairing.** A `pull-request` Workflow may declare
   `outcomes.<outcome>.relay` only to a `pull-request` Workflow
   (`pull-request` -> `pull-request`). `issue` -> `issue` and
   `issue` -> `pull-request` are unchanged; `pull-request` -> `issue`
   stays refused. Every other static rule is shared: the target exists,
   is not the sender, declares `input.relay-label`, the Relay graph is
   acyclic, every Relay Label is distinct from every other label in the
   file, and every refusal names the offending key.
2. **`relay` on `unfinished` is refused under CI Resume too.** Round
   Handoff already refused it (an `issue`-only ending); CI Resume claims
   the same `unfinished` ending of a `pull-request` Attempt, so a Relay
   there would claim one ending twice.
3. **The sender hands over its own input.** Unlike an `issue` sender —
   whose Relay comment and label land on the delivery pull request it
   opened — a `pull-request` sender's single terminal comment already
   sits on the handed-over pull request. It carries the record there,
   and the receiver's Relay Label joins the existing add-end-labels
   write on that same pull request. There is no second comment and no
   new terminal write, and recovery replays the label from the recorded
   comment exactly as for an `issue` receiver, so an interrupt after
   any terminal write still hands over exactly once.
4. **A v2 record.** A `pull-request` sender's record uses the
   `<!-- relay-record v2 … -->` fence and adds two facts: the head SHA
   the sending Attempt ended on (its landed push, else the head it
   claimed), and no `issue` field where the chain started from no
   issue. Where the chain did start from an issue — followed through
   the sender pin's Relay and CI Resume sources, so
   `issue` -> `pull-request` -> `pull-request` (including a sender
   claimed through CI Resume, which relays with its series pin's
   authorisation) — the record names that issue. A reader accepts v1
   and v2, so records written by earlier releases still read; a v1
   block still requires its `issue` field. An older release searches
   only for the v1 fence, so it reads a v2 record as absent — never as
   a guess, and never as the `issue` -> `pull-request` delivery shape
   its intake would otherwise half-recognise.
5. **The head is part of trust.** The receiver trusts the record only
   when its recorded `head_sha` still equals the live head; a different
   head is `relay-replaced`, as a Resume Offer is (§23): someone else
   pushed, so a human decides. Everything else is §22 unchanged —
   Agent Identity author id, canonical terminal marker of the exact
   source Attempt (whose input number is this pull request for a
   pull-request sender), newest terminal comment, matching names, and
   declaration in the receiver's pinned configuration. A human-applied
   Relay Label authorises nothing. The receiver's `input.ci-status`,
   `drafts` and label filters gate this lane exactly as for an `issue`
   sender, so `queue list` and the Probe report the relayed pull
   request eligible in lock-step with the sweep.
6. **No authorisation is created.** The record carries the originating
   human authorisation from the chain's first Claim unchanged, through
   every Relay and every CI Resume in between, and a sender whose pin
   carries none records no Relay (the existing `missing-authorisation`
   diagnostic); a sender with no determinable ended head records none
   either (`missing-head-sha`).

## Consequences

- `review` -> `merge` and similar pull-request chains run with no
  human relabelling and no runtime Relay counter; loop protection
  remains static acyclicity only. Cycles and a round counter are
  separate children of #892 and are not decided here.
- The marker shape distinguishes the two pull-request Relay shapes at
  every reader: an `issue` sender's marker names the source issue, a
  `pull-request` sender's marker names the handed-over pull request
  itself. Recovery relies on that distinction to replay the label
  through the terminal writes instead of posting a second comment.
- Contract §3, §5.2, §15.3 and §22, the operator guide, the glossary
  (`CONTEXT.md`), both JSON schemas and the acceptance matrix
  (CFG-50, INP-27, REC-29) are updated with this change.

## Rejected

- **Keeping the v1 fence and adding fields.** An older reader ignores
  unknown fields, so a v2-shaped record carrying an `issue` would read
  back as an `issue` -> `pull-request` delivery Relay — a guess at a
  shape it does not implement. The fence bump makes the new shape
  absent to old readers by construction.
- **Naming the sender's input in a new `source_pull_request` field.**
  The existing `pull_request` field already names the handed-over pull
  request in both shapes; the trusted terminal marker says whose input
  it was. A second field would let the two disagree.
- **Pinning the source issue on the Attempt pin.** Originally rejected
  on the ground that the pin chain (Relay source, then CI Resume
  source, then that Attempt's pin) already names every hop, so deriving
  the origin issue from it needs no new ledger column, and an
  unresolvable chain omits the issue rather than guessing. **Now done
  (#917), because that ground is wrong across ledgers:** a Worker with
  its own state volume does not hold another Workflow's pins, so the
  walk stops after one hop and a chain longer than
  `issue -> pull-request -> pull-request` loses its source issue. A
  Relay Claim that takes a pull request therefore pins the issue the
  consumed record names (`relay_source_issue`), and the origin walk
  returns the first such pin it meets — its own first, then the resumed
  Attempt's for a CI Resume. Pins written before the column existed
  read as `None` and the walk proceeds exactly as it did.
