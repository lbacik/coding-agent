---
status: accepted
---

# A pull-request Workflow reads CI Status as data, without waiting

Part of [#767](https://github.com/lbacik/coding-agent/issues/767). Contract
§7.4 says "Reviews, labels, author and CI status are not supplied" (INP-15).
A pull-request Workflow therefore learns that a pull request is red only when
the pinned Validation Contract fails in the Worker. CI jobs outside the
Validation Contract are invisible: some cannot run in a Worker at all, such
as this repository's `producer conformance` job, which builds an image, or
agent-battles' browser e2e suite. The model also never sees CI's own failure
output.

A real run shows the gap. In `merge#762/1` the merge commit `f552f874` was
red on GitHub's `check` job, and the Attempt never saw that. It found the
same failure only because that job's commands happen to be in the Validation
Contract. The Attempt then ended `completed` five seconds before CI on its
final head had even started.

This ADR relaxes the §7.4 boundary in one place: **CI Status** (see
`CONTEXT.md`) of the Input Head, read by a Runtime Operation and by a
selection filter, for `pull-request` Workflows only.

## Decision

1. **CI Status is data, never evidence.**
   - It comes from outside the Worker, and its outcome depends on the
     candidate code, so it is never Validation Evidence and never satisfies
     `requires` ([ADR 0018](0018-runtime-owned-validation-authenticates-the-invocation-not-the-code.md)
     is unchanged).
   - It is framed as data in the same way as the title, the body and
     Trusted Comments ([ADR 0035](0035-a-comment-reaches-a-step-only-by-its-authors-identity-pinned-at-claim-never-as-drift.md)),
     and the same redaction applies to it.
   - It carries no instruction or authority channel. Test names, log lines
     and assertion messages come partly from the pull request's own code.

2. **One read-only operation, `read-ci-status`.** It is available in
   `pull-request` Workflows only and never calls a model.
   - **What it reads:** the CI Status of the current Input Head.
   - **No waiting:** it reads the state at that moment and returns at once.
     There is no `wait-minutes` and no separate `wait-for-ci`. It holds no
     Claim time beyond the read, and §10's code-owned-timeout rule is
     untouched.
   - **Results:** `red`, `green`, `pending` and `none`, plus the universal
     `error` and `limit-exceeded`.
   - **No Effect Intent:** it performs no external write, so
     [ADR 0028](0028-every-external-write-is-an-intent-settled-once.md)
     does not apply.

3. **Classification is code-owned.** YAML only routes the results; it never
   remaps a conclusion.

   Each check falls into a bucket:

   | Bucket | Actions job conclusions or statuses | Commit status states |
   |---|---|---|
   | success | `success`, `neutral`, `skipped` | `success` |
   | failure | `failure`, `cancelled`, `timed_out`, `action_required`, `startup_failure`, `stale` | `failure`, `error` |
   | pending | `queued`, `in_progress`, `waiting`, `requested`, `pending` | `pending` |

   The overall result is the first rule that matches, in this order:

   1. No selected check exists → `none`.
   2. Any check is pending → `pending`.
   3. Any check failed → `red`.
   4. Otherwise → `green`.

   **`pending` outranks `red` on purpose.** Acting on a partial red means
   fixing some failures while others are still unknown. The push then
   supersedes the running jobs, and a second round follows. Because the read
   does not wait, a pending pull request simply comes back later with the
   whole picture.

   `pending` facts still list the checks that have already failed, with
   their logs. A Workflow that wants to start early can route `pending`
   onward with `{optional: <step>.facts}`.

4. **Which run counts.**
   - **Only the Input Head:** CI Status is always about the Input Head
     exactly. When nothing has reported for it yet, the result is `none`.
     It never falls back to an earlier SHA of the branch, whose results
     describe different code.
   - **Latest per check:** a re-run supersedes the earlier run of the same
     check. For an Actions job a check is identified by `(workflow name, job
     name)`; for a commit status, by its `context`.
   - **Selection:** every check counts (`all`), minus the names in the
     Workflow's `ci.exclude`. That list is matched exactly against the job
     name or the status context, which is the name GitHub shows for the
     check.
   - **No `required` mode.** Required checks can be read without the
     Administration permission only from rulesets, and this repository uses
     classic branch protection. The motivating jobs are not required checks
     anyway. A `required` mode backed by rulesets can be added later without
     changing the result contract.

5. **One declaration of the checks, shared.** A `pull-request` Workflow may
   declare `ci: {exclude: [<name>, ...]}`. The operation and the selection
   filter (decision 6) both use it. The operation has no `with` keys of its
   own, so the filter and the operation can never judge different sets of
   checks.

6. **A selection filter, `input.ci-status`.** It is a list of CI Status
   results, for `pull-request` Workflows only.
   - **What it does:** a candidate is eligible only when the CI Status of
     its Input Head is in the list. Like every §5.3 filter it narrows and
     never authorises, and it is evaluated at selection and at the Claim
     read-back, never at later Gates.
   - **Why it exists:** an excluded candidate is left untouched (§5.2). Its
     Selection Label stays, and the Worker moves on to other pull requests.
     Without this filter a `pending` read at entry would end the Attempt
     and consume the label.
   - **Example:** a `merge` Workflow uses `ci-status: [red, none]`. A
     conflicted pull request usually has no CI at all, because a
     `pull_request` trigger needs the merge ref, which does not exist while
     the conflict is unresolved.
   - **Failure handling:** a failed read excludes the candidate for that
     poll (fail-closed) and records a diagnostic event. At the read-back,
     a failed read is a failed read-back, so the Claim is `released`.
   - **What it records:** the filter writes the result and the SHA it judged
     to the Claim record. It supplies no step facts: only `read-ci-status`
     does.

7. **Pinning, not Drift.** A change in CI during an Attempt (a new run, a
   re-run, a changed conclusion) is not Drift and is not disclosed. Each
   read is pinned in its step's facts. When a step runs again, its latest
   execution wins, as for every operation.

8. **Source: GitHub Actions and commit statuses.** §18 requires a
   fine-grained PAT, and a fine-grained PAT cannot call the Checks API.
   - **What is read:** GitHub Actions jobs (through the Actions API) and
     commit statuses.
   - **What is invisible:** check runs posted by third-party apps that are
     not Actions jobs. Check-run annotations are invisible too. Both are
     named as a known limitation of CI Status.
   - **First implementation step: a spike.** Check whether GraphQL
     `statusCheckRollup` with a fine-grained PAT returns check runs. If it
     does, the source can widen without changing the result contract.

9. **Facts and caps.**
   - **Facts per check:** `workflow`, `name`, `source` (`actions-job` |
     `commit-status`), the raw state, the bucket, `head_sha` and
     `details_url`. A commit status adds `description`.
   - **Log tails:** only for a failed Actions job, at most 8,000 characters
     per job and 32,000 in total. Over the total, the longest tails are
     trimmed first; a job is never dropped whole.
   - **Full logs:** stored in the Attempt Archive and pinned by digest in
     the Run Ledger. The model sees only the tails. Reading more is a
     separate decision, because operation facts have no capped-result
     reader today.
   - **Admission:** unchanged. The facts are part of the opening request,
     and an oversized opening ends `prefix-too-large`.

10. **Token permissions are checked at startup, only when the operation is
    used.**
    - **New permissions:** the PAT needs "Actions: read" and "Commit
      statuses: read". The Workflows permission stays at "No access".
    - **Probe:** when any declared Workflow uses `read-ci-status` or
      `input.ci-status`, startup makes one read with each permission. A
      403 is a Startup Refusal that names the missing permission.
    - **First of its kind:** this is the first startup check that depends
      on which operations the Workflows use.

11. **Static refusals.** `config validate` refuses the following in an
    `issue` Workflow: `read-ci-status`, `input.ci-status` and `ci`. For
    `issue` Workflows this is deferred, not rejected. Defining it would
    first need a decision on which revision to read: the CI of the pull
    request the Attempt opened.

## Considered options

- **Waiting inside the operation (`wait-minutes`).** Rejected. It holds the
  Claim and spends wall-clock on idle polling, and it needs a YAML-set
  bound beside §10's code-owned timeouts. Reading the state at once, plus
  the selection filter, covers the entry case without waiting.
- **`red` outranking `pending`.** Rejected (decision 3): it leads to a
  partial fix, superseded jobs and an extra round.
- **A configurable conclusion mapping.** Rejected: operation results are
  runtime-authored, and YAML only routes them.
- **Keeping the Selection Label after a `pending` end, with a time-based
  cooldown filter.** Rejected. The label-per-Attempt authorisation is
  fundamental (§5.1). A time-based cooldown approximates "CI settled"
  badly. And the oldest-first order would starve the other pull requests.
- **A second credential (a GitHub App with Checks: read).** Rejected for
  now. It breaks "one identity, one secret" on GitHub
  ([ADR 0005](0005-agent-identity-is-the-repository-owner.md),
  [ADR 0038](0038-the-issue-tracker-and-the-code-host-are-reached-only-through-their-ports.md)
  decision 5), and the motivating jobs are all Actions jobs.
- **Reading required checks from classic branch protection.** Rejected: it
  needs Administration: read.
- **Every CI job in the Validation Contract, a CI summary written into the
  pull-request body, or `gh` through `shell`.** These are rejected in
  #767: a Worker has no Docker or browser host; an edit to the body is
  Drift; and the shell is credential-free (§9.4).

## Consequences

- **Contract changes:**
  - §7.4: CI Status is supplied only through `read-ci-status` facts.
  - §5.3: the `ci-status` filter.
  - §3: the static rows of decision 11.
  - §10.1 and a new §10.10: the catalog entry.
  - §4.1 and §18: the conditional permission probe.
  - The acceptance matrix: INP-15 is updated and new rows are added. The
    opening-frame sentence that says no CI status is supplied changes to
    match.
- **Configuration:** `ci` and `input.ci-status` are additive keys in
  Workflow Configuration v4, like `enable-auto-merge` and Relay before
  them.
- **The S0a credential runbook** lists the two conditional permissions.
- **Out of scope: confirmation after the Attempt's own push.** A read
  straight after `commit-and-push` is almost always `pending`, and the
  Attempt then ends with the Selection Label removed. Confirming CI on the
  head the Attempt published needs a way to resume after CI settles. That
  is a separate decision: a Pickup-style lane for pull-request Workflows
  whose eligibility reuses the `ci-status` filter. It is tracked in
  [#770](https://github.com/lbacik/coding-agent/issues/770).
