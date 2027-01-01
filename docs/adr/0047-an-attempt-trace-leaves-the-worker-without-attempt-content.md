---
status: accepted
---

# An Attempt Trace leaves the Worker without Attempt content

An operator may add an optional file-level `tracing` section to the Workflow
Configuration (`version: 4` and `version: 5`) and get one content-free
**Attempt Trace** per Attempt in LangSmith (#889, building on #887). The
section is:

```yaml
tracing:
  kind: langsmith
  content: none
  api-key-env: LANGSMITH_API_KEY
  url: https://api.smith.langchain.com   # or url-env: LANGSMITH_ENDPOINT
```

`kind` today admits only `langsmith`. `content` today admits only `none`:
no prompts, responses, tool arguments, tool results, tool schemas or
exception texts leave the Worker. The value `redacted` is recognised but
refused until a redacted mode exists, with a refusal that says so. The
credential is named, never given: `api-key-env` names the environment
variable holding the LangSmith API key and an inline `api-key` is refused.
Exactly one of `url` (a literal `http`/`https` address with a host, no
userinfo, query or fragment) and `url-env` (the name of the variable holding
the address) is required; both or neither is refused. Every refusal names
its YAML path (§2.9 of the step-workflow runtime contract).

At `run` startup the named variables — including `LANGSMITH_API_KEY` and
`LANGSMITH_ENDPOINT` when they are the ones named — are resolved before the
environment is cleared, the key joins the redaction registry, and the named
variables are then removed from the process environment (and stripped from
child-process environments), so only the configured export can use them. A
missing key, or a missing or malformed address, refuses startup before any
Attempt opens. LangSmith's native LangChain tracing stays disabled
process-wide always (#887): building a model or calling a tool does not turn
a configured export off, because the resolved key and address live in the
Worker's startup state, never read back from the environment. Without the
section nothing changes.

## Why

- **Structure without content.** The trace answers "where did the Attempt
  spend its rounds, tools, Sub-agents and Advisors, and how did it end?"
  without carrying anything the Attempt read or wrote. One trace per Attempt
  has the Attempt Id, Workflow, Target Repository, input number and Pinned
  Model on its root; Step Executions appear as steps containing their model
  calls (with token counts from the reported usage), tool calls, Sub-agents
  and Advisors; Runtime Operations appear as steps. Run inputs are always
  empty, an error carries the exception's class name only, and export is
  **allowed by list**: run fields and metadata keys are built from closed
  allowlists at serialisation, so a new field offered by a future SDK
  version is dropped by default rather than exported.
- **The Provider Capability Assertion and finalisation after a restart are
  not exported.** The recorder is ambient only around the Workflow run
  itself, so startup capability work and recovery finalisation record
  nothing.
- **The SDK client is not used for export.** Probing the installed LangSmith
  SDK (0.14.17) showed its batch ingest taking ~15 s against a closed port
  (retry backoff) and its failure logging printing a partially masked API
  key — both violating this decision's bounds. The Worker instead posts the
  SDK's batch body shape (`{"post": [...]}` to `{url}/runs/batch`) directly
  over a short-timeout HTTP client: one attempt, no retries, with one total
  2-second bound on the whole request (#913). httpx's timeout limits each
  connect, read and write separately, so a server dripping one byte at a
  time could otherwise hold the POST open indefinitely (12.1 s observed
  against a local drip server); the POST therefore runs in a daemon thread
  joined for at most 2 seconds, while building and redacting the records
  stays in the calling thread. On timeout the export returns failure with
  one warning naming `TimeoutError`; a request that finishes later prints
  and raises nothing, and the daemon thread never delays process exit. The
  export also runs after the Attempt is finalised on the normal path —
  root finished, then finalisation (terminal comment and labels), then
  export — and still runs exactly once if finalisation raises, after which
  that exception propagates unchanged; on the workflow-error path it runs
  after the root is finished with the error, before re-raising. A rejected
  key (401/403) or an unreachable server logs one warning naming the status
  or exception type only — never the key, never in part, never a server
  body — and the Attempt ends with the same outcome it would have had;
  SIGTERM completion stays within `worker.shutdown-grace-seconds`.
- **The section is pinned without the key.** The Effective Configuration
  records the section's kind, content, the variable *names* and the literal
  `url` when one is set, never the key value. Without the section, existing
  Effective Configuration digests are unchanged.

## Consequences

- `content: redacted` needs its own decision before it can be accepted: a
  redacted-content mode would have to say exactly which fields may leave,
  through the same allowlist recorder, and until then it is refused rather
  than silently treated as `none`. *(That decision is
  [ADR 0048](0048-an-attempt-trace-may-export-redacted-content-on-explicit-opt-in.md)
  (#890); the metadata mode above remains the default.)*
- Widening the export (new kinds, new metadata keys, new run fields) is a
  deliberate allowlist change with a sentinel test, never a consequence of
  an SDK upgrade.
- The export is best-effort by design: LangSmith being down, slow or
  refusing the key never changes an Attempt's outcome, and no Attempt waits
  on it beyond the single bounded attempt.
- *(Later addition, #1009: the section gained an optional `project` key
  naming the LangSmith project every exported run is posted under. It
  defaults to `coding-agent` — the fixed name every export used before —
  so several deployments can be kept apart in one workspace, an omitted
  key and an explicit `project: coding-agent` pin identically in the
  Effective Configuration, and configurations without the section keep
  their existing digests. The historical decision above is unchanged.)*
- *(Later addition, #1007: the single POST's one total bound is now
  10 seconds rather than 2, still one attempt with no retries. Once
  shutdown has been requested the bound is the short 2 seconds: at
  most 2 seconds in total when shutdown was requested before the POST
  starts, and at most 2 more seconds from when a mid-export request
  is observed, never more than the 10 seconds in total. Every export
  logs one outcome line — result, body size in bytes, run count,
  dropped count and POST-wait duration, never content, a key in any
  part, or a server body — so an oversized trace is visible instead
  of silently lost. Splitting the trace into several requests,
  compression, retries and fetching the server's size limit at export
  stay out of scope until those logs show bodies approaching it.
  The 2-second shutdown wait alone does not guarantee the remaining
  shutdown grace: how much grace finalisation has already spent, and
  the grace deadline itself, remain the separate finalisation
  contract. The historical decision above is otherwise unchanged.)*
