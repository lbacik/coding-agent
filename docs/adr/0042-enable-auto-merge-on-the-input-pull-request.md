---
status: accepted
---

# Enable auto-merge on the Input pull request

Part of [#782](https://github.com/lbacik/coding-agent/issues/782), following
[ADR 0039](0039-github-native-auto-merge-after-open-pull-request.md).
A `pull-request` Workflow that fixes a red pull request or resolves its
conflict with the base (the `merge` Workflow of an agent-forge deployment)
cannot turn on GitHub native auto-merge. When the fix lands and CI turns
green, the pull request still waits for a human to merge it.

At v0.5.6 this cannot be configured: `enable-auto-merge` is `issue`-only
(ADR 0039 decision 1), `config validate` refuses it in a `pull-request`
Workflow, and ADR 0041 lists "Merging on green" as out of scope.

## Decision

1. **Catalog.** `enable-auto-merge` becomes a both-Workflow operation.
   In an `issue` Workflow it acts on the Attempt's own delivery pull
   request (ADR 0039 unchanged). In a `pull-request` Workflow it acts on
   the **Input pull request**. Business results are unchanged:
   `enabled` / `already-enabled` / `unavailable` (plus
   `requirement-unmet` where `with.requires` is given, and the universal
   `error` / `limit-exceeded`). Direct merge and approval stay out of the
   catalog.
2. **The Worker still never merges.** GitHub merges once branch protection
   or rulesets are satisfied. ADR 0039 narrowed the never-merge rule to
   "the Worker never merges past the Code Host's gate"; this ADR extends
   that narrowed rule to Input pull requests. No ADR amendment beyond this
   record is needed.
3. **Author guard.** A `pull-request` Attempt only arms a pull request
   whose author is the Agent Identity (numeric id where bound, else login).
   Any other pull request ends `unavailable` with no Effect Intent, so a
   human's own pull request is never set to auto-merge by a Worker.
4. **Reversal guard from GitHub, not from a receipt.** A `pull-request`
   Attempt did not open its Input pull request, so it holds no receipt to
   tell "never enabled" from "a human turned it off". Before any write it
   reads the pull-request timeline for `AUTO_MERGE_DISABLED_EVENT` entries
   whose actor is not the Agent Identity
   (`CodeHostPort.auto_merge_disabled_by_other`). Any such event ends
   `already-enabled` without a write: a human-disabled auto-merge is a
   reversal and is never re-created. A disable by the Agent Identity
   itself, or an entry with no human actor (GitHub itself), is not a
   reversal. The prior-receipt reversal of ADR 0039 still applies too: a
   second `enable-auto-merge` execution on the same Attempt ends
   `already-enabled`.
5. **Head pinning.** Auto-merge is armed only while the Input pull request
   head equals the Attempt's last published head — `expected_head` (the
   Input Head advanced by the Attempt's own `commit-and-push` landings), or
   the Input Head when nothing was pushed. A moved head ends
   `unavailable` (no new `stale-head` result), so auto-merge is never armed
   on a head the Attempt did not validate.
6. **Same results and semantics as §10.9 otherwise.** `with.method`
   (`merge` / `squash` / `rebase`, default `squash`), `requires`, the Gate
   before the write, `enabled` (own Effect Intent and Receipt) /
   `already-enabled` (also when already merged) / `unavailable`
   (repository setting off, draft, closed, ineligible, moved head), and
   crash recovery through the generic Effect settlement (the intent pins
   the Input pull-request number and the pinned head; the module replays
   it).
7. **Static checks.** The catalog input-type rule no longer refuses the
   operation in `pull-request` Workflows. The placement check keeps
   refusing an `issue` Workflow with no non-draft `open-pull-request`
   step, and allows `pull-request` Workflows unconditionally (they act on
   the Input pull request, so no `open-pull-request` step is needed).
8. **CI Resume interaction.** Arming auto-merge on a `pending` head makes
   the Resume offer of ADR 0041 unnecessary when CI goes green (GitHub
   merges). Workflows that arm auto-merge should route `pending`/`none`
   to it and keep the `red` lane for the Resume shape; `unfinished`
   remains reachable after the step for the red path.

## Consequences

- The contract §10.9 covers both targets, the catalog table lists
  `enable-auto-merge` as both-Workflow, and §14.2 notes the timeline
  reversal alongside the receipt reversal.
- The tracker/code-host port gains `auto_merge_disabled_by_other`; the
  fake tracker seeds it for tests.
- `delivery.pull_request` (§19) is unchanged: the auto-merge receipt on
  an Input pull request adds no projection field, same as on a delivery
  pull request.
