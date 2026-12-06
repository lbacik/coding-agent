---
status: accepted
---

# The GitHub REST API address is a Workflow Configuration setting

Decided in the triage of
[#815](https://github.com/lbacik/coding-agent/issues/815). The Conformance
Harness ([#816](https://github.com/lbacik/coding-agent/issues/816)) needs to
point a containerised Worker at a fake GitHub API run as a sidecar. Today
every GitHub adapter reaches `https://api.github.com` and nothing else. The
harness drives the real image and writes its Workflow Configuration into the
state volume, so it can steer the Worker only through what the production
entry paths read. A seam that only tests can construct, as in
[ADR 0019](0019-the-silence-ends-stage-control-is-reachable-only-from-the-experiment-harness.md),
is not possible here: a hidden knob in a container is still a production
knob, just undocumented.

## Decision

1. **An operator setting, not a test seam.** The GitHub REST API base
   address is a documented Workflow Configuration setting. It is validated
   by the schema and by `config validate` and is described in the operator
   guide. Omitted, the Worker behaves exactly as today
   (`https://api.github.com`).
2. **Shape.** `target` takes at most one of `api-url` (a literal URL) or
   `api-url-env` (the name of an environment variable holding the URL). This
   mirrors `gateway.url` / `gateway.url-env`: one baked configuration can run
   against different addresses. The variable is read once per Worker process
   at startup. An unset, empty or malformed value refuses startup with no
   Attempt opened, and the refusal names the variable, never its value. The
   key is optional, so the Workflow Configuration stays `version: 4`.
3. **Value rules.** These are the same as for a gateway URL, through the
   same canonicalisation: `http` or `https`, a host, an optional port and
   path (a path prefix such as `/api/v3` is allowed), no userinfo, query or
   fragment. Scheme and host are lowercased and a trailing `/` is dropped.
   `http` is allowed and sends the token in clear text. The operator guide
   says so, as it does for the gateway key.
4. **One address per identity.** Where the Issue Tracker and the Code Host
   coincide, there is one Agent Identity and one secret
   ([ADR 0038](0038-the-issue-tracker-and-the-code-host-are-reached-only-through-their-ports.md)
   decision 5), and so one address. Every GitHub-backed path uses it:
   - Worker startup checks and identity resolution;
   - the step tracker and every runtime read and write;
   - repository file reads;
   - the Probe, which reads the Worker's own `--config`.

   Under the v5 shape the setting moves to `target.code_host`, and a
   `github` tracker that the configuration omits inherits it. A tracker
   entry gets its own address only when it gets its own `token-env`.
5. **The REST API only.** The git remote, the credential-helper store
   host, the redaction hosts and the noreply commit address keep deriving
   from the Code Host profile's `github.com`. This decision does not add
   GitHub Enterprise Server support: that needs the git host too and is a
   separate decision.
6. **Pinned in the Effective Configuration.** When set, the resolved,
   canonical URL (not the variable name) is recorded as
   `file.target.api_url`. Attempts against different addresses therefore
   have different digests. When the setting is omitted the key is absent:
   the record stays `version: 4` and every existing digest is unchanged, as
   with [ADR 0030](0030-the-workflow-configuration-may-supply-the-project-profile.md)'s
   optional `project_profile`.
7. **The standalone commands.** `preflight` and `startup-check` read no
   Workflow Configuration. They take an `--api-url` flag with the same
   value rules, defaulting to `https://api.github.com`.

The token goes wherever this setting points. That is acceptable only because
the Workflow Configuration never comes from the Target Repository: no
project or input content can redirect the Agent Identity's credential.

## Considered options

- **An environment variable only (for example `GITHUB_API_URL`).**
  Rejected. ADR 0030 holds that environment variables carry credentials
  only. A configuration key gets static validation, a pin in the Effective
  Configuration and freedom from drift between Workers that share one configuration.
- **A harness-only seam.** Rejected. The harness drives the real image, and
  the image reads only production inputs.
- **Separate addresses for the Issue Tracker and the Code Host.** Rejected
  for now. No planned deployment splits two GitHub systems, and the address
  follows the identity.
- **Moving the git host with the API address (GitHub Enterprise Server).**
  Deferred. It changes the Code Host profile, the credential store, the
  redaction hosts and the noreply address, and the harness needs none of
  it. Producer conformance never reaches git at startup.
- **`https` only.** Rejected. A sidecar on a Docker network would need TLS
  and a trusted CA baked into the image, and the gateway URL already admits
  `http`.
