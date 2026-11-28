"""Shared intake-lane configuration: what every Claim lane runs under (§5, §6, §8, §22).

Contract: the Claim sequence pins the same startup bytes whatever lane
claims the input — the Agent Identity, the base branch the Base Revision is
read against, the pinned Effective Configuration the Attempt opens with,
and the prompt/activation/profile blobs the Attempt Archive holds before
the ledger transaction the Claim depends on.

Dependency-light on purpose: this module imports only stdlib and the
identity-mode alias, so the Pickup and Relay lanes can share it without
reaching back into the Claim lane.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class LaneConfig:
    """The configuration every intake lane shares (§5, §6, §8, §22).

    ``workflow_id`` is the claiming Workflow; ``agent_login``/``agent_id``
    are the Agent Identity; ``base_branch`` the configured base branch the
    Base Revision is read against; ``effective_configuration`` the pinned
    record the Attempt opens with; the prompt/activation/profile blobs are
    the startup bytes the Claim archives before its ledger transaction.

    All shared fields but the Workflow id are keyword-only with defaults, so
    lane subclasses can add their required lane labels/limits positionally
    while keeping the existing positional/keyword construction working
    (``dataclasses.replace`` included).
    """

    workflow_id: str
    agent_login: str = field(default="", kw_only=True)
    agent_id: int | None = field(default=None, kw_only=True)
    base_branch: str = field(default="main", kw_only=True)
    effective_configuration: Mapping[str, object] = field(default_factory=dict, kw_only=True)
    prompt_texts: Mapping[str, str] = field(default_factory=dict, kw_only=True)
    activation_deliveries: Mapping[str, str] = field(default_factory=dict, kw_only=True)
    activation_components: Mapping[str, Mapping[str, bytes]] = field(
        default_factory=dict, kw_only=True
    )
    profile_text: str | None = field(default=None, kw_only=True)


__all__ = [
    "LaneConfig",
]
