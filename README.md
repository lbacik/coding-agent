# Coding Agent

A containerised agent that runs declarative step Workflows against one configured GitHub
repository: for example, it takes an issue, implements it with the upstream `/implement` skill and
hands a pull request back to a human, or it reviews an existing pull request. Which inputs it takes,
which steps run in which order, what each step may do and spend, and how it ends are all declared in
a YAML [Workflow Configuration](#configuring-a-workflow).

The vocabulary this README uses — **Worker**, **Workflow**, **Target Repository**,
**Project Profile**, **Skill Bundle**, **Validation Contract** — is fixed in
[`CONTEXT.md`](./CONTEXT.md); the behaviour is fixed in
[the step-workflow runtime contract](./docs/contract/step-workflow-runtime-contract.md).

## What exists today

`main` runs the step-workflow runtime: all slices S1–S10 of
[the step-workflow implementation plan](./docs/plan/step-workflow-implementation-plan.md) are in
place, and the cutover (S10) removed the fixed MVP Attempt graph and its `version: 1`
configuration. Releases up to and including `v0.2.0` still run the MVP runtime described by
[the MVP runtime contract](./docs/contract/mvp-runtime-contract.md), now a frozen design record.

| Command | Slice | What it does |
| --- | --- | --- |
| `agent preflight` | v1 S0b | Performs every write probe the contract's identity section requires, against a **sandbox** repository. |
| `agent startup-check` | v1 S0b | The non-mutating startup checks: identity, token kind, push permission, rate-limit headroom. |
| `agent prepare-skill-bundle` | SKV3 | Prepares the Skill Bundle deployment: validates the configuration, policy and prompts, then publishes `requirements.json`, `manifest.json` and `validation.json` as one completed generation (`--mode installed` adopts offline, `--mode install` resolves and installs). No GitHub access. |
| `agent verify-skill-bundle` | SKV3 | Re-checks the prepared Skill Bundle deployment against the final roots, offline and read-only. Runs during the image build; re-runnable against a built image. No GitHub access. |
| `agent draft-skill-policy` | SKV3 | Drafts a Skill Bundle policy for operator review, offline: carries forward the reviews that still match and drafts placeholder-only reviews for new or changed members. The draft always fails validation until the operator resolves every placeholder, so it is never an approval. No GitHub access. |
| `agent validate` | v1 S2c | Runs a Project Profile's Validation Contract for real against a checkout: bootstrap, `test_all` and every check, or one `test_targeted` file. |
| `agent provider-check` | v1 S3.3 | The Provider Capability Assertion, standalone: one live call proving a Pinned Model can be used at all. No GitHub access. |
| `agent config validate` | S1 | Validates a `version: 3` Workflow Configuration file statically, offline, with no Attempt, no installed skills, no secrets and no GitHub write. |
| `agent run` | S10 | The Worker: runs one Workflow of the configuration — selects its inputs (issues or pull requests) by Selection Label, claims each by assignment, runs the Workflow's steps and finalises with a terminal comment, one Attempt at a time. |

## Requirements

- **CLI use**: Python 3.13 and [uv](https://docs.astral.sh/uv/). A GitHub fine-grained token for
  the two commands that talk to GitHub.
- **Container use**: Docker. The base image carries coding-agent, agent-installer and their own
  dependencies; a derived deployment image adds the Supported Toolchain Matrix — Python 3.13/uv,
  PHP 8.4/Composer, Node 22/pnpm and npm in the reference deployment — so a Target Project's own
  toolchain does not need to be installed on the host.

## Using the agent from the CLI

```sh
uv sync                 # install into .venv, from the committed lockfile
uv run agent --help
```

Run it as `uv run agent <command>`, or activate the environment (`source .venv/bin/activate`) and
call `agent` directly. Every command exits `0` on success and non-zero with the failure named on
stderr.

### The credential

The two GitHub commands read the token from an environment variable, `GITHUB_TOKEN` by default;
`--token-env` names a different one. An unversioned `.env` at the repository root is loaded at
startup for local operator use (existing environment variables are never overridden) — it is
`.gitignore`d and must stay that way. The containerised Worker never uses it; it gets its
credential from the deployment environment.

Provisioning the token and the sandbox repository is
[the S0a runbook](./docs/runbooks/s0a-agent-identity-credential.md).

### Additional local environment files

The CLI always loads an optional `.env` in its working directory. For local IDE settings that
should supplement it (for example a database URL used by `run`), pass an application-level
file before the command:

```sh
uv run agent --app-env-file ./tmp/jh-api-agent.env run ...
```

Variables already in the process or `.env` keep precedence. This is intentionally separate from
uv's own `--env-file` option, which some IDE launchers do not forward.

### `agent startup-check` — read-only

```sh
GITHUB_TOKEN=github_pat_... uv run agent startup-check --repo <owner>/<sandbox-repo>
```

Prints the Agent Identity's account id and login, whether `permissions.push`
is true, and the rate-limit headroom. Performs no write.

### `agent preflight` — writes, so sandbox only

```sh
GITHUB_TOKEN=github_pat_... uv run agent preflight --repo <owner>/<sandbox-repo>
```

Opens a probe issue of its own, comments on it, adds and removes a label, pushes a branch, opens
and closes a pull request, confirms that a push touching `.github/workflows/` is **rejected**, then
closes the probe issue with the results summarised on it. An empty sandbox gets its first commit
made for it. **Never run this against the real Target Repository** — it writes for real, and the
rejected-workflow probe only means anything where the Workflows permission was deliberately
withheld.

### `agent validate` — no GitHub access

Runs one checkout's own Validation Contract, exactly as the harness node will:

```sh
uv run agent validate \
  --project-dir /path/to/target-project \
  --evidence-dir /path/to/evidence
```

The Project Profile is read from `<project-dir>/docs/agents/project-profile.yml` unless `--profile`
points elsewhere. `--skip-bootstrap` skips the bootstrap command when it has already run;
`--targeted <path>` runs `test_targeted` against that one test file instead of `test_all` and the
checks. Each command is reported with its exit code, its executed test count and its individual
failure identifiers, read out of the JUnit XML the profile declares:

```
[PASS] bootstrap: command='uv sync --frozen' exit=0 executed=None failures=[] (passed)
[FAIL] test_all: command='uv run pytest …' exit=1 executed=2 failures=['tests.test_extra::test_shout'] (failed)
```

Running it against this repository's own fixtures needs the fixture's toolchain on the host, which
is what the reference deployment image exists for — see the container section below.

### `agent provider-check` — no GitHub access

```sh
uv run agent provider-check --provider anthropic
uv run agent provider-check --provider openai
```

Makes one live call to the named Pinned Model and asserts the Provider Capability: tool calling
works, the pinned effort level is honoured, usage is reported non-zero, and a Price Table entry
exists for it (ADR 0009). A refusal exits non-zero with nothing opened; `agent run` makes the
same assertion at startup, for the Pinned Model its Workflow Configuration names.

### `agent run` — the Worker; writes, so sandbox only until you mean it

```sh
uv run agent config validate --config ./tmp/workflow/workflow.yml --workflow implement
uv run agent run --config ./tmp/workflow/workflow.yml --workflow implement \
  --policy ./tmp/workflow/skill-policy.json --bundle-dir ./tmp/workflow/skill-bundle \
  --skill-home "$HOME"
```

The repository, base branch, token variable, Pinned Model, prices, limits and steps all come
from the [Workflow Configuration](#configuring-a-workflow); `run` takes no repository or provider
flag of its own. `--workflow` selects which of the file's Workflows this process runs: one Worker
runs one Workflow, so two scenarios (say `implement` and `review`) mean two Workers — but the
whole file is always validated and the whole `skills` declaration always counts as the bundle
membership, whatever `--workflow` selects. Startup runs
in the contract's order — validate the configuration, repeat the full offline deployment
verification, check only the selected Workflow's secrets, run the
non-mutating GitHub checks, run the Provider Capability Assertion, open the Run Ledger — and any
refusal exits non-zero with no Attempt opened and no GitHub write. A `version: 2` file is refused
with a migration diagnostic, and a Run Ledger holding an unfinished legacy Attempt or an
incompatible open record refuses startup: drain with the compatible release before upgrading
(see [Upgrading](./docs/ops/workflow-configuration.md#upgrading-drain-backup-and-rollback)).

The Worker then polls. It selects the open inputs — issues or pull requests, as the Workflow's
`input` declares — carrying the Workflow's Selection Label, takes the oldest eligible one, claims
it by assigning the Agent Identity, posting a Claim Comment and reading it back, and runs the
Workflow's steps from `start`, following each step's Routes until a Workflow End. Each Attempt ends
in exactly one Terminal Outcome, recorded in the Run Ledger before the terminal comment is
written; the Selection Label is then removed and the Workflow's end labels are applied. It sleeps
for `worker.poll-interval-seconds` only when a sweep claimed nothing. A Credential Failure halts
it at once, and three consecutive infrastructure-class failures halt it after the third Attempt is
finalised.

SIGTERM ends the live Attempt `interrupted` within `worker.shutdown-grace-seconds`, and an Attempt
a process loss interrupted is settled at the next startup; see
[Stopping the Worker](./docs/ops/workflow-configuration.md#stopping-the-worker).

While it works the Worker mirrors its progress to its stdout/stderr container log: one `run:` line
per committed Contract Event (Claim, step open/end, route, outcome, halts, operator commands),
one line per model turn naming the tool calls made, `run: no ready issue` once when a sweep
selects nothing, and the Attempt's tokens, cost, tool calls and elapsed time on its end-of-Attempt
line. Set `CODING_AGENT_LOG_TURNS=0` to turn only the per-model-turn lines off (unset or any other
value leaves them on); the Contract Event lines always print.

**Point it at the sandbox until you mean it**: it assigns, comments, labels, pushes and opens pull
requests for real.

Other flags: `--state-dir` (default `/var/lib/coding-agent`) for the Run Ledger, mirror, workspace
and evidence root; `--policy` for the `skill-policy.json` of the prepared deployment;
`--bundle-dir` for the directory holding the prepared `requirements.json`, `manifest.json` and
`validation.json`; `--skill-home` for the runtime user's home whose managed store the deployment
was prepared against. Prepare that deployment first with no secrets set:

```sh
uv run agent prepare-skill-bundle --mode installed \
  --config ./tmp/workflow/workflow.yml --policy ./tmp/workflow/skill-policy.json \
  --bundle-dir ./tmp/workflow/skill-bundle --home "$HOME"
uv run agent verify-skill-bundle \
  --config ./tmp/workflow/workflow.yml --policy ./tmp/workflow/skill-policy.json \
  --bundle-dir ./tmp/workflow/skill-bundle --home "$HOME"
```

The removed legacy options (`run --skills-home`, `--skill-bundle-dir`,
`--skill-bundle-ignore-file`, the install/list report inputs and the ignore-file input) fail
with a usage error pointing at these replacements. There is no skip-bundle, skip-credentials or
build-mode switch.

Outside the image, also generate the Supported Toolchain Matrix from the toolchains installed on
the host first:

```sh
uv run python scripts/generate-toolchain-matrix.py
```

The CLI discovers `./tmp/toolchain-matrix.json` by default locally. Set
`CODING_AGENT_TOOLCHAIN_MATRIX` or pass `--toolchain-matrix PATH` to use another file. A derived
deployment image generates the same file at build time from an explicit runtime selection
(`--runtime python --runtime php --runtime node`) and keeps using its immutable build output at
`/opt/coding-agent/toolchain-matrix.json`; a missing or malformed file is reported before any
Attempt state or model call is created. The bare base image carries no Matrix at all, so
`agent run` against it refuses at startup, naming the missing file.

### Developing on the agent itself

```sh
uv run pytest        # no network, no Docker
uv run mypy src tests
```

## Configuring a Workflow

The Worker's whole policy lives in one operator-owned YAML file, the **Workflow Configuration**
(`version: 3`). It declares the Target Repository, the Pinned Model(s), the configuration-wide
Skill Bundle membership and one or more Workflows.
A Workflow says which inputs it takes, which steps run and in which order, what each step may do
and spend, and how the Attempt ends; the runtime itself knows no scenario. The file and every
prompt file it names are read once at startup, and an edit affects the next Attempt, never one
already open.

- **Start from the example.** [`examples/workflows.yaml`](./examples/workflows.yaml) holds two
  complete Workflows: `implement` (issue in, pull request out, with a self-review loop and an
  AI-assisted Handoff) and `review` (existing pull request in, review out). Its prompt files are in
  [`examples/prompts/`](./examples/prompts). To keep the previous behaviour on purpose, declare the
  old four-skill selection explicitly as the reference deployment does —
  [`docker/deployment/workflow.yml`](./docker/deployment/workflow.yml) pins
  `mattpocock/skills` at commit `3cca18b368ae95cdbdebbff572ccafa662551015` with
  `include: [implement, tdd, code-review, codebase-design]` and a reviewed
  [`skill-policy.json`](./docker/deployment/skill-policy.json) whose per-file dispositions carry
  forward only for matching content (see
  [Upgrading](./docs/ops/workflow-configuration.md#upgrading-drain-backup-and-rollback)).
- **Read the guide.** [The operator guide](./docs/ops/workflow-configuration.md) explains every
  key: input selection, agent and operation steps, Routes and loops, limits and Reserved Steps,
  Terminal Outcomes and end labels, the common validation errors and how the Worker stops.
- **The contract is the authority.** Where the guide and
  [the step-workflow runtime contract](./docs/contract/step-workflow-runtime-contract.md)
  disagree, the contract wins.
- **Issue comments reach declaring steps as data.** An agent step of an
  issue Workflow may declare `input.comments` to be framed the issue's
  Trusted Comments pinned at Claim. Trust is by numeric account id — the
  issue author, the Target Repository owner and the Agent Identity — so
  under a dedicated identity the repository owner's comments are trusted,
  while under a shared identity the Worker's own writing is told apart by
  Attempt Marker rather than by account: Claim and terminal comments are
  excluded, a hand-written owner comment still reaches the model, and a
  `post-comment` publication arrives as the publishing Workflow's document.
- **A pull request's linked issue reaches declaring steps as data.** An agent step of a
  pull-request Workflow may declare `{optional: input.linked-issue}` to be framed the
  issue the pull request is for, pinned once at Claim from the Relay record, a trusted
  Attempt Marker, or the Code Host's closing references — so a review can judge the
  change against what was asked, not against its author's summary of it. Declaring
  `{optional: input.linked-issue.comments}` instead (or as well) frames that issue's
  Trusted Comments, pinned at the same Claim under the same trust and framing as an
  issue's own `input.comments` — a `triage` brief posted on the issue reaches the
  review step as its document, and later posts or edits are never seen.

A minimal Workflow, trimmed from the example — readiness, one agent step, validation with one
fix-up round, then push and a pull request:

```yaml
version: 3

target:
  kind: github
  repository: OWNER/REPO
  base-branch: main
  token-env: GITHUB_TOKEN               # the variable's name, never its value

models:
  sonnet:
    provider: anthropic
    model: claude-sonnet-5
    endpoint: messages
    effort: medium
    api-key-env: ANTHROPIC_API_KEY
    prices-usd-per-mtok: {input: 2.00, output: 10.00, cache-read: 0.20, cache-write: 2.50}

skills:                                 # the Skill Bundle membership (missing or [] = empty bundle)
  - source: git+https://github.com/mattpocock/skills.git
    include: [implement, code-review]

workflows:
  implement:
    model: sonnet
    input:
      type: issue                       # or pull-request
      label: agent:implement            # the Selection Label a human applies
      exclude: [ready-for-human]
    limits:                             # Attempt Ceiling: all four meters are mandatory
      cost-usd: 10
      tokens: 2000000
      tool-calls: 300
      wall-clock-minutes: 45
    outcomes:                           # end labels per Terminal Outcome
      unfinished: {labels: [ready-for-human]}
      failed: {labels: [ready-for-human]}

    start: preflight
    defaults:
      routes:                           # reserved results only
        error: {end: failed}
        limit-exceeded: {end: unfinished}

    steps:
      preflight:
        operation: check-readiness
        routes:
          ready: process
          not-ready: {end: blocked}

      process:
        agent:
          instructions:
            - skill: implement
          tools: [workspace-read, workspace-write, shell, tests]
          inputs:
            - optional: validate.facts  # why the previous validation failed, if it ran
          results:
            done:
              summary: document
        max-executions: 2               # one fix-up round after a failed validation
        routes:
          done: validate

      validate:
        operation: run-validation
        max-executions: 2
        routes:
          passed: push
          failed: process

      push:
        operation: commit-and-push
        routes:
          pushed: open-pr
          no-changes: {end: blocked}

      open-pr:
        operation: open-pull-request
        with:
          body: process.done.summary
          requires: [run-validation: passed]
        routes:
          opened: {end: completed}
          already-open: {end: completed}
          requirement-unmet: {end: failed}
```

Validation is strict and fail-fast — unknown keys, unrouted results, unreachable steps, limits that
do not add up all refuse startup — so check a file before running it:

```sh
uv run agent config validate --config ./tmp/workflow/workflow.yml                       # the whole file, every Workflow
uv run agent config validate --config ./tmp/workflow/workflow.yml --workflow implement  # same checks; --workflow only selects the run target
```

A `version: 2` file is refused with exit 1 and a migration diagnostic before anything is
installed, checked live, claimed or written: rewrite it as `version: 3` with an explicit
`skills` declaration (see [Upgrading](./docs/ops/workflow-configuration.md#upgrading-drain-backup-and-rollback)).
Validation needs no secrets, so never use dummy credentials to make a build pass.

## Using the agent in Docker

The container story has two layers. The **base image** — the default output of `docker build .` —
packages coding-agent, agent-installer and only the dependencies those applications need
(Python/uv for the Worker, Node for agent-installer, plus Git and CA certificates). It
carries no fetch utilities (`curl`, `gpg`, `unzip`) and no Target Project toolchain:
a plain default build produces a base without those executables, while package-source
verification (the NodeSource key is fingerprint-verified in a transient build stage and
the apt source stays `signed-by`-scoped) and the lockfile installs are retained.
A **deployment image**, built `FROM` the base, adds the Target Project's toolchains, the
Supported Toolchain Matrix generated from an explicit runtime selection, the installed
Skill Bundle, and verification reports. Only a deployment image (plus an operator-supplied
Workflow Configuration) can run a Workflow: `agent run` against the bare base refuses at
startup, naming the missing Matrix. The base image also ships the Matrix generator at
`/opt/coding-agent/generate-toolchain-matrix.py`, so a derived image generates its Matrix
without copying the script out of this repository; the base itself carries no Matrix. The
base image is the only supported starting point for derived images — the test-only
reference deployment (`docker/deployment/Dockerfile`) proves the sequence and is
unsupported as a production base.

> **Agent Forge integration.** An external builder assembles a derived deployment image
> `FROM` the base image — the only supported starting point — prepares the Skill Bundle
> and verifies the final roots exactly as the test-only reference deployment
> does, then renders the `run` invocation with explicit `--config`, `--policy`, `--bundle-dir`
> and `--skill-home` paths — see [the documented sequence](./docs/ops/workflow-configuration.md#external-builders-the-agent-forge-sequence).
> Building `FROM` the reference deployment image is unsupported for production.
> Forge support is not advertised as verified until that adapter is exercised.

### Build the images

```sh
docker build -t coding-agent:dev .                       # the reusable base image (the only `docker build .` output)
docker build -f docker/deployment/Dockerfile \
  --build-arg BASE_IMAGE=coding-agent:dev -t coding-agent:deployment .   # the test-only reference deployment image
```

The test-only reference deployment build (`docker/deployment/Dockerfile`, `FROM` the locally
built base) pins every toolchain of its test set to one version (Python 3.13/uv, PHP 8.4/Composer,
Node 22/pnpm and npm), generates the Supported Toolchain Matrix it actually produced at
`/opt/coding-agent/toolchain-matrix.json` with the base image's shipped generator
(`/opt/coding-agent/generate-toolchain-matrix.py`) from an explicit `--runtime` selection,
bakes the `version: 3` instruction package (`docker/deployment/`: workflow, prompts,
skill-policy.json), and — as the runtime `agent` user, with no Worker GitHub/model secrets
set — runs `agent config validate`, `agent prepare-skill-bundle --mode install`, and `agent
verify-skill-bundle` against the final roots after the last relevant copy. So a bundle that
silently shrank, drifted off its pin, lost a companion file, or declares a member the install
cannot provide **fails the build**, naming what was wrong. It is a test fixture proving the
builder sequence, never a production base: production deployments build their own derived
image `FROM` the base image with only their Target Project's toolchains.

The base build fetches no Skill Bundle and installs no PHP, Composer or pnpm; its default command
prints CLI help (`agent --help`) and needs no Workflow Configuration. The reference
deployment installs the utilities it needs (`curl`, `unzip`) in its own build, ahead of
the Sury/Composer steps. A downstream Dockerfile that uses `curl`, `unzip` or `gpg`
must install it explicitly the same way (`curl`, `unzip`, or `gnupg`) — the reusable
base layers deliberately carry none of them.

### The short way: compose

[`compose.yaml`](./compose.yaml) encodes the run flags below — the read-only root filesystem, the
writable `/tmp`, the state volume, the credential names — so a command is just its own arguments:

```sh
docker compose run --rm agent startup-check --repo <owner>/<sandbox-repo>
docker compose run --rm agent --help
```

The `worker` service is the Worker itself, `agent run`, against the baked instruction package
(`/etc/coding-agent/workflow.yml`, its prompts, and `skill-policy.json`) with the prepared bundle
records at `/opt/coding-agent/skill-bundle`, the store under the runtime home `/home/agent`, the
Matrix at `/opt/coding-agent/toolchain-matrix.json`, and state at `/var/lib/coding-agent`.
`WORKFLOW` selects the Workflow id (default `implement`):

```sh
WORKFLOW=implement docker compose up worker
```

To run an operator-prepared external package instead of the baked one, mount its roots read-only
and override the command's `--config/--policy/--bundle-dir` paths to point at them (see
`compose.yaml`); `--skill-home` must point at the runtime home the package was prepared against.

`stop_grace_period` (60 s) stays above the default `worker.shutdown-grace-seconds` (30 s); raise
both together.

It is never restarted automatically: a halt is meant to stay a halt until an operator looks.

The `worker` carries the operator-contract discovery labels, so a Forge-deployed
container is discoverable as a Managed Instance. `AGENT_INSTANCE_NAME` names it,
defaulting to `coding-agent`, so it resolves with nothing set.

The `agent` service runs the base image; `worker` and `validate` build the test-only
reference deployment image from `docker/deployment/Dockerfile` (a derived image `FROM` the
locally built base — build `agent` first on a fresh checkout — never a production base).

Compose builds the images on first use and reuses them afterwards; `docker compose build` rebuilds
them when the Dockerfile or the sources they copy have moved.

The `validate` service additionally mounts a checkout at
`/var/lib/coding-agent/workspaces/target`. `TARGET_PROJECT` names it, and defaults to this
repository's Python L2 fixture, so the service runs as a real demonstration with nothing set:

```sh
docker compose run --rm validate                       # the fixture: one test fails, by design
TARGET_PROJECT=../my-project docker compose run --rm validate
TARGET_PROJECT=../my-project docker compose run --rm validate \
  --skip-bootstrap --targeted tests/test_greeting.py
```

The credential is passed by name only. `GITHUB_TOKEN` is what the CLI reads by default;
`SANDBOX_TOKEN` is passed through as well, so a sandbox credential already sitting in `.env` can be
selected with `--token-env SANDBOX_TOKEN` instead of being copied under a second name. Compose
interpolates `.env` when it loads the file, so `docker compose config` prints those values in
plaintext — read it, don't paste it.

`docker compose down -v` removes the state volume and everything cached in it.

Compose does not replace the verification scripts further down: those build the image themselves,
run one deliberately failing build, and drive containers with flags of their own.

### Run a command by hand

The image defines no entrypoint: pass the command you want. It already runs as the non-root
`agent` user (uid 1000), and expects a read-only root filesystem with `/tmp` and one volume at
`/var/lib/coding-agent` writable.

```sh
docker volume create coding-agent-state

docker run --rm --read-only --tmpfs /tmp \
  -v coding-agent-state:/var/lib/coding-agent \
  coding-agent:dev agent --help
```

Everything a package manager writes — uv (and, in a deployment image, Composer and pnpm) caches,
mirrors, workspaces, evidence, logs — is redirected onto that volume, so the read-only root
filesystem is not a special mode: it is how the image is meant to run.

### Talk to GitHub from the container

Pass the credential in from the deployment environment, never bake it into the image:

```sh
docker run --rm --read-only --tmpfs /tmp \
  -v coding-agent-state:/var/lib/coding-agent \
  -e GITHUB_TOKEN \
  coding-agent:dev agent startup-check --repo <owner>/<sandbox-repo>
```

### Validate a Target Project inside the image

Validating needs a deployment image: the bare base carries no Target Project toolchain and no
Toolchain Matrix. Mount the checkout under the volume's workspace area — writable, because
`bootstrap` installs into it — and give the evidence its own directory:

```sh
docker run --rm --read-only --tmpfs /tmp \
  -v coding-agent-state:/var/lib/coding-agent \
  -v "$PWD/../my-project:/var/lib/coding-agent/workspaces/my-project" \
  coding-agent:deployment \
  agent validate \
    --project-dir /var/lib/coding-agent/workspaces/my-project \
    --evidence-dir /var/lib/coding-agent/artifacts/my-project
```

If the project should stay untouched on the host, mount it `:ro` and copy it onto the volume first,
the way [`scripts/l2-verify/python.sh`](./scripts/l2-verify/python.sh) does.

### Verify a build

Two scripts exercise the images the way a real bootstrap would, rather than reading the Dockerfile.
Both build the images themselves and clean up the volumes they create:

```sh
./scripts/verify-image.sh              # base CLIs and refusals, deployment matrix, read-only rootfs, Skill Bundle layers
./scripts/verify-image.sh --base-only  # base image only: no deployment build, no Composer download
./scripts/verify-l2-fixtures.sh        # bootstraps and validates the Python, PHP and TypeScript fixtures
```

`verify-image.sh` checks the base image (uid/HOME, `agent`/`agentctl`/`agent-installer` under a
read-only rootfs, `uv` refusing interpreter downloads, no curl/gpg/unzip, the shipped Matrix
generator at `/opt/coding-agent/generate-toolchain-matrix.py` — including a Python-only derived
Matrix generated with `--runtime python` — no PHP/Composer/pnpm/baked package/prepared
records/store/Matrix — each absent binary probed individually — CLI help as the default
command, and `agent run` refusing at startup naming the missing Matrix) and the test-only
reference deployment image (Matrix contents, real pnpm/Composer/uv
bootstraps, secret-free `config validate`, the baked roots plus all three prepared records, and
`verify-skill-bundle` re-run against the final roots — never a builder-stage log — with exactly
the four installed skills). It also checks copy semantics on purpose: a relocated identical tree
verifies, a byte-edited copy refuses until re-prepared, and declaring an uninstallable member
fails the build naming what was wrong.
`verify-image.sh --base-only` builds only the base image and additionally exercises it as the
runtime agent user (uid 1000) with networking disabled: the Worker CLI plus a real installer
install of a skill from a local Git fixture at a pinned commit (the fixture HEAD carries
different content, so the check proves the pin). It never builds the deployment target and never
fetches Composer, so it stays green during a Composer outage.
`verify-l2-fixtures.sh` runs the fixtures against the reference deployment image. Both honour
`IMAGE_TAG` for the deployment image (default `coding-agent:verify`); `verify-image.sh` honours
`BASE_IMAGE_TAG` for the base image (default `coding-agent:base`) in both modes.

## What a Target Project must declare

`agent validate` reads the Target Project's **Project Profile** at
`docs/agents/project-profile.yml`. It declares how the project bootstraps, tests and checks itself,
how those commands report individual results, and what runtime versions and services they need:

```yaml
schema: 2
language: python
working_directory: "."
toolchain:
  python: "3.13"
  package_manager: uv
commands:
  bootstrap: uv sync --frozen
  test_all: uv run pytest -q --junit-xml={evidence_dir}/test_all.xml
  test_targeted: uv run pytest -q --junit-xml={evidence_dir}/test_targeted.xml {path}
evidence:
  format: junit-xml
  test_all: "{evidence_dir}/test_all.xml"
  test_targeted: "{evidence_dir}/test_targeted.xml"
checks: none
```

`checks: none` is a declaration that the project has no checks, and satisfies the requirement —
it is not the same as leaving `checks` out. A missing `evidence` block is a missing Readiness Fact,
and an unknown `schema` or a toolchain outside the Supported Toolchain Matrix makes the environment
unsupported: in each case `agent validate` refuses rather than guessing.

Working profiles for all three languages live under [`fixtures/l2/`](./fixtures/l2) — Python with
uv and pytest, PHP with Composer, PHPUnit, a non-root `working_directory` and a declared service,
TypeScript with pnpm, vitest and a `tsc` check.

## Reading further

- [`CONTEXT.md`](./CONTEXT.md) — the glossary the whole effort speaks.
- [`docs/ops/workflow-configuration.md`](./docs/ops/workflow-configuration.md) — the operator guide to writing a Workflow Configuration.
- [`docs/ops/v3-breaking-change-notice.md`](./docs/ops/v3-breaking-change-notice.md) — the versioned breaking changes shipping with the first v3 release (`coding-agent 0.3.0`).
- [`docs/plan/v3-release-evidence.md`](./docs/plan/v3-release-evidence.md) — the v3 release record: exact versions, source commits, reviewed policies, the SKV3-01…SKV3-36 evidence mapping and how to reproduce it.
- [`docs/contract/step-workflow-runtime-contract.md`](./docs/contract/step-workflow-runtime-contract.md) — what the Worker must do.
- [`docs/plan/step-workflow-implementation-plan.md`](./docs/plan/step-workflow-implementation-plan.md) and [the step-workflow acceptance matrix](./docs/plan/step-workflow-acceptance-matrix.md) — the build order and what proves each slice.
- [`docs/runbooks/`](./docs/runbooks) — the agent identity credential and recovering from a lost Run Ledger.
- [`docs/adr/`](./docs/adr) — the decisions, and why they went the way they did.
- Frozen design records: [the MVP runtime contract](./docs/contract/mvp-runtime-contract.md), [plan](./docs/plan/mvp-implementation-plan.md) and [acceptance matrix](./docs/plan/mvp-acceptance-matrix.md), which describe `v0.2.0` and earlier; [the v1 runtime contract](./docs/contract/v1-runtime-contract.md), [plan](./docs/plan/v1-implementation-plan.md) and [acceptance matrix](./docs/plan/v1-acceptance-matrix.md).
