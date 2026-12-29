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
