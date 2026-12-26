# C3: Attempt execution

One of the two views of the [Worker components](./c3-components.md): how one claimed input moves
through the Workflow graph. Each step is either an agent conversation or a Runtime Operation with no
model. **Attempt run** is where the other view, [Worker lifecycle](./c3-worker-lifecycle.md), hands
over.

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

## Notes

Not drawn: the **Ledger store**. The graph, the agent step loop, Limits, Runtime
Operations, the Effects driver and Finalisation all record through it.
Also omitted: the file tools read and write the workspace directly, and the CI and base-conflict
operations read the Code Host through its port, with no Effect because they write nothing.
