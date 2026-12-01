# Changelog

## Unreleased (next patch after v0.5.3)

- Added `agent config graph --config <file>`: a static, offline Mermaid
  renderer next to `config validate`/`config schema`. The default Route
  view shows every effective Route with distinct edge styles for own,
  inherited and conversation-inheriting Routes; `--source langgraph`
  prints the compiled `StateGraph` topology. See
  `docs/ops/workflow-configuration.md`.
- Trimmed the reusable base image: a plain default build no longer ships
  the `curl`, `gpg` or `unzip` executables. The NodeSource repository key
  is fingerprint-verified in a transient build-only stage that exposes
  only the keyring to the base, the apt source stays `signed-by`-scoped,
  and the reference deployment installs its own `curl`/`unzip` ahead of
  the Sury/Composer steps. `verify-image.sh --base-only` checks just the
  base image — per-binary absence probes plus a real pinned-commit skill
  install as the agent user with networking disabled — without building
  the deployment target or fetching Composer.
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
