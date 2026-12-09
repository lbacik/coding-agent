#!/usr/bin/env bash
# Producer conformance suite (issue #260): the operator-contract checks
# that only run against the built base image — real process death, `docker
# exec` / `docker run` invocation, the read-only root filesystem, the
# discovery labels and the socket permissions — plus the schema and
# drift gates that also run in-process under pytest, and the pinned
# operator-contract producer suite through the verb-protocol harness
# (`conformance/harness`, #813, #816) against the built reference deployment
# image, whose baked toolchain matrix, skill policy and Skill Bundle let the
# containerised Worker start. Provisioned-image
# checks (toolchain matrix, Skill Bundle) live in scripts/verify-image.sh
# against the reference deployment image instead.
#
# Usage: ./conformance/producer-suite.sh [--image TAG]
# Skips Docker sections gracefully where no daemon is reachable (this
# repository's own agent container has none); CI runs them all.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."

IMAGE_TAG="coding-agent:base"
while [ $# -gt 0 ]; do
  case "$1" in
    --image=*) IMAGE_TAG="${1#--image=}" ;;
    --image) IMAGE_TAG="${2:?--image needs a value}"; shift ;;
    *) IMAGE_TAG="$1" ;;
  esac
  shift
done

FAILED=0
pass() { echo "[PASS] $1"; }
fail() { echo "[FAIL] $1" >&2; FAILED=1; }
skip() { echo "[SKIP] $1"; }

have_docker() { command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; }

echo "=== schema gate (no Docker needed) ==="
if uv run --locked pytest -q tests/test_conformance_schemas.py tests/test_conformance_harness.py tests/test_conformance_docker_harness.py tests/test_conformance_pin.py; then
  pass "in-repo conformance suites are green"
else
  fail "in-repo conformance suites failed"
fi

echo "=== drift gate: a deliberate deviation must fail ==="
if ./conformance/check-drift.sh >/tmp/producer-drift.log 2>&1; then
  pass "deliberate contract deviation fails as required"
else
  fail "drift gate did not fail on deviation: $(cat /tmp/producer-drift.log)"
fi
rm -f /tmp/producer-drift.log

if ! have_docker; then
  skip "no Docker daemon: image checks need CI or a human with Docker"
  if [ "$FAILED" -ne 0 ]; then exit 1; fi
  exit 0
fi

echo "=== building base image ${IMAGE_TAG} ==="
docker build -t "$IMAGE_TAG" .

DEPLOYMENT_TAG="coding-agent:deployment"
echo "=== building reference deployment image ${DEPLOYMENT_TAG} ==="
docker build -f docker/deployment/Dockerfile --build-arg BASE_IMAGE="$IMAGE_TAG" -t "$DEPLOYMENT_TAG" .

VOLUME_NAME="conformance-producer-$$"
cleanup() { docker volume rm -f "$VOLUME_NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT
docker volume create "$VOLUME_NAME" >/dev/null

echo "--- docker exec --user agent reaches agentctl ---"
if docker run -d --name "conformance-worker-$$" --read-only --tmpfs /tmp \
    -v "$VOLUME_NAME:/var/lib/coding-agent" "$IMAGE_TAG" sleep 300 >/dev/null; then
  CONTAINER="conformance-worker-$$"
  cleanup_container() { docker rm -f "$CONTAINER" >/dev/null 2>&1 || true; }
  trap 'cleanup_container; cleanup' EXIT
  if docker exec --user agent "$CONTAINER" agentctl --contract 1 status >/tmp/producer-exec.log 2>&1; then
    # A bare container has no Worker listening: agent_unreachable (exit 6)
    # proves exec, the user and the binary all resolved past the envelope.
    pass "docker exec --user agent reaches agentctl"
  else
    code=$?
    if [ "$code" -eq 6 ]; then
      pass "docker exec --user agent reaches agentctl (agent_unreachable, no listener)"
    else
      fail "docker exec agentctl failed: $(cat /tmp/producer-exec.log)"
    fi
  fi
  rm -f /tmp/producer-exec.log

  echo "--- real process death: SIGKILL then SIGTERM ---"
  if docker kill -s KILL "$CONTAINER" >/dev/null 2>&1; then
    pass "docker kill -s KILL lands on the container"
  else
    fail "docker kill -s KILL failed"
  fi
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  if docker run -d --name "$CONTAINER" --read-only --tmpfs /tmp \
      -v "$VOLUME_NAME:/var/lib/coding-agent" "$IMAGE_TAG" sleep 300 >/dev/null \
    && docker stop "$CONTAINER" >/dev/null 2>&1; then
    pass "docker stop lands on the container"
  else
    fail "docker stop failed"
  fi
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  trap cleanup EXIT
else
  fail "could not start a throwaway container from ${IMAGE_TAG}"
fi

echo "--- docker run --read-only invocation ---"
if docker run --rm --read-only --tmpfs /tmp --user 1000:1000 \
    -v "$VOLUME_NAME:/var/lib/coding-agent" \
    "$IMAGE_TAG" agentctl --contract 1 status >/tmp/producer-run.log 2>&1; then
  fail "bare agentctl status unexpectedly succeeded: $(cat /tmp/producer-run.log)"
else
  code=$?
  if [ "$code" -eq 6 ]; then
    pass "docker run --read-only reaches agentctl (agent_unreachable, no listener)"
  else
    fail "docker run agentctl exited $code, want 6: $(cat /tmp/producer-run.log)"
  fi
fi
rm -f /tmp/producer-run.log

echo "--- probe mode over a read-only volume ---"
# A Probe answers the stopped Worker's ``queue list`` with no lock, no
# writes, no credentials and no engine. A bare volume holds no Workflow
# Configuration, so ``queue list`` answers internal (exit 7): the ``--``
# separator parsed and the producer path was reached without an engine.
if docker run --rm --read-only --tmpfs /tmp --user 1000:1000 \
    -v "$VOLUME_NAME:/var/lib/coding-agent" \
    "$IMAGE_TAG" agentctl --contract 1 --probe queue list -- agent run \
    --config /var/lib/coding-agent/workflows.yaml --workflow implement \
    >/tmp/producer-probe.log 2>&1; then
  fail "bare probe queue list unexpectedly succeeded: $(cat /tmp/producer-probe.log)"
else
  code=$?
  if [ "$code" -eq 7 ]; then
    pass "probe queue list reaches the producer past the separator (internal, no volume state)"
  else
    fail "probe queue list exited $code, want 7: $(cat /tmp/producer-probe.log)"
  fi
fi
rm -f /tmp/producer-probe.log

echo "--- probe mode rejects other operations without a volume ---"
# Mode precedes state and the tracker: ``--probe status`` answers
# unsupported (exit 3) with ``details.mode: "probe"`` even where the
# volume holds nothing.
if docker run --rm --read-only --tmpfs /tmp --user 1000:1000 \
    -v "$VOLUME_NAME:/var/lib/coding-agent" \
    "$IMAGE_TAG" agentctl --contract 1 --probe status -- agent run \
    >/tmp/producer-probe-mode.log 2>&1; then
  fail "probe status unexpectedly succeeded: $(cat /tmp/producer-probe-mode.log)"
else
  code=$?
  if [ "$code" -eq 3 ] && grep -q '"mode":"probe"' /tmp/producer-probe-mode.log; then
    pass "probe status answers unsupported with details.mode probe"
  else
    fail "probe status exited $code without mode probe: $(cat /tmp/producer-probe-mode.log)"
  fi
fi
rm -f /tmp/producer-probe-mode.log

echo "--- labels: deployment only, never the image ---"
if docker image inspect "$IMAGE_TAG" | grep -q "io.github.lbacik.agent-operator"; then
  fail "image carries discovery labels; they belong on the compose worker service"
else
  pass "image carries no discovery labels"
fi

echo "--- read-only root filesystem, /tmp writable ---"
if docker run --rm --read-only --tmpfs /tmp --user 1000:1000 \
    -v "$VOLUME_NAME:/var/lib/coding-agent" \
    "$IMAGE_TAG" bash -c 'touch /tmp/probe && ! touch /opt/probe 2>/dev/null' >/dev/null 2>&1; then
  pass "root filesystem is read-only with /tmp writable"
else
  fail "read-only root filesystem check failed"
fi

echo "--- socket permissions are covered in-process ---"
if uv run --locked pytest -q -k "socket_permissions or discovery_labels" >/dev/null 2>&1; then
  pass "socket 0600 / dir 0700 and discovery-label assertions are green"
else
  fail "socket/label assertions failed"
fi

echo "=== operator-contract producer suite through conformance/harness ==="
# The pinned suite (agent_operator_contract.producer_suite) drives the
# reference deployment image only through the verb-protocol harness: the base
# image lacks the baked toolchain matrix, skill policy and Skill Bundle, so a
# Worker started from it refuses startup. The suite runs every scenario
# against a started instance, then the Unstarted Instance scenarios against
# one created with `started: false`. `expect-fail.txt` is empty since #816:
# every scenario passes, or its harness verb answers `unsupported` and the
# suite reports it as not run. `--expect-fail` is exact, so a regression
# fails this section until it is relisted. No `--require-all`: scenarios
# whose harness verb answers `unsupported` are reported as not run.
CAPABILITIES="$(uv run --locked python -c 'from coding_agent.agentctl import ADVERTISED_CAPABILITIES as c; print(",".join(sorted(c)))')"
EXPECT_FAIL="$(sed -e 's/#.*//' -e 's/[[:space:]]//g' conformance/expect-fail.txt | { grep -v '^$' || true; } | paste -sd, -)"
HARNESS_STATE_DIR="$(mktemp -d)"
export CONFORMANCE_HARNESS_IMAGE="$DEPLOYMENT_TAG"
export CONFORMANCE_HARNESS_STATE="${HARNESS_STATE_DIR}/instance.json"
if uv run --locked python -m agent_operator_contract.producer_suite \
    --harness conformance/harness \
    --capabilities "$CAPABILITIES" \
    --expect-fail "$EXPECT_FAIL"; then
  pass "producer suite matches conformance/expect-fail.txt"
else
  fail "producer suite: a scenario outside expect-fail.txt failed, or a listed one did not"
fi
# The suite tears its instances down; this only catches one it left behind.
uv run --locked conformance/harness teardown '{"verb":"teardown","params":{}}' >/dev/null 2>&1 || true
rm -rf "$HARNESS_STATE_DIR"

if [ "$FAILED" -ne 0 ]; then exit 1; fi
echo "producer suite: all green"
