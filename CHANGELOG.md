# Changelog

## Unreleased (next patch after v0.5.3)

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
