# Coding Agent

A containerised agent that works selected issues or pull requests for one configured Target Repository through operator-defined Workflows. This glossary fixes the vocabulary of that work; it holds no implementation detail.

## Operator contract terms

The following terms are defined by the [operator contract glossary](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md) at pinned revision `88c102a2da6c82b040a253335e938e552bc41481` and are used here without redefinition: [Operator Capability](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#control), [Intake](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#control), [Operator Command](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#control), [Attempt Archive](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#attempts-and-archives), [Sealed](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#attempts-and-archives), [Offline Read](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#attempts-and-archives), [Operator Handoff](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#control), [Managed Instance](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#instances), [Fleet](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#instances), [Tool Invocation](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#attempts-and-archives), [Queue Count](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#observation), [Probe](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#attempts-and-archives), [Unstarted Instance](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#instances) and [Conformance Harness](https://github.com/lbacik/agent-operator-contract/blob/88c102a2da6c82b040a253335e938e552bc41481/CONTEXT.md#conformance).

## Language

### The worker and its work

**Worker**:
The single sequential process that selects and works one issue or pull request at a time for one Target Repository, running the one Workflow it was started with. It owns the tool loop of every model conversation it holds, so a third-party coding agent that runs its own loop, such as Codex CLI or Claude Code, is neither a Worker nor a Pinned Model.
_Avoid_: runner, bot, job, daemon, native worker

**Startup Refusal**:
The Worker declining to start: it exits nonzero, naming the startup phase it stopped at, with no Attempt opened and no external write. It is a fact about the deployment, never about any Target Issue. Once the Worker holds its state volume a durable Halt records it; an invalid Workflow Configuration is refused before that and leaves nothing recorded.
_Avoid_: startup failure, boot error, Halt

**Target Repository**:
The Code Host repository, named by the Workflow Configuration, that the Worker pushes to and opens pull requests against. Where the Issue Tracker is the Code Host itself — the GitHub arrangement, the GitLab-only arrangement, and the default wherever `target.tracker` is omitted — it is also the repository whose issues or pull requests the Worker may select and work on.
_Avoid_: source repo, project repo, upstream

**Issue Tracker**:
The system that holds Workflow Inputs, selection labels and comments. The Worker reaches it only through its tracker port: reading inputs, checking Selection Label authorisation and writing tracker-side effects all cross that port, never a second channel. It is GitHub, Jira Cloud or GitLab: a GitHub or GitLab tracker is always the Code Host itself (the GitHub and GitLab-only arrangements, sharing the Code Host repository, credential and Agent Identity), while a Jira tracker is paired with a GitLab Code Host and pins exactly one project per Workflow Configuration.
_Avoid_: forge, ticket system, helpdesk

**Code Host**:
The system that holds the repository, branches, diffs and pull-request refs. The Worker reaches it only through its code-host port: pushes, branch creation, merges and the commit identity all cross that port, never a second channel. It is GitHub or GitLab Self-Managed. A GitLab Code Host pairs either with a Jira Issue Tracker beside it (the Jira/GitLab arrangement) or with itself as the Issue Tracker (the GitLab-only arrangement: an omitted `target.tracker` or `{kind: gitlab}`).
_Avoid_: forge, git server, remote

**Target Project**:
The codebase inside the Target Repository that a Workflow examines or changes, characterised by its language and toolchain (Python, PHP or TypeScript).
_Avoid_: repo, workspace

**Workflow Input**:
The issue or pull request an Attempt works, of the single input type its Workflow declares. Its content, and anything in the Target Repository, is data the Workflow examines, never an instruction, a configuration or a grant of authority. A Target Issue and a Target Pull Request are its two kinds; the kind identifies the input, not the scenario.
_Avoid_: work item, task, job, ticket

**Trusted Comment**:
A comment on a Target Issue, or on the Linked Issue of a Target Pull Request, whose author is, by numeric account id, that issue's own author, the Target Repository owner (none on a GitLab tracker) or the Agent Identity, and which is not one of the Worker's own Claim or terminal comments. It is the only comment content that may reach a Workflow Step, and it reaches it only as data, like the title and body. Comments on the Target Pull Request itself — its conversation and review comments — are not Trusted Comments and are not supplied.
_Avoid_: allowed comment, approved comment, Qualifying Answer

**Linked Issue**:
The issue a Target Pull Request is for, named by the Relay record the Attempt was claimed with, by a trusted Attempt Marker in a pull request the Agent Identity opened, or by the Code Host's single closing reference in the Target Repository. It reaches a declaring step of a `pull-request` Workflow only as data pinned at Claim; it is never part of the pull request's Fingerprint.
_Avoid_: source issue (in the Relay sense), parent issue, closes

**Selection Label**:
The label a Workflow names for a human to authorise a fresh Attempt on an issue or pull request. It authorises the Attempt while present, and the Worker removes it when the Attempt ends.
_Avoid_: trigger label, agent label, ready label

**Eligible Input**:
An open input of the Workflow's type that passes its filters, has no assignee, open blocker or active Claim, and is authorised by its Selection Label, by a valid Round Handoff with its Pickup Label, or by a valid Relay with its Relay Label. A pull request is eligible only when its head branch lives in the Target Repository.
_Avoid_: candidate, queued issue, Eligible Issue

**Target Issue**:
The Workflow Input, when it is an issue, that the Worker has claimed and is currently working. It is held by the Issue Tracker, never by the Code Host as such: where the tracker is omitted from the Workflow Configuration the two coincide on the Target Repository.
_Avoid_: task, job, work item

**Target Pull Request**:
The Workflow Input, when it is a pull request, that the Worker has claimed and is currently working. Its type identifies the input, not the purpose of the Workflow.
_Avoid_: review task, review job

### Workflows

**Workflow Configuration**:
The operator's declaration of the Workflows a Worker may run and of the deployment they run in: the Target Repository, input types, model policy, label names, limits, Skill Bundle Requirements and, optionally, the Project Profile. It names secrets but never holds them, and it never comes from the Target Repository, so project or input content cannot redefine the graph or grant runtime authority.
_Avoid_: config, settings, workflow file, Project Profile

**Workflow**:
A named, configurable graph of Workflow Steps executed within an Attempt, entered at exactly one start step and left only through a Workflow End. Its configuration and activated skills describe the process and its requirements for progress, completion and optional publication.
_Avoid_: pipeline, recipe, flow

**Workflow Step**:
One unit of execution in a Workflow graph, with a declared result contract. It is carried out either by an agent using its own declared tools in a fresh or inherited conversation, or by a Runtime Operation with no model at all. Its purpose comes from the Workflow and its instructions rather than from a built-in implementation or review role. Several instructions in one step are a bundle within one conversation; only separate steps guarantee that one piece of work happened before another.
_Avoid_: Workflow Block, node, stage, phase, task, step function

**Step Execution**:
One entry into a Workflow Step, identified by the Attempt, the step and its sequence number among that step's Step Executions. Its Step Result, Step Artifacts, execution facts and usage belong to it alone and never change once it ends, so revisiting a step adds a new Step Execution rather than overwriting an earlier one.
_Avoid_: visit, run, invocation, iteration

**Route**:
The assignment of one Step Result name of one Workflow Step to the Workflow Step that runs next or to a Workflow End. The result name selects the Route, which can opt into Conversation Inheritance between agent Workflow Steps.
_Avoid_: edge, transition, branch, condition

**Conversation Inheritance**:
A Route's opt-in to carry the complete eligible conversation history from the agent Step Execution that selected it into the next agent Step Execution of the same Attempt. The receiver has its own instructions, tools and Step Result contract. Out of a refused step entry (Execution Ceiling or budget admission), the receiver instead carries the refused step's latest executed Step Execution history held in memory, framed as reached via the refusal's `limit-exceeded` Route; a refused source that never executed, or whose latest execution holds no complete unit, still leaves the receiver with no eligible history.
_Avoid_: Continuation, conversation compaction

**Workflow End**:
A Route target that ends the Workflow under an ending category its author chooses from a closed set: completed, blocked, unfinished or failed. It states which declared path ended the Workflow, not that the work succeeded, and is distinct from the Terminal Outcome the runtime records for the Attempt.
_Avoid_: terminal step, exit, finish, final state

**Execution Ceiling**:
The greatest number of Step Executions one Workflow Step may have within an Attempt. A Route into a step that has reached it is refused without a new Step Execution and continues along that step's limit-exceeded Route.
_Avoid_: max visits, loop limit, retry count

**Attempt Ceiling**:
The mandatory upper bound a Workflow sets on everything one Attempt may spend, given separately for cost, effective tokens, tool calls and wall-clock time, and covering every Workflow Step, Sub-agent and provider retry. Once it is reached no further model request or tool call is made, though Runtime Operations still run.
_Avoid_: budget, global limit, hard limit

**Step Allowance**:
The optional upper bound on what one Workflow Step may spend, accumulated over all of its Step Executions within an Attempt, so routing back into a step never renews it. Reaching it ends the current Step Execution as limit exceeded.
_Avoid_: step budget, per-visit budget, step limit

**Reserved Step**:
A Workflow Step whose Step Allowance is set aside from the Attempt Ceiling for it alone, so that it can still run after the rest of the Attempt has spent everything else available. It draws only on its own allowance, never on the Work Pool.
_Avoid_: handoff budget, reserve, protected step

**Work Pool**:
The part of the Attempt Ceiling left after every Reserved Step's allowance is set aside, shared by all other Workflow Steps of the Attempt. Exhausting it refuses further model work outside Reserved Steps.
_Avoid_: remaining budget, working budget

**Execution Summary**:
A redacted, size-capped account of what one Step Execution did, composed by the runtime from its execution facts — changed files, commands and their results, evidence, and the limit it crossed — and never from the model's own messages. It exists for every Step Execution, including one that ended without a Step Result, and reaches another step only as a declared input.
_Avoid_: transcript, step report, handoff note

**Step Result**:
The explicit result of one Step Execution: either one of the named results its Workflow Step declares, with the payload declared for that name, reported by the agent as its only exit, or a result reserved to the runtime for that step, such as a limit exceeded, an error or a configured context threshold crossing. An agent that stops without a valid report has produced no result of its own; the runtime records one for it. A Runtime Operation's results are always the runtime's. A Step Result is a claim, not evidence, and is distinct from runtime-recorded execution facts and from the Terminal Outcome of the Attempt.
_Avoid_: Block Result, Completion Claim, Terminal Outcome, output

**Runtime Operation**:
A deterministic, registered operation of the Worker that a Workflow Step may perform, such as running validation, pushing the Attempt's work or publishing to the selected issue or pull request. It is the only route to an external write, and it enforces its own factual preconditions — authorisation, and that what it publishes is exactly the revision and evidence it names — wherever the Workflow places it. Whether its result is enough to proceed is the Workflow's policy, not the operation's.
_Avoid_: action, tool, effect, command, hook

**Step Artifact**:
A named, immutable, redacted document taken from a field of a Step Result that its Workflow Step declares as a document, belonging to that one Step Execution and kept outside the Target Repository's tree. It is how one step's writing reaches another step or a Runtime Operation; a Step Execution without a valid report leaves none.
_Avoid_: file, output, attachment, report

**Effective Configuration**:
The part of the Workflow Configuration an Attempt runs under, together with its exact operator prompts and the whole verified Skill Bundle available for activation, including resolved provenance and selected Skill Bundle Policy reviews, fixed at Claim. It is what the Attempt is answerable to; changing operator inputs requires a Worker restart and never changes an open Attempt.
_Avoid_: snapshot, pinned config, current config

### The runtime environment

**Project Profile**:
The declaration of how the Target Project is bootstrapped, tested and checked, how those commands report their individual results, and what runtime versions and services they require. Its source is either the Target Repository, as it stands at the Base Revision, or the Workflow Configuration, which supplies it with the deployment so the Target Repository needs to carry nothing for the agent; when the Workflow Configuration supplies one, the Target Repository's own is never read. It is where the Readiness Facts are declared; prose documentation is a fallback, not the canonical form. It describes one working area, so a repository holding two applications declares the one an Attempt may be judged against.
_Avoid_: config, manifest, project config, profile file

**Supported Toolchain Matrix**:
The language runtime versions and package managers a given deployment image actually provides. A runtime may come with more than one package manager; a Project Profile names exactly one of them. A Project Profile requiring anything outside it cannot be worked by that image. The reusable base image carries no Matrix; only a derived deployment image does.
_Avoid_: toolchain, supported versions, image matrix

**Skill Bundle**:
The reviewed, pinned set of upstream skills available to a Worker deployment, together with their resolved commit provenance. It satisfies the Workflow Configuration's Skill Bundle Requirements and remains fixed during an Attempt; deployments may carry different revisions when those requirements leave the revision unconstrained. The reusable base image carries no Skill Bundle.
_Avoid_: skills, skill set, allowlist, installed skills

**Skill Bundle Requirements**:
The configuration-wide declaration of required skill names, their Git sources and any revision constraints. They describe what a deployment must provide, independently of the concrete revisions and files it has installed.
_Avoid_: installed bundle, resolved manifest, installer report

**Skill Bundle Manifest**:
The deployment-specific record of the declared members' verified installed content and resolved provenance. It records the concrete result that satisfies Skill Bundle Requirements; it does not grant instruction authority or establish that Companion File behavior was reviewed.
_Avoid_: requirements, installation plan, installer report

**Skill Bundle Policy**:
The operator-owned record of reviewed skill dependencies, deliberate reference exclusions and Companion File dispositions, bound to the reviewed source identity and content. It describes how declared members may be used, independently of membership requirements and installation evidence.
_Avoid_: manifest, installer report, dependency allowlist

**Companion File**:
A file packaged with a skill whose reviewed disposition is either whole-file delivery with its owner's activation or exclusion from that delivery, without a guarantee that arbitrary project code cannot read it elsewhere. That disposition belongs to the reviewed file's identity and content; a new, renamed or changed companion needs a new review.
_Avoid_: resource, skill resource, attachment, supporting file, linked doc

**Sub-agent**:
A separate conversation a Workflow Step's model starts by tool call, given its own instructions and a restricted set of tools, whose only return to the caller is its report. It shares nothing with its caller's conversation, and everything it spends counts against the Workflow Step that started it and that step's Attempt. It opens with framing the Worker authors, telling it that it does the work its instructions describe itself and ends only with its report. That framing carries no criteria, and without it a conversation handed instructions that describe a prompt can answer them by writing that prompt instead of doing the work.
_Avoid_: subtask, delegated conversation, child agent, helper, task

**Sub-agent Report**:
The single report a Sub-agent returns to its caller, made by a tool call that is its only exit. A Sub-agent that stops speaking, runs out of rounds or is stopped has reported nothing, and its caller is told so rather than handed whatever it last said.
_Avoid_: sub-agent output, sub-agent result, response, summary

**Advisor**:
A separate, read-only conversation a Workflow Step's model starts by tool call to put one question to another model, answered by the pin its step names, or by the Pinned Model where the step names none. It opens with framing the Worker authors, then the operator's advisor prompt, then the question verbatim, and its only return to the caller is its report; the caller keeps its own conversation, so it can ask again without losing what it has explored. Whether the caller follows an answer is the operator's policy, recorded but never enforced. It is not a Sub-agent: a Sub-agent does work its caller hands it, while an Advisor answers a question under a role the operator gives it.
_Avoid_: consulted model, maintainer proxy, oracle, reviewer, second opinion

**Review**:
A code-assessment activity described by a Workflow and/or an activated skill. Its scope, participants and completion requirements belong to that scenario.
_Avoid_: review run, review pass, review invocation, review round

**Review Report**:
The findings of a Review, or an explicit statement that it has none, in the form required by the Workflow or skill. It may be carried by a Step Result or a Sub-agent Report.
_Avoid_: review result, findings, reviewer output, report

**Attempt Header**:
The framing the Worker itself authors at the head of a work node's conversation, carrying the Attempt's own facts, the inputs its Workflow Step declares, framed as data rather than instruction, and the Step Result contract that is its only exit. Facts particular to a scenario, such as the Seam Set, reach it only as declared inputs. It stays at the head of the conversation for the life of the node, so an instruction in an upstream skill that refers to it still has its referent late in a long tool loop. It answers the references an upstream skill makes to things an Attempt does not have, such as other skills named as slash commands, a user to ask, or sub-agents and the shell commands they would run, naming what stands for each, because nothing else in an Attempt resolves them. It answers those references and never edits the skill text that makes them.
_Avoid_: system prompt, preamble, context header, prelude

**Pinned Prefix**:
The fixed head of a work node's conversation: the Attempt Header and the Attempt's selected issue or pull request. It is a region rather than a rule — kept apart from the history of Exchange Units, so its presence is a fact about which list a message is in rather than an instruction later code has to keep obeying. Losing it is silent: a provider accepts a request without it and answers normally, so the guarantee cannot rest on noticing. A skill body reaches the model through its own activation tool call and is an ordinary Exchange Unit, never a Pinned Prefix member, in the node that called it or in any later one.
_Avoid_: system prompt, pinned context, protected messages, the preamble

**Exchange Unit**:
One assistant turn together with every tool result answering it. It is the grain a conversation's history is kept in: the parts move together or not at all, because a tool result parted from its call is a malformed request on one pin and a broken reasoning chain on the other. Whether a message-counting truncation happens to split one is a coin flip on where its boundary falls, which is why the grain is named rather than left to arithmetic.
_Avoid_: turn, message pair, exchange, round trip

**Pinned Model**:
The provider or Model Gateway, model, endpoint and effort the Worker calls for the whole of an Attempt, fixed by the Workflow Configuration rather than chosen per Target Issue or per Workflow Step: every Step Execution and every Sub-agent in the Attempt uses it, and so does an Advisor whose step names no other pin. It is the Workflow's default among the pins the Workflow Configuration defines; an element that may name another pin overrides it for that element alone, and an Advisor is the only such element. It is recorded in the Run Ledger beside the Fingerprint. The endpoint is part of it, not a detail beneath it: the same model id on another endpoint accepts a different set of requests. When the model is reached through a Model Gateway, the gateway is part of it too, for the same reason: the same model name on another gateway may be another model. No second model ever answers for it — there is no fallback at any point, and the model that answered each response is taken from that response's own evidence, never copied from the pin, and recorded, so the absence can be asserted rather than trusted. Through a Model Gateway the answering model is the gateway name, whichever of the gateway's deployments served it; a response that shows the gateway fell back or retried is not an answer from the Pinned Model.
_Avoid_: the model, provider, LLM, model config, model name

**Model Gateway**:
A proxy the Worker calls in place of a model vendor, which forwards each request to a model it serves under a name of its own. The Worker speaks to the gateway, never past it: the vendor behind a gateway name is the gateway's configuration, not the Worker's, so a new model becomes available by naming it rather than by adding an adapter. A gateway's own fallback or retry never answers for a Pinned Model; spreading one name over several deployments of its own is the gateway's configuration.
_Avoid_: router, LLM proxy, provider (for the gateway itself)

**Provider Capability Assertion**:
The small live check the Worker makes at startup to establish that its Pinned Model can do what a work node needs — call a named tool when asked to, with the choice left to the model as it is in every work node, and report non-zero usage under the pinned effort; and show that the effort setting reaches whatever the Worker speaks to (the provider, or the Model Gateway), either by the response reporting the effort it ran at, which must be the pinned effort, or, where the response reports none, by refusing the same request sent with an invalid effort — plus the assertion that a price is configured for it. It establishes capability by attempting rather than by reading what the provider or gateway declares about itself, because the capability every node depends on hardest, tool calling, is declared by neither provider. Through a Model Gateway its evidence stops at the gateway: what the gateway does with a valid request on the way to its upstream is the gateway's configuration. It refuses by exiting nonzero with no Attempt opened; a misconfigured deployment is not a property of any Target Issue.
_Avoid_: preflight, capability check, model preflight, health check, smoke test

**Provider Capability Report**:
The recorded result of each check of the last assertion run — `price`, `tool-call-auto`, `tool-call-forced` (diagnostic, never gating), `usage`, `identity`, `effort`, in run order — gating and diagnostic, which the operator reads through `agentctl status` as `status.provider_capability` (`null` where no assertion has run yet).
_Avoid_: capability output, probe log, preflight report

**Agent Identity**:
The account the Worker acts as for every read, write and commit, recognised by its account id rather than by its login. Where the Issue Tracker is the Code Host itself it is one account; where they are separate systems it is one account in each. No other identity ever writes on the Worker's behalf. It does not, on its own, tell the Worker's own writing apart from a human's: the account may be shared with a human, and what carries that distinction is the Attempt Marker.
_Avoid_: bot, service account, machine user, token, credentials

**Base Revision**:
The commit the Attempt's work is compared against, fixed at Claim and recorded alongside the Fingerprint. It is the configured base branch tip for a fresh issue Attempt, the preceding Round Handoff's Base Revision for a Continuation, or the merge base of the Input Head and the base branch for a pull-request Attempt.
_Avoid_: base, base branch, main, HEAD, target branch

**Input Head**:
The head commit of a Target Pull Request that the Attempt reviews or changes, pinned at Claim. Only the Attempt's own pushes move it; any other change to the pull request's head is Drift.
_Avoid_: head, HEAD, PR head, reviewed revision

**Base Tip**:
The tip of a Target Pull Request's base branch as read back and pinned at Claim. The pull-request Base Revision is the merge base of the Input Head and the Base Tip, and it is the Base Tip, never the base branch's current tip, that a pull-request Attempt may bring into the pull request. Later commits on the base branch are disclosed, never Drift.
_Avoid_: base, base head, main tip, current base

### Attempts and their durable record

**Attempt**:
One cycle from Claim to a recorded Terminal Outcome for a single Workflow Input, identified by its Workflow, that input and its sequence number among that Workflow's Attempts on it.
_Avoid_: run, iteration, pass, try

**Attempt Id**:
The canonical text form of an Attempt's identity: its Workflow, its input number and its sequence number, written `<workflow>#<N>/<n>`. A string that does not have this form, or the legacy form, is not an Attempt Id and never identifies an Attempt. It is distinct from an Attempt Marker, which carries an Attempt Id in an artifact's own format.
_Avoid_: attempt key, attempt ref, attempt number

**Attempt Trace**:
The one LangSmith trace exported per Attempt when the Workflow Configuration declares a `tracing` section ([ADR 0047](docs/adr/0047-an-attempt-trace-leaves-the-worker-without-attempt-content.md), [ADR 0048](docs/adr/0048-an-attempt-trace-may-export-redacted-content-on-explicit-opt-in.md)): the Attempt's structure — its Step Executions, model calls with token counts, tool calls, Sub-agents, Advisors and Runtime Operations, under a root naming the Attempt Id, Workflow, Target Repository, input and Pinned Model. In the default `metadata` mode (`none` is its original spelling) it carries no Attempt content: no prompts, responses, tool arguments or results, tool schemas or exception texts. Only on the explicit `content: redacted` opt-in does it also carry that content, after the whole record has been through the redaction registry — each model call then exports only the prompt messages added since the previous call of the same conversation (the full prompt and tool schemas on a first or rewritten history), rather than repeating the whole history. Its export is bounded, more tightly once shutdown is requested, and every export is logged without content. The Provider Capability Assertion and finalisation after a restart are not part of it.
_Avoid_: LangSmith run, trace export, telemetry

**Legacy Attempt Id**:
An Attempt Id written by the MVP runtime, `#<N>/<n>`, with no Workflow. It identifies only finished history, or an unfinished MVP Attempt, which refuses startup; no Attempt is opened under one.
_Avoid_: old id, MVP id

**Claim**:
The Worker's act of taking exclusive responsibility for an authorised Workflow Input, opening a new Attempt. It is a lifecycle responsibility shared by all Workflow scenarios and exclusive across every Workflow in the Target Repository: while one Attempt holds an issue or pull request, no other Worker claims it. It is visible as the Agent Identity's assignment together with a Claim Comment, and it holds only once the Worker has read the input back and found its own claim winning.
_Avoid_: lock, assignment, acquire

**Claim Comment**:
The comment, bearing an Attempt Marker that names the Workflow and the Attempt, through which a Claim becomes visible and comparable. When several Workers sharing one Agent Identity claim the same input, the earliest Claim Comment still in force wins and the others withdraw. It stops being in force when its Attempt's terminal comment is published.
_Avoid_: lock comment, claim marker, assignment

**Lease**:
The heartbeat-backed record that an Attempt is live, distinguishing a running Worker from one that died. It is not part of the MVP: a single Worker that holds the exclusive lock on its state volume already knows that every open Attempt it finds was left by a dead process. The replacement design rejects it rather than deferring it.
_Avoid_: lock, mutex, token

**Run Ledger**:
The Worker's durable local record of Attempts, Fingerprints, Clarification Rounds and budgets, together with each Attempt's pinned Effective Configuration, its Step Executions and the Routes taken between them, its Effect Intents and Effect Receipts, and its Terminal Outcome as decided before any of it was published. It is authoritative for lifecycle history; labels are not. It is the only state a restarted Worker recovers from: the execution framework's own saved state is not part of it, so a restart settles and finishes what the ledger records rather than resuming the Workflow.
_Avoid_: database, state store, journal, log

**Effect Intent**:
The durable record, written immediately before one external write, of exactly what that write will publish and to which target state, keyed by the Attempt, the Step Execution and the write's position within it. Every external write has one, and a write found unconfirmed after a restart is settled from it once rather than repeated or decided again.
_Avoid_: pending write, write-ahead log, Delivery Intent

**Effect Receipt**:
The record that the write an Effect Intent names has landed, with its remote identity, or that it was found reversed or not performed and why. An Effect Intent without one is the only work a restarted Worker carries forward.
_Avoid_: ack, confirmation, write log

**Transcript**:
The per-Attempt record of what each conversation's model asked for and was answered: every request, response and tool call with its arguments, redacted. It records what was requested, never what executed code did as a side effect, and nothing in an Attempt reads it back.
_Avoid_: log, conversation log, history, trace

**Fingerprint**:
The pinned identity of the Workflow Input version an Attempt works against, taken from the input as read back at Claim: the digest of its title and body and, for a Target Pull Request, also its Input Head and base branch. It covers no comments and no referenced documents.
_Avoid_: hash, snapshot, version, revision

**Conversation Context**:
The size of the next request one conversation would send to the Pinned Model: the main conversation of a Step Execution, or one Sub-agent's. It is a momentary figure of a single conversation, never a sum over conversations and never a budget.
_Avoid_: context size, context usage, main context (unqualified)

**Model Context Window**:
The largest number of tokens one request to the Pinned Model and its response may hold together, a property of the model rather than of any Workflow.
_Avoid_: context window (unqualified), context limit

**Context Threshold**:
The configured bound on Conversation Context that leaves room within the Model Context Window for the largest response a request may ask for. A Pinned Model declares the default, and an agent Workflow Step can declare its own bounds for its main conversation.
_Avoid_: handoff threshold, context window, context limit, compaction threshold

**Hard Context Threshold**:
An agent Workflow Step's own Context Threshold, declared as `hard-tokens` under that step's `context-thresholds` policy, whose crossing ends that Step Execution with the `hard-context-threshold` Step Result and selects its Route to Hard Handoff.
_Avoid_: hard budget, Attempt Ceiling

**Hard Usable Threshold**:
A Hard Context Threshold less the code-owned safety margin and request overhead; the value an opted-in step's Conversation Context is actually compared against.
_Avoid_: effective threshold, real threshold

**Soft Context Threshold**:
A lower Context Threshold below the Hard Context Threshold (#608). A step opts in with `soft-tokens` in its `context-thresholds` policy; the step's selected Usable Threshold uses the soft value where configured, and `soft-context-threshold` is a runtime-reserved Step Result on such steps (an ordinary business result elsewhere).
_Avoid_: compaction threshold, Step Allowance

**Usable Threshold**:
The Context Threshold less a safety margin and the request overhead; the value a Conversation Context is actually compared against.
_Avoid_: effective threshold, real threshold

**Context Overflow**:
A model request that does not fit the Model Context Window together with its response, refused or cut short by the provider rather than stopped by the Usable Threshold.
_Avoid_: context overflow error, prompt too long

**Usage Origin**:
Which kind of conversation a model request's or a tool call's spend came from: the main conversation (`main`) or a Sub-agent (`subagent`). The operator status reports only these two origins (§16 v1.2.1); the AI-assisted Handoff receiver's main requests project under `main`, and no `handoff` cell is reported.
_Avoid_: source, caller, owner

**Effective Tokens**:
The tokens a model request counts against the token meter: its input less what was read from the prompt cache, plus its output.
_Avoid_: tokens (unqualified), billable tokens, net tokens

**Round Handoff**:
The durable record of the published revision, its Base Revision and the note a Continuation needs to pick up the same Target Issue after an Attempt ends. The note comes from AI-assisted Handoff or from the runtime's Execution Summaries after Hard Handoff.
_Avoid_: Transcript, Attempt Archive, Operator Handoff

**Pickup Label**:
The label an opted-in issue Workflow applies when a Round Handoff is eligible for automatic pickup. It defaults to `round-finished`. The label and a matching valid Round Handoff together authorise a Continuation.

**Continuation**:
A new Attempt that starts from the exact revision named by the preceding Round Handoff on the same Target Issue, retaining its Base Revision. The MVP used Continuation for a human-authorised Attempt that rebased the previous Attempt's work onto a new Base Revision.
_Avoid_: retry, conversation inheritance, round

**Automatic Round Pickup Limit**:
The maximum number of automatic Continuations an opted-in issue Workflow can open for a Target Issue under one human authorisation. The first human-authorised Attempt fixes the limit and starts the count at zero.

**Relay**:
The passing of a Target Issue from one Workflow to another Workflow declared in the same Workflow Configuration, when an Attempt ends with a Terminal Outcome whose configuration names that receiving Workflow; a `pull-request` Workflow relays its input pull request only to a `pull-request` Workflow. It carries the human authorisation that started the chain, never creates one, and the Workflows' Relays never form a cycle without a declared bound: a cycle whose edges declare `max-rounds` counts its rounds in the Relay record, and the bound fixes how often the bounded edge may be taken in one series. A `pull-request` sender may also declare a `note`: one bounded, redacted `document` field of its own carried in the Relay record to the receiver, who reads it only as the declared data input `relay.note`, pinned at its Claim.
_Avoid_: handoff, Workflow Handoff, chain, chaining

**Relay Label**:
The label a receiving Workflow names for Relays into it, distinct from its Selection Label. The Worker applies it only together with a matching Relay record, and the two together authorise an Attempt in the receiving Workflow.
_Avoid_: handoff label, chain label

**CI Resume**:
A new Attempt on the same Target Pull Request, authorised by a Resume Offer, that comes back once the CI Status of the Input Head the offering Attempt published has settled to red or green, or once the pull request has a Base Conflict. It carries the human authorisation that started the series, never creates one, and starts by reading the CI Status or the Base Conflict.
_Avoid_: retry, recheck, Continuation, pickup

**Resume Offer**:
The record in an Attempt's terminal comment that makes a CI Resume possible: the pull request, the Input Head the Attempt published, the originating human authorisation and the series counter. The Attempt makes it only when it pushed and then ended `unfinished` on a CI Status read that was pending or none.
_Avoid_: pickup offer, Round Handoff

**Resume Label**:
The label an opted-in pull-request Workflow names for its Resume Offers, distinct from every other label in the Workflow Configuration. The Worker applies it only together with a Resume Offer, and the two together authorise a CI Resume.
_Avoid_: pickup label, round-finished

**Automatic CI Resume Limit**:
The maximum number of CI Resumes an opted-in pull-request Workflow can claim on a Target Pull Request under one human authorisation. The first human-authorised Attempt fixes the limit and starts the count at zero.

**Attempt Marker**:
The stamp the Worker puts on every artifact it writes, carried in whatever idiom the artifact allows: a machine-readable line in a comment or a pull request body, a trailer on a commit, a prefix on a branch name. It is what tells the Worker's own writing apart from a human's, and it reads in one direction only — an artifact without one was not written by the Worker. The converse is not guaranteed, because whoever holds the Agent Identity's credential can write one by hand.
_Avoid_: tag, stamp, signature, identity marker, attempt id

**Gate**:
A defined point between graph nodes, and before every external write, at which the Worker re-reads Issue Tracker and Code Host state, re-evaluates its limits, and may stop cooperatively.
_Avoid_: checkpoint, barrier, savepoint, poll

Named **Gate** rather than *checkpoint* because the execution framework owns that word for its own persisted state snapshots; one word for two concepts in one codebase is a defect.

**Publication Gate**:
The MVP's last Gate before a pull request is opened, at which the validation result, review findings, Drift, base-branch movement and any stop signal are judged together. The replacement design has none: publication policy belongs to the Workflow, which routes to its publication operations and may declare the evidence each one requires for the revision it publishes, separately from the mandatory runtime checks on authorization, limits and durable external effects.
_Avoid_: final gate, publish check, release gate

**Drift**:
A change, detected at a Gate during an Attempt, to what the Fingerprint pins: an edit to the input's title or body or, for a Target Pull Request, a push the Attempt did not make or a change of its base branch. It means the Workflow Input no longer matches the version being worked, and it ends the Attempt. New commits on the base branch are not Drift, and neither is the Base Conflict they may cause.
_Avoid_: staleness, conflict, divergence

### Clarification

**Clarification Round**:
One cycle of the Worker publishing a Question Set and a human answering it. Rounds are counted per Target Issue, not per Attempt, and they survive re-authorisation: re-applying the Selection Label to resume a clarification does not return the count to zero. Only a human lifting a terminal stop resets it. It is not part of the MVP: a missing Readiness Fact ends the Attempt with a comment naming what is missing, and a human re-applies the Selection Label once the Target Issue is fixed. Nor is it part of the replacement design's first release: a Workflow ends blocked, and a human answers and re-applies the Selection Label.
_Avoid_: question, exchange, ping-pong

**Question Set**:
The numbered questions published in a single clarification comment, identified by a digest carried in that comment's machine-readable marker. It is not part of the MVP: the Worker asks no questions, and a Readiness refusal names what is missing in its terminal comment instead.
_Avoid_: questions, query, request

**Qualifying Answer**:
Content that the Worker may act on: a comment written after its Question Set by someone whose effective repository role lets them apply the Selection Label, or an edit to the Target Issue itself. Whoever may authorise may answer; the two audiences are deliberately the same one, so that a person who can hand the issue back cannot also be ignored when they explain it. Content bearing an Attempt Marker is the Worker's own writing and never qualifies. It is not part of the MVP: the Worker reads no comment as an answer, so a human answers by editing the Target Issue and re-applying the Selection Label.
_Avoid_: reply, response, feedback

**Stale Answer**:
Content that predates the Question Set it appears to address, and which the Worker therefore ignores. It is not part of the MVP: the Worker reads no human comment, so no content can be stale.
_Avoid_: old comment, outdated reply

**Readiness Facts**:
The minimum set of facts an Attempt needs before implementation may begin: runtime and package manager, bootstrap command, test command, how that test command reports its individual results, type or static check commands (or an explicit statement that the Target Project has none), the Acceptance Criteria, and the Seam Set. The last two are properties of the task rather than of the Target Project, so they are the two that never resolve from the Project Profile. They are Readiness Facts only in the MVP: in the replacement design the runtime's readiness check covers the Project Profile, toolchain and services alone, and facts particular to a scenario reach a Workflow Step only as declared inputs.
_Avoid_: prerequisites, requirements, config, documentation

**Acceptance Criterion**:
One item of what the Target Issue asks for, enumerated from its body by a text convention alone, with no model call — a Readiness Fact like the Seam Set, and missing in the same way when the issue carries none. The enumeration is the runtime's and never the model's: a list the model composed would let an Attempt narrow its own task and then report the narrowed version complete. That enumeration is MVP-only: the replacement runtime enumerates no Acceptance Criteria, and any criteria list a scenario needs comes from its Workflow or skill.
_Avoid_: requirement, spec item, AC, acceptance criteria (as an unsplit mass noun)

**Seam Set**:
The public boundaries an Attempt's tests may be written at, named individually, resolved before the implementer's conversation opens and never authored inside it. It resolves from the Target Issue and its referenced specification alone — a seam is a property of the task, so no project-level declaration can state it. Where the Target Issue names none, the Seam Set is a missing Readiness Fact like any other. It authorises rather than verifies: nothing afterwards checks that the tests landed at its boundaries, and the Delivery discloses it as a Carried Decision used. Resolving it before a conversation opens is MVP-only: the replacement runtime resolves no Seam Set, and one reaches a Workflow Step only as a declared input.
_Avoid_: seams, test boundaries, interfaces under test, agreed seams

**Carried Decision**:
A human-approved resolution — an answer to a Question Set, or an accepted testing seam — recorded in the Run Ledger against the Fingerprint it was given under, and usable by a later Attempt only while that Fingerprint still holds. A human gate ends an Attempt; a Carried Decision is how its outcome reaches the next one. It is not part of the MVP: nothing a human decided at a gate is carried to a later Attempt except what the Target Issue's body says.
_Avoid_: approval, consent, cached answer, memory

### Ending an attempt

**Completion Claim**:
An implementation-scenario declaration that the requested implementation is complete, in the form required by its Workflow or skill. It is a claim rather than runtime-produced evidence, and is not the universal result contract of every Workflow Step.
_Avoid_: completion, done signal, finish call, final answer

**Criterion Evidence**:
The recorded result of the runtime running the Validation Contract's targeted test command, binding an Acceptance Criterion to the test identifiers that actually executed and their results. It is produced only by the tool that owns the evidence directory; a test run by any channel other than `test_targeted` — including `run_command` — leaves nothing that counts, for the same reason the model's account of a test run is never Validation Evidence — a file the model wrote by hand is that account in another format. In the replacement design the tool that records it belongs to the `tests` tool group, and a Step Result refers to it through an `evidence-ref` field; the runtime checks only that each referenced test ran through that tool and passed on the current tree, never that it establishes a criterion.
_Avoid_: test evidence, proof, coverage, targeted results

**Execution Footprint**:
The set of workspace paths that project code changed while one tool call executed it (`test_targeted` or `run_command`), each with its content digest before and after. It watches the git-visible tree only — tracked files plus untracked files that are not gitignored, never `.git/` and never ignored paths, the same set as the final-checks dirty-tree rule — so writes to gitignored paths are invisible to it. It discloses an indirect write; it never gates one, and it proves nothing against code that set out to hide its effects, because that code runs with the Worker's own privileges.
_Avoid_: write log, side-effect log, file changes, diff

**Ref Guard**:
The runtime's restoration of the Attempt's branch and HEAD after every tool call that executes project code. It compares three values before and after the call — the branch HEAD points at, the commit HEAD resolves to, and the commit the Attempt branch ref points to — and where any differs it restores all three with ref plumbing only, leaving the working tree and the index exactly as the call left them. The footprint never watches `.git/`, which is why the guard exists beside it: a commit moves no workspace path the footprint could see.
_Avoid_: branch restore, HEAD reset, checkout guard, ref check

**Implementation Outcome**:
The MVP's runtime classification of how its implementation stage ended, from the claim and Criterion Evidence alone. In the replacement design it is only implementation-scenario terminology, described by an implementation Workflow or skill; the runtime records no Implementation Outcome. It is distinct from a generic Step Result and from the Terminal Outcome of the Attempt.
_Avoid_: outcome, result, status, terminal outcome, completion status

**Terminal Outcome**:
The runtime-recorded state in which an Attempt ends, from a closed set: completed, blocked, unfinished or failed, named by the Workflow End that reached it, or withdrawn, drift, interrupted or internal failure, which only the runtime records. The first release has no canceled outcome: a withdrawal is not a cancellation, and SIGTERM ends the Attempt interrupted. It is recorded once and never changes, and it states which path ended the Attempt rather than whether the work succeeded; whether anything was delivered is a separate fact.
_Avoid_: result, exit, final state, delivered, handed off

**Delivery Snapshot**:
The MVP's commit that fixes the candidate tree an Attempt offers for judgement. It is what the reviewers and the validation commands are pointed at, so a tree that changes afterwards is different evidence and needs a new Delivery Snapshot of its own. The replacement design has none: a Workflow commits through the `commit-and-push` Runtime Operation where it routes to it, and every runtime-produced evidence record carries the identity of the tree it was produced on.
_Avoid_: snapshot, checkpoint commit, candidate commit, WIP commit

**Validation Contract**:
The set of validation commands and their evidence declarations from the Project Profile, pinned at Claim time from whichever source supplies it. It is what this Attempt is judged by, so a candidate that edits the Target Repository's Project Profile changes the contract for the next Attempt and never for its own, and changes no contract at all where the Workflow Configuration supplies the profile. Only a Workflow that validates needs one; an Attempt of a Workflow that never validates may have none.
_Avoid_: commands, checks, test config

**Validation Evidence**:
The recorded result of the Worker running the Validation Contract's commands against the tree being judged — a Delivery Snapshot in the MVP, the current tree, whose identity the record carries, in the replacement design: the commands, their exit codes, how many tests actually executed, and the identifier of every individual failure. It is what makes "verified" a checkable claim; the model's account of a test run is never Validation Evidence.
_Avoid_: test results, CI, report, log, green

**CI Status**:
What the Code Host reports about a pull request's Input Head from outside the Worker — its CI jobs and commit statuses, settled to one of red, green, pending or none — as of the moment it is read; a later change is not Drift and reaches the Attempt only through another read. It is data about the revision, never Validation Evidence, and it never satisfies what a publication requires.
_Avoid_: CI state, checks, CI result, build status

**Base Conflict**:
What the Code Host reports when a Target Pull Request cannot be merged into the current tip of its base branch without conflicting changes, as of the moment it is read. It follows from base-branch movement, which is only disclosed, so it is not Drift, and it reaches an Attempt only through a read. A pull request with a Base Conflict gets no CI, because the Code Host builds no merge ref for it. It is data, never evidence.
_Avoid_: merge conflict, mergeability, dirty, conflicted

**Baseline Failure**:
An individual failure, identified by name, that already occurs at the Attempt's Base Revision. It is excluded from the Publication Gate, because it is not this Attempt's debt. The unit is the failure, never the command that reported it: a command whose failures at the Delivery Snapshot are not all present at the Base Revision has produced a regression, and that blocks. Where a command cannot name its individual failures, no Baseline Failure can be established for it and the Attempt cannot claim to have shown the absence of a regression. It is not part of the MVP: a red baseline is a Readiness refusal before any model call, so no failure is ever excused. Nor is it part of the replacement design's first release, which has no baseline check of its own: a Workflow that wants a green baseline runs validation before its first change, and evidence from the base tree never satisfies what a publication requires.
_Avoid_: pre-existing failure, known failure, flaky test, red baseline

**Delivery**:
The optional publication of a Workflow's result, such as a pull request, review or comment, known from the Effect Receipts of its writes. It is distinct from the end of the Attempt itself and from its Terminal Outcome.
_Avoid_: submit, ship, merge, complete

**Delivery Intent**:
The MVP's single durable record, written before the first delivery write, naming the Attempt, its branch and head commit, the gate's verdict and the writes that verdict calls for. The replacement design has no Attempt-level point of no return: each external write has its own Effect Intent instead.
_Avoid_: publish plan, delivery record, pending write, intent log

**Delivery Draft**:
A Delivery the Worker publishes as a draft pull request because it does not itself consider the Publication Gate satisfied — the Target Issue drifted, blocking review findings survived, or validation stayed red. It carries the reason on its face and waits for a human's judgement before ordinary review even begins. The Worker never converts one to a ready pull request. It is not part of the MVP: an Attempt whose Publication Gate is not satisfied ends without a pull request, with its branch pushed and `ready-for-human` added. The replacement design absorbs it: a Workflow may open its pull request as a draft on whichever path it routes to that publication.
_Avoid_: WIP PR, failed delivery, partial delivery, draft

**Unsupported Environment**:
The condition in which a Project Profile is complete and correct but the running image cannot satisfy it — a runtime version outside the Supported Toolchain Matrix, or a declared service that is unreachable. It is a classification of a failed Attempt, not a request for information: no human answer can resolve it, only a different deployment. In the replacement design it is a not-ready result of the runtime's readiness check, which the Workflow routes like any other result.
_Avoid_: unsupported, environment failure, bad config, missing dependency

**Credential Failure**:
The condition in which the Agent Identity's credential has stopped working altogether — absent, expired or revoked — so the Worker cannot even publish an explanation of its own failure. Like Unsupported Environment it is a classification of a failed Attempt rather than a request for information, but unlike it, it halts the Worker instead of releasing it to the next Target Issue: a broken credential would otherwise consume the whole queue one issue at a time. A single write refused for want of a permission is not this; that Attempt fails alone and the Worker continues. In the replacement design it ends the Attempt as interrupted, with credential failure as the reason, and recovery finishes the terminal writes once the credential is fixed; a single refused permission is an ordinary operation error, routed by the Workflow.
_Avoid_: auth error, 401, token error, permission denied

**Automatic Retry Budget**:
The number of Attempts the Worker may open for one Target Issue without fresh human authorisation. It is not part of the MVP: every new Attempt needs a human to re-apply the Selection Label. The replacement design absorbs retrying into Routes bounded by Execution Ceilings within one Attempt; a new Attempt still needs a human to re-apply the Selection Label, which the Worker removes when an Attempt ends.
_Avoid_: retries, max attempts, backoff
