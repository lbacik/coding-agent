# Step-workflow acceptance matrix

**Status: current.** This document defines what must be true before the step-workflow runtime replaces the MVP runtime, and how each thing is shown to be true. Behaviour is defined by [the step-workflow runtime contract](../contract/step-workflow-runtime-contract.md). The slices are in [the step-workflow implementation plan](./step-workflow-implementation-plan.md). [The MVP acceptance matrix](./mvp-acceptance-matrix.md) is a frozen design record.

The catalogue of scenarios was agreed in [What specification, acceptance scenarios and implementation order make step workflows ready to build?](https://github.com/lbacik/coding-agent/issues/285#issuecomment-6800378643) (**#285**). It incorporates the scenarios of its sibling decisions, cited by ticket number:

| Cited as | Decision |
| --- | --- |
| #279 | [What may a Workflow configure, and which guarantees remain mandatory in the runtime?](https://github.com/lbacik/coding-agent/issues/279#issuecomment-6797755715) |
| #280 | [What is the execution and data contract of one Workflow Step?](https://github.com/lbacik/coding-agent/issues/280#issuecomment-6798402008) |
| #281 | [How do Step Results select successors, bound loops and terminate a Workflow?](https://github.com/lbacik/coding-agent/issues/281#issuecomment-6798622518) |
| #282 | [How do step limits, Attempt budgets and AI-assisted Handoff compose?](https://github.com/lbacik/coding-agent/issues/282#issuecomment-6798892866) |
| #283 | [How are step transitions, terminal outcomes and external effects recorded and recovered?](https://github.com/lbacik/coding-agent/issues/283#issuecomment-6799526314) |
| #284 | [Can one YAML contract express implementation and standalone review with explicit failure paths?](https://github.com/lbacik/coding-agent/issues/284#issuecomment-6800063171) |
| #286 | [How are issue and pull-request inputs selected, claimed and pinned for a Workflow?](https://github.com/lbacik/coding-agent/issues/286#issuecomment-6799233346) |
| #288 | [Which details did the step-workflow contract transcription leave open?](https://github.com/lbacik/coding-agent/issues/288#issuecomment-6801265307) |

## How to read a row

Every row states four things besides its scenario:

- **Layer.** The section a row sits in is its layer, L1–L4 (below).
- **Owed by.** The slice that must make the row green: S1–S10 (S7 is split into S7a and S7b). A slice is done when its rows are green.
- **Contract.** The section of [the step-workflow runtime contract](../contract/step-workflow-runtime-contract.md) the row proves.
- **Source.** The decision the row comes from.

### Row identifiers

Ids are stable and are never renumbered. A row whose meaning changes gets a new id. Rows are grouped by area; the prefix names the area, not the layer.

| Prefix | Area |
| --- | --- |
| `CFG-` | Workflow Configuration, static validation, pinning. `CFG-1` … `CFG-35` are the 35 invalid configurations, numbered as their fixture files. |
| `STEP-` | One Workflow Step: `agent` executor, Step Results, inputs, Step Artifacts, evidence. |
| `ROUTE-` | Routes, Execution Ceilings, Workflow Ends, the compiled graph. |
| `LIM-` | Meters, Attempt Ceiling, Step Allowances, Reserved Steps, admission. |
| `INP-` | Workflow Inputs, selection, Claim, pinning, Drift and withdrawal. |
| `OP-` | Runtime Operations and their writes. |
| `REC-` | Recording, external effects, Terminal Outcomes, finalisation and recovery. |
| `OPC-` | The operator-contract projection. |
| `GW-` | The Model Gateway path: L1 live rows over a real gateway, proved by the same assertions as the fake-gateway unit tests. |

These ids belong to this matrix. They are unrelated to the MVP matrix's `REC-CLM-*`, `REC-DEL-*` and similar ids.

**Traces.** The 13 execution traces of the [owner-reviewed prototype](https://github.com/lbacik/coding-agent/blob/dc9e93f3cde841af93a92a3543d1bc65cea48bda/prototypes/workflow-yaml/README.md#execution-traces) are rows; each names its trace as "Trace: *&lt;Workflow&gt; / &lt;name&gt;*" and expects the trace's Step Executions, writes and Terminal Outcome exactly. They run against `examples/workflows.yaml`. The trace *review / Operator cancels* (REC-23) is retired, because the first release has no cancellation (#288); REC-25 re-expresses it as a SIGTERM.

## Four layers

The L1–L4 scheme of the MVP is retained (#285 point 8).

| Layer | What it exercises | Fixtures | Cost | When it runs |
| --- | --- | --- | --- | --- |
| **L1: Provider contract** | The provider's own contract: tool calling, usage reporting, the output cap | Real provider API, smallest prompts | small, real | Explicitly, marked; never in the default run |
| **L2: Language and profile** | `check-readiness` and `run-validation` per language; evidence parsing | Three real repositories, inside the image | none | Default run, in the image |
| **L3: Behaviour scenarios** | Validation, the compiled graph, steps, limits, inputs, effects, recovery, injected crashes | Fake GitHub and scripted model in `tests/support/` | none | Default run |
| **L4: Real smoke** | An implementation, then a review of the pull request it opened, through `agent run` | Sandbox repository, real provider | real | Manual, before the release tag |

- **Every slice runs end to end against a scripted model before any live run.**
- **The fake GitHub is held to the real one.** It gains a contract suite for the new writes (Claim Comment, review, comment, lookup by Effect Intent key), and the real side of that suite runs against the sandbox repository (OP-14).
- **Real process death** runs through `conformance/producer-suite.sh kill` (REC-20), in addition to the crashes L3 injects.
- **Retained regressions.** MVP rows that prove a mechanism this contract retains unchanged keep running under their MVP ids: the L1 provider rows, the L2 language rows, the Worker lifecycle (startup, poll loop, Durable Intake and Operator Commands, Halting, Contract Events, Offline Read), identity and authorisation, rate-limit classification and the Sub-agent mechanics this contract keeps. A row whose mechanism is replaced is withdrawn with its suite in S10.

---

## L1: Provider contract

Runs for every provider the code-owned model table supports.

### Model Gateway rows (`GW-`)

Through a Model Gateway the same provider contract is proved live against
the operator's real gateway. The fake gateway
(`tests/support/fake_gateway.py`) replays the vendored recordings in
`tests/fixtures/gateway/` through the real adapter using the shared
assertions in `tests/support/gateway_assertions.py`; the `GW-` rows run
those same assertions against a real gateway, which keeps the fake true to
it. When the two diverge, the recordings are re-recorded.

- The rows are marked `l1_gateway`, gated on `TEST_GATEWAY_URL`,
  `TEST_GATEWAY_API_KEY` and `TEST_GATEWAY_MODEL`, and never run by default
  or in CI. They run manually before each release tag and after each
  LiteLLM upgrade.
- Every row below is **not yet run: the test gateway has no pinnable model
  and no L1 aliases**.
- Each row records the upstream and the observed `x-litellm-version` as a
  fact about that run, never as a support claim: there is no
  supported-upstream matrix. When a row runs, transcribe its printed
  `[GW-n]` fact line into the row, replacing the not-yet-run note.
- The code-owned model table (`src/coding_agent/provider/config.py`) names
  the direct pins; the test gateway's L1 aliases name the pinnable gateway
  names once the test gateway provides them. An L1 alias is the gateway's
  own name for a deployment — the `model` value a gateway pin pins, reported
  back in `x-litellm-model-group`.
- L4 stays direct-only: no gateway row runs there.

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| LIM-17 | A request sent with the Pinned Model's code-owned output cap, asked for more output than the cap allows | The provider accepts the cap and stops at it; the response is an ordinary model response carrying usage | S5 | §11 | #282 |
| STEP-17 | The Provider Capability Assertion at startup includes the Pinned Model's output cap | The gating probe binds its tool unforced (`auto`) and sends a prompt asking for a call; the assertion succeeds with the cap set; a model outside the code-owned table refuses startup | S2 | §2.10, §4 | #282, #283 |
| L1-4b | The diagnostic forced probe is silently downgraded to `auto` | The model answers the contrary prompt with text instead of calling the probe tool; the report records `text-answer` for `tool-call-forced` and startup passes on the gating `auto` leg — the diagnostic never refuses by itself; a fake that drops `tool_choice` is enough to run this row | S2 | §4 | #340, #474 |
| GW-1 | A successful Provider Capability Assertion against the real gateway | The gating `auto` probe calls the probe tool under the pinned effort — the reported effort equals the pin, or the invalid effort is refused where nothing is reported — and the forced probe is recorded as a diagnostic; the upstream and `x-litellm-version` are recorded. **Not yet run: the test gateway has no pinnable model and no L1 aliases.** | S2 | §4 | #348, #474 |
| GW-2 | A response whose `x-litellm-model-group` equals the pinned name | The identity check passes: the group is the pinned name with no fallback or retry evidence; the upstream and `x-litellm-version` are recorded. **Not yet run: the test gateway has no pinnable model and no L1 aliases.** | S4 | §9.1 | #348 |
| GW-3 | A cheap two-turn tool loop against the real gateway | The assistant turn, including encrypted reasoning, is carried back verbatim in the second request; both legs send the per-request suppression. **Not yet run: the test gateway has no pinnable model and no L1 aliases.** | S4 | §9.1 | #348 |
| GW-4 | A provoked gateway retry while `num_retries: 0` is sent | The identity evidence shows no retry happened; the recorded wire bodies show the suppression was sent. **Not yet run: the test gateway has no pinnable model and no L1 aliases.** | S4 | §9.1 | #348 |
| GW-5 | A provoked fallback while `disable_fallbacks: true` is sent | The identity evidence shows no fallback happened; the recorded wire body shows the suppression was sent. **Not yet run: the test gateway has no pinnable model and no L1 aliases.** | S4 | §9.1 | #348 |

## L2: Language and profile

Runs once per supported language repository.

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| OP-1 | `check-readiness` on a repository with a valid Project Profile and its toolchain | `ready`; the bootstrap ran; the facts name toolchain and services | S7a | §10.2 | #285 |
| OP-2 | `check-readiness` with no profile, an invalid profile, and an unsupported environment (toolchain outside the matrix, unknown `schema`, unreachable service) | `not-ready` each time, with a fact naming what is missing or wrong; no model call | S7a | §10.2 | #285 |
| OP-3 | `check-readiness` whose `bootstrap` fails | `error` | S7a | §10.2 | #285 |
| OP-4 | `run-validation` on a green and on a red tree | `passed` / `failed`, with Validation Evidence bound to the tree's revision identity | S7a | §10.3, §13.4 | #280, #285 |

## L3: Behaviour scenarios

### Configuration and validation (`CFG-`)

Table-driven: one test runs every fixture in `tests/fixtures/workflows/invalid/` (moved from the prototype in S1) and asserts its `# expect:` message, and one asserts that `examples/workflows.yaml` is valid.

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| CFG-1 | A duplicate key | Refused: duplicate key | S1 | §2.7 | #281, #284 |
| CFG-2 | An unknown field (`max-execution`) | Refused: unsupported field | S1 | §2.7 | #281, #284 |
| CFG-3 | `start` names no step | Refused: not a step id | S1 | §3 | #281 |
| CFG-4 | A Route to an unknown target | Refused: unknown target | S1 | §3 | #281 |
| CFG-5 | A Route key outside the step's result set | Refused: not a possible result | S1 | §3 | #281 |
| CFG-6 | A declared business result left unrouted | Refused: result is not routed | S1 | §3 | #281 |
| CFG-7 | A business result in `defaults.routes` | Refused: defaults may route only runtime-reserved results | S1 | §3 | #281 |
| CFG-8 | `requirement-unmet` routed on an operation without `with.requires` | Refused: not a possible result | S1 | §3 | #281 |
| CFG-9 | `stale-head` routed on an operation that cannot produce it | Refused: not a possible result | S1 | §3 | #281, #286 |
| CFG-10 | A list of Route targets (fan-out) | Refused: exactly one target | S1 | §3 | #281 |
| CFG-11 | A per-step `model` | Refused with the targeted message | S1 | §3 | #280 |
| CFG-12 | A condition or expression on a step | Refused: conditions/expressions are not supported | S1 | §3 | #281 |
| CFG-13 | A wildcard Route | Refused: no wildcard | S1 | §3 | #281 |
| CFG-14 | A step unreachable from `start` | Refused: unreachable | S1 | §3 | #281 |
| CFG-15 | `limit-exceeded` Routes forming a cycle | Refused; the message names the cycle | S1 | §3 | #281 |
| CFG-16 | A reserved result routed directly to `{end: completed}` | Refused | S1 | §3 | #281, #283 |
| CFG-17 | A reserved result routed directly to `{end: blocked}` | Refused | S1 | §3 | #281, #283 |
| CFG-18 | An unknown end category | Refused | S1 | §3 | #283 |
| CFG-19 | A runtime-only Terminal Outcome as a Workflow End | Refused | S1 | §3 | #281, #283 |
| CFG-20 | A required input not proven on every path | Refused: not proven | S1 | §3 | #281 |
| CFG-21 | `limits` on an `operation` step | Refused | S1 | §3 | #282 |
| CFG-22 | A Reserved Step whose allowance lacks a meter | Refused: declares all four meters | S1 | §3 | #282 |
| CFG-23 | Reserved allowances reaching the Attempt Ceiling | Refused: must stay below the Attempt Ceiling | S1 | §3 | #282 |
| CFG-24 | A Step Allowance larger than the Work Pool | Refused: exceeds the Work Pool | S1 | §3 | #282 |
| CFG-25 | `publish-review` in an `issue` Workflow | Refused: available only in `pull-request` Workflows | S1 | §3 | #286 |
| CFG-26 | `open-pull-request` in a `pull-request` Workflow | Refused: available only in `issue` Workflows | S1 | §3 | #286 |
| CFG-27 | A GitHub tool requested for the model | Refused: unknown tool group | S1 | §3 | #280 |
| CFG-28 | An always-present tool declared | Refused: always present | S1 | §3 | #280 |
| CFG-29 | A publication body from a non-`document` field | Refused | S1 | §3 | #280, #284 |
| CFG-30 | An expression in a reference position | Refused: not a reference | S1 | §3 | #284 |
| CFG-31 | A reserved result declared as a model result | Refused | S1 | §3 | #280 |
| CFG-32 | An anchor or alias | Refused | S1 | §2.7 | #284 |
| CFG-33 | End labels for an unknown Terminal Outcome | Refused | S1 | §3 | #283, #284 |
| CFG-34 | A facts-mode `post-comment` | Refused: there is no facts-mode comment | S1 | §3 | #284 |
| CFG-35 | A pull-request title from the payload | Refused: fixed runtime template | S1 | §3 | #284 |
| CFG-36 | `examples/workflows.yaml`, both Workflows | Valid; CI validates it on every change | S1 | §2, §3 | #285 |
| CFG-37 | A Reserved Step reading the required `process.facts`, reached only through `process`'s `limit-exceeded` Route, including its Execution Ceiling refusal | Valid: a refusal edge implies the refused step has run | S1 | §3 | #284 |
| CFG-38 | `agent config validate` on a valid and on an invalid file | Offline, no network call; prints environment-variable names, never values; an invalid file exits non-zero naming the YAML path of every fault; an unknown or missing `--workflow` lists the ids | S1 | §2.9 | #285 |
| CFG-39 | An inline secret; a prompt path escaping the configuration directory; a skill outside the Skill Bundle | Each refused at startup | S1 | §2.8 | #279 |
| CFG-40 | The compiled graph of each example Workflow | One node per step; `add_edge(START, start)` is the only plain edge; exactly one conditional edge per step whose keys are the step's results after defaults; one end node per used category; no `Send`, `Command(goto)` or `interrupt`; `checkpointer=None`; `recursion_limit` derived from the sum of Execution Ceilings | S3 | §8.5 | #281 |
| CFG-41 | Open an Attempt, then restart with an edited configuration file | The Attempt's Effective Configuration (compiled Workflow, prompt bytes, statically named skill texts, Skill Bundle identity, Pinned Model with prices, context window and output cap, `worker` settings) and its one digest are unchanged; recovery uses only pinned values | S2 | §2.10 | #283 |
| CFG-42 | Startup with an unfinished Attempt whose pinned record is missing or unreadable | Startup refused | S2 | §2.10, §16 | #283 |
| CFG-43 | An end label equal to its own Workflow's Selection Label; an end label equal to another Workflow's Selection Label in the same file | Refused each time: the Worker never applies a Selection Label | S1 | §3 | #288 |
| CFG-44 | `outcomes.canceled` | Refused: `canceled` is not a Terminal Outcome of the first release | S1 | §3, §15.1 | #288 |
| CFG-45 | A file with no `worker` block and a Workflow with no `max-parallel-subagents`; the same file with explicit values | Valid; the defaults are a 60 s poll interval, a 30 s shutdown grace and 2 parallel Sub-agents; explicit values are used as given | S1 | §2.1, §2.2 | #288 |
| CFG-46 | `max-parallel-subagents` of `0`, `-1`, `1.5` and `"2"` | Each refused | S1 | §3 | #288 |
| CFG-47 | `read-ci-status`, `input.ci-status` and `ci` in an `issue` Workflow; `ci.exclude` with a bad shape; a startup with `read-ci-status` / `ci-status` and a 403 on the Actions or commit-status read | Each refused at `config validate` (issue Workflows: deferred, not defined); the 403 is a Startup Refusal naming `Actions: read` / `Commit statuses: read`; no probe without the surface | S1 | §3, §4.1, §18 | #767 |
| CFG-48 | `ci-resume` in an `issue` Workflow; a missing or non-positive `max-resumes`; a missing `label`; a Resume Label equal to a Selection, end, Pickup, Relay or other Resume Label, or to an own filter label; an `entry` that is missing or not a `read-ci-status` or `read-base-conflict` step; no `read-ci-status` step routing `pending` or `none` directly to `{end: unfinished}` | Each refused at `config validate`, naming the offending key | S1 | §3 | #770 |
| CFG-49 | A `ci-resume` `entry` naming a `read-base-conflict` step of the same Workflow; `read-base-conflict` in an `issue` Workflow | The first validates; the second is refused at `config validate`, naming the offending key | S1 | §3 | #794 |
| CFG-50 | A `pull-request` Workflow relaying to a `pull-request` Workflow; a `pull-request` Workflow relaying to an `issue` Workflow; a self-Relay or a Relay cycle through pull-request Workflows; a Relay target without `input.relay-label`; every Relay Label collision on a pull-request Relay; `relay` on `unfinished` in a Workflow with CI Resume enabled | The first validates; each refusal refuses at `config validate`, naming the offending key (the cycle names the cycle) | S1 | §3, §22 | #893 |
| CFG-52 | A Relay cycle between `pull-request` Workflows with one bounded edge (`relay: {to: rework, max-rounds: 2}`); the same cycle unbounded; a bounded cycle through an `issue` Workflow; a bounded self-Relay; a non-positive or non-integer `max-rounds`; an unknown key in the `relay` mapping | The bounded cycle validates (and `agent config graph` renders it); each refusal refuses at `config validate`, naming the cycle and the missing `max-rounds` key, or the offending key | S1 | §3, §22 | #894 |
| CFG-53 | A `pull-request` sender declaring `relay: {to: rework, note: review.rejected.findings}` where the document is proven on every path to `blocked`; the same note reachable by another Route to `blocked`; a `note` naming facts or a non-`document` field; a `note` on an `issue` sender; `{optional: relay.note}` required, in an `issue` Workflow, without `input.relay-label`, or as an operation `with.body`; a step id `relay` | The proven note validates and rides the pinned Effective Configuration; each refusal refuses at `config validate` naming `outcomes.<outcome>.relay.note` (or the offending input/body/step path) | S1 | §2.5, §3, §22 | #895 |
| CFG-54 | On the GitLab-only pairing (tracker omitted or `{kind: gitlab}`): a `pull-request` Workflow declaring `input.relay-label` with an `issue` Workflow relaying to it; `outcomes.<x>.relay` declared on a `pull-request` Workflow; the same `issue` -> `pull-request` Relay on the Jira/GitLab pairing | The first validates; the second is refused at `config validate` naming `workflows.<id>.outcomes.<x>.relay`; the Jira/GitLab fault set is unchanged (`pull-request` input refusal, no new relay-path faults) | S1 | §2.11, §3, §22 | #997 |
| CFG-51 | `input.linked-issue` on a `pull-request` Workflow's agent step in the required form; in an `issue` Workflow; as an operation `with.body` reference (required and optional forms); the optional form on a `pull-request` agent step | The optional form on a pull-request agent step validates; each refusal refuses at `config validate`, naming the offending reference | S1 | §2.5, §3 | #896 |

### Workflow Steps (`STEP-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| STEP-1 | Two `agent` steps in sequence | The second opens a new conversation with no message history from the first; the workspace carries over | S4 | §9.1 | #280 |
| STEP-2 | An `agent` step with ordered `skill:` and `prompt:` instructions | Activated by the runtime at conversation open in the declared order, verbatim; the whole pinned Skill Bundle stays activatable on demand; instructions grant no tool | S4 | §9.3 | #280 |
| STEP-3 | An `agent` step declaring only `workspace-read` | Only that group's tools plus the always-present report, skill-activation and capped-result-reader tools are bound; no GitHub tool exists in any group | S4 | §9.4 | #280 |
| STEP-4 | The opening frame of an `agent` step | The Pinned Prefix is the generic Attempt Header, the input framed as data, the declared inputs and the Step Result contract; no Acceptance Criteria or Seam Set is enumerated | S4 | §9.2 | #280, #285 |
| STEP-5 | A report naming an undeclared result, then one whose payload violates its schema | Each returns to the model as a tool error; after the bounded number of corrections the Step Execution ends `error` | S4 | §9.5 | #280 |
| STEP-6 | A response with no report, repeated | Bounded correction, then `error` | S4 | §9.5 | #280, #282 |
| STEP-7 | A `done` report whose `evidence-ref` names a test that did not run through `tests`, or failed, or ran on an earlier tree | The report is malformed; corrected or ends `error` | S4 | §9.5 | #280 |
| STEP-8 | A report with a `document` field | One named, immutable, redacted Step Artifact is stored outside the Target Repository tree | S4 | §9.6 | #280 |
| STEP-9 | A Step Execution ending `error` or `limit-exceeded` | No Step Result and no Step Artifact; Transcript, evidence, footprint and usage kept; the workspace is not rolled back | S4 | §9.6 | #280 |
| STEP-10 | A step entered three times | Step Executions numbered 1, 2, 3; each one's result, artifacts, facts and usage immutable once ended | S3 | §9.1, §13.2 | #280 |
| STEP-11 | Inputs reading a step that ran twice; an optional input whose step never ran; a required input missing at run time | The latest Step Execution is read; the optional input is absent; the missing required input ends the consumer `error` without a model call | S4 | §9.7 | #280, #281 |
| STEP-12 | A `<step>.facts` input after that step ended `limit-exceeded` | The Execution Summary exists: changed files, commands and results, revision-bound evidence, the limit crossed, the spend; redacted; within the code-owned cap; no Transcript or message content | S4 | §9.7 | #282 |
| STEP-13 | An `agent` step with `subagents` spawning a group after activating `code-review` | Sub-agents run with their fixed read-only tools; their spend counts to the step and the Attempt; no Review is attributed and no commit, push or gate follows from the activation | S4 | §9.8 | #279, #280 |
| STEP-14 | A main-conversation request whose Conversation Context would exceed the Usable Threshold | The request is not sent; the Step Execution ends `limit-exceeded` with `{"scope": "step", "reason": "context-threshold"}` and is routed by the Workflow; no fresh conversation opens inside the Step Execution | S4 | §9.9 | ADR 0033 |
| STEP-15 | Evidence recorded on a clean tree and on a dirty one | Each record carries the tree identity: the commit when clean, otherwise the digest over tracked plus non-ignored untracked files | S7a | §13.4 | #280 |
| STEP-16 | Every request of an Attempt, including Sub-agents | All use the one Pinned Model; there is no fallback | S4 | §9.1 | #280 |
| STEP-18 | A Step Execution whose model raises a non-retryable `ModelError`, and one whose retryable error fails all three tries | Each Step Execution ends `error` and is routed by the Workflow; the detail names the provider error class and status (redacted); each failed hold settles `charged` at its worst case; the Worker goes on | S4 | §9.6 | #570 (baseline for #563) |
| STEP-19 | A Sub-agent whose model raises a non-retryable `ModelError`, and one raising `ContextOverflowError` | The first ends `no-report` / `provider-failure` with the redacted provider error class and status in `subagent_ended`; the second ends `no-report` / `context-window`; the caller continues and the Worker goes on | S4 | §9.8 | #570 (baseline for #563) |

### Routing and the graph (`ROUTE-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| ROUTE-1 | A Workflow whose YAML lists `start` last | Execution begins at `start`; step order in YAML is meaningless | S3 | §8.1 | #281 |
| ROUTE-2 | A step with its own `error` Route and a default `error` Route | The step's Route is taken | S3 | §8.1 | #281 |
| ROUTE-3 | A Route into a step at its Execution Ceiling | No Step Execution is created and the sequence does not advance; an `execution-ceiling` transition fact is recorded; routing follows that step's `limit-exceeded` Route | S3 | §8.3 | #281 |
| ROUTE-4 | A Workflow End reached | The fact "ended at end X after result R of step S" is recorded, and the Terminal Outcome is X | S3 | §8.2 | #281, #283 |
| ROUTE-5 | A runtime defect returns a result outside the step's path map; separately, a `GraphRecursionError` | Neither is routed through `error`; the Attempt ends `internal-failure` | S3 | §8.4 | #281 |
| ROUTE-6 | Trace: *implement / Happy path* | `preflight#1=ready, process#1=done, validate#1=passed, self-review#1=approved, push#1=pushed, open-pr#1=opened`; writes: push, pull request; `completed` | S3 | §8 | #284 |
| ROUTE-7 | Trace: *implement / Validation keeps failing* | `process` and `validate` alternate three times; the fourth `process` entry is refused; `ai-handoff#1=handoff, handoff-push#1=pushed` publishes the AI-assisted Round Handoff; `unfinished` | S3 | §8.3 | #284 |
| ROUTE-8 | Trace: *implement / Self-review never approves* | The third `self-review` entry is refused; its default `limit-exceeded` Route runs `hard-handoff#1=pushed`; `unfinished` | S3 | §8.3 | #284 |
| ROUTE-9 | Trace: *implement / Model says blocked* | `process#1=blocked, explain-blocked#1=posted`; one comment written; `blocked` | S3 | §8 | #284 |
| ROUTE-10 | Trace: *review / Happy path* | `review#1=reviewed, publish#1=published`; one review written; `completed` | S3 | §8 | #284 |
| ROUTE-11 | Trace: *review / Publish retried* | `publish#1=error, publish#2=error`; the retry is a Route bounded by `max-executions: 2`; `failed` | S3 | §8.3 | #281, #284 |

### Limits (`LIM-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| LIM-1 | Spend in each of the four meters | Cost, effective tokens (cache reads excluded), tool calls and wall clock are metered per step and per Attempt; there is no request counter | S5 | §11.1 | #282 |
| LIM-2 | `process ⇄ validate` looping three times under a 12 USD Step Allowance | All `process` Step Executions draw on one allowance; exhausting it routes `limit-exceeded` to `ai-handoff` | S5 | §11.2 | #282 |
| LIM-3 | The Work Pool exhausted during `process` | `process` ends `limit-exceeded`; `ai-handoff` runs on its intact reserve | S5 | §11.3 | #282 |
| LIM-4 | The reserve exhausted during `ai-handoff` | `ai-handoff` ends `limit-exceeded`; the Hard Handoff runs with no model | S5 | §11.3 | #282 |
| LIM-5 | A Reserved Step running while the Work Pool still has headroom | It draws only on its own allowance; a re-entry gets only what remains | S5 | §11.3 | #282 |
| LIM-6 | A request whose worst-case bound exceeds the remaining allowance, pool, reserve or ceiling | The request is not sent; the Step Execution ends `limit-exceeded` with moment `before-request` | S5 | §11.4 | #282 |
| LIM-7 | Two concurrent Sub-agents whose requests each fit the headroom alone but not together | The second is not admitted: the first's hold is in force while it is in flight | S5 | §11.4 | #282 |
| LIM-8 | A failed request with no usage metadata; a crash with an admission hold open | Each is charged its admitted worst case | S5 | §11.4, §13.2 | #282, #283 |
| LIM-9 | A tool call beyond the tool-call limit | Counted when requested; not executed; the Step Execution ends `limit-exceeded` with moment `tool-call` | S5 | §11.5 | #282 |
| LIM-10 | A command or model request running into the remaining time | Its timeout is min(code-owned timeout, remaining step/pool/reserve time); on expiry the process group is killed or the request abandoned and charged | S5 | §11.5 | #282 |
| LIM-11 | The Attempt Ceiling exhausted mid-Workflow | No further model request or tool call; `agent` steps are refused `limit-exceeded`; `operation` steps still run under their own timeouts, so the Hard Handoff runs | S5 | §11.6 | #282 |
| LIM-12 | Several limits crossed at once | The fact records scope, every dimension crossed, limit, spend and moment; the primary reason follows the precedence process interruption > Attempt Ceiling > Work Pool / reserve > Step Allowance > Execution Ceiling | S5 | §11.7 | #282 |
| LIM-13 | Sub-agent spend and provider retries | Counted against the calling step and the Attempt | S5 | §11.2 | #282 |
| LIM-14 | Trace: *implement / Process over budget* | `process#1=limit-exceeded, ai-handoff#1=limit-exceeded, hard-handoff#1=pushed`; `unfinished` | S5 | §11.3 | #284 |
| LIM-15 | Trace: *review / Review over budget* | `review#1=limit-exceeded, ai-handoff#1=partial, handoff-comment#1=posted`; `unfinished` | S5 | §11.3 | #284 |
| LIM-16 | Wall clock with a Reserved Step | Non-reserved model work stops at the Attempt deadline minus the reserved minutes; Attempt wall clock runs from opening and includes operation time, and bars model work, not cleanup | S5 | §11.3, §11.6 | #282 |

### Inputs and Claim (`INP-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| INP-1 | Existing-PR review: a `review` Workflow (`pull-request`, `agent:review`) claims an open same-repository pull request | The read-back pins the Input Head and the merge-base Base Revision; the review step runs; `publish-review` publishes against the Input Head; at the end the label is removed and the assignment released | S6 | §5, §6, §7 | #286 scenario 1 |
| INP-2 | Second scenario on the same PR: `fixup` (`agent:fixup`) labelled while `review` holds the pull request | `fixup` skips it while the `review` Claim is in force, claims it after release; its compare-and-swap push advances the Input Head without Drift | S6 | §6, §7 | #286 scenario 2 |
| INP-3 | Foreign push during an Attempt; a foreign push between the Gate and the write | The first ends the Attempt `drift` at the next Gate; the second yields a routable `stale-head` from `publish-review` or `commit-and-push` | S6 | §7 | #286 scenario 3 |
| INP-4 | Issue-to-PR implementation | An `implement` Workflow opens a pull request, which stays eligible for `review`; with `skip-open-agent-pr` the implementation Workflow skips the issue while its agent pull request is open | S6 | §5 | #286 scenario 4 |
| INP-5 | Two Workers sharing one Agent Identity claim the same input | The lowest Claim Comment id wins; the loser deletes its comment and does not remove the assignment | S6 | §6 | #286 scenario 5 |
| INP-6 | A label applied by a bot; label removal, closure or merge during an Attempt | Refused at Claim; each later event is a withdrawal, including at the Gate before a write. A label applied by the Agent Identity depends on the identity mode (INP-19, INP-20) | S6 | §6, §7 | #286 scenario 6, #288 |
| INP-7 | An issue body edited during an Attempt; a crash between assignment and the ledger write | The edit ends the Attempt `drift`; the crash is recovered from the recorded Claim intent and the assignment released | S6 | §7, §16 | #286 scenario 7 |
| INP-8 | A fork pull request labelled for review | Never eligible | S6 | §5 | #286 scenario 8 |
| INP-9 | Candidates failing each mandatory guard: closed, label absent, any assignee, an open native blocker | Each excluded; selection writes nothing | S6 | §5.2 | #286 |
| INP-10 | `require-all`, `require-any`, `exclude` and `drafts` filters | Filters narrow, never authorise; drafts excluded by default | S6 | §5.3 | #286 |
| INP-11 | An open pull request merely containing an Attempt-Marker substring, by another author | Does not exclude the issue under `skip-open-agent-pr`: only the Agent Identity's open pull request with this Workflow's marker for that issue does; another Workflow's marker never does (#717) | S6 | §5.3 | #286 |
| INP-12 | Several eligible inputs; `next issue N` | Ordered `(created_at, number)` ascending; the priority command passes the same guards | S6 | §5.4 | #286 |
| INP-13 | Two Attempts of `implement` and one of `review` on input 42 | Ids `implement#42/1`, `implement#42/2`, `review#42/1`; the Workflow id appears in the marker, the commit trailer and the issue Attempt branch `agent/implement/42/<n>-<slug>` | S6 | §6.3 | #286 |
| INP-14 | Claim of an issue whose body changes between listing and read-back | The Fingerprint is the read-back's title and body; the workspace is checked out exactly at the Base Revision pinned at Claim | S6 | §7.1 | #286 |
| INP-15 | The Attempt facts given to a step | Attempt id, Workflow id, input type and number, title and body as data, Base Revision, current revision, and for pull requests base branch, head branch and Input Head; no comments, reviews, labels or author; CI Status only as `read-ci-status` facts (INP-22) | S6 | §7.4 | #286 |
| INP-16 | Trace: *implement / Issue edited mid-run* | `preflight#1=ready, process#1=done`, then `drift`; no writes besides finalisation | S6 | §7.3 | #284 |
| INP-17 | Trace: *review / Foreign push* | `review#1=reviewed`, then `drift` | S6 | §7.3 | #284 |
| INP-18 | New commits on the base branch during an Attempt | Not Drift; disclosed only | S6 | §7.3 | #286 |
| INP-19 | Shared identity (the Agent Identity's id equals the Target Repository owner's): the Selection Label last applied by the Agent Identity, and by a `Bot`-type account | The first is accepted as the owner's authorisation; the second is refused at Claim; the Attempt records the actor, the time and the mode `shared-identity`; no YAML key selects the mode | S6 | §5.1, §18 | #288 |
| INP-20 | Dedicated identity (the ids differ): the Selection Label last applied by the Agent Identity, by a `Bot`-type account, and by a human | The first two are refused at Claim; the human's is accepted; the actor and time are recorded | S6 | §5.1, §18 | #286, #288 |
| INP-21 | The Attempt facts given to a pull-request step, and to an issue step | The pull-request facts carry the pinned Base Tip alongside the base branch, head branch and Input Head; the issue facts carry no Base Tip | S6 | §7.4 | #636 |
| INP-22 | The `ci-status` selection filter and the Claim read-back | A candidate is eligible only when the CI Status of its Input Head is in `input.ci-status`; the filter and `read-ci-status` share `ci.exclude`; a CI change during an Attempt is not Drift; a failed read excludes fail-closed at selection and releases the Claim at the read-back | S6 | §5.3, §6.2, §7.3 | #767 |
| INP-23 | An opted-in pull-request Attempt that pushes, then reads `pending` (and, separately, `none`) and routes to `{end: unfinished}`; the same ending without a push; an `unfinished` ending reached from another step | Only the first makes a Resume Offer: the terminal comment carries the `ci-resume-record v1` record (source Attempt, Workflow, pull request, published head SHA, Resume Label, originating human authorisation, `used/limit`) and the Resume Label replaces the configured `unfinished` end labels; the others keep the configured labels and consume the Selection Label | S6 | §15.3, §23 | #770 |
| INP-24 | A pull request with a trusted offer whose head CI is `pending`, then `none`, then `red`, then `green`; the same pull request also carrying the Selection Label while CI is `pending` | `pending` and `none` are skipped untouched with a diagnostic event and no write; `red` and `green` are claimed as a CI Resume ahead of the Selection lane, entering at `ci-resume.entry` with the carried authorisation as its selection actor and `input.ci-status` not applied; while `pending`, intake falls through to the Selection lane, whose terminal comment supersedes the offer and whose end removes the Resume Label | S6 | §5.2, §6.2, §23 | #770 |
| INP-25 | A Resume Label applied by a human with no record; a record not authored by the Agent Identity, or superseded by a newer terminal comment of another Workflow; a head pushed by someone else after the offer; a Workflow that no longer declares `ci-resume`; a series at its limit; a Resume Label removed during a CI Resume | Diagnosed before model work with no Claim and no write as `resume-replaced` (the first four), `resume-undeclared` and `resume-exhausted`, the label left in place; removing the Resume Label mid-Attempt is a withdrawal | S6 | §7.3, §23 | #770 |
| INP-26 | A trusted offer whose head CI is `pending` and whose pull request is `dirty`; the same with `unknown` mergeability; the same with the conflict read failing; a `green` head with a clean base; a `green` head that is also `dirty` | The `dirty` heads are claimed as a CI Resume ahead of the Selection lane with `resume_reason` `base-conflict` (winning over `ci-settled`), entering at `ci-resume.entry`; `unknown` and the failed read are skipped untouched with no write; the `green`-only head is claimed with `ci-settled` | S6 | §10.11, §23 | #794 |
| INP-27 | A trusted v2 Relay record from a `pull-request` Workflow on its input pull request: a human-applied Relay Label with no record; a forged, mismatched or superseded record; a live head differing from the recorded head; a head failing the receiver's `input.ci-status`, `drafts` or label filters; a Relay the receiver's configuration does not declare | The valid record is claimed ahead of the Selection Label, pinning the originating human authorisation even through `issue` -> `pull-request` -> `pull-request` and a CI Resume claim; every other case is diagnosed before model work with no Claim and no write as `relay-replaced` (or `relay-undeclared`), the CI and filter cases waiting silently, the label left in place; `queue list` and the Probe report the relayed pull request eligible exactly when the sweep would claim it | S6 | §5.2, §22 | #893 |
| INP-28 | A `pull-request` Workflow declaring `{optional: input.linked-issue}`: the Relay record names the source issue; an Agent-Identity pull request carries a marker naming an `issue` Workflow's Attempt; a marker pasted into a human's pull request; the Code Host reports no, several, or another-repository closing references; the selected number is unreadable or is a pull request; the issue is edited after Claim; a Workflow that does not declare the input | The issue is read once at the Claim read-back, pinned and archived outside the Fingerprint, and framed only to declaring steps as data (redacted, size-capped with a visible marker); the Relay source wins, then the trusted marker, then the single same-repository closing reference; every other case pins the input absent with its reason (`none`, `several`, `another-repository`, `unreadable`, `not-an-issue`) without failing the Claim; a later edit is neither seen nor Drift; an undeclared Workflow makes no extra read and its records are unchanged | S6 | §7.2, §7.4 | #896 |
| INP-29 | A Relay record taking a declared bounded edge: with its `used/limit` counter; missing the counter; malformed or over-limit; the counter absent in a record taking an unbounded edge into the same cycle | The counterexample cases authorise nothing (`relay-replaced`, no Claim, no write); the counted record is claimed ahead of the Selection Label pinning the counters; the first unbounded Relay into the cycle stays valid because absence means the edge was not taken in this series | S6 | §5.2, §22 | #894 |
| INP-30 | A trusted Relay record carrying a note (including a note containing a line that would close the record block); the same Relay claimed after the sender's comment is edited; a Relay record without a note | The receiver's Claim pins the exact note text (bounded and redacted, truncation marked as for a Round Handoff note) and a later edit changes nothing; a Relay without a note pins none, and `{optional: relay.note}` resolves absent for a Selection, a CI Resume and that Relay | S6 | §2.5, §7.4, §22 | #895 |
| INP-31 | On GitLab-only, an `issue` sender relaying its delivery merge request to a `pull-request` receiver, where issue and merge request share a number; a forged, mismatched (marker number naming the other object), superseded or human-label-only record; the relayed head's CI green or pending under `ci-status: [red, none]` | The record, Relay Label and Claim land on the merge request (other labels intact), never the issue; a forged, mismatched, superseded or human-labelled case claims nothing, writes nothing and leaves the label; green/pending waits untouched with its label, red/none claims with the originating authorisation pinned; `queue list` shows the merge request eligible exactly when the sweep would claim it | S6 | §2.11, §22 | #997 |

### Runtime Operations (`OP-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| OP-5 | `commit-and-push` with changes and with none (issue Workflow) | `pushed` with the revision / `no-changes`; fast-forward only, never forced | S7a | §10.4 | #280 |
| OP-6 | `commit-and-push` to a pull-request head whose remote head equals the Input Head, and one where it moved | Compare-and-swap push lands and advances the Input Head / `stale-head`, nothing forced | S7a | §10.4 | #286 |
| OP-7 | `open-pull-request` | Opened from the pushed revision, title from the fixed runtime template over the Target Issue title, body from the named `document` field, draft per `with.draft`; an existing one is `already-open` | S7b | §10.5 | #280, #284 |
| OP-8 | `publish-review` | Published through the GitHub review API as a COMMENT event against the current Input Head, body from the named `document` field; a moved head yields `stale-head` | S7b | §10.6 | #280, #285 |
| OP-9 | `post-comment` on an issue and on a pull request | One comment on the input, body from the named `document` field | S7b | §10.7 | #284 |
| OP-10 | A publication with `requires: [run-validation: passed]` when validation passed only on an earlier tree, or only on the base tree | `requirement-unmet` before any write | S7b | §10.1 | #280, #285 |
| OP-21 | `run-validation` passes on a dirty tree, then `commit-and-push` commits exactly that tree; a publication with `requires: [run-validation: passed]` on the new commit | The new commit inherits the dirty tree's result, so `requires` holds; a workspace change after validation means no inheritance and `requirement-unmet` | S7a/S7b | §10.4 | #444 |
| OP-11 | An operation placed anywhere in the graph after a withdrawal or without an active Claim | Not performed; the precondition holds regardless of graph placement | S7b | §10.1 | #280 |
| OP-12 | Trace: *review / Head moved at write time* | `publish#1=stale-head`; the review is `not-performed (stale-head)`; `failed` | S7b | §10.6 | #284 |
| OP-13 | A single refused permission on a write; a push touching `.github/workflows/` | The operation ends `error`, routed by the Workflow | S7a | §10.4, §14.4 | #283 |
| OP-14 | The fake-GitHub contract suite for the Claim Comment, review, comment and lookup by Effect Intent key | Passes against the fake and against the sandbox repository | S6, S7b | §14 | #285 |
| OP-17 | `open-pull-request` with `with.draft: false` (the default) and with `with.draft: true` | The ready pull request carries `Closes #<issue>`; the draft carries `Part of #<issue>` and no closing keyword | S7b | §10.5 | #288 |
| OP-18 | A pull request, a review and a `post-comment` comment | Each body is the `document` verbatim, then the provenance footer (Attempt id, Workflow id, publishing step id, Effective Configuration digest, and the Base Revision / the reviewed Input Head / no revision) and the Attempt Marker; the runtime adds no validation evidence | S7b | §14.4 | #288 |
| OP-19 | A `document` that would make a body exceed GitHub's limit | Only the `document` is truncated, with an explicit truncation marker and a pointer to the Step Artifact; the closing keyword, footer and marker are intact; the rendered body is recorded with its Effect Intent and recovery publishes it unchanged | S7b, S8 | §14.4 | #288 |
| OP-20 | A model-authored `document` containing `Closes #<n>` | Published verbatim; the runtime does not rewrite it | S7b | §14.4 | #288 |
| OP-22 | `update-from-base` on a pull-request Attempt: a cleanly merging base, a conflicting base, an already-merged base, a second call with a pending parent, and base-branch commits made after Claim; the same operation in an `issue` Workflow | `merged` with the merged content uncommitted in the working tree / `conflicted` with conflict markers and the conflicted paths in the result's facts / `up-to-date` with nothing changed / `error` ("merge already pending") / only the pinned Base Tip is ever merged, never the branch's current tip; no external write in any case; refused at `config validate` in an `issue` Workflow | S7a | §10.8 | #636 |
| OP-23 | A pull request conflicting with base-branch commits made after it branched: `update-from-base`, resolution by a step, then `commit-and-push` | `pushed`; the commit has exactly two parents (the old Input Head and the Base Tip), fast-forwards the remote head branch, and the merge base of the new head and the Base Tip is the Base Tip | S7a | §10.4, §10.8 | #636 |
| OP-24 | Merge-commit guards in `commit-and-push`: a tree differing from the automatic merge result outside the conflicted paths; an unresolved marker line; a `MERGE_HEAD` left by `shell` without `update-from-base`; a pending parent across a `stale-head` or `error` that creates no commit | Each of the first two ends `error` naming the paths, with no new result; the `MERGE_HEAD` commit has one parent and the merge state is cleared; the pending parent survives and is consumed by the next `commit-and-push` that creates a commit | S7a | §10.4 | #636 |
| OP-25 | A merge commit touching `.github/workflows/`: a base-branch change brought in by the merge, a hand edit, and a hand-resolved conflict in a workflows file | The brought-in base change is allowed; each hand edit ends `error`, routed by the Workflow | S7a | §10.4 | #636 |
| OP-26 | The change-versus-base reader after the merge commit lands; the Base Revision fact; a `requires: [run-validation: passed]` publication on the merge commit | The reader shows only the pull request's own changes against the Base Tip; the Base Revision fact still reports the Claim-time merge base; the merge commit inherits its tree's validation result through the tree-identity binding, so `requires` holds as before | S7a | §9.4, §10.4 | #636 |
| OP-27 | `enable-auto-merge` on an `issue` Attempt: a ready delivery pull request; "Allow auto-merge" off; a draft, closed or moved-head delivery pull request; an unknown `with.method`; with only a draft `open-pull-request` | `enabled` through its own Effect Intent and Receipt; `unavailable` with no Intent where the repository setting is off or the pull request is ineligible; `error` on operational failures; refused at `config validate` after a draft-only pull request | S7b | §10.9 | #761 |
| OP-28 | A crash between the `enable-auto-merge` Intent and its write (the write landed / absent / the head moved); a human-disabled auto-merge with a prior receipt | The landed write records its receipt with nothing written twice; the absent write is performed once; the moved head records `not-performed`; the reversal ends `already-enabled` and is never re-created | S8 | §10.9, §14.2 | #761 |
| OP-32 | `enable-auto-merge` on a `pull-request` Attempt: an agent-authored Input pull request at the published head; a human-authored Input pull request; a timeline `AUTO_MERGE_DISABLED_EVENT` by a non-Agent actor; a draft, closed, merged or moved-head Input pull request | `enabled` through its own Effect Intent and Receipt on the Input pull request; `unavailable` with no Intent for a human-authored, draft, closed or moved-head pull request; `already-enabled` for a merged pull request or a timeline reversal; allowed at `config validate` without an `open-pull-request` step | S7b | §10.9 | #782 |
| OP-33 | A crash between the Input `enable-auto-merge` Intent and its write (the write landed / absent / the head moved) | The landed write records its receipt with nothing written twice; the absent write is performed once; the moved head records `not-performed` | S8 | §10.9, §14.2 | #782 |
| OP-29 | `read-ci-status` classification: every check counts minus `ci.exclude`; only the Input Head; latest per `(workflow, job)` / `context`; `pending` outranks `red`; unknown states fail closed | `red` / `green` / `pending` / `none` plus `error`; an excluded failure is invisible | S7a | §10.10 | #767 |
| OP-30 | `read-ci-status` facts, caps and archive: per-check facts with tails only for failed Actions jobs (8k per job, 32k total, longest first); full logs in the Attempt Archive pinned by digest; `pending` facts still list failed checks; never evidence, never `requires`; no model call, no write, Gate before the read | Facts ride the opening request; oversized openings end `prefix-too-large` | S7a | §10.10 | #767 |
| OP-34 | `read-base-conflict` classification (`dirty` conflicts; absent judgements are `unknown`; anything else is `clear`); the operation on a `clear` / `unknown` / judged-other-head pull request; `read-base-conflict` in an `issue` Workflow; the GitHub adapter parsing | `conflicting` / `clear` / `unknown` plus `error`; a judged other head ends `error` and guesses nothing; the issue Workflow ends `error`; never evidence, never `requires`; no model call, no write, Gate before the read | S7a | §10.11 | #794 |

### Recording, effects and recovery (`REC-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| REC-1 | Any Step Execution | Its opening (step, sequence number, entry Route) is written before it starts; its end (result with payload, facts, usage, any `limit-exceeded` fact) is committed before the router selects a successor | S2, S3 | §13.2 | #283 |
| REC-2 | A Route taken, a refused entry, a Workflow End | Each recorded as a transition fact | S3 | §13.2 | #283 |
| REC-3 | A fresh ledger and one written by the MVP runtime | The ledger carries an explicit schema version; evolution is additive; the old runtime keeps working until S10 | S2 | §13.1 | #283, #285 |
| REC-4 | Every external write kind: push, pull request, review, comment, label, assignment, Claim Comment | Each has an Effect Intent keyed `(Attempt id, step, Step Execution number, write ordinal)` with the rendered payload and expected target state, written after the Gate immediately before the write, and an Effect Receipt; the key travels in the write's Attempt Marker | S2, S7b | §14.1 | #283 |
| REC-5 | Crash between an Effect Intent and its write; the write landed | Restart finds it remotely by key and records the receipt; nothing is written twice | S8 | §14.2 | #283 |
| REC-6 | Crash between an Effect Intent and its write; the write is absent | Restart re-checks the factual preconditions; if they hold the write is performed once, otherwise recorded `not-performed` with its reason | S8 | §14.2 | #283 |
| REC-7 | Crashes injected before an intent, and after a write before its receipt | Before: no write is attempted at restart. After: the receipt is recovered by lookup | S8 | §14.2 | #285 |
| REC-8 | A human-closed own pull request found at restart | Never re-created; reported | S8 | §14.2 | #283 |
| REC-9 | Drift after a pull request opened | The pull request is kept and listed in the terminal comment | S8 | §14.3 | #283 |
| REC-10 | An unconfirmed Claim found at restart | Own Claim Comment deleted by key; assignment removed if no other Claim is in force; record `released`; no Terminal Outcome, no terminal comment | S8 | §16.2 | #283 |
| REC-11 | Startup on a state volume holding a legacy Attempt that is neither `finished` nor `released` | Halt, telling the operator to drain it with the last pre-change release; nothing deleted. Active only from S10 | S10 | §16.4 | #283, #285 |
| REC-12 | Restart with a Step Execution left open by a process loss | It is closed as interrupted by process loss (a runtime fact, never routed); no Workflow Step runs; the Attempt ends `interrupted`, or `withdrawn` if the input was withdrawn meanwhile | S8 | §16.1 | #283 |
| REC-13 | Any ending | The Terminal Outcome, rendered terminal comment and terminal-write list are recorded once and immutably before the terminal writes; a second record is refused | S8 | §15.2 | #283 |
| REC-14 | Terminal writes | Exactly one terminal comment from the fixed template (Attempt id, Terminal Outcome, ending step, Step Result and Workflow End, limit fact, landed and `not-performed` effects, uncommitted-file count), posted even on a closed or merged input; Selection Label removed; the Workflow's end labels for that outcome applied; assignment removed when no other Claim is in force | S8 | §15.3 | #283 |
| REC-15 | An Attempt that opened a pull request and then ends `failed` | Nothing landed is reverted: no close, no draft conversion, no branch deletion, no removal of reviews or comments | S8 | §14.3 | #283 |
| REC-16 | A runtime-only ending (SIGTERM, withdrawal, Drift) with a model request in flight, and with a write in flight | The request is discarded; the write is settled | S8 | §12 | #283, #285, #288 |
| REC-17 | A Credential Failure | The Attempt ends `interrupted` / `credential-failure` and the Worker halts; recovery finishes the terminal writes after the credential is fixed | S8 | §16.3 | #283 |
| REC-18 | Three consecutive recovery write failures | The Worker halts with `recovery-write-failure` | S8 | §16.3 | #283 |
| REC-27 | Three consecutive Attempts each with a Step Execution ending `error` on a provider failure, routed to a non-infrastructure End; then a run with a clean Attempt in between, and one with three context-overflow `error` ends | The first run halts with the infrastructure-failure halt after the third is finalised; the clean Attempt resets the count; three Context Overflows never halt | S8 | §4.4 | #570 (baseline for #563) |
| REC-28 | A CI Resume that reads `red`, fixes, pushes and reads `pending` again, repeated up to the limit; a lost Claim and a recovered terminal write within the series; a deployed limit changed mid-series | Each claimed CI Resume consumes exactly one resume (`used + 1` under the claimed limit); a lost Claim and a recovered write consume none; the changed limit applies only to the next series; the exhausted series makes no offer, keeps the configured `unfinished` end labels and states the exhaustion | S8 | §15.3, §23 | #770 |
| REC-29 | A `pull-request` Attempt ending on a relaying outcome, interrupted after its terminal comment (and after each later terminal write) before the receipt; a record written by an earlier release | Restart finishes the Relay from the recorded comment — the Relay Label in the existing add-end-labels write, no second comment, no new terminal write — handing over exactly once; earlier v1 records still read, and an older release reads a v2 record as absent, never as a guess | S8 | §15.3, §22 | #893 |
| REC-30 | A pull request always rejected around a bounded `review -> rework -> review` cycle with `max-rounds: 2`; a lost Claim and a recovered terminal write inside the series; a deployed limit changed mid-series; a CI Resume inside the series; a fresh human Selection after exhaustion | Exactly two `rework` Attempts and three reviews, then the configured end labels and no Relay Label, the terminal comment stating exhaustion; a lost Claim, a replay and a recovery consume and grant no round; the changed limit applies to the next series; the Resume keeps its own counter and leaves the round counters unchanged; the fresh Selection starts a new series at zero | S8 | §15.3, §22, §23 | #894 |
| REC-31 | A `pull-request` sender whose Relay declares a note, interrupted after its terminal comment before the receipt | Restart publishes the recorded note from the stored terminal comment exactly once and never composes it again from the ledger | S8 | §15.3, §22 | #895 |
| REC-32 | On GitLab-only, a crash between an `issue` sender's Relay record, Relay Label and the receiver's Claim (including issue `#N` / merge request `!N` sharing a number, a label already consumed by the Claim, and a superseding terminal); a Code Host facet write failing on GitLab | Restart recovery repeats no external write and never confuses the issue with the merge request in the record, Claim pin, ledger or recovery; a superseded or already-consumed Relay writes nothing; on GitLab the failed write leaves the Attempt unfinished so recovery replays the recorded terminal row | S8 | §15.3, §22 | #997 |
| REC-19 | Trace: *implement / Worker crash* | `process#1` closed as interrupted by process loss; `interrupted` | S8 | §16.1 | #284 |
| REC-20 | Real process death via `producer-suite.sh kill` | Restart settles and finalises the Attempt as REC-12 says | S8 | §16.1 | #285 |
| REC-21 | Restart with a dirty tree | The dirty tree is never committed or pushed; the terminal comment reports the uncommitted-file count | S8 | §16.1 | #283 |
| REC-22 | Ledger loss, then a new Attempt on an input with earlier Attempts | `n` is rebuilt from the Attempt branches and markers on GitHub, so no branch or marker collides | S6 | §16.5 | #285, #286 |
| ~~REC-23~~ | ~~Trace: *review / Operator cancels*~~ | **Retired** by #288: the first release has no cancellation and no `canceled` outcome. Replaced by REC-25 | — | — | #284, #288 |
| REC-24 | SIGTERM during a Step Execution | The live Attempt takes the restart finalisation while the process is alive, within `worker.shutdown-grace-seconds`, and ends `interrupted` with reason `shutdown` (or `withdrawn`); whatever the grace does not finish is finished by recovery at the next start | S8 | §12 | #283, #288 |
| REC-25 | SIGTERM during `review` of the example `review` Workflow | `review#1` ends without a Step Result; `interrupted` / `shutdown`; the Selection Label is removed; `attention_required` is `true` | S8 | §12 | #284, #288 |
| REC-26 | Static validation bypassed, with a terminal-write list naming the Workflow's own Selection Label as an end label | The Worker never writes its own Workflow's Selection Label | S8 | §15.3, §18 | #288 |

### Operator projection (`OPC-`)

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| OPC-1 | `attempts show` for each Terminal Outcome | `outcome.native` is the Terminal Outcome; `outcome.reason` is the limit or error fact, otherwise the Workflow End with the step and Step Result that reached it | S9 | §19 | #283, #285 |
| OPC-2 | An Attempt that opened a pull request; one that published only a review | `delivery.pull_request` from the `open-pull-request` receipt / `delivery` null | S9 | §19 | #283 |
| OPC-3 | `attention_required` | `true` for `failed`, `unfinished`, `blocked`, `interrupted`, `internal-failure` and whenever an effect is unsettled or `not-performed`; `false` for `completed`, `withdrawn` and `drift`; a SIGTERM-ended `interrupted` / `shutdown` is `true` | S9 | §19 | #283, #288 |
| OPC-4 | `attempt_id` and native phase | `<workflow>#<N>/<n>`; the phase is the step id plus Step Execution number | S9 | §19 | #285 |
| OPC-5 | The budget projection | The four meters with effective tokens, from the Attempt Ceiling and its spend | S9 | §19 | #285 |
| OPC-6 | Capabilities of an `issue` Worker and of a `pull-request` Worker | `next-issue` advertised only by the `issue` Worker; the other answers `unsupported`; `handoff now` stays `unsupported` | S9 | §19 | #283, #285 |
| OPC-7 | An Attempt Archive after an Attempt with Step Artifacts and a `limit-exceeded` step | `native.` step events in `events.jsonl`; Step Artifacts and Execution Summaries in the manifest | S9 | §4.5, §19 | #285 |
| OPC-8 | `conformance/producer-suite.sh` | Green against the new runtime | S9, S10 | §19 | #285 |

## L4: Real smoke

Manual, on the sandbox repository, with a real provider, before the release tag that contains the cutover. L4 stays direct-only: no gateway row runs at L4.

| Id | Scenario | Expected | Owed by | Contract | Source |
| --- | --- | --- | --- | --- | --- |
| OP-15 | `agent run --workflow implement` on a labelled sandbox issue | A pull request is opened from a pushed revision on which `run-validation` passed; `completed`; the label is removed | S10 | §8–§15 | #285 |
| OP-16 | `agent run --workflow review` on that pull request | A COMMENT review is published against its head; `completed` | S10 | §8–§15 | #285 |

## SKV3: v3 skill-bundle acceptance (transition resolution)

The 36 rows required by the [transition resolution](https://github.com/lbacik/coding-agent/issues/378#issuecomment-6877971121)
(SKV3-01…SKV3-36). Every row needs executable evidence at the public
phase/runtime boundary named below: exit status, diagnostics, published
files and their bytes, model-visible activation content, ledger and archive
records, and the absence of GitHub writes. Unit fakes may exercise
deterministic branches but never substitute for the real installer, the
image, or the retained live-provider gates. Rows marked **release gate**
are proved outside the unit suite — by the released compatible
agent-installer against recorded fixtures, the local CLI without Docker,
and the real derived image — and the unit column names the in-repo tests
that pin the same behaviour deterministically.

| Id | Required result | Evidence |
| --- | --- | --- |
| SKV3-01 | Valid v3 accepted; legacy v2 refused with exit 1 and migration guidance; strict syntax refusals retained, no install/network/Attempt on refusal | `tests/test_step_workflow_config_v3.py`, `tests/test_step_workflow_config.py`, `tests/test_workflow_schema.py` |
| SKV3-02 | Several sources; exact names (case, spaces, underscores); both HTTPS spellings normalised consistently; duplicate sources/members rejected | `tests/test_step_workflow_config_v3.py` |
| SKV3-03 | Unsafe locator, unsupported transport, empty/null ref rejected before subprocess/logging; diagnostics never echo credentials | `tests/test_step_workflow_config_v3.py`, `tests/test_skill_bundle_install.py` (credential-redaction tests) |
| SKV3-04 | `skills` missing and `skills: []` both mean an empty bundle; static and on-demand references refuse; no default four skills | `tests/test_step_workflow_config_v3.py`, `tests/test_skill_bundle_run.py`, `tests/test_skill_bundle_deployment.py` (empty-bundle happy path) |
| SKV3-05 | Every command validates the whole file; `--workflow` selects only the run target and never hides faults or narrows membership; inert graph compilation | `tests/test_step_workflow_config.py` (fault in any Workflow still refuses), `tests/test_prompt_bytes.py` (every Workflow read) |
| SKV3-06 | Missing/unreadable/invalid-UTF-8 prompt, symlink escape refused normally with location; contained symlink and CRLF/non-ASCII preserved byte for byte | `tests/test_prompt_bytes.py`, `tests/test_skill_bundle_deployment.py` (bound and relocated prompts) |
| SKV3-07 | Exact full commit, saved symbolic resolution reusable offline, missing resolution refuses without network; unconstrained members may hold different verified commits | `tests/test_skill_bundle_install.py` (per-group resolution, exact commit, HEAD groups), `tests/test_skill_bundle_installed.py` (offline adoption, resolution manifest) |
| SKV3-08 | **Release gate.** Symbolic/new unconstrained install; identical bytes at another commit still need freshly verified provenance | `tests/test_skill_bundle_install.py` (identical-bytes review reuse, unit seam) plus the real-installer proof against recorded fixtures |
| SKV3-09 | Every requested member positively verified; partial/refused/skipped member publishes no mixed successful generation and discloses changes | `tests/test_skill_bundle_install.py` (empty/non-success buckets, updated-bucket verification), `tests/test_skill_bundle_deployment.py` (failed generation publishes nothing) |
| SKV3-10 | Only the declared subset verified/activatable; unrelated store content untouched; no Claude exposure links required | `tests/test_skill_bundle_installed.py` (declared subset, optional exposures), `tests/test_skill_bundle_real_installer.py` (SKV3-10 shared-store proof) |
| SKV3-11 | Wrong source, missing provenance, malformed/unknown-version generated files or reports refused, including duplicate keys/digests/cross-reference errors | `tests/test_skill_bundle_installed.py` (wrong source, no membership redefinition), `tests/test_skill_bundle_deployment.py` (strict record refusals) |
| SKV3-12 | Missing/changed/extra/renamed nested or hidden file, executable-bit/symlink/special-file change refused; only documented installer metadata exempt | `tests/test_skill_bundle_installed.py` (inventory binding tests) |
| SKV3-13 | Complete explicit closure; missing reviewed dependency refused by name; finite closed cycles neither install nor activate recursively | `tests/test_skill_bundle_reviewed_closure.py` |
| SKV3-14 | Review matches source, name, `SKILL.md` digest and full inventory exactly; changed content expires review; identical content at another commit reuses it | `tests/test_skill_bundle_installed.py` (zero/several-match refusals, expiry, reuse) |
| SKV3-15 | Contextual exclusions and irrelevant setup references validated; no global ignore list, no auto-approval | `tests/test_skill_bundle_reviewed_closure.py` (scanner-ruling tests) |
| SKV3-16 | Reviewed non-delivery retained; required script/resource use refused; arbitrary upstream layouts never silently accepted | `tests/test_skill_bundle_reviewed_closure.py` (unsupported-use refusals), `tests/test_skill_bundle_installed.py` (inject restrictions) |
| SKV3-17 | Static and on-demand activation deliver complete verbatim `SKILL.md`, ordered `inject` companions and separate notices; no resource reader or network fetch | `tests/test_skill_delivery_vectors.py`, `tests/test_skill_bundle_run.py` |
| SKV3-18 | Unknown/undeclared/absolute/traversal/path-shaped/differently-cased names refused as typed outcomes with no filesystem access | `tests/test_skill_activation_registry.py` |
| SKV3-19 | On-demand-only members available; repeated/indirect activation acknowledged; activation grants no tools, dependencies or operations | `tests/test_skill_bundle_run.py` |
| SKV3-20 | Build phases pass with no Worker GitHub/model secrets; no fake secrets or live startup calls | `tests/test_v3_release_evidence.py` (full local sequence secret-free), `tests/test_deployment_baked.py`, `scripts/verify-image.sh` (unsets secrets), CI `config validate` step (no secrets in env) |
| SKV3-21 | Missing selected key refuses before live calls/Attempt/writes; a key used only by another Workflow does not block | `tests/test_worker_run.py` (selected-only secret tests) |
| SKV3-22 | YAML/prompt/policy bytes differing from the prepared ones refuse even when semantically equivalent; no verifier refresh/repair | `tests/test_skill_bundle_deployment.py` (byte-change and policy/prompt binding refusals) |
| SKV3-23 | Relocated identical tree verifies with unchanged effective identity; incomplete multi-stage copy refuses against final roots | `tests/test_skill_bundle_deployment.py` (relocated tree), `scripts/verify-image.sh` (copy semantics, final roots) |
| SKV3-24 | Inputs changed during preparation/verification detected; published records form one completed generation; earlier generation accepted only if independently valid now | `tests/test_skill_bundle_deployment.py` (atomic publication, collected faults), time-of-check guards in `skillbundle/deployment.py` |
| SKV3-25 | Activations/prompts frozen in-process; disk or mount edits adopted only by restart with re-preparation and full checks | `tests/test_skill_activation_registry.py` (no filesystem after startup) |
| SKV3-26 | Identity changes on on-demand member/review/order/notice/prompt/non-delivered/commit changes; exact serializer and delivery golden vectors | `tests/test_effective_configuration_v2.py` |
| SKV3-27 | Relocation, image retag, producer-version-only change, unused catalog edit leave the identity unchanged; edited bound files still need re-preparation | `tests/test_effective_configuration_v2.py` |
| SKV3-28 | **Release gate.** Crash before archive durability leaves no dependent Claim; crash after leaves whole confirmed state with orphaned unflushed files permitted | `tests/test_claim_content_archive.py` (crash windows, unit seam) plus the deterministic runtime crash/restart proof |
| SKV3-29 | Recovery from pinned identity and required archive blobs after the deployment changed, without the former store; no graph/model replay or current-file fallback | `tests/test_archive_recovery.py`, `tests/test_step_finalisation.py` |
| SKV3-30 | Missing/corrupt/escaping/symlinked/incompatible core or required blob refuses, naming Attempt and fault; no partial success, current-file repair or skipped gate | `tests/test_archive_recovery.py` |
| SKV3-31 | Legacy unfinished records refused without conversion or fabricated archives; closed legacy history stays listable/viewable/exportable; drain/rollback documented | `tests/test_archive_recovery.py` (legacy refusals, closed-history tests) |
| SKV3-32 | Old CLI options, missing inputs, bad mode and unknown Workflow exit 2 (usage) or 1 (unknown id) with migration help; diagnostics/success streams follow the phase contract | `tests/test_cli.py` |
| SKV3-33 | **Release gate.** Same guarantees from the local CLI without Docker and from a real derived image with baked and external packages; final-root verification after the last copy | `tests/test_v3_release_evidence.py` (local validate→prepare→verify→run-startup, no Docker), `tests/test_skill_bundle_deployment.py` (CLI round-trip, same phase functions) plus `scripts/verify-image.sh` (baked and external packages, final roots) and `scripts/verify-l2-fixtures.sh` |
| SKV3-34 | **Release gate.** Bare base stays a useful CLI and refuses missing deployment prerequisites (Matrix); Matrix describes installed deployment tools; readiness stays tied to the actual Attempt | `tests/test_skill_bundle_run.py` (missing-Matrix refusal), `tests/test_cli.py`, plus the `verify-image.sh` base-image checks |
| SKV3-35 | Original defect assertions stay effective after the v3 fixture migration; credential stripping, footprint/ref-guard, authorization, effects and conformance retained | `tests/test_step_workflow_config.py`, full suite green with no coverage deleted |
| SKV3-36 | Four established skills at the recorded commit plus a second source, nested `agents/openai.yaml` and hidden files; no host-installed auto-approval | `tests/test_skill_bundle_real_installer.py` (two sources, host-conflict refusal), `tests/test_deployment_baked.py` (pinned four-member bundle) plus the real-installer proof |
