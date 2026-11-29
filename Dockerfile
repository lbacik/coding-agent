# syntax=docker/dockerfile:1

# coding-agent base image (the default — and only — output of `docker build .`).
#
# This image packages coding-agent and agent-installer plus only the
# dependencies those applications need (Python/uv for the Worker, Node for
# agent-installer, Git and CA certificates). It is NOT a runnable Worker
# deployment: it carries no Target Project toolchain (PHP/Composer/pnpm),
# no Skill Bundle, no Workflow Configuration or prompts, and no Supported
# Toolchain Matrix. `agent run` against it refuses at startup, naming the
# missing artifact.
#
# The base also carries no fetch utilities (curl, gpg, unzip): the
# NodeSource key arrives through the transient `nodesource-key` stage, which
# verifies it by fingerprint and exposes only the keyring, and the
# reference deployment installs its own curl/unzip. A downstream Dockerfile
# that uses curl, unzip or gpg must install it explicitly (curl, unzip, or
# gnupg).
#
# The base image ships the Supported Toolchain Matrix generator at the stable
# documented path `/opt/coding-agent/generate-toolchain-matrix.py`. A derived
# deployment image provisions only its own Target Project's toolchains, then
# runs the shipped generator with an explicit `--runtime` selection
# (`--runtime python`, repeatable) to produce its Matrix at
# `/opt/coding-agent/toolchain-matrix.json`. The base itself carries no
# Matrix, so generating one is always the derived image's job.
#
# A runnable deployment image is assembled FROM this base image by provisioning
# the Target Project's toolchains, generating the Supported Toolchain Matrix
# from an explicit runtime selection, and installing the Skill Bundle. The
# test-only reference deployment is the example of such a derived image: it
# lives in `docker/deployment/Dockerfile` (built with the repository root as
# the build context, e.g. `docker build -f docker/deployment/Dockerfile .`),
# and Compose's `worker`/`validate` services and `scripts/verify-image.sh`
# build it from there.
#
# Production contract: the base image is the only supported starting point
# for derived deployment images. Building FROM the reference deployment
# image is unsupported for production — it is a test fixture carrying the
# test toolchain set, not a production base.

# The pins below are base-image dependencies (the Worker's own runtime and
# the agent-installer runtime), not Target Project toolchains. Target Project
# toolchain pins (PHP minor, pnpm, Composer) live on the reference
# deployment's own build file at `docker/deployment/Dockerfile`.
ARG PYTHON_IMAGE=python:3.13-slim-bookworm@sha256:ed86c82274b3c69b52fb5820f358f0bd7df0b603332063cb5c6e32bd220c3e6e
ARG NODE_MAJOR=22
ARG NODE_VERSION=22.23.2-1nodesource1
ARG UV_VERSION=0.5.29
# NodeSource repository key identity, verified by fingerprint in the transient
# `nodesource-key` stage below before the key is trusted. The key file is
# shared across Node majors, so this pin is independent of NODE_MAJOR.
ARG NODESOURCE_KEY_FINGERPRINT=6F71F525282841EEDAF851B42F59B5F99B1BE0B4

# --- Transient NodeSource key-fetch stage (build-only) ---
#
# Build utilities (curl, gnupg) live and die in this stage: its layers never
# land in the reusable base. It downloads the NodeSource repository key,
# verifies the download against the pinned fingerprint above, and exposes
# only the dearmored keyring for the base stage to copy. No other output of
# this stage may reach the base.
FROM ${PYTHON_IMAGE} AS nodesource-key

ARG NODESOURCE_KEY_FINGERPRINT

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      curl \
      gnupg \
    && rm -rf /var/lib/apt/lists/*

RUN mkdir -p /out \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key -o /tmp/nodesource.key \
    && gpg --show-keys --with-colons /tmp/nodesource.key | grep -q "^fpr:.*:${NODESOURCE_KEY_FINGERPRINT}:$" \
    && gpg --dearmor -o /out/nodesource.gpg /tmp/nodesource.key \
    && chmod 644 /out/nodesource.gpg \
    && rm -f /tmp/nodesource.key

FROM ${PYTHON_IMAGE} AS base

ARG NODE_MAJOR
ARG NODE_VERSION
ARG UV_VERSION

# uv must never provision a Python interpreter during an Attempt (ADR 0001):
# a version outside the matrix is an Unsupported Environment, not a download.
ENV UV_PYTHON_DOWNLOADS=never \
    PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive

# The base carries no fetch utilities: curl, gnupg and unzip are build-only
# (the NodeSource key arrives via the transient `nodesource-key` stage) or
# deployment-only (the `deployment` stage installs its own). A downstream
# Dockerfile that uses curl, unzip or gpg must install it explicitly (curl,
# unzip, or gnupg). Git and CA certificates stay: the installer clones real
# HTTPS repositories at runtime.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      git \
    && rm -rf /var/lib/apt/lists/*

# Node, from NodeSource, pinned to one package version: agent-installer
# runs on Node, so a compatible runtime is a base-image dependency. It is
# not a Target Project toolchain: pnpm (and any Node project toolchain)
# is provisioned by derived images only.
#
# The repository key is copied from the transient `nodesource-key` stage,
# which verified it against the pinned fingerprint before dearmoring: only
# the keyring file reaches this stage, so the base needs neither curl nor
# gnupg. The apt source is scoped with `signed-by`, and apt still verifies
# every package signature through its own gpgv — removing the gpg CLI does
# not remove apt's signature verification.
COPY --from=nodesource-key /out/nodesource.gpg /usr/share/keyrings/nodesource.gpg
RUN printf 'Types: deb\nURIs: https://deb.nodesource.com/node_%s.x\nSuites: nodistro\nComponents: main\nArchitectures: %s\nSigned-By: /usr/share/keyrings/nodesource.gpg\n' \
      "${NODE_MAJOR}" "$(dpkg --print-architecture)" \
      > /etc/apt/sources.list.d/nodesource.sources \
    && printf 'Package: nsolid\nPin: origin deb.nodesource.com\nPin-Priority: 600\n' \
      > /etc/apt/preferences.d/nsolid \
    && printf 'Package: nodejs\nPin: origin deb.nodesource.com\nPin-Priority: 600\n' \
      > /etc/apt/preferences.d/nodejs \
    && apt-get update \
    && apt-get install -y --no-install-recommends nodejs=${NODE_VERSION} \
    && rm -rf /var/lib/apt/lists/*

# uv, pinned to one version, installed as a Python package alongside the
# interpreter it drives.
RUN pip install --no-cache-dir "uv==${UV_VERSION}"

RUN useradd --create-home --home-dir /home/agent --uid 1000 --shell /bin/bash agent

RUN install -d -o agent -g agent /var/lib/coding-agent \
    /var/lib/coding-agent/mirrors \
    /var/lib/coding-agent/workspaces \
    /var/lib/coding-agent/caches \
    /var/lib/coding-agent/caches/uv \
    /var/lib/coding-agent/artifacts \
    /var/lib/coding-agent/logs

VOLUME ["/var/lib/coding-agent"]

# agent-installer, declared as a `>=0.8.0` range in
# docker/agent-installer/package.json with the exact resolved release pinned
# by this repository's own lockfile (`npm ci` stays reproducible; an upgrade
# is a lockfile refresh, not a code change) rather than a global install:
# the installer declares its own runtime dependencies with caret ranges and
# publishes no shrinkwrap, so pinning the installer's own version would not
# pin its dependency tree. 0.8.0 is the minimum release satisfying
# agent-installer#74 (complete Git artifact provenance, freshly verified
# installed copies, offline subset verification); 0.6.0 silently dropped
# `install --ref` (the root program swallowed the option), so it installed
# upstream HEAD whatever SKILLS_REF said; 0.7.x honoured it but lacked the
# complete provenance the Skill Bundle deployment requires.
COPY docker/agent-installer/package.json docker/agent-installer/package-lock.json /opt/agent-installer/
RUN cd /opt/agent-installer && npm ci
ENV PATH="/opt/agent-installer/node_modules/.bin:${PATH}"

# The three verification layers are this project's responsibility, not
# agent-installer's (#6 §5, issue #15): comparing what got installed against
# the Skill Bundle, dependency closure, and "is this bundle complete".
# Installed here, ahead of the runtime user switch, so uv's own
# lockfile-driven install matches the toolchain above.
WORKDIR /opt/coding-agent
COPY pyproject.toml uv.lock ./
COPY src ./src
# Compile bytecode at build time: the reference deployment mounts the root
# filesystem read-only, so an interpreter that starts without usable `.pyc`
# files recompiles every imported module from source on each `agentctl`
# invocation (issue #730: `attempts list` took 13–17 s on Pi-class hardware,
# almost all of it import time). `--compile-bytecode` covers the venv's
# installed dependencies; the explicit `compileall` covers this project's
# own sources, which `uv sync` installs editable (outside the venv), so the
# venv pass alone would leave them uncompiled. Derived images (the
# `deployment` target and downstream ones) inherit these layers.
RUN uv sync --frozen --no-dev --compile-bytecode \
 && /opt/coding-agent/.venv/bin/python -m compileall -q /opt/coding-agent/src
ENV PATH="/opt/coding-agent/.venv/bin:${PATH}"
# Operator contract CLI (issue #247, adoption step 4): the contract CLI is
# served from /usr/local/bin/agentctl so `docker exec --user agent` reaches
# it on the read-only root filesystem without a TTY. Installed here, ahead
# of the runtime user switch, as a symlink into the lockfile-driven venv.
RUN ln -s /opt/coding-agent/.venv/bin/agentctl /usr/local/bin/agentctl

# The Supported Toolchain Matrix generator, shipped in the base image at its
# stable documented path so any derived image can provision its own Target
# Project toolchains and generate its Matrix with an explicit `--runtime`
# selection — without copying the script out of this repository. The base
# image itself carries no Matrix: generating one is the derived image's job
# (the reference deployment at `docker/deployment/Dockerfile` runs
# `python3 /opt/coding-agent/generate-toolchain-matrix.py
# --runtime python --runtime php --runtime node
# --output /opt/coding-agent/toolchain-matrix.json` after provisioning its
# toolchains).
COPY scripts/generate-toolchain-matrix.py /opt/coding-agent/generate-toolchain-matrix.py
RUN chmod 0755 /opt/coding-agent/generate-toolchain-matrix.py

# A container's stdout is a pipe, not a TTY, so Python would block-buffer
# it: `docker compose up worker` then showed no Terminal Outcome line until
# the buffer filled (seen on the first real delivery, #154).
ENV PYTHONUNBUFFERED=1

# Redirects the cache and writable state the base image's own tools write
# off the read-only root filesystem and onto the volume layout above. Set
# only now, after every root-owned build step above: setting it earlier
# would have this build's own `uv sync` calls write root-owned cache
# entries onto /var/lib/coding-agent, which Docker would then bake into a
# fresh named volume's initial content — unwritable by the agent user at
# runtime. Derived images add their own Target Project toolchain redirects
# (Composer, pnpm, npm) the same way, after their own root-run install
# steps; see the reference deployment for the pattern.
ENV XDG_CACHE_HOME=/var/lib/coding-agent/caches

USER agent
ENV HOME=/home/agent
WORKDIR /home/agent

# The image's default command is a useful CLI default. It presumes no
# Workflow Configuration and selects no application scenario: a runnable
# deployment is a derived image plus an operator-supplied command such as
# `agent run --config /etc/coding-agent/workflow.yml --workflow implement`.
# There is still no entrypoint, so every other command — the verification
# scripts' `bash`, `id`, `agent validate` — is simply passed in its place.
CMD ["agent", "--help"]
