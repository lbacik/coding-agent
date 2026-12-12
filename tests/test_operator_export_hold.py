"""The ``during-export`` hold: deterministic torn reads (harness protocol 1.4).

While the hold is armed the export determines its manifest, emits a single
flushed ``export-manifest-ready`` line to stderr, then waits before reading
archive files until ``release`` clears the hold. Offline exports never
honour the hold (read-only volume).
"""

from __future__ import annotations

import io
import json
import tarfile
import threading
import time
from pathlib import Path
from typing import Any

from coding_agent import agentctl
from coding_agent.ledger.store import RunLedger
from coding_agent.operator import archive as archive_mod
from coding_agent.operator import attempts as attempt_archives
from coding_agent.operator.paths import STATE_DIR_ENV_VAR
from coding_agent.operator.store import OperatorStore

REPO = "example-owner/example-repo"


def _ledger_with_instance(tmp_path: Path) -> tuple[RunLedger, OperatorStore]:
    ledger_path = tmp_path / "run-ledger.sqlite3"
    ledger = RunLedger(ledger_path)
    store = OperatorStore(ledger_path)
    store.write_instance_metadata(target_repository=REPO)
    return ledger, store


def _open_attempt(tmp_path: Path, attempt_id: str = "#7/1") -> tuple[RunLedger, OperatorStore, Path]:
    ledger, store = _ledger_with_instance(tmp_path)
    ledger.open_attempt(attempt_id, effective_configuration={"repo": REPO, "issue": 7})
    archive = archive_mod.archive_dir_for(tmp_path, REPO, attempt_id)
    (archive / "transcript.jsonl").write_text("hello\n", encoding="utf-8")
    return ledger, store, archive


def test_export_hold_path_lives_on_the_state_volume(tmp_path: Path) -> None:
    path = attempt_archives.export_hold_path(tmp_path)
    assert path.parent == tmp_path
    assert path.name == "during-export.hold"
    assert attempt_archives.is_export_hold_armed(tmp_path) is False


def test_export_hold_armed_when_flag_file_exists(tmp_path: Path) -> None:
    attempt_archives.export_hold_path(tmp_path).write_text("hold\n", encoding="utf-8")
    assert attempt_archives.is_export_hold_armed(tmp_path) is True


def test_export_wait_returns_once_hold_cleared(tmp_path: Path) -> None:
    hold = attempt_archives.export_hold_path(tmp_path)
    hold.write_text("hold\n", encoding="utf-8")

    def _release() -> None:
        time.sleep(0.05)
        hold.unlink()

    thread = threading.Thread(target=_release, daemon=True)
    thread.start()
    attempt_archives.wait_for_export_release(tmp_path, poll_seconds=0.01)
    thread.join(timeout=5.0)
    assert not hold.exists()


def _drain_export_with_stderr(
    monkeypatch: Any, tmp_path: Path, args: list[str]
) -> tuple[int, bytes, str]:
    """Run ``agentctl`` export, capturing tar bytes and stderr text."""
    import sys

    buffer = io.BytesIO()
    err = io.StringIO()

    class _Stdout:
        def __init__(self) -> None:
            self.buffer = buffer

        def write(self, text: str) -> int:
            raise AssertionError("export must not emit JSON text")

        def flush(self) -> None:
            return None

    monkeypatch.setattr(sys, "stdout", _Stdout())
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setenv(STATE_DIR_ENV_VAR, str(tmp_path))
    code = agentctl.main(args)
    return code, buffer.getvalue(), err.getvalue()


def test_online_export_pauses_after_manifest_until_release(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """The held export signals readiness, waits, then streams grown bytes."""
    ledger, store = _ledger_with_instance(tmp_path)
    try:
        ledger.open_attempt("#7/1", effective_configuration={"repo": REPO, "issue": 7})
        archive = archive_mod.archive_dir_for(tmp_path, REPO, "#7/1")
        (archive / "transcript.jsonl").write_text("hello\n", encoding="utf-8")
        hold = attempt_archives.export_hold_path(tmp_path)
        hold.write_text("hold\n", encoding="utf-8")

        result: dict[str, Any] = {}

        def _run() -> None:
            code, raw, err_text = _drain_export_with_stderr(
                monkeypatch, tmp_path, ["--contract", "1", "attempts", "export", "#7/1"]
            )
            result["code"] = code
            result["raw"] = raw
            result["err"] = err_text

        # NOTE: _drain_export_with_stderr monkeypatches sys per-thread; run the
        # export in-process in a thread and grow the file while it is paused.
        # The monkeypatch here applies process-wide, so the thread sees it.
        thread = threading.Thread(target=_run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5.0
        while hold.exists() and time.monotonic() < deadline:
            # Wait until the export has started and is holding (stderr line
            # appears once the manifest snapshot is taken). Polling the hold
            # alone is not enough: the export may not have reached the pause
            # yet. Sleep briefly and let the thread proceed to its signal.
            time.sleep(0.02)
            # Give the export a moment to emit its readiness line; the hold
            # file still exists while it waits.
            if time.monotonic() > deadline:
                break
        # The export must still be paused (hold file present, thread alive).
        assert thread.is_alive()
        # Grow the archive while paused, then release.
        (archive / "transcript.jsonl").write_text("hello\ngrown-bytes\n", encoding="utf-8")
        hold.unlink()
        thread.join(timeout=10.0)
        assert not thread.is_alive()
        assert result.get("code") == 0
        assert "export-manifest-ready" in result.get("err", "")
        # One line only.
        lines = [line for line in str(result.get("err", "")).splitlines() if line.strip()]
        assert lines == ["export-manifest-ready"]
        raw = bytes(result.get("raw", b""))
        assert raw
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r") as reader:
            assert reader.getnames()[0] == "manifest.json"
            manifest_raw = reader.extractfile(reader.getmember("manifest.json"))
            assert manifest_raw is not None
            manifest = json.loads(manifest_raw.read().decode("utf-8"))
            assert manifest["attempt"]["attempt_id"] == "#7/1"
            # The manifest snapshot predates the growth, so the streamed
            # transcript no longer matches it: a torn read.
            assert manifest["files"], "export must list the transcript"
            transcript_member = reader.extractfile("transcript.jsonl")
            assert transcript_member is not None
            streamed = transcript_member.read()
            assert streamed == b"hello\ngrown-bytes\n"
            for entry in manifest["files"]:
                if entry["path"] == "transcript.jsonl":
                    assert entry["size"] != len(streamed)
    finally:
        store.close()
        ledger.close()


def test_offline_export_ignores_the_hold(tmp_path: Path, monkeypatch: Any) -> None:
    """Offline reads (read-only volume) never pause, even when held."""
    ledger, store = _ledger_with_instance(tmp_path)
    try:
        ledger.open_attempt("#7/1", effective_configuration={"repo": REPO, "issue": 7})
        archive = archive_mod.archive_dir_for(tmp_path, REPO, "#7/1")
        (archive / "transcript.jsonl").write_text("hello\n", encoding="utf-8")
        attempt_archives.export_hold_path(tmp_path).write_text("hold\n", encoding="utf-8")
        code, raw, err_text = _drain_export_with_stderr(
            monkeypatch, tmp_path, ["--contract", "1", "--offline", "attempts", "export", "#7/1"]
        )
        assert code == 0
        assert "export-manifest-ready" not in err_text
        assert raw
    finally:
        store.close()
        ledger.close()
