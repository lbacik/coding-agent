"""The operator read path stays light (issue #730).

``attempts list``/``show`` on a read-only root filesystem recompiled every
imported module from source on each ``agentctl`` call (13–17 s on Pi-class
hardware, past the consumer timeout) because the serving path imported the
provider/LangChain stack. The read path (live volume-direct and Offline
Read) must import no ``langchain*`` module while returning the same
contract payloads.

The ledger is seeded in-process (heavy imports allowed), then a fresh
``python -I`` subprocess performs the reads: ``-I`` drops the current
directory from ``sys.path``, mirroring the container where only installed
code is importable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from support.effective_config import make_test_record

from coding_agent.ledger.store import RunLedger
from coding_agent.operator import attempts as attempt_archives

ATTEMPT_ID = "w#7/1"
UNKNOWN_ATTEMPT_ID = "w#7/9"

STEP_POLICY_SOFT = 60_000
STEP_POLICY_HARD = 70_000
PIN_SAFETY_MARGIN = 1_000
PIN_REQUEST_OVERHEAD = 500

EXPECTED_SELECTED_THRESHOLD = STEP_POLICY_SOFT - PIN_SAFETY_MARGIN - PIN_REQUEST_OVERHEAD
EXPECTED_HARD_THRESHOLD = STEP_POLICY_HARD - PIN_SAFETY_MARGIN - PIN_REQUEST_OVERHEAD
EXPECTED_CONTEXT_WINDOW = 200_000

_PROBE = """\
import json
import sys
from pathlib import Path

ledger_path = Path(sys.argv[1])
state_dir = Path(sys.argv[2])
attempt_id = sys.argv[3]
unknown_attempt_id = sys.argv[4]

from coding_agent.ledger.offline import open_offline_ledger
from coding_agent.operator import attempts as archives
from coding_agent.operator import snapshots as snapshots

live_page, live_cursor = archives.list_attempts_page(ledger_path, limit=20)
live_shown = archives.show_attempt(
    ledger_path=ledger_path, state_dir=state_dir, attempt_id=attempt_id
)
live_missing = archives.show_attempt(
    ledger_path=ledger_path, state_dir=state_dir, attempt_id=unknown_attempt_id
)
with open_offline_ledger(ledger_path) as reader:
    off_page, off_cursor = snapshots.attempts_page(
        reader, limit=20, before=None, state_dir=state_dir
    )
with open_offline_ledger(ledger_path) as reader:
    off_shown = archives.show_attempt(
        ledger_path=reader.path, state_dir=state_dir, attempt_id=attempt_id
    )
with open_offline_ledger(ledger_path) as reader:
    from coding_agent.workflow.effective_reads import (
        effective_ceiling,
        is_operation_step,
        model_context_window_tokens,
        record_context_margins,
        round_handoff_policy,
        selected_usable_thresholds,
    )

    stored = reader.get_attempt(attempt_id)
    record = stored.effective_configuration if stored is not None else None
    selected, hard = selected_usable_thresholds(record, "build")
    safety, overhead = record_context_margins(record)
    thresholds = {
        "selected": selected,
        "hard": hard,
        "window": model_context_window_tokens(record),
        "safety": safety,
        "overhead": overhead,
        "ceiling": effective_ceiling(record),
        "is_operation": is_operation_step(record, "build"),
        "pickup": round_handoff_policy(record),
    }
heavy = sorted(
    module
    for module in sys.modules
    if module == "langchain"
    or module.startswith("langchain.")
    or module == "langchain_core"
    or module.startswith("langchain_core.")
)
print(
    json.dumps(
        {
            "live_page": live_page,
            "live_cursor": live_cursor,
            "live_shown": live_shown,
            "live_missing": live_missing,
            "off_page": off_page,
            "off_cursor": off_cursor,
            "off_shown": off_shown,
            "thresholds": thresholds,
            "heavy": heavy,
        }
    )
)
"""


def _step_effective_config() -> dict[str, Any]:
    """A step record with a threshold-policy step, exercising projection."""
    build_step: dict[str, object] = {
        "id": "build",
        "agent": {
            "instructions": [{"skill": None, "prompt": "prompt:main"}],
            "tools": [],
            "inputs": [],
            "results": {},
        },
        "operation": None,
        "with_body": False,
        "with_draft": False,
        "with_requires": [],
        "max_executions": 1,
        "limits": {},
        "reserved": False,
        "context_thresholds": {
            "soft_tokens": STEP_POLICY_SOFT,
            "hard_tokens": STEP_POLICY_HARD,
        },
        "routes": {"done": {"end": "done"}},
    }
    return dict(make_test_record(steps={"build": build_step}))


def _scrub(value: Any) -> Any:
    """Copy ``value`` with wall-clock fields neutralised for cross-process comparison."""
    if isinstance(value, dict):
        return {
            key: "<scrubbed>" if key == "observed_at" else _scrub(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


def _run_probe(tmp_path: Path) -> dict[str, Any]:
    """Seed a step Attempt, then read it back in a fresh interpreter."""
    ledger_path = tmp_path / "run-ledger.sqlite3"
    ledger = RunLedger(ledger_path)
    try:
        ledger.open_attempt(ATTEMPT_ID, effective_configuration=_step_effective_config())
        ledger.open_step_execution(ATTEMPT_ID, step_id="build", seq=1)
    finally:
        ledger.close()
    probe_path = tmp_path / "read_path_probe.py"
    probe_path.write_text(_PROBE, encoding="utf-8")
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("GITHUB_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")
    }
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            str(probe_path),
            str(ledger_path),
            str(tmp_path),
            ATTEMPT_ID,
            UNKNOWN_ATTEMPT_ID,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert completed.returncode == 0, completed.stderr
    result: dict[str, Any] = json.loads(completed.stdout)
    return result


def test_attempts_list_and_show_stay_light(tmp_path: Path) -> None:
    """List/show on both read paths import no ``langchain*`` and agree."""
    result = _run_probe(tmp_path)

    assert result["heavy"] == []
    assert result["live_missing"] is None

    assert result["live_cursor"] is None
    assert result["off_cursor"] is None
    assert [entry["attempt_id"] for entry in result["live_page"]] == [ATTEMPT_ID]
    assert _scrub(result["off_page"]) == _scrub(result["live_page"])
    assert _scrub(result["off_shown"]) == _scrub(result["live_shown"])

    shown = result["live_shown"]
    assert shown["attempt"]["attempt_id"] == ATTEMPT_ID
    assert isinstance(shown["manifest"], list)

    thresholds = result["thresholds"]
    assert thresholds["selected"] == EXPECTED_SELECTED_THRESHOLD
    assert thresholds["hard"] == EXPECTED_HARD_THRESHOLD
    assert thresholds["window"] == EXPECTED_CONTEXT_WINDOW
    assert thresholds["safety"] == PIN_SAFETY_MARGIN
    assert thresholds["overhead"] == PIN_REQUEST_OVERHEAD
    assert thresholds["ceiling"]["cost_usd"] == 5.0
    assert thresholds["is_operation"] is False
    assert thresholds["pickup"] is None
