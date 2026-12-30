# Producer conformance (issues #260, #813, #816)

The coding-agent producer conformance suite for the operator contract,
at the pinned contract tag, runs against the built coding-agent image
in CI so drift from the contract fails the build. It has two halves:
this repository's own checks (#260) and the contract's pinned producer
suite, `agent_operator_contract.producer_suite`, which drives the image
through the verb-protocol Conformance Harness `conformance/harness`
(#813).

**Pin.** `contract-pin.txt` holds the pinned `agent-operator-contract`
tag (`v1.4.2`, contract 1.4) with its tag object and commit. The same
tag is pinned in four places, which must agree
(`tests/test_conformance_pin.py` checks them): this file, the
repository-root `contract-pin.txt`, the `agent-operator-contract`
dependency in `pyproject.toml` / `uv.lock`, and `CONTRACT_PIN` in
`src/coding_agent/conformance/__init__.py`.

- The JSON Schemas are the published documents of the pinned tag,
  loaded from the installed package (`agent_operator_contract.documents`)
  by `src/coding_agent/conformance/schemas.py`; no schema is copied into
  this repository. Every reply shape the in-process `agentctl` tests
  produce validates against them (`tests/test_conformance_schemas.py`).
- `src/coding_agent/conformance/harness.py` is the in-process harness
  of #260, separate from the verb-protocol one below. It implements the
  five harness API operations the issue names over the existing fake
  provider (`tests/support/scripted_model.py`) and fake GitHub
  (`tests/support/fake_step_tracker.py`): make an issue eligible, hold an
  Attempt at a phase, finish an Attempt with a given outcome, crash
  the process, stop the container.

## The verb-protocol harness (`conformance/harness`)

`conformance/harness <verb> '<request-json>'` speaks harness protocol
1.4 (the contract's `fixtures/harness/README.md`). Every invocation
writes exactly one JSON document and a newline to stdout and exits 0,
or 1 (`failed`), 2 (`usage`) or 3 (`unsupported`). A verb mismatch
between argv and the document, bad JSON or an unknown parameter answers
`usage`. The logic is in `conformance/docker_harness.py`. It runs on the
host, drives `docker`, and is neither in the image nor in the installed
package. Run it in the project environment (`uv run`).

- **`setup`** creates a Managed Instance shaped like the reference
  deployment's `worker` service in `compose.yaml`: its Worker command
  with `--config` pointing at `/var/lib/coding-agent/workflows.yaml` in
  the volume, the discovery labels (the instance name is the container
  name), `--read-only` with the `/tmp` and operator-socket tmpfs mounts,
  `--init`, the 60 s stop grace period, the `agent` exec user and a fresh
  state volume. The instance also gets a per-instance docker network with
  two sidecars on it: a fake GitHub API (`fake_github.py`) and a fake
  LiteLLM gateway (`fake_litellm.py`), run from bind-mounted host files
  so the image needs no install. The harness writes a Workflow
  Configuration naming the requested `repository` into the volume, with
  `target.api-url` pointing at the fake tracker, the `conformance` model
  as a LiteLLM gateway pin at the fake gateway, and a 2 s poll interval.
  The Worker container joins the instance network carrying the fake
  `GITHUB_TOKEN` and model key, so startup passes without real secrets;
  the Probe inherits the container's networks and environment, so it can
  read the queue. That is configuration, not engine state: the volume
  holds no Run Ledger and no instance row. With `started: false` the
  Worker container is only created (`docker create`), giving an Unstarted
  Instance — the sidecars still run, so the Probe can read. Otherwise the
  Worker runs detached and the harness waits for the start to settle
  (`identity` answers over `docker exec`, or the container exits). The
  reply's `capabilities` are the engine's `ADVERTISED_CAPABILITIES`,
  whatever was requested.
- **`teardown`** removes the Worker, both sidecars, the network, the
  volume and the host sidecar directory of the last `setup`, and succeeds
  (`removed: false`) when there is nothing to remove.
- **`start-container`** waits for any old Worker to exit, starts the
  instance's container (an Unstarted Instance's first start) and waits for
  the fresh Worker to settle the same way, so the next read sees
  `starting` rather than the old `draining` Worker (#869). It holds the
  startup gate first: the fake gateway keeps back its answers to the
  Worker's Provider Capability Assertion, so the Worker stays in `starting`
  until `release` however fast it starts (#929). A start by `setup` or by
  `release` itself is not held.
- **`stop-container`** opens the startup gate, so a Worker still held in
  `starting` can act on the signal, and stops the Worker's container
  (`docker stop`).
- **`terminate`** holds the model gate, sends `SIGTERM`
  (`docker kill -s TERM`), opens the model gate and the startup gate so a
  blocked model or startup check returns promptly with the signal already
  observed, waits for the old Worker to exit and re-holds the model gate,
  so the next start observes a fresh Worker (#869).
- **`crash`** with `point: now` `SIGKILL`s the Worker; any other point is
  `unsupported` (`crash-point`).
- **`set-issue`** plants or drops an issue in the fake tracker's state
  file (eligible means open and carrying the `agent:implement` Selection
  Label with a human `labeled` event).
- **`set-tracker`** switches the fake tracker between whole (`ok`) and
  failing (`unavailable`, which answers `tracker_unreachable` like a real
  transport failure) reads; `partial` is `unsupported`
  (`tracker-state`).
- **`release`** clears any `during-export` hold so a paused export resumes,
  opens the startup gate and waits for the Worker to leave `starting`, then
  answers `released: true`. The model gate stays held across
  `release` (#867), so the Claim stays observable for the suite's read or
  control operation.
- **`grow-archive`** appends bytes to the Attempt archive's
  `transcript.jsonl` inside the Worker. While a `during-export` hold pauses
  the export, the growth lands between its manifest snapshot and its file
  streaming, so the same export carries the torn read (1.4).
- **`finish-attempt`** opens the model gate so the held Attempt finishes,
  waits for it and re-arms the hold (#867).
- **`hold`** at `during-export` pauses the next `attempts export` after its
  manifest is determined (signalled with `export-manifest-ready` on stderr)
  until `release`; any other point answers `unsupported` (`hold-point`).
  **`hold-lock`**, **`halt`**,
  **`defer-publication`** and **`fail-finalization`** answer
  `unsupported`: the engine exposes no hook for them (see the table).

The suite invokes the harness with no extra arguments, so it is
configured from the environment: `CONFORMANCE_HARNESS_IMAGE` (default
`coding-agent:deployment`), `CONFORMANCE_HARNESS_DOCKER` (default
`docker`) and `CONFORMANCE_HARNESS_STATE`, the file in which it remembers
the container and volume between invocations.

### Verbs left `unsupported`, and why

| Verb (or parameter) | `details.what` / `details.name` | Reason |
| --- | --- | --- |
| `hold` (any point but `during-export`) | `hold-point` / the requested `point` | The engine can only pause an export mid-stream, not Attempt progress. |
| `crash` (any point but `now`) | `crash-point` / the requested `point` | The engine has no one-shot crash hook; only an immediate `SIGKILL` is possible. |
| `hold-lock` | `verb` / `hold-lock` | The engine lock is held by the Worker itself; the harness cannot hold it without deadlocking the read it measures. |
| `halt` | `verb` / `halt` | The engine cannot halt by harness decision. |
| `defer-publication` | `verb` / `defer-publication` | The engine publishes synchronously, so there is nothing to defer. |
| `fail-finalization` | `verb` / `fail-finalization` | The engine cannot fail finalization on demand. |
| `set-tracker` with `partial` | `tracker-state` / `partial` | The engine cannot cut a queue read short with `complete: false`. |
| `setup` with `config` | `parameter` / `config` | coding-agent has no native setup knobs. |

### The expect-fail ratchet

`conformance/expect-fail.txt` lists the scenarios expected to fail: one
ID per line, each with its reason and a pointer to the issue that will
fix it. `producer-suite.sh` passes every ID to `--expect-fail` and does
not pass `--require-all`, so scenarios whose harness verb answers
`unsupported` are reported as not run. `--expect-fail` is exact: a listed
scenario that passes, does not run or does not exist fails the run, just
like an unlisted failure. When a change makes a scenario pass, delete its
line in the same change. The list only shrinks; since #816 it is empty:
every scenario passes, or its verb answers `unsupported` and the suite
reports it as not run, which also needs no listing.

### Follow-ups

- #815 (done): a configurable GitHub API base URL (`target.api-url`),
  so the Worker can talk to a fake tracker.
- #816 (done, this change): fake GitHub and model sidecars for the
  containerised Worker, and the remaining harness verbs. The suite runs
  against the reference deployment image, whose baked toolchain matrix,
  skill policy and Skill Bundle get the Worker past the artifact checks
  of its startup.

## What runs where

| Check | In-repo (`pytest`) | CI against the built image |
| --- | --- | --- |
| `agentctl` reply shapes validate against the schemas | `tests/test_conformance_schemas.py` | same suite, plus `producer-suite.sh schema` |
| harness implements all five operations | `tests/test_conformance_harness.py` | same suite |
| real process death (`SIGKILL`) and `SIGTERM` stop | subprocess kill/stop over a real OS process | `producer-suite.sh kill` runs the same against a container (`docker kill -s KILL`, `docker stop`) |
| `docker exec --user agent` / `docker run` invocation | exact argv constructors asserted without a daemon | `producer-suite.sh exec` runs them for real |
| read-only root filesystem, `/tmp` writable, volume layout | `Dockerfile`/`compose.yaml` structural assertions | `producer-suite.sh rootfs` runs a real bootstrap under `--read-only` |
| discovery labels on the `worker` service only, never the image | `tests/test_conformance_harness.py` + `test_operator_listener.py` | `producer-suite.sh labels` via `docker inspect` |
| socket directory `0700`, socket `0600`, no network listener | live listener test + `assert_socket_permissions` | `producer-suite.sh socket` via `docker exec stat` |
| a deliberate deviation fails | `test_conformance_schemas_negative` (corrupted fixture rejected) + `check-drift.sh` | `producer-suite.sh drift` runs `check-drift.sh` |
| verb-protocol harness: `docker` argv, every reply against `harness-reply.schema.json`, exit codes | `tests/test_conformance_docker_harness.py` (fake `docker`) | the pinned producer suite through `conformance/harness`, ratcheted by `expect-fail.txt` |

This container has no Docker, so `producer-suite.sh` skips its
Docker sections gracefully when no daemon is reachable; CI (with a
daemon) runs them all. The in-repo tests never need Docker.

## Running it

```sh
uv run --locked pytest -q tests/test_conformance_schemas.py tests/test_conformance_harness.py tests/test_conformance_docker_harness.py tests/test_conformance_pin.py
./conformance/producer-suite.sh --image coding-agent:base
./conformance/check-drift.sh
```

To run only the pinned suite against an image you have already built:

```sh
CONFORMANCE_HARNESS_IMAGE=coding-agent:deployment uv run --locked \
  python -m agent_operator_contract.producer_suite --harness conformance/harness \
  --capabilities next-issue,pool,queue,stop-after \
  --expect-fail "$(sed -e 's/#.*//' -e 's/[[:space:]]//g' conformance/expect-fail.txt | { grep -v '^$' || true; } | paste -sd, -)"
```
