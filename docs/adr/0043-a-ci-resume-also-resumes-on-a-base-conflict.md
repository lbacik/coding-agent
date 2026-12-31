---
status: accepted
---

# A CI Resume also resumes on a Base Conflict

Part of [#794](https://github.com/lbacik/coding-agent/issues/794), following
[ADR 0041](0041-a-pull-request-workflow-resumes-once-ci-settles-on-its-own-push.md)
and amending its decisions 6, 7 and 11.

A `pull-request` Workflow (the `merge` shape: `sync` → `resolve` →
`commit-and-push` → `confirm-ci`) can push a conflict resolution against a
Base Tip that is already stale. `update-from-base` merges the Base Tip pinned
at Claim, never the base branch's current tip
([ADR 0034](0034-a-pull-request-takes-its-base-only-through-a-runtime-merge-of-the-base-tip.md)).
If the base branch moves after the Claim and touches the same files, the
pushed head has a **Base Conflict** (see `CONTEXT.md`). GitHub runs no
`pull_request` workflow for it, so `confirm-ci` reads `none`, and the
Attempt ends `unfinished` with a Resume Offer. Under ADR 0041 decision 6 that
offer is eligible only once CI settles to `red` or `green`. That never
happens, so the pull request stays parked indefinitely: the Selection Label
has been consumed, the Resume Label has replaced `ready-for-human`, and
nobody is notified.

ADR 0041 decision 11 accepted this ("a push no CI runs for stays pending
forever; the Resume Label is the visible signal"). Production showed the
signal does not work. In one evening two pull requests of the same
deployment were parked this way, with the base moving 7 s and 5 s after the
Claim. With several Workers delivering a chain of pull requests that touch
the same files, this race is routine.

## Decision

1. **A new read-only operation, `read-base-conflict`.**
   - **Scope:** available in `pull-request` Workflows only. `config validate`
     refuses it in an `issue` Workflow. It has no `with` keys.
   - **Behaviour:** no model call, no external write, and so no Effect
     Intent ([ADR 0028](0028-every-external-write-is-an-intent-settled-once.md)
     does not apply). It reads the pull request from the Code Host at that
     moment and returns at once, with no waiting.
   - **Results:** `conflicting`, `clear` and `unknown`, plus the universal
     `error` and `limit-exceeded`.
     - `conflicting`: the Code Host reports a Base Conflict. On GitHub that
       is `mergeable_state == "dirty"`.
     - `unknown`: the Code Host has not computed it yet (GitHub
       `mergeable == null` or `mergeable_state == "unknown"`).
     - `clear`: any other known state. Other reasons a pull request cannot
       be merged, such as `blocked`, `behind`, `unstable` or `draft`, are
       not a Base Conflict.
   - **Facts:** the raw `mergeable` and `mergeable_state`, the head SHA the
     Code Host judged, the base branch's current tip as reported, and the
     pinned Base Tip.
   - **Head check:** if the judged head SHA differs from the Input Head, the
     operation ends `error` and does not guess. Such a push is Drift, which
     the next Gate detects.
   - **Data, never evidence:** like CI Status
     ([ADR 0040](0040-a-pull-request-workflow-reads-ci-status-as-data-without-waiting.md)
     decision 1), a Base Conflict is framed as data and never satisfies
     `requires`.
   - **Not Drift:** it follows from base-branch movement, which is only
     disclosed. A later change reaches the Attempt only through another
     read, pinned in that step's facts.
   - **Permissions:** it needs none beyond "Pull requests: read", which §18
     already requires, so there is no new startup probe.

2. **A Base Conflict also makes a Resume Offer eligible** (amends ADR 0041
   decision 6). A trusted offer is eligible when all of these hold:
   - the Input Head still equals the recorded SHA (unchanged);
   - the CI Status of that head is `red` or `green`, **or** the pull
     request has a Base Conflict;
   - the counter is below its limit, and the shared guards of §5.2 hold
     (unchanged).

   This stays code-owned: YAML cannot configure it.
   - **Unknown is not a conflict:** a Base Conflict read that comes back
     `unknown` counts as no conflict, so the offer keeps waiting for CI as
     before, and a later poll reads it again.
   - **Failed reads:** a failed read excludes the offer for that poll
     (fail-closed). At the Claim read-back it releases the Claim, as a
     failed CI Status read does.
   - **Regardless of `entry`:** this applies whatever `ci-resume.entry`
     names. A Workflow whose entry is still `read-ci-status` reads `none`,
     re-offers, and after the series exhausts its counter it ends with its
     configured `unfinished` labels (`ready-for-human`). That is a bounded
     path to a human instead of a pull request parked forever. A Workflow
     whose entry is `read-base-conflict` routes `conflicting` back into its
     own `update-from-base`, and recovers.

3. **The resume reason is recorded.**
   - **In the Claim record:** a CI Resume's Claim record and its Attempt
     facts carry `resume_reason`, which is `base-conflict` or `ci-settled`.
     When both hold, `base-conflict` wins, because it is what needs action.
   - **In the poll diagnostic:** the event recorded when a poll skips a
     waiting offer names the reason, `ci-unsettled`.

4. **`ci-resume.entry` may name a `read-base-conflict` step** (amends ADR
   0041 decision 7). The entry must now be a `read-ci-status` step or a
   `read-base-conflict` step of the same Workflow. A CI Resume still never
   enters at `start`.
   - **Fresh Base Tip:** the CI Resume pins a fresh Base Tip at its own Claim
     read-back (ADR 0041 decision 10). Routing `conflicting` to
     `update-from-base` therefore merges the base as it is now, without
     changing ADR 0034.
   - **Recommended shape** for a `merge` Workflow:
     - `entry: check-base-conflict` (a `read-base-conflict` step);
     - `conflicting` routes to `sync`;
     - `clear` and `unknown` route to `confirm-ci`.

5. **One counter.** A resume caused by a Base Conflict consumes the same
   `max-resumes` series counter as any other CI Resume (ADR 0041 decision
   8). There is no new key. When the series is exhausted, the escalation to
   a human described in decision 2 follows.

6. **Decision 11 of ADR 0041 still holds for every other `none`.** An offer
   whose head gets no CI for any other reason, such as a `paths-ignore`
   filter, disabled Actions or an untriggered branch, still waits with no
   expiry. Only a Base Conflict is detected, and it is detected without a
   clock.

## Considered options

- **Escalation only, with no offer when the head is conflicting.** Rejected.
  GitHub computes mergeability asynchronously, so a read at `confirm-ci`,
  seconds after the push, usually sees `unknown` and would still make the
  offer. It also never recovers on its own. Recovery through the resume
  lane gives escalation for free once the counter runs out.
- **A `conflicting` result on `read-ci-status`.** Rejected.
  - Routes are exhaustive (§3). An unconditional new result breaks every
    existing configuration that uses `read-ci-status`.
  - A conditional result needs a switch on an operation that ADR 0040
    deliberately keeps free of `with` keys.
  - Either way it needs a precedence rule against `red`, `green`, `pending`
    and `none`.
  - A Base Conflict is a fact about the pull request against its base, not
    about the checks on its Input Head.
- **Expiring or escalating every offer after a time or poll bound.**
  Rejected. It would reopen the cooldown that ADR 0040 and ADR 0041
  rejected, and selection writes nothing (§5.2), so there is no place to
  expire an offer.
- **Re-running `sync` before `commit-and-push` when the base has moved.**
  Rejected. `update-from-base` merges the pinned Base Tip, so a second
  `sync` merges the same commit. Re-pinning mid-Attempt would reverse ADR
  0034, and it would still not close a race measured in seconds.
- **Eligibility on a Base Conflict only when `entry` is `read-base-conflict`,
  or requiring that entry statically.** Rejected. The first leaves existing
  configurations parked forever. The second is a breaking change for every
  `ci-resume` configuration.
- **Treating `mergeable == false` as a Base Conflict.** Rejected: it does
  not distinguish a content conflict from other unmergeable states.
- **A separate counter for conflict resumes.** Rejected: one series, one
  limit, and no new key.

## Consequences

- **Contract changes:**
  - §10.1: a new catalog row and a new §10.11, `read-base-conflict`.
  - §3: the static rules of decisions 1 and 4.
  - §23: eligibility, entry and the resume reason.
  - §7.4: a Base Conflict reaches a step only through `read-base-conflict`
    facts.
  - The acceptance matrix gets new rows.
- **Configuration:** additive. Workflow Configuration v4 gains one
  operation, and no existing configuration changes meaning or stops
  validating.
- **Glossary:** Base Conflict is added to `CONTEXT.md`, and CI Resume and
  Drift are amended.
- **Not addressed:** a selection filter on Base Conflict (`input.*`), Base
  Conflict reads in `issue` Workflows, and merging on green.

## Amendment: the GitLab mapping

The decision above was written for GitHub: any other known state is
`clear`. For GitLab that rule is overridden. The GitLab Code Host
(`fetch_base_conflict`) maps only an exact `detailed_merge_status` of
`mergeable` to `clear`; every other valid `detailed_merge_status`
(`checking`, `unchecked`, `blocked`, `behind`, `unstable`, and so on)
is `unknown` regardless of `has_conflicts`. GitLab supplies no
`base_sha` (always `None`). A merge request with a conflict and
another failing check can therefore read `unknown`, so a Base
Conflict resume does not start from that read (CI may still
independently resume it). The GitHub rule above stands for GitHub.

Amended for the unfinished conflict check (#988): GitLab can report
`detailed_merge_status: conflict` while its conflict check is still
running — `CheckConflictStatusService` answers "checking" and the
detailed status names the first check that has not succeeded, which
is `conflict`. So `conflict` reads `conflicting` only when
`has_conflicts` is exactly `true`; with `has_conflicts` false,
absent, null or non-boolean it reads `unknown`, never `clear`. For
this field only, that is an explicit exception to the malformed-data
rule (status/SHA/`diff_refs` validation still errors): `has_conflicts`
was previously ignored and is often absent, and an error read would
exclude the offer for that poll even when CI has settled, whereas
`unknown` still allows an independent CI-settled claim. The legacy
`merge_status` (deprecated) is still never read.
