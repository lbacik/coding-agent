# Changelog

Versions without an entry here are listed on the repository's GitHub
Releases page.

## Unreleased

## v0.5.20 (2027-01-01)

GitLab-only (GitLab as both tracker and Code Host) now supports these
options; the Jira/GitLab pairing still refuses them:

- Added `skip-open-agent-pr`. A merge request from a fork never causes a
  skip, and a failed or malformed merge-request read stops selection
  (#996).
- Added the Relay from an issue Workflow to a pull-request Workflow, so
  `implement` can hand its delivery merge request to `merge`. A Relay
  declared on a pull-request Workflow is still refused (#997).
- Added Round Handoff and `report-inherited-work` for issue Workflows.
  The handoff record uses a new v2 format there; GitHub and Jira records
  are unchanged (#995).
- Added `enable-auto-merge` for an issue Workflow's delivery merge
  request, with `method: squash` or `merge` (`rebase` is refused). It
  needs GitLab 17.11 or later. The step ends `unavailable` unless the
  project requires pipeline success, the pushed head has an unfinished
  pipeline, and the bot may merge into the target branch. GitLab
  ignores a request not to squash when the merge request already has
  squash on, so `method: merge` ends `unavailable` there too (#998,
  #1004, #1017).

Other changes:

- Added the spec'd `tracing.project` key (#1009): exported Attempt Trace
  runs now go to the configured LangSmith project instead of always
  `coding-agent`, so several deployments sharing one workspace can be
  kept apart. The key is optional in `version: 4` and `version: 5`,
  defaults to `coding-agent` (existing configurations are unchanged in
  effect), must be a non-empty string, and is pinned in the Effective
  Configuration, whose digest therefore changes for a configuration with
  a `tracing` section.
- Changed what `content: redacted` tracing exports: each model call now
  carries only the messages added since the previous call of the same
  conversation, instead of the whole history again. Large traces had
  outgrown the export time limit and were lost. The limit is now 10
  seconds (2 once shutdown is requested), and every export logs one line
  with its result, size and duration (#1007).
- Fixed LangSmith showing no prompt/completion token split for model
  calls (#1006).
- Fixed a Claim race in the Relay, Pickup and CI Resume lanes that no
  Worker won: the winner released its Claim when it saw the loser's Claim
  Comment. The `attempt released` operator event now also names the
  reason (#1005).
- Fixed shutdown waiting on Git without a limit. After a SIGTERM, the Git
  calls that settle an interrupted push now share the remaining shutdown
  grace; a push still unsettled then is left to recovery (#994).
- Fixed the GitLab-only startup notice for a project with automatic issue
  closing turned off. The Worker read a field GitLab does not send, so the
  notice never appeared; it now reads `autoclose_referenced_issues` (#884).

## v0.5.19 (2026-12-31)

- Fixed recovery after an interrupted push reporting the Worker's own
  commit as `drift`, on GitHub and GitLab alike. When a source-branch push
  had landed but the Worker stopped before recording it, the restart
  compared the head with the one pinned at Claim. The Attempt now ends
  `interrupted`, with the end labels of that outcome and
  `attention_required: true`; a SIGTERM after a landed push gives the same
  result. A head pushed by someone else still ends `drift`, also on top of
  the Attempt's own commit, and no push is repeated (#987).
- Fixed GitLab Base Conflict reading an unfinished conflict check as a
  conflict. Shortly after a push GitLab can still report
  `detailed_merge_status: conflict`, so a CI Resume could start on a
  conflict that no longer existed and use up one of its resumes.
  `conflict` now reads `conflicting` only when `has_conflicts` is `true`,
  and `unknown` otherwise (#988).
- Fixed `description-blockers` dropping a blocker declared after an empty
  HTML comment (`<!-->` or `<!--->`), so that a blocked issue could be
  claimed (#986).

## v0.5.18 (2026-12-30)

- Raised the maximum Pinned Model `max-rounds` from 32 to 128 (the
  default stays 8, so a configuration that omits `max-rounds` keeps the
  same Effective Configuration digest): a Sub-agent or Advisor reviewing
  a large change can now be given more than 32 rounds to read before it
  must report. Rollback caveat: an older Worker refuses recovery of an
  Effective Configuration recorded with `max_rounds` between 33 and 128,
  so roll back only before such a run is recorded (#982).
- Fixed the GitLab Selection Label accepting an application by a deleted
  account. GitLab moves the label events of a deleted user or bot to its
  Ghost User, which `GET /users/:id` reports as `bot: false`, so a label
  applied by a since-deleted bot counted as a human's. A `bot: false`
  actor must now also be returned with `exclude_internal=true`; otherwise
  the candidate is refused with zero writes. For a token without admin
  rights this also refuses labels from blocked and banned users (#950).
- Fixed `read-ci-status` storing failed job logs unredacted in the Attempt
  Archive (`content/<digest>` and `<step>.<n>.facts.json`), on GitHub and
  GitLab alike. The model, the Transcript and the Run Ledger got redacted
  text, except that a secret crossing the 8,000-character cut of a log tail
  could leave a fragment there. If a CI job may have printed one of the
  Worker's own secrets, rotate it and delete the affected archives. The
  Execution Summary of every operation is now redacted before it is
  written, including the error text of a failed one (#950).
- Fixed GitLab merge-request selection (and the CI Resume lane) always
  failing on GitLab CE: the native-blocker guard reads the Enterprise-only
  `/blocks` endpoint, which CE answers 404. Where the merge request reads
  successfully on both sides of a page-1 404 with body
  `{"error": "404 Not Found"}`, the merge request is now treated as having
  no native blockers and the Worker warns once per start; absence is
  re-probed on every evaluation, and every other failure (an unrecognised
  404 body, 403, 5xx, a timeout, a malformed body, or a 404 for the merge
  request itself) still stops selection. Authenticated CE and unlicensed
  Enterprise shapes are unverified and fail closed unless recognised
  (#965).
- Fixed Claim release and recovery on every tracker when two Workers share
  one Agent Identity. Recovery of a Claim without a recorded receipt could
  delete the other Worker's Claim Comment; each Claim Comment now carries
  its own token, and only a matching one is deleted. The assignment is now
  kept when another Claim appears just before the release. Upgrade caveat:
  if an older Worker stopped after recording a Claim intent but before
  recording its receipt, recovery now fails closed and asks for manual
  cleanup by an operator (#966).
- Fixed `max-parallel-subagents` having no effect: a spawn group ran its
  Sub-agents one at a time. Up to that many (default 2) now run at once
  (#964).
- Fixed GitLab CI Status reading `none` or `green` for a head whose CI
  failed: a failed pipeline without jobs and a failed bridge hidden by an
  external status of the same name now read `red`. The `canceling` and
  `waiting_for_callback` states read `pending` instead of failing the
  read, and job logs without a declared charset are decoded as UTF-8
  (#968).
- Fixed `description-blockers` silently dropping declared blockers, so
  that a blocked issue could be claimed. Descriptions are now parsed as
  CommonMark, and an issue URL on another instance or a `project#12`
  reference counts as an open blocker. References in code or in HTML
  comments declare nothing (#967, #981).
- Fixed three GitLab adapter defects: an event of a deleted label no longer
  blocks a valid Selection Label, every GitLab request now has a
  10-second connect and read timeout, and a closing reference to another
  project no longer names an issue of the Target Repository (#970).
- Fixed the GitLab-only `merge` example in
  `docs/ops/workflow-configuration.md`: it passed validation but could not
  repair a merge request, and it ended `completed` on red CI. Replace a
  Workflow copied from the earlier example (#969).

## v0.5.15 (2026-12-29)

- Fixed LangSmith tracing exporting unredacted Attempt content when
  `LANGSMITH_TRACING` / `LANGCHAIN_TRACING_V2` and an API key were
  present in the environment: LangChain/LangGraph traced runs on their
  own, recording tool results inside `tool.invoke` before the redaction
  registry could run. The Worker now disables LangSmith tracing and
  removes the `LANGSMITH_*`/`LANGCHAIN_*` variables that enable or
  direct an export at every entry point that builds a model, asserts
  provider capability, dispatches a CLI command, or invokes a tool, so
  environment variables alone never enable tracing (#887).
- Added an optional `tracing` section to the Workflow Configuration
  (`version: 4` and `version: 5`): with `kind: langsmith` and
  `content: none`, the Worker exports one content-free Attempt Trace per
  Attempt to LangSmith — the Attempt's structure (Step Executions, model
  calls with token counts, tool calls, Sub-agents, Advisors, Runtime
  Operations) under a root naming the Attempt, Workflow, Target
  Repository, input and Pinned Model, with no prompts, responses, tool
  arguments or results, tool schemas or exception texts. The key is named
  by `api-key-env` (never inline), resolved at startup before the
  environment is cleared and registered for redaction; a missing key or
  address refuses startup, while a rejected key or unreachable server only
  logs a warning and never changes an Attempt's outcome. Without the
  section, tracing stays off and Effective Configuration digests are
  unchanged (#889, ADR 0047).
- `tracing.content: redacted` now exports Attempt content to LangSmith
  on explicit opt-in (ADR 0048, #890): prompts, responses, tool arguments
  and results, tool schemas and exception texts, after the whole exported
  record has been through the redaction registry — registered secrets
  (including JSON-escaped forms) become `«redacted:<name>»`, and a record
  that cannot be redacted safely is dropped, never sent raw. The default
  stays `metadata` (with `none` kept as its original spelling):
  structure only, no Attempt content. The operator guide warns that
  redacted mode sends Target Project source code to the configured
  service and that redaction removes registered secrets only.

## v0.5.11 (2026-12-10)

- Added fake GitHub and LiteLLM sidecars plus the remaining harness verbs
  to the verb-protocol Conformance Harness, and emptied
  `conformance/expect-fail.txt`. `setup` now creates a per-instance docker
  network with a fake tracker (`conformance/fake_github.py`) and a fake
  gateway (`conformance/fake_litellm.py`) on it, points the Worker's
  Workflow Configuration at them (`target.api-url`, a LiteLLM gateway pin),
  and starts the Worker on the reference deployment image with the fake
  credentials, so startup passes and the Probe can read the queue.
  `set-issue`, `set-tracker` (`ok`/`unavailable`), `release` (no-op),
  `stop-container`, `terminate`, `crash` (`now`) and `grow-archive` are
  genuine; `hold`, `finish-attempt`, other `crash` points,
  `set-tracker: partial`, `hold-lock`, `halt`, `defer-publication` and
  `fail-finalization` answer `unsupported` with the contract's
  `what`/`name` (documented in `conformance/README.md`). Every producer
  suite scenario passes, or its verb is unsupported and the suite reports
  it as not run. `producer-suite.sh` builds `coding-agent:deployment`
  for the suite (#816).

## v0.5.10 (2026-12-06)

- Added `conformance/harness`, a Conformance Harness that speaks harness
  protocol 1.3, and CI now runs the pinned operator-contract producer
  suite (`agent_operator_contract.producer_suite`) through it against the
  built image. `setup` creates a Managed Instance shaped like the
  reference `worker` service, with a fresh state volume that holds only a
  minimal Workflow Configuration. `setup` with `started: false` creates an
  Unstarted Instance that is never started. `teardown` and
  `start-container` are supported, and every other verb answers
  `unsupported`. `unstarted-offline-reads` passes. The scenarios that need
  a running Worker are listed in `conformance/expect-fail.txt` until #816
  supplies a fake tracker and model (#813).
- Moved to operator contract 1.4 (agent-operator-contract `v1.4.0`): an
  Offline Read of an Unstarted Instance (a state volume with no Run Ledger
  or no recorded instance) answers `identity` and `status.identity` with
  `repository: null` instead of `""`. The producer names only a
  repository the engine recorded on the volume; it never derives one from
  the Workflow Configuration. A recorded instance still wins, and the
  replies report `contract.minor: 4` (#810).
- Fixed the reference deployment's `implement` Workflow ending a
  successful Attempt as `completed` without delivering anything. It now
  runs `preflight (check-readiness) → process → validate (run-validation)
  → push (commit-and-push) → open-pr (open-pull-request)`, and
  `completed` is reachable only through `open-pr` (`opened` or
  `already-open`) after `run-validation: passed` and a pushed revision. A
  `failed` validation routes back to `process` (bounded by
  `max-executions: 3`), `hard-handoff` and `blocked` are unchanged, and
  nothing is merged. `prompts/implement-policy.md` now leaves validation
  and publication to the Workflow (#811).

## v0.5.9 (2026-12-05)

- Fixed Probe mode on a never-started Worker: `--probe queue list` with no
  Run Ledger file in the state directory now answers the queue a Worker
  started on that volume would answer, instead of `internal`. The missing
  ledger is read as empty (a Claim Comment with no record stays in force)
  and nothing is created on the state volume. A ledger file that exists
  but cannot be read still answers `internal` (#808).

## v0.5.8 (2026-12-04)

- Added operator contract 1.3 (agent-operator-contract `v1.3.0`):
  `agentctl --contract 1 queue list [--limit N]` reports a running
  Worker's Eligible Inputs as `{repository, kind, number, lane}` items,
  with `complete`, `observed_at` and a `count` Figure. The read uses the
  same enumeration as the Claim path, writes nothing, and skips the
  Pickup lane's mirror fetch. `--limit` defaults to 100 and cannot
  exceed 100. A read that runs past the 20 s producer budget returns a
  partial result with `complete: false`. When the tracker cannot be
  read, the reply is the new retryable `unavailable` error (exit 8)
  with a `details.reason` such as `tracker_unreachable`,
  `credentials_missing` or `rate_limited`, never a zero count.
  `queue list --offline` answers `unsupported`, and `status` stays
  networkless (#799).
- Added Probe mode for a stopped Worker:
  `agentctl --contract 1 --probe queue list [--limit N] -- <original args>`
  answers `queue list` from a container started like the stopped one,
  with volumes mounted read-only. It takes no lock, writes nothing,
  opens no Claim, needs no model credentials and does not start the
  engine. Every other operation answers `unsupported` with
  `details.mode: "probe"`. A running instance answers `rejected` with
  `details.reason: "instance_running"`, and `--probe` together with
  `--offline` is `usage`. The Offline Read identity now advertises
  `queue` (#800).

## v0.5.7 (2026-12-02)

- Added `agent config graph --config <file>`: a static, offline Mermaid
  renderer next to `config validate`/`config schema`. The default Route
  view shows every effective Route with distinct edge styles for own,
  inherited and conversation-inheriting Routes; `--source langgraph`
  prints the compiled `StateGraph` topology. See
  `docs/ops/workflow-configuration.md`.

## v0.5.5 (2026-11-30)

- Trimmed the reusable base image: a plain default build no longer ships
  the `curl`, `gpg` or `unzip` executables. The NodeSource repository key
  is fingerprint-verified in a transient build-only stage that exposes
  only the keyring to the base, the apt source stays `signed-by`-scoped,
  and the reference deployment installs its own `curl`/`unzip` ahead of
  the Sury/Composer steps. `verify-image.sh --base-only` checks just the
  base image — per-binary absence probes plus a real pinned-commit skill
  install as the agent user with networking disabled — without building
  the deployment target or fetching Composer.

## v0.5.4 (2026-11-28)

- Fixed a Continuation's Round Handoff losing its published ref: a
  Continuation ending on a publishing `no-changes` Route reuses the
  incoming trusted offer's named ref where the remote still serves it at
  exactly the workspace HEAD, without creating a commit or requiring a
  new remote branch. A deleted or moved ref, or an unverifiable Base
  Revision, still diagnoses `unavailable-revision`.
- Fixed Continuations resetting the pickup count: each successfully
  claimed Continuation publishes `used + 1` under the claimed offer's
  limit, across Workers, so `max-automatic-pickups` bounds a series and
  the offer at the limit is exhausted (`pickup-limit-reached`). A lost
  Claim, a refused pickup or a recovered terminal write consumes no
  pickup; a fresh human-authorised Attempt starts a new series at zero.
