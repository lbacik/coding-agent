# C3: Worker lifecycle

One of the two views of the [Worker components](./c3-components.md): from startup, through polling
and the Claim, to handing an Attempt over for execution. **Attempt run** is where the other view,
[Attempt execution](./c3-attempt-execution.md), picks up.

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
    attempt["<b>Attempt run</b><br/>[Component]<br/><br/>See C3: Attempt execution"]:::focus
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
