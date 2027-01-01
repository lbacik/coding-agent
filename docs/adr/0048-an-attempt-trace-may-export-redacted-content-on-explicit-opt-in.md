---
status: accepted
---

# An Attempt Trace may export redacted content on explicit opt-in

ADR 0047 gave LangSmith a content-free Attempt Trace and refused
`content: redacted` until a redacted mode existed with its own
decision. This is that decision (#890, from the #888 spec).

`tracing.content` now admits `metadata` (the default, also when the key
is omitted), `none` (ADR 0047's original spelling of the same
content-free mode, kept for existing configurations) and `redacted`:

- **Metadata mode is unchanged.** No prompts, responses, tool
  arguments, tool results, tool schemas or exception texts leave the
  Worker; run inputs are empty and an error is the exception's class
  name only.
- **`redacted` is an explicit opt-in only.** The model-request and
  tool-call seams record prompt messages, tool schemas and the
  response on the `llm` span, and tool arguments, the tool schema and
  the result on the `tool` span; a span that raises records the
  exception text. Nothing is recorded in metadata mode.
- **Redaction is whole-record and single-path.** At export, every run
  record — inputs, outputs, error text, tool schemas, metadata, name —
  passes through the one redaction registry (§18 of the MVP runtime
  contract), including the registry's JSON-escaped secret forms, and
  a registered secret is replaced by `«redacted:<name>»`. There is no
  second redaction path in the exporter. If redacting or serialising
  a record fails, or a secret survives redaction, the record is
  dropped and never exported raw; the remaining records still post.
- **The operator is warned in the guide.** Redacted mode sends Target
  Project source code to the configured service, and redaction
  removes registered secrets only — unregistered credentials and all
  other content leave as-is.

## Consequences

- Existing configurations saying `content: none` keep working with
  unchanged meaning; omitting `content` in a new section gets the
  default content-free `metadata` mode, never redacted content.
- Effective Configuration pinning is unchanged in shape: it records
  the `content` value as configured (or the default), never a key.
- The export stays best-effort and bounded exactly as ADR 0047 set
  out: dropping a record warns without changing the Attempt's
  outcome.
- *(Later addition, #1007: in `redacted` mode each `llm` run no longer
  repeats its whole prompt history. Keyed by the run's parent span —
  the step span for main calls, the `advisor` span for Advisor calls,
  a per-member `subagent` span for Sub-agent members, never across
  conversations — the first call of a conversation, and any call
  whose messages do not extend the previous call's as a prefix
  (a handoff, a compaction, an edited or shorter history), exports
  the full messages and tools with `messages_delta_from: null`. A
  prefix-extending call exports only the added suffix, with
  `messages_delta_from` naming the previous run's id, and omits
  `tools` when they are unchanged (present in full when they change);
  unchanged history is an empty suffix. A reader reconstructs a
  call's full prompt by following those ids; an absent marker means
  a legacy full snapshot, a full reset is self-contained, and a
  dropped predecessor leaves dependent deltas visibly incomplete
  rather than silently partial. Whole-record redaction, per-record
  dropping and metadata mode are unchanged; the historical decision
  above is otherwise unchanged.)*
