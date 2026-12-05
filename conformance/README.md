# Producer conformance (issues #260, #813)

The coding-agent producer conformance suite for the operator contract,
at the pinned contract tag, runs against the built coding-agent image
in CI so drift from the contract fails the build. It has two halves:
this repository's own checks (#260) and the contract's pinned producer
suite, `agent_operator_contract.producer_suite`, which drives the image
through the verb-protocol Conformance Harness `conformance/harness`
(#813).

**Pin.** `contract-pin.txt` holds the pinned `agent-operator-contract`
tag (`v1.4.0`, contract 1.4) with its tag object and commit. The same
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
1.3 (the contract's `fixtures/harness/README.md`). Every invocation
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
  state volume. The harness writes a minimal Workflow Configuration
  naming the requested `repository` into the volume. That is
  configuration, not engine state: the volume holds no Run Ledger and no
  instance row. With `started: false` the container is only created
  (`docker create`), giving an Unstarted Instance; otherwise it runs
  detached and the harness waits for the start to settle (`identity`
  answers over `docker exec`, or the container exits). The reply's
  `capabilities` are the engine's `ADVERTISED_CAPABILITIES`, whatever was
  requested.
- **`teardown`** removes the container and volume of the last `setup`,
  and succeeds (`removed: false`) when there is nothing to remove.
- **`start-container`** starts the instance's container (an Unstarted
  Instance's first start) and waits for it to settle the same way.
- **Every other verb** answers `unsupported` with
  `details: {what: "verb", name: <verb>}`.

The suite invokes the harness with no extra arguments, so it is
configured from the environment: `CONFORMANCE_HARNESS_IMAGE` (default
`coding-agent:base`), `CONFORMANCE_HARNESS_DOCKER` (default `docker`)
and `CONFORMANCE_HARNESS_STATE`, the file in which it remembers the
container and volume between invocations.

No secrets are supplied, and the base image has none of the reference
deployment's Supported Toolchain Matrix, skill policy or Skill Bundle, so
every start ends in a Startup Refusal and the container exits.
Every scenario that needs a running Worker fails today. Only the
Unstarted Instance's Offline Read, `unstarted-offline-reads`, passes, and
it must keep passing.

### The expect-fail ratchet

`conformance/expect-fail.txt` lists the scenarios that fail today: one
ID per line, each with its reason and a pointer to #816. `producer-suite.sh`
passes every ID to `--expect-fail` and does not pass `--require-all`, so
scenarios whose harness verb answers `unsupported` are reported as not
run. `--expect-fail` is exact: a listed scenario that passes, does not
run or does not exist fails the run, just like an unlisted failure. When
a change makes a scenario pass, delete its line in the same change. The
list only shrinks.

### Follow-ups

- #815: a configurable GitHub API base URL, so the Worker can talk to a
  fake tracker.
- #816: fake GitHub and model sidecars for the containerised Worker, and
  the remaining harness verbs (`set-issue`, `hold`, `release`, `crash`,
  `stop-container` and the rest). That issue empties `expect-fail.txt`.
  It also has to get the Worker past the artifact checks of its startup:
  either run the suite against the reference deployment image or supply
  the toolchain matrix, skill policy and Skill Bundle to the base image's
  container.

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
CONFORMANCE_HARNESS_IMAGE=coding-agent:base uv run --locked \
  python -m agent_operator_contract.producer_suite --harness conformance/harness \
  --capabilities next-issue,pool,queue,stop-after \
  --expect-fail "$(sed -e 's/#.*//' -e 's/[[:space:]]//g' conformance/expect-fail.txt | grep -v '^$' | paste -sd, -)"
```
