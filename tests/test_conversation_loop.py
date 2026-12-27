"""The shared model/tool loop: round order and where a round may end."""

from __future__ import annotations

from typing import Any

import pytest
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage

from coding_agent.runtime.graph.conversation_loop import (
    Ended,
    ToolTurn,
    run_conversation,
)


def _calls(*names: str) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": {}, "id": f"id-{index}"}
            for index, name in enumerate(names)
        ],
    )


class _Scripted:
    """Logs every hook; ends where ``end_at`` names the hook's log entry."""

    def __init__(self, responses: list[BaseMessage], end_at: str = "") -> None:
        self.responses = responses
        self.end_at = end_at
        self.log: list[str] = []

    def _note(self, entry: str) -> Ended[str] | None:
        self.log.append(entry)
        return Ended(entry) if entry == self.end_at else None

    def before_request(self) -> Ended[str] | None:
        return self._note("before")

    def request(self) -> BaseMessage | Ended[str]:
        return self._note("request") or self.responses.pop(0)

    def on_silence(self, response: BaseMessage) -> Ended[str] | None:
        return self._note("silence")

    def charge(self, calls: list[Any]) -> Ended[str] | None:
        return self._note("charge")

    def run_next_call(self, turn: ToolTurn) -> Ended[str] | None:
        name = turn.calls[turn.index]["name"]
        turn.results.append(ToolMessage(content=name, tool_call_id=name))
        turn.index += 2 if name == "pair" else 1
        return self._note(name)

    def settle_turn(self, turn: ToolTurn) -> Ended[str] | None:
        return self._note("settle:" + ",".join(str(m.content) for m in turn.results))

    def exhausted(self) -> str:
        return "exhausted"


FULL_ROUND = ["before", "request", "charge", "a", "b", "settle:a,b"]


@pytest.mark.parametrize("end_at", FULL_ROUND)
def test_a_round_runs_in_order_and_ends_at_the_first_ending(end_at: str) -> None:
    conversation = _Scripted([_calls("a", "b")], end_at)

    assert run_conversation(conversation, 5) == end_at
    assert conversation.log == FULL_ROUND[: FULL_ROUND.index(end_at) + 1]


def test_silence_skips_the_tool_turn_and_may_carry_on() -> None:
    conversation = _Scripted([AIMessage(content="hi"), _calls("a")], "settle:a")

    assert run_conversation(conversation, 5) == "settle:a"
    assert conversation.log[:5] == ["before", "request", "silence", "before", "request"]


def test_a_handler_may_consume_several_calls() -> None:
    conversation = _Scripted([_calls("pair", "skipped", "c")], "settle:pair,c")

    assert run_conversation(conversation, 1) == "settle:pair,c"


def test_the_round_bound_ends_exhausted() -> None:
    conversation = _Scripted([_calls("a"), _calls("a"), _calls("a")])

    assert run_conversation(conversation, 2) == "exhausted"
    assert conversation.log.count("request") == 2
