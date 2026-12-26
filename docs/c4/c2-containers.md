# C2: Containers

The runnable parts and data stores of the Coding Agent. A *container* here is the C4 term: a process
or a data store, not a Docker container. Previous level: [C1: System Context](./c1-system-context.md).
Next level: [C3: Worker components](./c3-components.md).

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 240}}}%%
flowchart TB
  operator["<b>Operator</b><br/>[Person]"]:::person

  subgraph system["Coding Agent [Software System]"]
    cli["<b>agent one-shot commands</b><br/>[Container: Python CLI]<br/><br/>Preflight, configuration checks, Skill Bundle preparation, validation"]:::container
    agentctl["<b>agentctl</b><br/>[Container: Python CLI]<br/><br/>Operator contract: status, commands, queue, Attempt history"]:::container
    installer["<b>agent-installer</b><br/>[Container: Node.js CLI]<br/><br/>Fetches and installs upstream skills"]:::container
    worker["<b>Worker</b><br/>[Container: Python 3.13, LangGraph]<br/><br/>agent run: claims one input at a time and runs one Workflow on it"]:::container
    package[("<b>Instruction package</b><br/>[Container: image files]<br/><br/>Workflow Configuration, prompts, skill policy, Skill Bundle, Toolchain Matrix")]:::store
    ledger[("<b>Run Ledger</b><br/>[Container: SQLite, WAL]<br/><br/>Attempts, steps, effects, Intake, Operator Commands")]:::store
    archives[("<b>Attempt Archives</b><br/>[Container: files on the volume]<br/><br/>Transcripts, events, evidence")]:::store
    workspaces[("<b>Mirror and workspaces</b><br/>[Container: git on the volume]<br/><br/>Target Repository mirror and checkouts")]:::store
  end

  skills["<b>Skill sources</b><br/>[External System]"]:::external
  model["<b>Model provider</b><br/>[External System]"]:::external
  tracker["<b>Issue Tracker</b><br/>[External System]"]:::external
  host["<b>Code Host</b><br/>[External System]"]:::external

  operator -->|"Prepares and checks a deployment"| cli
  operator -->|"Controls and inspects<br/>[docker exec]"| agentctl
  operator -->|"Starts<br/>[docker compose]"| worker

  cli -->|"Runs<br/>[subprocess]"| installer
  cli -->|"Validates, writes bundle records"| package
  installer -->|"Clones<br/>[git]"| skills
  installer -->|"Installs skills"| package

  agentctl -->|"Reads state, sends commands<br/>[JSON over Unix socket]"| worker
  agentctl -->|"Reads"| ledger
  agentctl -->|"Reads, exports"| archives

  worker -->|"Loads and verifies"| package
  worker -->|"Reads and writes"| ledger
  worker -->|"Writes"| archives
  worker -->|"Fetches, edits, runs project commands"| workspaces
  worker -->|"Model requests<br/>[HTTPS]"| model
  worker -->|"Selects, claims, comments<br/>[HTTPS]"| tracker
  worker -->|"Pushes, opens pull requests<br/>[HTTPS, git]"| host

  classDef person fill:#08427b,stroke:#052e56,color:#ffffff
  classDef container fill:#2272b9,stroke:#0b4884,color:#ffffff
  classDef store fill:#2d6a6a,stroke:#1c4747,color:#ffffff
  classDef external fill:#6b6b6b,stroke:#4d4d4d,color:#ffffff
  style system fill:none,stroke:#1168bd,stroke-width:2px,stroke-dasharray:6 4
```

## Containers

| Container | Where it lives | Responsibility |
| --- | --- | --- |
| Worker | `agent run`, the Compose `worker` service | The one long-running process. It holds an exclusive lock on the state volume, so one volume has one Worker. |
| `agentctl` | `src/coding_agent/agentctl.py` | Serves the operator contract. It has no network listener to talk to: the Worker's socket sits on a tmpfs inside its container. |
| `agent` one-shot commands | `src/coding_agent/cli.py` | `preflight`, `startup-check`, `provider-check`, `validate`, `config`, `prepare-skill-bundle`, `verify-skill-bundle`, `draft-skill-policy`. |
| `agent-installer` | `docker/agent-installer/` | Third-party CLI, used when a Skill Bundle is prepared, normally at image build. |
| Instruction package | `/etc/coding-agent`, `/opt/coding-agent`, `/home/agent` | What an Attempt is answerable to. Read-only at run time. |
| Run Ledger | `/var/lib/coding-agent/run-ledger.sqlite3` | The authoritative lifecycle record. |
| Attempt Archives | `/var/lib/coding-agent/evidence` | One directory per Attempt. |
| Mirror and workspaces | `/var/lib/coding-agent/mirrors`, `/var/lib/coding-agent/workspaces` | Local git state of the Target Repository. |

## Notes

- The paths are those of the reference deployment in [`compose.yaml`](../../compose.yaml). The base
  image carries no instruction package; a derived deployment image adds it.
- Not drawn, to keep the diagram readable: `agent preflight` and `agent startup-check` call GitHub,
  `agent provider-check` calls the model provider, and the Target Project's `bootstrap` command calls
  package registries.
- `agentctl` can also answer for a stopped Worker. `--offline` reads a copy of the Run Ledger;
  `--probe` additionally asks the Issue Tracker for the queue.
