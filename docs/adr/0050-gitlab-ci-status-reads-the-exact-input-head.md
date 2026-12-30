---
status: accepted
---

# GitLab CI Status reads the exact Input Head

Part of [#946](https://github.com/lbacik/coding-agent/issues/946), under
[#940](https://github.com/lbacik/coding-agent/issues/940). ADR 0040 defined
CI Status as data read through the Code Host port on the exact Input Head;
its GitHub adapter already served it, and the GitLab adapter answered
`none` for every SHA without a provider call. This ADR records how the
GitLab reader supplies the same facts, without changing the port (the
three CI methods keep taking `head_sha` alone — no MR identity crosses
the port), without changing the shared classifier, and without touching
the §3 pairing refusal that keeps `read-ci-status` and the `ci-status`
filter out of GitLab-backed Workflows (that enablement is a sibling).

## Decision

1. **Exact head only.** Pipelines are listed with `sha=<head>` and only
   pipelines whose `sha` equals the Input Head count. A pipeline for an
   older SHA, or for the synthetic SHA of a merged-result pipeline,
   never determines the result; a head whose only pipeline is a
   merged-result pipeline reads `none` absent other checks. A non-string
   or missing `sha`, or a non-integer pipeline `id`, is a malformed read
   and fails closed.
2. **No pipeline yet is `none`.** A fresh push whose pipeline has not
   been created yet and a genuinely CI-less head both read `none`:
   ADR 0040 decision 4 (an exact head with no checks is `none`) is kept
   unchanged, with no contract amendment. Selection on `red` or `none`
   therefore sees the same outcome the operation reports for both.
3. **Precedence and deduplication.** Jobs are read with
   `include_retried=true`, every page. The latest attempt per
   `(pipeline, name)` (highest job id) counts, then the latest pipeline
   per job name across the main pipelines (highest pipeline id — branch
   and MR pipelines on the same SHA compete on id alone, with no source
   priority). A superseded pipeline's job never wins over a newer
   pipeline's same-name job. Commit statuses are read with `all=true`
   for the exact head and deduped by `name`, highest id winning.
4. **Job-row suppression.** In GitLab a pipeline job, a bridge and an
   external commit status can be the same row. A commit status whose
   `id` is in the full job inventory (every attempt, main and child
   pipelines, bridges included) **and** whose `name` equals that job's
   name is suppressed; the same id under a different name is a malformed
   read and raises. A same-name external status under a distinct id is
   a different check and always counts beside the job. No inventory is
   cached across calls: each method call re-reads.
5. **Bridges count; children don't.** A bridge job in a main pipeline is
   an ordinary job (a failed bridge is `red`, and its trace is fetched
   like any failed job's). Same-project child pipelines
   (`source=parent_pipeline`) are enumerated only for the identity map
   in decision 4 — their jobs never count. A bridge's downstream
   pipeline, in this or another project, is never traversed.
6. **States.** GitLab states normalise at the adapter into the shared
   classifier's vocabulary; the raw GitLab state rides the port fact as
   `raw_status` and the bucket is computed only from the normalised
   fields:
   - Jobs: `success`→completed/`success`; `failed`→`failure`;
     `canceled`→`cancelled`; `skipped`→`skipped`; `running`→
     `in_progress`; `created`, `waiting_for_resource`, `preparing`,
     `pending`, `scheduled`→`queued`; `manual`→completed/`neutral` when
     `allow_failure`, else `waiting` (pending).
   - Commit statuses: `success`, `skipped`→`success`; `failed`,
     `canceled`→`failure`; `error`→`error`; `pending`, `created`,
     `waiting_for_resource`, `preparing`, `running`, `scheduled`→
     `pending`; `manual`→`success` when `allow_failure`, else `pending`.
   - An optional job that ran and failed or was canceled still buckets
     failure (ADR 0040 decision 4: every check counts); `ci.exclude` is
     the only opt-out. Only an optional *manual* job is neutralised,
     because it has not run. An unknown state, or a missing/non-boolean
     `allow_failure`, raises.
7. **Fail closed.** Pipelines, jobs and commit statuses are paginated
   (`per_page=100`, following `X-Next-Page` when present, else the
   full-page rule); more than 100 pages raises rather than truncating.
   A non-200/non-list body, a malformed entry (bad id/name, a job whose
   `pipeline.id` is not the requested pipeline, a status for a missing
   or non-string `sha`), a denied read or a slow read raises — selection
   excludes the candidate and the operation ends `error`; it can never
   become `none` or `green`. Commit statuses whose `sha` differs from
   the head are excluded, as pipelines are.
8. **Traces.** A failed job's log tail is
   `GET /projects/:id/jobs/:job_id/trace`: 200 is the text, anything
   else (including the 404 of an absent job or log) raises, and the
   shared runtime converts that to an empty tail while keeping `red`,
   with the same 8,000/32,000 caps, redaction and archiving as GitHub.
   Selection (`read_ci_result`) never fetches a trace.
9. **Probe and floor.** The conditional CI probe on a GitLab Code Host
   reads the pipelines list (200 + list required), resolves the
   configured base branch's tip (URL-encoded branch segment, 200
   required), then reads that tip's commit statuses (200 + list
   required). A 401/403 names the pipelines read or the commit-status
   read; any other status, malformed body or transport failure raises —
   the probe never passes silently. There is no trace probe and no
   version probe. The documented support floor is GitLab Self-Managed
   17.9, the first version with the commit-status `pipeline_id`,
   `order_by` and `sort` parameters this reader uses.

## Consequences

GitHub CI Status, its classifier and its YAML routing are unchanged;
the port gains only two defaulted fields (`raw_status`, `allow_failure`)
and the facts gain `normalized_state`/`allow_failure` keys beside the
provider's raw `state`. A GitLab head with a red pipeline now reads
`red` (with the failed job's trace tail) instead of `none`, and the
`read-ci-status` operation and the `ci-status` filter judge the same
checks under the same `ci.exclude` rules on both hosts.
