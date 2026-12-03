---
status: accepted
---

# A pull-request Workflow resumes once CI settles on its own push

Part of [#770](https://github.com/lbacik/coding-agent/issues/770), following
[ADR 0040](0040-a-pull-request-workflow-reads-ci-status-as-data-without-waiting.md).
`read-ci-status` never waits. A read straight after the Attempt's own
`commit-and-push` (a fix commit, or the merge commit of
[ADR 0034](0034-a-pull-request-takes-its-base-only-through-a-runtime-merge-of-the-base-tip.md))
is almost always `pending`, or `none` because no job has registered yet. The
Attempt then ends, §15.3 removes the Selection Label, and nobody comes back
to read the result.

A real run shows the gap. `merge#762/1` ended `completed` at 08:44:26. CI on
its final head `5cfb80b3` started at 08:44:31. The green result that
followed was luck, and nothing checked it.

This ADR adds a third intake lane for `pull-request` Workflows, the
**CI Resume** (see `CONTEXT.md`). It is modelled on Relay for the
authorisation and on Round Handoff for the counter.

## Decision

1. **A CI Resume is a fresh Attempt under carried authorisation.**
   - It is a new Attempt on the same Target Pull Request, with its own
     Attempt id, fresh Execution Ceilings and a fresh conversation.
   - **Not a Continuation.** A Continuation exists to carry a revision: an
     Attempt branch and a Base Revision. A pull-request Attempt has no
     Attempt branch. Its head branch is the pull request's own, and the
     read-back pins the Input Head anyway (§7.2).
   - **Not a self-Relay.** Relay is for `issue` Workflows only and forbids a
     self-Relay statically, and it has no runtime counter.
   - It **carries** the human authorisation that started the series and
     never creates one. It pins that authorisation as its selection actor
     and records the source Attempt id, as a relayed Attempt does.

2. **Opt-in per Workflow.** A `pull-request` Workflow declares
   `ci-resume: {max-resumes: <n>, label: <label>, entry: <step-id>}`.
   - `max-resumes` is a required positive integer: the Automatic CI Resume
     Limit.
   - `label` is the required Resume Label. It has no default, because
     several Workflows can act on one pull request.
   - `entry` is the required id of the step a CI Resume starts at (decision
     7).
   - Without `ci-resume` the Workflow makes no Resume Offer, and ADR 0040
     behaviour is unchanged.

3. **When the offer is made.** An Attempt of an opted-in Workflow makes a
   Resume Offer when all of these hold:
   - it ends at a Workflow End `unfinished`, reached **directly** from a
     `read-ci-status` step whose result is `pending` or `none`;
   - the Input Head at that End was **published by the series**. In a fresh
     Attempt that means the Attempt itself pushed. In a CI Resume it also
     covers the offer's recorded head, so a re-run that flips a settled head
     back to `pending` between selection and the entry read still yields an
     offer;
   - the series counter is below its limit (decision 8).

   `none` counts because a read seconds after a push usually finds no job
   registered yet. Without a push of the series, `pending` is only a race
   with the `input.ci-status` filter, and `none` really means "no CI". The
   Attempt then ends as ADR 0040 describes, and the label is consumed.

4. **The offer rides `unfinished`.**
   - The Terminal Outcome set stays closed (§15.1). `completed` keeps
     meaning "CI agreed", and `blocked` means a human's decision is needed,
     which this is not.
   - The terminal comment carries one versioned, machine-readable Resume
     Offer record, `<!-- ci-resume-record v1 … -->`. It holds:
     - the source Attempt id, the Workflow id and the pull request;
     - the full SHA of the published Input Head;
     - the Resume Label;
     - the originating human authorisation (the actor, numeric id, type and
       time of the Selection Label that started the series), carried
       unchanged;
     - the counter, `used/limit`.
   - In the existing add-end-labels write, the Resume Label **replaces** the
     configured `unfinished` end labels, as a live Pickup offer does. The
     four stable terminal writes are unchanged. Recovery finishes the offer
     from the recorded comment and never re-decides it.
   - The operator projection is unchanged: `unfinished` keeps
     `attention_required: true`, as for a live Round Handoff.
   - An Attempt that pinned no human authorisation to carry makes no offer
     and records a `missing-authorisation` diagnostic line, as for Relay.

5. **What authorises a CI Resume.** The Resume Label plus a trusted Resume
   Offer record. The record is trusted only when **all** of these hold:
   - it is authored by the Agent Identity's numeric id;
   - it carries the canonical terminal marker of its exact source Attempt;
   - it names this Workflow, this pull request and this Resume Label;
   - it is the **newest terminal comment of any Workflow** on the pull
     request, so a later Attempt of any Workflow supersedes it;
   - this Workflow's own pinned Effective Configuration declares
     `ci-resume`.

   The §5.1 `labeled`-event actor test does not apply, because the runtime
   applies the label itself. A Resume Label a human applied without a valid
   record authorises nothing.

6. **Eligibility is code-owned.** A trusted offer becomes eligible only
   when all of these hold:
   - **the Input Head equals the recorded SHA.** A push the series did not
     make lapses the offer. The resumed Attempt never adopts a head nobody
     authorised it to work on, consistent with the same push being Drift
     during an Attempt;
   - **the CI Status of that head is `red` or `green`,** judged with the
     Workflow's `ci.exclude`. The offer means "come back when CI has
     settled". YAML cannot configure this condition, because a list that
     admits `pending` would resume on every poll and burn the limit within
     minutes. `input.ci-status` belongs to the Selection lane only and does
     not apply here;
   - the counter is below its limit;
   - the shared guards of §5.2 hold. The Selection Label and its actor test
     are replaced by the lane's own signal.

   YAML keeps all policy: whether to offer, the limit, the label,
   `ci.exclude`, and every Route the CI Resume takes from its CI Status.

   Eligibility is evaluated at selection and again at the Claim read-back.
   - **Invalid signals.** A signal that is invalid, superseded or lapsed is
     diagnosed before model work, with no Claim and no write, and the label
     stays for a human. The reasons are:
     - `resume-replaced`: the record is absent, invalid, forged, mismatched
       or superseded, or the Input Head has moved;
     - `resume-undeclared`: the Workflow no longer declares `ci-resume`;
     - `resume-exhausted`: the counter has reached its limit.
   - **Unsettled CI.** A valid offer whose CI is still `pending` or `none`
     is simply not eligible yet. It is left untouched and the Worker moves
     on.
   - **A failed CI Status read** excludes the offer for that poll
     (fail-closed). At the read-back it releases the Claim, as for the
     `input.ci-status` filter.

   *Amended by [ADR 0043](0043-a-ci-resume-also-resumes-on-a-base-conflict.md): a Base Conflict also makes an offer eligible.*

7. **A CI Resume enters at `ci-resume.entry`, not at `start`.**

   *Amended by [ADR 0043](0043-a-ci-resume-also-resumes-on-a-base-conflict.md): the entry may also be a `read-base-conflict` step.*

   - The entry step must be a `read-ci-status` step of the same Workflow.
   - Entering at `start` would run the Workflow's work again, for example a
     second merge in a `merge` Workflow.
   - The §17 rule that "no Runtime Operation routes differently for a fresh
     Attempt and a Continuation" governs Continuation only. This lane
     exists only to read CI, so it begins there.

8. **The counter mirrors §17.**
   - The series is counted per human authorisation. The first
     human-authorised Attempt fixes the limit and starts the count at zero.
   - Each successfully claimed CI Resume consumes exactly one resume, and
     its own offer carries `used + 1` under the claimed offer's limit.
   - A lost Claim, a refused resume, or a replayed or recovered terminal
     write consumes none.
   - A changed deployed limit applies to the next series, never to the
     running one.
   - An exhausted series makes no offer. It keeps the configured
     `unfinished` end labels and states the exhaustion in its terminal
     comment.
   - The loop the limit actually bounds is red → fix → push → `pending`.

9. **Lane order and the Selection Label.**
   - A `pull-request` Worker tries the Resume Label first, then the
     Selection Label. A valid and eligible offer wins.
   - An offer that is valid but not yet eligible (CI still `pending`) does
     not block the Selection lane. If a human applies the Selection Label
     meanwhile, intake falls through to it, with its actor test and
     `input.ci-status`. That Attempt's terminal comment supersedes the
     offer.
   - At the end of any Attempt of the Workflow on the pull request, the
     Worker removes the Resume Label together with the Selection Label. A
     human therefore always overrides an offer by re-authorising.

10. **Withdrawal.** In a CI Resume the Resume Label is the authorising
    label. A human removing it, closing the pull request or merging it is a
    withdrawal (§7.3). The CI Resume pins its Input Head (the recorded
    SHA), base branch, Base Tip and Base Revision from its own read-back,
    as a fresh pull-request Attempt does (§7.2).

11. **No expiry.**

    *Amended by [ADR 0043](0043-a-ci-resume-also-resumes-on-a-base-conflict.md): an offer whose head has a Base Conflict becomes eligible; every other `none` still has no expiry.*

    - An offer whose CI never settles (a job stuck in `queued`, or a push
      no CI runs for) stays pending forever. The Resume Label on the pull
      request is the visible signal, and a human removes it.
    - Selection writes nothing (§5.2), so the runtime has no place to
      expire an offer. A time-based rule would also reintroduce the
      cooldown ADR 0040 rejected.
    - Each poll that skips a waiting offer records a diagnostic event, so
      the operator can see stuck offers. There is no tracker write.
    - On a pull request closed or merged with a live offer, the label stays
      as an inert leftover: the "not open" guard excludes the pull request,
      and nothing is written.

12. **Static validation** (`config validate`) enforces:
    - `ci-resume` only in a `pull-request` Workflow;
    - `max-resumes` a positive integer;
    - `label` a non-empty label, distinct from every Selection Label, end
      label, Pickup Label, Relay Label and other Resume Label in the file,
      and from its own Workflow's `require-all`, `require-any` and
      `exclude`;
    - no end label equal to any Resume Label;
    - `entry` naming a `read-ci-status` step of the Workflow;
    - at least one `read-ci-status` step routing `pending` or `none`
      **directly** to `{end: unfinished}`. Without that Route no offer is
      possible, and the opt-in would be dead configuration.

## Considered options

- **A Continuation (extending §17).** Rejected (decision 1): there is no
  Attempt branch or work commit to carry, and §17's entry-at-`start` rule
  would repeat the Workflow's work.
- **A self-Relay.** Rejected: it would undo two static rules of §22 (no
  self-Relay; `issue` Workflows only) and still lack a counter.
- **Reusing `input.ci-status` for eligibility.** Rejected: one list cannot
  serve both lanes. ADR 0040's `merge` example selects on `[red, none]`, and
  a resumed `merge` must be eligible on `green` to end `completed`.
- **A configurable resume list (`ci-resume.ci-status`), with `pending`
  refused statically.** Rejected: the condition follows from what the
  offer means, not from scenario policy. Admitting `none` would also
  re-claim before CI starts and end exactly as today.
- **`blocked`, or a new Terminal Outcome such as `awaiting-ci`.** Rejected:
  `blocked` means a human's decision is needed, and a new outcome would
  reopen the closed set and the operator-contract projection.
- **Adopting a moved head.** Rejected (decision 6): it would act on code the
  series never published and no human authorised.
- **Entering at `start`.** Rejected (decision 7).
- **Expiry after a time limit.** Rejected (decision 11).
- **Waiting inside `read-ci-status`.** Already rejected by ADR 0040.

## Consequences

- **Contract changes:**
  - §2.2: the `ci-resume` key.
  - §3: the static rules of decision 12.
  - §5.1 and §5.2: the Resume lane and the lane order for `pull-request`
    Workers.
  - §6.2: the Resume lane ahead of the Selection lane.
  - §7.3: withdrawal by the Resume Label.
  - §15.3: the Resume Label in the terminal writes.
  - A new §23, CI Resume.
  - The acceptance matrix: new rows.
- **Configuration:** `ci-resume` is an additive key in Workflow
  Configuration v4, like `round-handoff`, Relay and `ci` before it.
- **Glossary:** CI Resume, Resume Offer, Resume Label and Automatic CI
  Resume Limit are added to `CONTEXT.md`.
- **Operator view:** a waiting offer is an `unfinished` Attempt with
  `attention_required: true`. This is accepted for consistency with Round
  Handoff.
- **Out of scope:**
  - CI confirmation for `issue` Workflows. ADR 0040 decision 11 still
    defers CI Status there.
  - Merging on green. `enable-auto-merge` stays issue-only (ADR 0039), and
    the Worker never merges.
