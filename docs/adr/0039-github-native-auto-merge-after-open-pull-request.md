---
status: accepted
---

# GitHub native auto-merge after open-pull-request

An `issue` Workflow can end with a ready pull request (`open-pull-request`
with `with.draft: false`), but nothing in the Workflow can ask for that
pull request to land once the repository's own gate is satisfied. The
predecessor, simple-coding-agent, had `PR_AUTO_MERGE` (`off` / `always` /
`label`) and `PR_MERGE_METHOD`; operators moving to coding-agent lose that
and have to wire up a repository-side action instead. This decision adds
**auto-merge only**: a Runtime Operation that turns on GitHub's native
auto-merge for the pull request the Attempt opened. It does not add a
direct merge or an approval.

## Why a separate operation, not a `with.auto-merge` flag

One external write is one Effect Intent settled once
([ADR 0028](0028-every-external-write-is-an-intent-settled-once.md)): the
auto-merge enablement gets its own Intent and Receipt, and the Workflow
decides by routing whether and when to enable it. A Workflow that never
places the operation behaves exactly as it does today.

## Decision

1. **Catalog.** One operation, `enable-auto-merge`, for `issue`
   Workflows only, acting on the Attempt's own delivery pull request.
   Business results are `enabled` / `already-enabled` / `unavailable`
   (plus `requirement-unmet` where `with.requires` is given, and the
   universal `error` / `limit-exceeded`). Direct merge and approval stay
   out of the catalog.
2. **The Worker still never merges.** GitHub merges once branch
   protection or rulesets (required checks, reviews) are satisfied. The
   never-merge rule narrows to "the Worker never merges past the Code
   Host's gate".
3. **Method.** `with.method` is `merge` / `squash` / `rebase`, default
   `squash` — the predecessor's `PR_MERGE_METHOD` carried over as a
   parameter, not an environment variable.
4. **Static refusal.** `config validate` refuses the operation in a
   non-`issue` Workflow (the catalog's input-type rule) and where the
   Workflow holds no non-draft `open-pull-request` step, because GitHub
   rejects auto-merge on drafts.
5. **Preconditions before the write.** The Gate (active Claim, no
   withdrawal or Drift), then: a delivery pull request exists, is open
   and ready, and its head still equals the pushed revision. Misses end
   `unavailable` with no Effect Intent — the same "no write" shape as
   `open-pull-request`'s `unavailable-revision`. "Allow auto-merge" being
   off in the repository, or an ineligible pull request, is likewise
   `unavailable`, never `error`; operational failures are `error`.
6. **Settlement on restart.** The remote check is whether the pull
   request has an `autoMergeRequest` or is already merged. Either is a
   receipt. A human turning auto-merge off is a reversal and is never
   re-created: settlement (and the forward path) that finds a prior
   `enable-auto-merge` receipt for the Attempt ends `already-enabled`
   without a new write. Settlement is generic through the Effect
   registry — no operation-specific ladder.
7. **Identity.** Enabling auto-merge needs pull-request write access on
   the Agent Identity's token: the same scope `open-pull-request`
   already requires, so no new credential is needed. This holds for both
   PAT and App identities.
8. **No label-gated mode.** The predecessor's `PR_AUTO_MERGE=label` is
   out of scope: operators who want it run separate Workflows selected
   by label filters instead.
9. **Projection unchanged.** `delivery.pull_request` (§19) still comes
   only from the `open-pull-request` receipt; the auto-merge receipt
   adds no field. The terminal comment already reports the Attempt's
   step executions, auto-merge included.

## Consequences

- The contract amends the never-merge rule (§1) to allow native
  auto-merge only, gains §10.9, and moves "auto-merge" out of the §20
  future list. "Merge" (direct) and "approval" stay listed there.
- The operation is a code-host write through the tracker/code-host
  ports like every other publication, with its own Effect module, so
  restart settlement and the Attempt Marker discipline apply unchanged.
