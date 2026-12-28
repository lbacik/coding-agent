# C1: System Context

Who uses the Coding Agent and which systems it depends on. Terms follow
[`CONTEXT.md`](../../CONTEXT.md). Next level: [C2: Containers](./c2-containers.md).

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 260}}}%%
flowchart TB
  human["<b>Issue author / reviewer</b><br/>[Person]<br/><br/>Authorises work with the Selection Label and reviews the resulting pull request"]:::person
  operator["<b>Operator</b><br/>[Person]<br/><br/>Owns the Workflow Configuration and runs the Worker"]:::person

  agent["<b>Coding Agent</b><br/>[Software System]<br/><br/>Works issues or pull requests of one Target Repository through operator-defined Workflows"]:::system

  tracker["<b>Issue Tracker</b><br/>[External System]<br/><br/>GitHub Issues, GitLab Issues or Jira Cloud"]:::external
  host["<b>Code Host</b><br/>[External System]<br/><br/>GitHub or GitLab Self-Managed; holds the Target Repository"]:::external
  model["<b>Model provider</b><br/>[External System]<br/><br/>Anthropic, OpenAI or a LiteLLM Model Gateway"]:::external
  registries["<b>Package registries</b><br/>[External System]<br/><br/>Dependencies of the Target Project"]:::external
  skills["<b>Skill sources</b><br/>[External System]<br/><br/>Git repositories with upstream skills"]:::external

  human -->|"Writes issues, applies labels"| tracker
  human -->|"Reviews and merges"| host
  operator -->|"Configures, starts, stops, inspects"| agent
  agent -->|"Selects, claims, comments, labels<br/>[HTTPS]"| tracker
  agent -->|"Fetches, pushes, opens pull requests, reviews<br/>[HTTPS, git]"| host
  agent -->|"Sends model requests<br/>[HTTPS]"| model
  agent -->|"Installs project dependencies<br/>[HTTPS]"| registries
  agent -->|"Installs the Skill Bundle, before the Worker runs<br/>[git]"| skills

  classDef person fill:#08427b,stroke:#052e56,color:#ffffff
  classDef system fill:#1168bd,stroke:#0b4884,color:#ffffff
  classDef external fill:#6b6b6b,stroke:#4d4d4d,color:#ffffff
```

## Notes

- **Three arrangements are supported.** Either GitHub is both the Issue Tracker and the Code Host,
  GitLab Self-Managed is both (the GitLab-only arrangement), or Jira Cloud is paired with GitLab
  Self-Managed. Workflow Configuration validation refuses any other pairing. See [ADR 0038](../adr/0038-the-issue-tracker-and-the-code-host-are-reached-only-through-their-ports.md)
  and [Workflow Configuration](../ops/workflow-configuration.md).
- **The model never writes to an external system through a dedicated tool.** Pushes, pull requests
  and comments are Runtime Operations of the Worker, recorded as Effect Intents first. See
  [ADR 0028](../adr/0028-every-external-write-is-an-intent-settled-once.md).
- **The operator interface is a published contract.** An operator can call it directly or through
  tooling that speaks the
  [agent-operator-contract](https://github.com/lbacik/agent-operator-contract).
- **Package registries** are reached by the Target Project's own `bootstrap` command, which its
  Project Profile declares, not by the Worker's code.
