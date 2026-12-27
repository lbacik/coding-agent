"""The one model/tool loop behind a Step Execution and a Sub-agent (§9, ADR 0023).

The core owns only the order of a round: guard, request, silence, charge,
run the calls in call order, settle the turn. Every decision — budgets, the
stop signal, the context threshold, corrections, which exit tool ends the
run — belongs to the :class:`Conversation` it drives, and so does the shape
of the ending (``AgentStepOutcome`` or ``SubagentResult``).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langchain_core.tools import BaseTool

from coding_agent.runtime.graph.tool_call_turn import execute_tool_call
from coding_agent.runtime.redaction import SecretRegistry
from coding_agent.runtime.result_capping import ArtifactStore


@dataclass(frozen=True)
class Ended[EndT]:
    """The conversation is over, with the caller's own ending."""

    value: EndT


@dataclass
class ToolTurn:
    """One assistant turn's calls and the results gathered so far."""

    response: AIMessage
    calls: list[Any]
    results: list[ToolMessage] = field(default_factory=list)
    index: int = 0
    """The next call to run; a handler may consume several calls at once."""


@dataclass(frozen=True)
class OrdinaryTools:
    """Runs a non-exit call: validated, redacted, capped (§9)."""

    by_name: Mapping[str, BaseTool]
    registry: SecretRegistry
    limit: int
    store: ArtifactStore
    exempt: Collection[str] = frozenset()

    def run_next(self, turn: ToolTurn) -> None:
        """Run the turn's next call and append its result."""
        turn.results.append(
            execute_tool_call(
                turn.calls[turn.index],
                index=turn.index,
                tools_by_name=self.by_name,
                registry=self.registry,
                limit=self.limit,
                store=self.store,
                exempt_tool_names=self.exempt,
            )
        )
        turn.index += 1


class Conversation[EndT](Protocol):
    """The decisions of one conversation; ``None`` means "carry on"."""

    def before_request(self) -> Ended[EndT] | None:
        """Observe the stop signal and the context guard."""

    def request(self) -> BaseMessage | Ended[EndT]:
        """Send one model request and append the accepted response."""

    def on_silence(self, response: BaseMessage) -> Ended[EndT] | None:
        """Handle a response without tool calls."""

    def charge(self, calls: list[Any]) -> Ended[EndT] | None:
        """Bill the batch before any of its calls runs."""

    def run_next_call(self, turn: ToolTurn) -> Ended[EndT] | None:
        """Run ``turn.calls[turn.index]`` and advance ``turn.index``."""

    def settle_turn(self, turn: ToolTurn) -> Ended[EndT] | None:
        """Append the results to the history and look for an accepted report."""

    def exhausted(self) -> EndT:
        """The ending where the round bound is reached."""


def run_conversation[EndT](conversation: Conversation[EndT], max_rounds: int) -> EndT:
    """Drive ``conversation`` for at most ``max_rounds`` rounds to its ending."""
    for _ in range(max_rounds):
        ended = _run_round(conversation)
        if ended is not None:
            return ended.value
    return conversation.exhausted()


def _run_round[EndT](conversation: Conversation[EndT]) -> Ended[EndT] | None:
    ended = conversation.before_request()
    if ended is not None:
        return ended
    response = conversation.request()
    if isinstance(response, Ended):
        return response
    if not isinstance(response, AIMessage) or not response.tool_calls:
        return conversation.on_silence(response)
    calls: list[Any] = list(response.tool_calls)
    ended = conversation.charge(calls)
    if ended is not None:
        return ended
    turn = ToolTurn(response, calls)
    while turn.index < len(calls):
        ended = conversation.run_next_call(turn)
        if ended is not None:
            return ended
    return conversation.settle_turn(turn)
