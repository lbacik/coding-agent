"""The Relay terminal record: render and strict parse (#716, §22)."""

from __future__ import annotations

import pytest

from coding_agent.runtime.relay import (
    OriginAuthorisation,
    RelayRecord,
    parse_relay_block,
    render_relay_block,
    render_relay_section,
)

RECORD = RelayRecord(
    source_attempt="triage-7-1",
    source_workflow="triage",
    target_workflow="implement",
    issue=7,
    outcome="completed",
    relay_label="triaged",
    origin=OriginAuthorisation(
        actor="alice",
        actor_id=42,
        actor_type="User",
        actor_at="2026-11-28T10:00:00Z",
    ),
    identity_mode="dedicated",
)


def test_record_round_trips_through_the_terminal_comment() -> None:
    body = "head\n\n" + render_relay_section(RECORD) + "\n\nmarker\n"

    assert parse_relay_block(body) == RECORD


def test_v2_record_retains_its_fence_version() -> None:
    """#997: a pull-request sender's v2 record parses with version 2."""
    v2 = RelayRecord(
        source_attempt="review#101/1",
        source_workflow="review",
        target_workflow="merge",
        issue=7,
        outcome="completed",
        relay_label="relay:merge",
        origin=OriginAuthorisation(actor="alice", actor_id=42),
        pull_request=101,
        head_sha="a" * 40,
        version=2,
    )
    block = render_relay_block(v2)
    assert block.startswith("<!-- relay-record v2\n")
    parsed = parse_relay_block(block)
    assert parsed == v2
    assert parsed is not None and parsed.version == 2
    assert RECORD.version == 1
    legacy = parse_relay_block(render_relay_block(RECORD))
    assert legacy is not None and legacy.version == 1
    # An explicit v1 fence is authoritative even if the block carries a
    # head_sha field: the sender shape is the version, never inferred.
    explicit_v1 = RelayRecord(
        source_attempt="implement#7/1",
        source_workflow="implement",
        target_workflow="merge",
        issue=7,
        outcome="completed",
        relay_label="relay:merge",
        origin=OriginAuthorisation(actor="alice", actor_id=42),
        pull_request=101,
        head_sha="a" * 40,
        version=1,
    )
    assert explicit_v1.version == 1
    assert render_relay_block(explicit_v1).startswith("<!-- relay-record v1\n")
    assert parse_relay_block(render_relay_block(explicit_v1)) == explicit_v1


def test_optional_fields_may_be_absent() -> None:
    minimal = RelayRecord(
        source_attempt="a", source_workflow="s", target_workflow="t",
        issue=1, outcome="failed", relay_label="l",
        origin=OriginAuthorisation(actor="bob", actor_id=1),
    )

    assert parse_relay_block(render_relay_block(minimal)) == minimal


def test_unknown_fields_are_ignored_and_a_newer_version_reads_as_absent() -> None:
    block = render_relay_block(RECORD).replace("-->", "future_field: x\n-->")
    assert parse_relay_block(block) == RECORD
    assert parse_relay_block(render_relay_block(RECORD).replace("v1", "v3")) is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.replace("issue: 7", "issue: seven"),
        lambda b: b.replace("issue: 7", "issue: 0"),
        lambda b: b.replace("origin_actor_id: 42", "origin_actor_id: 0"),
        lambda b: b.replace("relay_label: triaged\n", ""),
        lambda b: b.replace("source_attempt: triage-7-1\n", ""),
        lambda b: b.replace("-->", ""),
        lambda b: b.replace("issue: 7", "issue: 7\nissue: 8"),
        lambda b: "no block here",
    ],
)
def test_malformed_or_forged_records_read_as_absent(mutate) -> None:  # type: ignore[no-untyped-def]
    assert parse_relay_block(mutate(render_relay_block(RECORD))) is None
