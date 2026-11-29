---
status: accepted
---

# One pinned toolchain version per language, provisioned at build time only

The agent image carries exactly one Python, one PHP and one Node version — its **Supported Toolchain Matrix** — and never provisions a toolchain during an Attempt. A Project Profile requiring a version outside that matrix is an **Unsupported Environment**: the Attempt fails with that classification rather than asking a human for information it already supplied correctly. Decided in [Define container and Python PHP TypeScript project profiles](https://github.com/lbacik/coding-agent/issues/6).

## Considered options

**A version manager in the image (mise/asdf), resolving the profile's declared versions at Attempt start.** Rejected: it turns every Attempt into a toolchain install of unbounded duration, spent against the 60-minute per-Attempt ceiling, and it makes the image non-reproducible — two runs of the same image can then execute against different interpreters.

**Letting uv fetch Python interpreters while PHP and Node stay fixed.** Rejected despite being nearly free, because uv already provisions interpreters and would do this by default. An asymmetric rule — "the agent installs Python versions but not PHP versions" — is a rule nobody remembers and nobody can predict from the code. `UV_PYTHON_DOWNLOADS=never` is therefore set explicitly, so the symmetry is enforced rather than assumed.

## Consequences

A target repository requiring an unavailable version needs a different image, not a different issue comment. This is affordable only because one deployment serves one Target Repository: matching the image to the repository is a deployment-time decision, not a runtime one. If that scoping assumption is ever dropped, revisit this ADR first.

Lifting the restriction for Python is a one-flag change, which makes the decision cheap to reverse for that language and expensive for the other two — the reason the symmetry is written down here rather than left to whoever edits the Dockerfile next.

## Addendum (2026-11-13): PHP is pinned at the minor level

An upstream that does not keep superseded builds cannot carry an exact package pin. Sury builds each architecture separately, publishes a different version string per arch, and keeps only the latest build, so an exact `php8.4-*=<version>` pin broke the arm64 build while amd64 still matched. The image therefore pins PHP to exactly one **minor** version (`PHP_MINOR`, via the `php<minor>-*` package names) and accepts whatever patch build sury currently offers. The exact patch baked into an image is an observed build output, not an input: the build records it in the Supported Toolchain Matrix (`toolchains.php.version`, queried from the built `php` binary). "One version per language" in this ADR means one minor per image from now on.

## Addendum (2026-11-14): the final image's toolchain selection belongs to deployment assembly

Build-time provisioning (never during an Attempt) remains required: matching the image to the repository stays a deployment-time decision, not a runtime one. What changes is *which* image carries *which* selection. The root Dockerfile's default output is now a reusable base image carrying only coding-agent, agent-installer and their own dependencies (Python/uv, Node). The base image's Python+uv (and Node) are the agent's own tools, not Target Project toolchains, and the base carries no Supported Toolchain Matrix at all. A derived deployment image provisions its Target Project's toolchains and generates its Matrix from an explicit runtime selection (`scripts/generate-toolchain-matrix.py --runtime ...`), so the Matrix describes the deployment — e.g. a PHP-only deployment's Matrix has no `python` entry even though the base Python is present. The generator must never infer supported runtimes from whatever is on PATH in a deployment build; with no `--runtime` flags it keeps the legacy auto-detect behaviour for local host use only.

## Addendum (2026-11-19): a runtime may carry several package managers; Node carries pnpm and npm

A Node Target Project that uses npm could not declare it: the Matrix held exactly one package manager per runtime, and for Node that was pnpm, so npm projects had to misstate their Project Profile to pass the toolchain check ([#488](https://github.com/lbacik/coding-agent/issues/488)). The Matrix now lists the package managers each runtime carries (`schema: 2`): each runtime entry replaces `package_manager` with a `package_managers` map keyed by manager name, each value holding the recorded `version`, and a Project Profile names exactly one of them. The reference deployment's Node carries both pnpm and npm; Python and PHP still carry one each (uv, Composer).

The loader keeps a closed allow-list per runtime (python: {uv}; php: {composer}; node: {pnpm, npm}) and refuses names outside it; it does not require every allowed manager to be present. A `schema: 1` file is refused with a hint to regenerate the Matrix — images always generate their own at build time, so only a stale local host file can be schema 1.

npm is not pinned on its own. It ships inside the Node package, and that package is pinned exactly, so the Node pin already fixes npm's version. As with the PHP patch, the npm version baked into an image is an observed build output, not an input: the build records it in the Matrix and nothing else installs or upgrades npm. A separate npm pin would only be needed if something ever replaced the npm that comes with Node.

An explicit runtime selection still never infers what it supports from PATH: selecting `node` requires every package manager the reference toolchain defines for Node (pnpm and npm), and the build fails naming whichever is absent. Yarn, and anything Corepack would fetch, stay out: adding them would bring back the in-Attempt provisioning this ADR forbids.

## Addendum (2026-11-29): this repository provisions no Target Project toolchain for production

This repository provisions no Target Project toolchain for production. The root `Dockerfile` describes only the Worker and its direct dependencies (Python/uv for the Worker, Node for agent-installer) plus the Supported Toolchain Matrix generator shipped at the stable image path `/opt/coding-agent/generate-toolchain-matrix.py`; the base image carries no Matrix. The reference deployment (`docker/deployment/Dockerfile`, built `FROM` the locally built base) is a test fixture: it provisions the test toolchain set, generates its Matrix with the shipped generator from an explicit runtime selection, and proves the builder sequence. Toolchain selection belongs to the external builder (Agent Forge, or an operator): a production deployment builds its own derived image `FROM` the base image — the only supported starting point — provisioning only its Target Project's toolchains and generating its Matrix the same way. Building `FROM` the reference deployment image is unsupported for production. This extends the 2026-11-14 addendum: the generator that addendum invoked as `scripts/generate-toolchain-matrix.py` now ships inside the base image, so a derived build no longer copies the script out of this repository.
