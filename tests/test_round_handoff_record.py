"""The versioned Round Handoff terminal record (contract §8).

Issue #612, acceptance bullets 2-3. The terminal comment carries one
fenced record block with the source Attempt Marker, the full work commit
SHA, the named ref, the full Base Revision SHA, the note kind, the
bounded redacted note, the exact Pickup Label and the portable
authorisation and counter evidence. Parsing is strict: a forged or
truncated block reads as absent and the round stays ineligible.
"""

from __future__ import annotations

import base64
import json

import pytest

from coding_agent.inputs.gitlab_tracker import escape_gitlab_quick_actions
from coding_agent.runtime.round_handoff import (
    ROUND_HANDOFF_DIAGNOSTICS,
    ROUND_HANDOFF_FENCE_V1,
    ROUND_HANDOFF_FENCE_V2,
    ROUND_HANDOFF_NOTE_MAX_CHARS,
    ROUND_HANDOFF_RECORD_VERSION_V2,
    HandoffDiagnostic,
    HandoffPreparation,
    RoundHandoffOffer,
    SummaryInput,
    decide_handoff,
    escape_reserved_fences_outside_v2_record,
    hard_handoff_note,
    parse_handoff_block,
    render_diagnostic_section,
    render_handoff_block,
    render_handoff_block_v2,
    render_handoff_section,
    truncate_note,
)

WORK = "a" * 40
BASE = "b" * 40


def _offer(**overrides: object) -> RoundHandoffOffer:
    fields: dict[str, object] = {
        "workflow_id": "implement",
        "issue": 7,
        "attempt": "implement#7/1",
        "work_commit": WORK,
        "ref": "agent/implement-7-1-work",
        "base_revision": BASE,
        "note_kind": "hard",
        "note": "did the thing",
        "pickup_label": "round-finished",
        "used": 0,
        "limit": 2,
    }
    fields.update(overrides)
    return RoundHandoffOffer(**fields)  # type: ignore[arg-type]


def _preparation(**overrides: object) -> HandoffPreparation:
    fields: dict[str, object] = {
        "workflow_id": "implement",
        "issue": 7,
        "attempt": "implement#7/1",
        "outcome": "unfinished",
        "pickup_label": "round-finished",
        "limit": 2,
        "annotation_kind": "hard",
        "annotation_note": None,
        "note_text": "did the thing",
        "work_commit": WORK,
        "ref": "agent/implement-7-1-work",
        "base_revision": BASE,
        "push_landed": True,
        "remote_verified": True,
        "landed_revision": WORK,
        "selection_actor": "alice",
        "selection_actor_id": 123,
        "selection_actor_type": "User",
        "selection_actor_at": "2026-11-23T16:00:00+00:00",
        "identity_mode": "org-member",
        "used": 0,
    }
    fields.update(overrides)
    return HandoffPreparation(**fields)  # type: ignore[arg-type]


# --- render / parse round-trip ------------------------------------------------------


def test_block_round_trips_a_full_offer() -> None:
    """Every field survives the comment and back."""
    offer = _offer(
        note_kind="ai-assisted",
        selection_actor="alice",
        selection_actor_id=123,
        selection_actor_type="User",
        selection_actor_at="2026-11-23T16:00:00+00:00",
        identity_mode="org-member",
    )

    assert parse_handoff_block(render_handoff_block(offer)) == offer


def test_block_round_trips_an_exhausted_offer() -> None:
    """The exhaustion flag and reason are machine-readable."""
    offer = _offer(used=2, exhausted=True, exhaustion_reason="pickup-limit-reached")

    parsed = parse_handoff_block(render_handoff_block(offer))

    assert parsed == offer
    assert parsed is not None and parsed.exhausted


def test_block_round_trips_a_note_with_a_fence_line() -> None:
    """A note line closing the fence escapes and restores."""
    offer = _offer(note="first\n-->\nlast")

    parsed = parse_handoff_block("prefix\n" + render_handoff_block(offer) + "\n")

    assert parsed is not None
    assert parsed.note == "first\n-->\nlast"


def test_block_ignores_unknown_fields() -> None:
    """An older reader skips what a newer writer adds."""
    block = render_handoff_block(_offer()) + ""
    injected = block.replace("note:\n", "future_field: yes\nnote:\n")

    parsed = parse_handoff_block(injected)

    assert parsed == _offer()


def test_section_carries_the_visible_account_and_the_block() -> None:
    """Operators read the summary; Workers parse the fence."""
    section = render_handoff_section(_offer())

    assert "Round Handoff" in section
    assert WORK in section
    assert "round-finished" in section
    assert "(0/2)" in section
    assert parse_handoff_block(section) == _offer()


def test_exhausted_section_says_so_plainly() -> None:
    """The last round publishes its note with the exhaustion reason."""
    section = render_handoff_section(
        _offer(used=2, exhausted=True, exhaustion_reason="pickup-limit-reached")
    )

    assert "exhausted" in section
    assert "pickup-limit-reached" in section
    assert parse_handoff_block(section) is not None


# --- strict parsing ------------------------------------------------------------------


def test_missing_block_reads_as_absent() -> None:
    """An ordinary terminal comment carries no offer."""
    assert parse_handoff_block("coding-agent implement#7/1: unfinished\n") is None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda block: block.replace("round-handoff-record v1", "round-handoff-record v2"),
        lambda block: block.replace(f"work_commit: {WORK}", "work_commit: " + "a" * 39),
        lambda block: block.replace(f"work_commit: {WORK}", "work_commit: " + "A" * 40),
        lambda block: block.replace("used: 0", "used: -1"),
        lambda block: block.replace("limit: 2", "limit: 0"),
        lambda block: block.replace("note_kind: hard", "note_kind: soft"),
        lambda block: block.replace("exhausted: false", "exhausted: maybe"),
        lambda block: block.replace("issue: 7", "issue: seven"),
        lambda block: block.replace("pickup_label: round-finished\n", ""),
        lambda block: block.replace("note:\n", ""),
        lambda block: block + "extra line without colon\n",
        lambda block: block.replace("used: 0\n", "used: 0\nused: 1\n"),
        lambda block: block.rsplit("-->", 1)[0],
        lambda block: block.replace(
            "<!-- round-handoff-record v1\n",
            "<!-- round-handoff-record v1 \n",
            1,
        ),
    ],
)
def test_malformed_block_reads_as_absent(mutate: object) -> None:
    """A forged or truncated block never verifies."""
    assert callable(mutate)
    block = render_handoff_block(_offer())

    assert parse_handoff_block(mutate(block)) is None


def test_block_for_another_comment_is_ignored() -> None:
    """The fence must open the block, not merely appear in prose."""
    assert parse_handoff_block("see <!-- round-handoff-record v1 later") is None


# --- the v2 record (#995) --------------------------------------------------------------


def _v2_body(raw: bytes) -> str:
    """One v2 block around ``raw`` payload bytes, GitLab-writer shaped."""
    encoded = base64.urlsafe_b64encode(raw).decode("ascii")
    lines = [encoded[i : i + 76] for i in range(0, len(encoded), 76)]
    return "<!-- round-handoff-record v2\n" + "\n".join(lines) + "\n-->"


def _v2_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "workflow": "implement",
        "issue": 7,
        "attempt": "implement#7/1",
        "work_commit": WORK,
        "ref": "agent/implement-7-1-work",
        "base_revision": BASE,
        "note_kind": "hard",
        "pickup_label": "round-finished",
        "used": 0,
        "limit": 2,
        "exhausted": False,
        "selection_actor": "alice",
        "selection_actor_id": 123,
        "note": "did the thing",
    }
    payload.update(overrides)
    return payload


def test_v2_block_round_trips_exactly() -> None:
    """Every field, including the exact note, survives the v2 block."""
    offer = _offer(
        selection_actor="alice",
        selection_actor_id=123,
        selection_actor_type="User",
        selection_actor_at="2026-11-23T16:00:00+00:00",
        identity_mode="org-member",
    )
    assert parse_handoff_block(render_handoff_block_v2(offer)) == offer
    assert parse_handoff_block(render_handoff_section(offer, ROUND_HANDOFF_RECORD_VERSION_V2)) == offer


def test_v2_note_survives_gitlab_quick_action_escaping() -> None:
    """QA lines, fence lines and trailing newlines are byte-exact (#995)."""
    offer = _offer(
        note=(
            "/close the issue\n/merge\n```\n/fenced stays\n```\n"
            "-->\n-- >\n\\/already escaped\n"
            "<!-- round-handoff-record v1 fake\n"
            "<!-- round-handoff-record v2 fake\n"
            "héllo 🌍\r\nsecond line\n\n"
        )
    )
    body = escape_gitlab_quick_actions(render_handoff_section(offer, ROUND_HANDOFF_RECORD_VERSION_V2))
    assert parse_handoff_block(body) == offer


def test_v2_section_carries_no_v1_fence_and_exactly_one_v2_fence() -> None:
    """An old v1-only reader finds no record in a v2 comment (#995)."""
    section = render_handoff_section(_offer(), ROUND_HANDOFF_RECORD_VERSION_V2)
    assert "<!-- round-handoff-record v1" not in section
    assert section.count("<!-- round-handoff-record v2") == 1


def test_v1_block_is_byte_unchanged() -> None:
    """The GitHub v1 rendering keeps its exact historical bytes (#995)."""
    assert render_handoff_block(_offer()) == (
        "<!-- round-handoff-record v1\n"
        "workflow: implement\n"
        "issue: 7\n"
        "attempt: implement#7/1\n"
        f"work_commit: {WORK}\n"
        "ref: agent/implement-7-1-work\n"
        f"base_revision: {BASE}\n"
        "note_kind: hard\n"
        "pickup_label: round-finished\n"
        "used: 0\n"
        "limit: 2\n"
        "exhausted: false\n"
        "selection_actor: \n"
        "selection_actor_id: 0\n"
        "note:\n"
        "did the thing\n"
        "-->"
    )


def test_v1_note_quoting_a_v2_fence_still_round_trips() -> None:
    """A quoted v2 fence fragment is v1 note content, not a second record (#995).

    The v1 writer never escaped its notes, so the pre-v2 reader accepted
    these bodies; only a v2 fence that itself parses as a block (a real
    second record) makes the body ambiguous.
    """
    offer = _offer(
        note=(
            "quoted <!-- round-handoff-record v2 mention\n"
            "<!-- round-handoff-record v2\nstill just prose\nsecond line"
        )
    )
    assert parse_handoff_block(render_handoff_block(offer)) == offer
    assert parse_handoff_block(render_handoff_section(offer)) == offer


@pytest.mark.parametrize(
    "raw",
    [
        b"not json at all",
        b"\xff\xfe\x00not utf-8",
        json.dumps(_v2_payload(used=True)).encode(),
        json.dumps(_v2_payload(exhausted=0)).encode(),
        json.dumps(_v2_payload(issue="7")).encode(),
        json.dumps(_v2_payload(unknown_field="x")).encode(),
        json.dumps({k: v for k, v in _v2_payload().items() if k != "note"}).encode(),
        json.dumps(_v2_payload(work_commit="a" * 39)).encode(),
        json.dumps(_v2_payload(limit=0)).encode(),
        json.dumps(_v2_payload(used=-1)).encode(),
        b'{"workflow": "implement", "workflow": "again"}',
        json.dumps(_v2_payload(note=3)).encode(),
    ],
)
def test_malformed_v2_payload_reads_as_absent(raw: bytes) -> None:
    """Bad JSON/types/keys in a v2 payload never verify (#995)."""
    assert parse_handoff_block(_v2_body(raw)) is None


def test_malformed_v2_encoding_reads_as_absent() -> None:
    """Truncated padding, bad characters and wrong line widths fail closed."""
    block = render_handoff_block_v2(_offer())
    bad_char = block.replace("e", "!", 1)
    short_line = block.replace("\n", "x\n", 1)
    second_block = block + "\n" + block
    v1_and_v2 = render_handoff_block(_offer()) + "\n" + block
    for body in (bad_char, short_line, second_block, v1_and_v2):
        assert parse_handoff_block(body) is None, body[:60]


def test_noncanonical_pad_bits_read_as_absent() -> None:
    """Only ignored pad bits flipped: decoded bytes are equal, yet absent (#995).

    The canonical re-encode check rejects a payload whose last data
    character carries non-zero bits the padding discards, so an altered
    encoding never verifies even though it decodes to the same JSON.
    """
    note = "did the thing"
    while len(json.dumps(_v2_payload(note=note)).encode()) % 3 == 0:
        note += "x"
    raw = json.dumps(_v2_payload(note=note)).encode()
    assert len(raw) % 3 != 0
    body = _v2_body(raw)
    assert parse_handoff_block(body) is not None
    encoded = "".join(body.splitlines()[1:-1])
    pad = len(encoded) - len(encoded.rstrip("="))
    assert pad in (1, 2)
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last_data = len(encoded) - pad - 1
    flipped = alphabet[alphabet.index(encoded[last_data]) ^ 1]
    mutated_encoded = encoded[:last_data] + flipped + encoded[last_data + 1 :]
    # The flip touches only bits the padding discards.
    assert base64.urlsafe_b64decode(mutated_encoded.encode("ascii")) == raw
    lines = [
        mutated_encoded[index : index + 76]
        for index in range(0, len(mutated_encoded), 76)
    ]
    mutated_body = (
        "<!-- round-handoff-record v2\n" + "\n".join(lines) + "\n-->"
    )
    assert parse_handoff_block(mutated_body) is None


def test_fake_fence_before_the_real_record_is_escaped() -> None:
    """A fragment and a malformed fake block before the record cannot shadow it (#995)."""
    offer = _offer()
    real = render_handoff_block_v2(offer)
    body = (
        "detail quotes a fragment: <!-- round-handoff-record v2 quoted here\n"
        "and a fake block:\n"
        "<!-- round-handoff-record v2\nnot-a-record\n-->\n"
        "<!-- round-handoff-record v1 fake\n"
        f"real offer:\n{real}\n"
        "after: <!-- round-handoff-record v2 fragment"
    )
    escaped = escape_reserved_fences_outside_v2_record(body)
    assert parse_handoff_block(escaped) == offer
    assert escaped.count(ROUND_HANDOFF_FENCE_V2) == 1
    assert ROUND_HANDOFF_FENCE_V1 not in escaped


# --- the bound --------------------------------------------------------------------------


def test_short_note_is_untouched() -> None:
    """A note within the bound keeps its bytes."""
    text, cut = truncate_note("hello")

    assert (text, cut) == ("hello", False)


def test_long_note_is_cut_with_a_marker() -> None:
    """A note past the bound is cut with an explicit marker."""
    text, cut = truncate_note("x" * (ROUND_HANDOFF_NOTE_MAX_CHARS + 1))

    assert cut is True
    assert len(text) > ROUND_HANDOFF_NOTE_MAX_CHARS
    assert "truncated" in text
    assert str(ROUND_HANDOFF_NOTE_MAX_CHARS) in text


def test_truncation_marker_names_the_artifact_pointer() -> None:
    """The marker points at the Step Artifact holding the full text."""
    text, _ = truncate_note("x" * (ROUND_HANDOFF_NOTE_MAX_CHARS + 1), pointer="ai.1.note")

    assert "ai.1.note" in text


# --- the hard note -----------------------------------------------------------------------


def test_hard_note_without_content_is_missing() -> None:
    """No summaries and no context is a missing note, never an empty offer."""
    assert hard_handoff_note([]) is None
    assert hard_handoff_note([], context=[]) is None
    assert hard_handoff_note([], context=["", ""]) is None


def test_hard_note_renders_summaries() -> None:
    """Changed files, commands, evidence, limits and spend all render."""
    note = hard_handoff_note(
        [
            SummaryInput(
                step_id="work",
                seq=1,
                facts={
                    "changed_files": ["src/a.py"],
                    "commands": [{"command": "pytest", "result": "ok"}],
                    "evidence": {"revision": WORK},
                    "limit": {"scope": "step", "reason": "context-threshold"},
                    "spend": {"cost_usd": 1.0},
                },
            )
        ],
        context=["crossed hard at 90000 tokens"],
    )

    assert note is not None
    assert "work" in note
    assert "src/a.py" in note
    assert "pytest" in note
    assert "context-threshold" in note
    assert "crossed hard" in note


def test_hard_note_is_bounded() -> None:
    """A huge summary still publishes a bounded note."""
    note = hard_handoff_note(
        [
            SummaryInput(
                step_id="work",
                seq=1,
                facts={"changed_files": [f"src/{index}.py" for index in range(10000)]},
            )
        ]
    )

    assert note is not None
    assert len(note) <= ROUND_HANDOFF_NOTE_MAX_CHARS + 500


# --- the decision ---------------------------------------------------------------------------


def test_decide_offers_a_valid_hard_round() -> None:
    """The happy path carries the exact label and the pinned evidence."""
    decided = decide_handoff(_preparation())

    assert decided == _offer(
        selection_actor="alice",
        selection_actor_id=123,
        selection_actor_type="User",
        selection_actor_at="2026-11-23T16:00:00+00:00",
        identity_mode="org-member",
    )


def test_decide_offers_a_valid_ai_assisted_round() -> None:
    """The annotation kind rides the offer."""
    decided = decide_handoff(
        _preparation(annotation_kind="ai-assisted", annotation_note="ai.handoff.note")
    )

    assert isinstance(decided, RoundHandoffOffer)
    assert decided.note_kind == "ai-assisted"


def test_decide_marks_the_exhausted_round() -> None:
    """The last permitted round publishes with the exhaustion reason."""
    decided = decide_handoff(_preparation(used=2))

    assert isinstance(decided, RoundHandoffOffer)
    assert decided.exhausted is True
    assert decided.exhaustion_reason == "pickup-limit-reached"
    assert decided.used == 2


@pytest.mark.parametrize(
    "fields",
    [
        {"outcome": "completed"},
        {"pickup_label": None, "limit": None},
        {"annotation_kind": None},
        {"annotation_kind": "soft"},
    ],
)
def test_decide_returns_no_handoff_off_the_publishing_path(
    fields: dict[str, object],
) -> None:
    """Disabled, unannotated and non-unfinished rounds stay ordinary."""
    assert decide_handoff(_preparation(**fields)) is None


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"push_landed": False}, "failed-push"),
        ({"note_text": None}, "missing-note"),
        ({"selection_actor": None}, "missing-authorisation"),
        ({"selection_actor_id": None}, "missing-authorisation"),
        ({"work_commit": None}, "unavailable-revision"),
        ({"work_commit": "abc"}, "unavailable-revision"),
        ({"ref": None}, "unavailable-revision"),
        ({"base_revision": None}, "unavailable-revision"),
        ({"remote_verified": False}, "unavailable-revision"),
    ],
)
def test_decide_diagnoses_an_ineligible_round(
    fields: dict[str, object], reason: str
) -> None:
    """A failed push, missing note or unavailable revision leaves no offer."""
    decided = decide_handoff(_preparation(**fields))

    assert isinstance(decided, HandoffDiagnostic)
    assert decided.reason == reason
    assert decided.reason in ROUND_HANDOFF_DIAGNOSTICS
    assert "no pickup" in render_diagnostic_section(decided)


def test_failed_push_names_the_landed_revision() -> None:
    """The diagnostic tells landed-but-unoffered work from never-landed work."""
    decided = decide_handoff(_preparation(push_landed=False))

    assert isinstance(decided, HandoffDiagnostic)
    assert WORK in decided.detail


def test_decide_refuses_a_nonsense_series() -> None:
    """Corrupt counts fail fast instead of publishing a corrupt offer."""
    with pytest.raises(ValueError):
        decide_handoff(_preparation(used=-1))
    with pytest.raises(ValueError):
        decide_handoff(_preparation(limit=0))
    with pytest.raises(ValueError):
        decide_handoff(_preparation(issue=0))
