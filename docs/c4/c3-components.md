# C3: Worker components

The inside of the **Worker** container, the only one with enough structure to need this level.
Components are groups of modules under `src/coding_agent/`, listed in the [table](#components).
Previous level: [C2: Containers](./c2-containers.md).

There are two views, because the Worker has two distinct concerns: its own lifecycle, and the
execution of one Attempt. **Attempt run** appears in both and connects them.

- [Worker lifecycle](./c3-worker-lifecycle.md): from startup, through polling and the Claim, to
  handing an Attempt over for execution.
- [Attempt execution](./c3-attempt-execution.md): how one claimed input moves through the Workflow
  graph.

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
  secrets, and most components use it, so it is not drawn.
- **LangGraph holds no durable state.** The graph is compiled with `checkpointer=None`; the Run
  Ledger is what a restarted Worker recovers from.
- **Recovery never re-enters the graph.** It settles recorded intents through the same Effect modules
  the forward path uses. See
  [ADR 0017](../adr/0017-recovery-finishes-a-recorded-outcome-from-the-run-ledger.md) and
  [ADR 0028](../adr/0028-every-external-write-is-an-intent-settled-once.md).
