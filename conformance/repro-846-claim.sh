#!/usr/bin/env bash
# Focused Docker reproduction for #846: cross-UID sidecar writes and Claim.
#
# The harness bind-mounts a host directory into the fake GitHub sidecar. On
# Linux CI the host UID differs from the image agent UID (1000), so the atomic
# replacement in ``fake_github.save_state`` needs directory write permission
# from either UID. This reproduction plants an eligible issue, waits for a
# confirmed Claim (assignee plus claim marker visible in the fake tracker),
# and -- on a failed Claim -- prints both the Worker and the fake GitHub
# sidecar logs, so a failed fixture write (e.g. ``PermissionError`` creating
# ``/sidecar/fake-github.tmp``) is visible. CI previously captured no sidecar
# traceback.
#
# Usage: ./conformance/repro-846-claim.sh [--image TAG] [--issue N]
# Needs a Docker daemon; skips gracefully where none is reachable.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
IMAGE_TAG="coding-agent:deployment"
ISSUE="311"
while [ $# -gt 0 ]; do
  case "$1" in
    --image=*) IMAGE_TAG="${1#--image=}" ;;
    --image) IMAGE_TAG="${2:?--image needs a value}"; shift ;;
    --issue=*) ISSUE="${1#--issue=}" ;;
    --issue) ISSUE="${2:?--issue needs a value}"; shift ;;
    *) ISSUE="$1" ;;
  esac
  shift
done
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "[SKIP] no Docker daemon: focused reproduction needs a human with Docker"
  exit 0
fi
HARNESS_STATE_DIR="$(mktemp -d)"
export CONFORMANCE_HARNESS_IMAGE="$IMAGE_TAG"
export CONFORMANCE_HARNESS_STATE="${HARNESS_STATE_DIR}/instance.json"
cleanup() {
  uv run --locked conformance/harness teardown '{"verb":"teardown","params":{}}' >/dev/null 2>&1 || true
  rm -rf "$HARNESS_STATE_DIR"
}
trap cleanup EXIT
echo "--- setup instance (image $IMAGE_TAG) ---"
SETUP_JSON="$(uv run --locked conformance/harness setup "{\"verb\":\"setup\",\"params\":{\"repository\":\"acme/widgets\"}}")"
echo "$SETUP_JSON"
CONTAINER="$(python3 -c 'import json,sys; print(json.load(sys.stdin)["result"]["container"])' <<<"$SETUP_JSON")"
GITHUB_SIDECAR="${CONTAINER}-github"
STATE_FILE="${TMPDIR:-/tmp}/${CONTAINER}-sidecars/fake-github.json"
echo "--- plant eligible issue $ISSUE ---"
uv run --locked conformance/harness set-issue "{\"verb\":\"set-issue\",\"params\":{\"issue\":$ISSUE,\"eligible\":true,\"title\":\"repro-846 claim me\"}}" >/dev/null
uv run --locked conformance/harness release '{"verb":"release","params":{}}' >/dev/null
echo "--- wait for a confirmed Claim (assignee plus marker) ---"
CONFIRMED=0
for _ in $(seq 1 60); do
  if python3 - "$STATE_FILE" "$ISSUE" <<'PYEOF'
import json, sys
from pathlib import Path
state_file, issue = Path(sys.argv[1]), sys.argv[2]
try:
    state = json.loads(state_file.read_text(encoding="utf-8"))
except OSError:
    sys.exit(1)
stored = (state.get("issues") or {}).get(str(issue)) or {}
assignees = [a.get("login") for a in stored.get("assignees") or [] if isinstance(a, dict)]
comments = [c.get("body") or "" for c in stored.get("comments") or [] if isinstance(c, dict)]
if "conformance-agent" in assignees and any("claim" in body for body in comments):
    sys.exit(0)
sys.exit(1)
PYEOF
  then
    CONFIRMED=1
    break
  fi
  sleep 2
done
if [ "$CONFIRMED" -eq 1 ]; then
  echo "[PASS] issue $ISSUE reached a confirmed Claim with assignee and marker"
  exit 0
fi
echo "[FAIL] issue $ISSUE never reached a confirmed Claim; dumping Worker and sidecar logs" >&2
echo "--- docker logs $CONTAINER ---" >&2
docker logs --tail 100 "$CONTAINER" >&2 || true
echo "--- docker logs $GITHUB_SIDECAR (fake tracker fixture writes) ---" >&2
docker logs --tail 100 "$GITHUB_SIDECAR" >&2 || true
exit 1
