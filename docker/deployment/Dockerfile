# syntax=docker/dockerfile:1

# The reference deployment image (test-only / test fixture).
#
# This is the test/reference example of a derived deployment image: it is
# built FROM the locally built base image (the root `Dockerfile`'s output),
# keeps the repository root as the build context, and takes the actual base
# as a build dependency via the overridable `BASE_IMAGE` reference — never a
# registry pull and never build-order-dependent:
#
#   docker build -t coding-agent:base .
#   docker build -f docker/deployment/Dockerfile \
#     --build-arg BASE_IMAGE=coding-agent:base -t coding-agent:deployment .
#
# It derives from the base image without changing it: the pinned test
# toolchain set (Python/uv, PHP 8.4 with extensions + Composer, Node + pnpm),
# the Supported Toolchain Matrix generated with the base image's shipped
# generator (`/opt/coding-agent/generate-toolchain-matrix.py`) from an
# explicit runtime selection, and the baked v3 instruction package
# (`docker/deployment/`: a `version: 3` Workflow Configuration, its prompt
# files, and the reviewed `skill-policy.json`) with the Skill Bundle prepared
# from it at build time. The build runs, as the runtime `agent` user and with
# no Worker GitHub/model secrets set: `agent config validate` (secret-free,
# SKV3-20), `agent prepare-skill-bundle --mode install`, then `agent
# verify-skill-bundle` against the final roots after the last relevant copy
# (SKV3-33). An edited copy or a missing declared member fails the build.
# Compose's `worker` and `validate` services build this file as the
# reference/example deployment image, not as a production image.
#
# TEST FIXTURE — never a production base. Production deployments build their
# own derived image FROM the base image (see the root `Dockerfile` and the
# "External builders" operator guide); building FROM this reference
# deployment image is unsupported for production.

ARG BASE_IMAGE=coding-agent:base
FROM ${BASE_IMAGE}

ARG PHP_MINOR=8.4
ARG PNPM_VERSION=9.15.4
ARG COMPOSER_VERSION=2.8.9
# The phar's SHA256 (from https://getcomposer.org/download/<version>/composer.phar.sha256sum),
# pinned alongside the version above. Overriding COMPOSER_VERSION via
# --build-arg requires passing the matching COMPOSER_SHA256 as well.
# The phar is architecture-independent, so one checksum covers amd64 and arm64.
ARG COMPOSER_SHA256=8e8829ec2b97fcb05158236984bc252bef902e7b8ff65555a1eeda4ec13fb82b
# No SKILLS_* build args and no secret build args: the Skill Bundle
# membership comes from the baked `docker/deployment/workflow.yml`, and the
# build runs with no Worker GitHub/model secrets set (SKV3-20, image).

USER root

# Deployment-only fetch utilities, installed here in the deployment's own
# build — never in the reusable base. curl provisions the Sury key/source
# and the Composer phar below; unzip unpacks the zip distributions Composer
# installs at runtime. gnupg is deliberately absent: the Sury key ships as a
# ready keyring file and the Composer phar is verified by its pinned SHA256,
# so no keyring operation needs the gpg CLI here either.
RUN apt-get update && apt-get install -y --no-install-recommends \
      curl \
      unzip \
    && rm -rf /var/lib/apt/lists/*

# PHP, from Sury (Debian bookworm has no 8.4 in its own repos), pinned to one
# minor version via the package names (php<minor>-*), with the extension set
# common Composer projects need. There is deliberately no exact patch pin:
# sury builds each architecture separately, publishes a different version
# string per arch, and drops superseded builds, so an exact `=<version>` pin
# cannot stay correct on both amd64 and arm64. Any patch build sury currently
# offers for the pinned minor is acceptable; apt resolves the whole set from
# one index update, and the exact patch baked into the image is recorded as
# a build output in /opt/coding-agent/toolchain-matrix.json. To build another
# minor, pass --build-arg PHP_MINOR=<major>.<minor> (e.g. 8.4).
RUN curl -fsSL https://packages.sury.org/php/apt.gpg -o /usr/share/keyrings/sury-php.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/sury-php.gpg] https://packages.sury.org/php/ bookworm main" \
         > /etc/apt/sources.list.d/sury-php.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
         php${PHP_MINOR}-cli \
         php${PHP_MINOR}-common \
         php${PHP_MINOR}-mbstring \
         php${PHP_MINOR}-xml \
         php${PHP_MINOR}-curl \
         php${PHP_MINOR}-zip \
         php${PHP_MINOR}-intl \
         php${PHP_MINOR}-bcmath \
         php${PHP_MINOR}-sqlite3 \
         php${PHP_MINOR}-mysql \
         php${PHP_MINOR}-pgsql \
    && rm -rf /var/lib/apt/lists/*

# Composer, pinned to one version, verified against its pinned SHA256 before it
# is trusted to run. Downloaded as a phar directly with plain curl, which
# sends no Accept-Encoding header: the previous PHP-installer path requested
# a gzip variant and getcomposer.org serves an empty body for some versioned
# phars (e.g. 2.8.9), which broke the build.
RUN curl -fsSL "https://getcomposer.org/download/${COMPOSER_VERSION}/composer.phar" -o /usr/local/bin/composer \
    && echo "${COMPOSER_SHA256}  /usr/local/bin/composer" | sha256sum -c - \
    && chmod 0755 /usr/local/bin/composer

# pnpm, pinned to one version. Not Corepack: since Node 22's bundled Corepack
# (>=0.31), `prepare --activate` installs a shim that still resolves and
# downloads whatever version the registry calls latest at invocation time
# when no project-local `packageManager` field is present — the same
# in-Attempt provisioning ADR 0001 forbids for Python, silently, for pnpm.
# npm runs here as root with HOME=/home/agent (inherited from the base
# stage), so its default cache and config homes would land root-owned under
# /home/agent and break every later `npm` invocation as the agent user.
# HOME=/root plus a throwaway --cache keeps the build's own npm state out of
# /home/agent, and the cleanup removes both roots' leftovers in the same
# layer; nothing npm created may survive under /home/agent.
RUN HOME=/root npm install -g "pnpm@${PNPM_VERSION}" --no-fund --no-audit --cache /tmp/npm-cache \
    && rm -rf /tmp/npm-cache /root/.npm /root/.config /home/agent/.npm /home/agent/.config

# The deployment's package-manager cache and writable state, redirected onto
# the volume like the base image's own uv cache: Composer's cache follows
# XDG_CACHE_HOME too, but its config home (config.json/auth.json) does not —
# COMPOSER_HOME covers both in one setting, verified against
# `composer config --global home` under a read-only rootfs. pnpm needs both
# its store-dir (its own config env var) and its update-check state
# (XDG_STATE_HOME) named explicitly. npm's cache follows `npm_config_cache`:
# without it, `npm install`/`npm ci` as the agent user would fall back to
# `~/.npm`, which is neither writable by the agent user (see the root-run
# install above) nor creatable under a read-only root filesystem. pnpm also
# reads `npm_config_*` variables, but it has no `cache` setting of its own —
# its cache location is the separate `cache-dir` setting — so the npm cache
# redirect leaves pnpm's store and cache locations unchanged.
# Set only here, after every root-run npm step above: setting it earlier
# would have this build's own root-run `npm install -g` write root-owned
# cache entries onto /var/lib/coding-agent, which Docker would then bake into
# a fresh named volume's initial content — unwritable by the agent user at
# runtime (the same ordering reason the base image sets XDG_CACHE_HOME only
# after its own root-owned build steps).
RUN install -d -o agent -g agent /var/lib/coding-agent/caches/composer \
    /var/lib/coding-agent/caches/pnpm \
    /var/lib/coding-agent/caches/npm
ENV COMPOSER_HOME=/var/lib/coding-agent/caches/composer
ENV XDG_STATE_HOME=/var/lib/coding-agent/caches/pnpm
ENV npm_config_store_dir=/var/lib/coding-agent/caches/pnpm
ENV npm_config_cache=/var/lib/coding-agent/caches/npm

# The Supported Toolchain Matrix: a build output read by later slices'
# toolchain assertion, not only by a human. Generated here, after this image
# provisioned its actual toolchains, with the generator the base image ships
# at `/opt/coding-agent/generate-toolchain-matrix.py`, from an explicit
# runtime selection — never inferred from whatever is on PATH, since the
# base image's own Python+uv (and Node) are not Target Project toolchains.
RUN python3 /opt/coding-agent/generate-toolchain-matrix.py \
      --runtime python --runtime php --runtime node \
      --output /opt/coding-agent/toolchain-matrix.json

# --- The baked v3 instruction package (reference deployment) ---
#
# The baked roots: the `version: 3` Workflow Configuration, the prompt files
# it names (resolved relative to the configuration, so they stay beside it),
# and the reviewed skill-policy.json. An operator may instead mount an
# external prepared package and pass its explicit paths to `agent run` (see
# compose.yaml); the baked files stay the image default.
COPY docker/deployment/workflow.yml /etc/coding-agent/workflow.yml
COPY docker/deployment/prompts /etc/coding-agent/prompts
COPY docker/deployment/skill-policy.json /etc/coding-agent/skill-policy.json

# The prepared bundle directory, owned by the runtime user ahead of the
# user switch so build-time preparation writes no root-owned bytes into it.
RUN install -d -o agent -g agent /opt/coding-agent/skill-bundle

USER agent

# Build-time preparation, never at startup: the image tag is the Skill
# Bundle's version. Runs as the runtime `agent` user with no Worker
# GitHub/model secrets set. `config validate` is static and offline; `mode
# install` resolves and installs the declared subset through the
# installer-adapter port (network only here); the final `verify-skill-bundle`
# re-checks the final roots after the last relevant copy, so it — not any
# builder-stage log — is the acceptance proof (SKV3-33). No COPY of the
# baked roots or the bundle directory may follow this step. A missing
# declared member fails the build here, naming what was wrong.
RUN agent config validate --config /etc/coding-agent/workflow.yml \
    && agent prepare-skill-bundle --mode install \
      --config /etc/coding-agent/workflow.yml \
      --policy /etc/coding-agent/skill-policy.json \
      --bundle-dir /opt/coding-agent/skill-bundle \
      --home /home/agent \
    && agent verify-skill-bundle \
      --config /etc/coding-agent/workflow.yml \
      --policy /etc/coding-agent/skill-policy.json \
      --bundle-dir /opt/coding-agent/skill-bundle \
      --home /home/agent
