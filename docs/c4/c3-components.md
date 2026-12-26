# C3: Worker components

The inside of the **Worker** container, the only one with enough structure to need this level.
Components are groups of modules under `src/coding_agent/`, listed in the [table](#components).
Previous level: [C2: Containers](./c2-containers.md).

There are two views, because the Worker has two distinct concerns: its own lifecycle, and the
execution of one Attempt. **Attempt run** appears in both and connects them.

## View 1: Worker lifecycle

From startup, through polling and the Claim, to handing an Attempt over for execution.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 220}}}%%
flowchart TB
  agentctl["<b>agentctl</b><br/>[Container: Python CLI]"]:::container

  subgraph worker["Worker [Container]"]
    loop["<b>Supervisor</b><br/>[Component]<br/><br/>Poll loop, halt policy, shutdown"]:::component
    startup["<b>Startup</b><br/>[Component]<br/><br/>Ordered checks with one refusal path"]:::component
    listener["<b>Operator listener</b><br/>[Component]<br/><br/>Serves reads and durable Operator Commands"]:::component
    config["<b>Configuration and Skill Bundle</b><br/>[Component]<br/><br/>Validates the Workflow Configuration, verifies the bundle"]:::component
    intake["<b>Intake and Claim</b><br/>[Component]<br/><br/>Selection, Claim, pickup, Relay and CI Resume lanes"]:::component
    recovery["<b>Finalisation and recovery</b><br/>[Component]<br/><br/>Settles Attempts left unfinished"]:::component
    attempt["<b>Attempt run</b><br/>[Component]<br/><br/>See view 2"]:::focus
    provider["<b>Provider adapter</b><br/>[Component]<br/><br/>Pinned Model and capability check"]:::component
    ports["<b>Tracker and Code Host ports</b><br/>[Component]<br/><br/>GitHub, Jira and GitLab adapters"]:::component
    store["<b>Ledger store</b><br/>[Component]<br/><br/>Typed access to the Run Ledger"]:::component
  end

  package[("<b>Instruction package</b><br/>[Container: image files]")]:::store
  model["<b>Model provider</b><br/>[External System]"]:::external
  remote["<b>Issue Tracker and Code Host</b><br/>[External Systems]"]:::external
  ledger[("<b>Run Ledger</b><br/>[Container: SQLite]")]:::store

  loop -->|"1. Starts"| startup
  loop -->|"2. Settles unfinished work"| recovery
  loop -->|"3. Selects and claims"| intake
  loop -->|"4. Runs the claimed Attempt"| attempt

  startup -->|"Loads and verifies"| config
  startup -->|"Asserts capability"| provider
  startup -->|"Checks identity and access"| ports
  startup -->|"Opens"| store
  startup -->|"Starts"| listener

  agentctl -->|"JSON over Unix socket"| listener
  listener -->|"Reads state, commits commands"| store
  intake -->|"Reads inputs, writes the Claim"| ports
  intake -->|"Opens the Attempt"| store
  recovery -->|"Looks up and completes writes"| ports
  recovery -->|"Reads intents, records outcomes"| store

  config --> package
  provider -->|"HTTPS"| model
  ports -->|"HTTPS"| remote
  store --> ledger

  classDef container fill:#2272b9,stroke:#0b4884,color:#ffffff
  classDef component fill:#85bbf0,stroke:#4a86c5,color:#0b2239
  classDef focus fill:#ffd27a,stroke:#b9821b,color:#3a2700
  classDef store fill:#2d6a6a,stroke:#1c4747,color:#ffffff
  classDef external fill:#6b6b6b,stroke:#4d4d4d,color:#ffffff
  style worker fill:none,stroke:#2272b9,stroke-width:2px,stroke-dasharray:6 4
```

## View 2: Attempt execution

How one claimed input moves through the Workflow graph. Each step is either an agent conversation or
a Runtime Operation with no model.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 220}}}%%
flowchart TB
  subgraph worker["Worker [Container]"]
    attempt["<b>Attempt run</b><br/>[Component]<br/><br/>Wires one Attempt and its workspace"]:::focus
    graph_["<b>Workflow graph</b><br/>[Component: LangGraph]<br/><br/>Follows Routes, enforces Execution Ceilings"]:::component
    finalisation["<b>Finalisation and recovery</b><br/>[Component]<br/><br/>Records the Terminal Outcome, then publishes it"]:::component
    agentstep["<b>Agent step loop</b><br/>[Component: LangChain]<br/><br/>Step, Sub-agent and Advisor conversations"]:::component
    operations["<b>Runtime Operations</b><br/>[Component]<br/><br/>Readiness, validation, push, publication, CI reads"]:::component
    limits["<b>Limits</b><br/>[Component]<br/><br/>Budgets, allowances, context thresholds"]:::component
    transcript["<b>Transcript</b><br/>[Component]<br/><br/>Records every request and response, redacted"]:::component
    toolset["<b>Toolset</b><br/>[Component]<br/><br/>File, shell and test tools, Footprint, Ref Guard"]:::component
    effects["<b>Effects driver</b><br/>[Component]<br/><br/>Intent, lookup, write, receipt"]:::component
    provider["<b>Provider adapter</b><br/>[Component]<br/><br/>Pinned Model client"]:::component
    validation["<b>Command runner</b><br/>[Component]<br/><br/>Runs project commands without credentials"]:::component
    git["<b>Git</b><br/>[Component]<br/><br/>Mirror, workspace, guarded push"]:::component
    ports["<b>Tracker and Code Host ports</b><br/>[Component]<br/><br/>GitHub, Jira and GitLab adapters"]:::component
  end

  model["<b>Model provider</b><br/>[External System]"]:::external
  archives[("<b>Attempt Archives</b><br/>[Container: files]")]:::store
  workspaces[("<b>Mirror and workspaces</b><br/>[Container: git]")]:::store
  remote["<b>Issue Tracker and Code Host</b><br/>[External Systems]"]:::external

  attempt -->|"Runs"| graph_
  attempt -->|"Ends with"| finalisation
  attempt -->|"Opens workspace"| git
  graph_ -->|"agent steps"| agentstep
  graph_ -->|"operation steps"| operations

  agentstep -->|"Asks for admission"| limits
  agentstep -->|"Calls the model through"| transcript
  agentstep -->|"Executes tool calls"| toolset
  transcript --> provider
  transcript --> archives
  toolset -->|"Runs commands"| validation

  operations -->|"Runs the Validation Contract"| validation
  operations -->|"Commits and pushes"| git
  operations -->|"Publishes"| effects
  finalisation -->|"Publishes"| effects
  effects --> ports

  provider -->|"HTTPS"| model
  validation -->|"subprocess"| workspaces
  git --> workspaces
  git -->|"git over HTTPS"| remote
  ports -->|"HTTPS"| remote

  classDef component fill:#85bbf0,stroke:#4a86c5,color:#0b2239
  classDef focus fill:#ffd27a,stroke:#b9821b,color:#3a2700
  classDef store fill:#2d6a6a,stroke:#1c4747,color:#ffffff
  classDef external fill:#6b6b6b,stroke:#4d4d4d,color:#ffffff
  style worker fill:none,stroke:#2272b9,stroke-width:2px,stroke-dasharray:6 4
```

Not drawn in view 2: the **Ledger store**. The graph, the agent step loop, Limits, Runtime
Operations, the Effects driver and Finalisation all record through it.
Also omitted: the file tools read and write the workspace directly, and the CI and base-conflict
operations read the Code Host through its port, with no Effect because they write nothing.

## Components

Paths are relative to `src/coding_agent/`.

| Component | Modules |
| --- | --- |
| Supervisor | `worker/supervisor.py`, `worker/run.py`, `worker/halt_policy.py` |
| Startup | `worker/startup.py`, `worker/ports.py`, `worker/volume.py`, `identity/` |
| Operator listener | `operator/listener.py`, `operator/commands.py`, `operator/snapshots.py`, `operator/live.py` |
| Configuration and Skill Bundle | `workflow/`, `skillbundle/`, `profile/` |
| Intake and Claim | `inputs/selection.py`, `inputs/claim.py`, `inputs/pickup.py`, `inputs/relay.py`, `inputs/resume.py`, `inputs/gates.py` |
| Tracker and Code Host ports | `inputs/port.py`; adapters `inputs/github.py`, `inputs/jira.py`, `inputs/gitlab_host.py`; transports `github/`, `jira/`, `gitlab/` |
| Ledger store | `ledger/` |
| Attempt run | `worker/attempt_run.py` |
| Workflow graph | `runtime/graph/workflow_graph.py`, `runtime/graph/step_executor.py` |
| Agent step loop | loop `runtime/graph/agent_step.py`, `runtime/graph/conversation_loop.py`, `runtime/graph/agent_model_request.py`, `runtime/graph/tool_call_turn.py`; step parts `runtime/graph/step_deps.py`, `runtime/graph/step_opening.py`, `runtime/graph/step_tools.py`, `runtime/graph/step_report.py`, `runtime/graph/step_tally.py`; Sub-agents and Advisor `runtime/graph/subagent.py`, `runtime/graph/subagent_member.py`, `runtime/graph/advisor.py`, `runtime/graph/step_advisor.py` |
| Toolset | `runtime/toolset.py`, `runtime/run_check.py`, `runtime/footprint.py`, `runtime/ref_guard.py` |
| Runtime Operations | `runtime/step_operations.py`, `runtime/step_publication.py`, `runtime/ci_status.py`, `runtime/base_conflict.py` |
| Command runner | `validate/` |
| Effects driver | `runtime/effects/` |
| Finalisation and recovery | `runtime/step_finalisation.py`, `runtime/step_recovery.py`, `runtime/push_settlement.py` |
| Git | `runtime/target_mirror.py`, `runtime/workspace_git.py`, `runtime/git.py` |
| Limits | `runtime/step_limits.py`, `runtime/budget_*.py`, `runtime/ceilings.py`, `runtime/conversation_context.py` |
| Transcript | `runtime/transcript.py` |
| Provider adapter | `provider/` |

## Notes

- **Redaction is cross-cutting.** `runtime/redaction.py` is the one place that removes registered
  secrets, and most components above use it, so it is not drawn.
- **LangGraph holds no durable state.** The graph is compiled with `checkpointer=None`; the Run
  Ledger is what a restarted Worker recovers from.
- **Recovery never re-enters the graph.** It settles recorded intents through the same Effect modules
  the forward path uses. See
  [ADR 0017](../adr/0017-recovery-finishes-a-recorded-outcome-from-the-run-ledger.md) and
  [ADR 0028](../adr/0028-every-external-write-is-an-intent-settled-once.md).
