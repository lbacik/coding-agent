---
status: accepted
---

# A bounded Relay cycle counts its rounds

Part of [#892](https://github.com/lbacik/coding-agent/issues/892), decided in
[#894](https://github.com/lbacik/coding-agent/issues/894), amending
[ADR 0045](0045-a-pull-request-workflow-relays-its-input-to-another-pull-request-workflow.md)
and §22. ADR 0045 let a `pull-request` Workflow relay its input pull
request to another `pull-request` Workflow, so `review` can hand to
`merge` with no human relabelling. The Relay graph stayed acyclic, so a
loop such as `review -> rework -> review` — review rejects, rework fixes,
review rejects again — still needed a human to relabel the pull request
every round, and loop protection was that static acyclicity only.

## Decision

1. **The bound.** An outcome's `relay` may be the mapping
   `{to: <workflow-id>, max-rounds: <positive integer>}`. The string form
   `relay: <workflow-id>` stays valid and means the same as
   `{to: <workflow-id>}`. Unknown keys in the mapping, a missing `to`, and
   a non-positive or non-integer `max-rounds` are refused, naming the key.
2. **Cycles.** `config validate` accepts a Relay cycle only when every
   cycle in the Relay graph contains at least one bounded edge; otherwise
   the refusal names the cycle and the missing `max-rounds` key. A cycle
   containing an `issue` Workflow stays refused, as does a self-Relay,
   bound or not. The runtime consequence is the one the bound exists for:
   a `pull-request` -> `pull-request` loop can now make progress under a
   counter instead of needing a human per round.
3. **The counter.** `max-rounds` is how many times the edge may be taken
   in one series; a series starts with a human-applied Selection Label.
   The counter travels in the Relay record as `used/limit` for each
   bounded edge (`rounds: review.blocked=1/2 …`). Taking a bounded edge
   writes `used + 1`; every other Relay in the series carries the
   counters on unchanged. The limit is fixed when the series first takes
   the edge, so a changed deployed limit applies to the next series. The
   receiving Worker pins the counters from the record it claims with, and
   a CI Resume or pickup inside the series finds them on the pin chain,
   unchanged.
4. **Exhaustion.** While a bounded edge is live, its Relay Label replaces
   the outcome's configured end labels — with, say, `ready-for-human`
   applied, the receiver's `exclude` would skip the pull request. Once
   the edge is exhausted there is no Relay, the configured end labels
   apply, and the terminal comment says the bound is exhausted. This
   follows Round Handoff and CI Resume, which replace the configured
   labels while live and restore them when exhausted. An edge without
   `max-rounds` keeps the earlier behaviour, where both labels apply.
5. **Authorisation.** A record with a missing, malformed or over-limit
   counter for a declared bounded edge authorises nothing. The counter is
   required only in the record that takes the bounded edge; in any other
   record its absence means the edge has not been taken in this series,
   so a first `implement -> review` Relay stays valid. Malformed counters
   read as an absent record (`relay-replaced`), as every other malformed
   record does.
6. **No double counting.** The counter moves only when a Relay is
   recorded by a live finalisation and only when the receiving Claim is
   confirmed: a lost Claim pins nothing, a replayed terminal write
   replays the stored record verbatim, and a recovered Attempt replays
   its recorded comment. None of them consumes or grants a round.
7. **Records.** The pinned Effective Configuration records the bound, on
   the sender's Relay entry and in the receiver's declared bounds.
   Records of files without `max-rounds` are unchanged: no `max_rounds`
   in the pinned entries and no `rounds:` line in the Relay record.

## Rejected

- **Counting in the Run Ledger instead of the Relay record.** The record
  is the one artefact every reader already trusts and replays; a ledger
  counter would need its own recovery story and could disagree with the
  comment a human (and an older release) reads.
- **An unbounded cycle with a global cycle counter.** One counter for a
  whole cycle cannot say which edge a series may still take, and a bound
  is a property an operator declares on the edge they mean to limit.
- **Keeping the configured end labels while a bounded edge is live.**
  The end labels a bounded outcome configures are the exhaustion labels
  (typically `ready-for-human`); applying them alongside the Relay Label
  would make the receiver's own `exclude` skip the pull request.
- **Comparing the record's limit with the deployed bound at intake.**
  The series fixes its limit at the first take; a redeployed bound
  applies to the next series, so the record's limit governs.
- **Refusing `max-rounds` outside cycles.** The bound is meaningful on
  any edge (it turns the outcome's end labels into an exhaustion
  fallback), so static validation does not require a cycle around it.

## Consequences

- Contract §3 and §22, the operator guide, the glossary (`CONTEXT.md`),
  both JSON schemas and the acceptance matrix (CFG-50, INP-27, REC-29)
  are updated with this change.
- The worst case of a bounded cycle is part of the operator guide: the
  rounds multiply the Attempt Ceilings of the Workflows in the cycle.
