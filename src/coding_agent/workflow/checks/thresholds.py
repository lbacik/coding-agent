"""Context and token limits: per-step policies and pin-backed bounds.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from coding_agent.workflow.checks.core import (
    STEP_THRESHOLD_FIELDS,
    Problems,
    check_keys,
    gateway_code_owned,
    positive_int_at,
)
from coding_agent.workflow.checks.limits import (
    _pin_for_workflow,
    _pin_output_and_window,
)
from coding_agent.workflow.schema import (
    ContextThresholds,
    ModelDecl,
    Workflow,
)


def validate_context_thresholds(
    problems: Problems, step_where: str, raw: Any
) -> ContextThresholds | None:
    """Validate one agent step's `context-thresholds` policy (§3).

    A mapping with required positive integer `hard-tokens` and optional
    positive integer `soft-tokens`; nulls, unknown fields and invalid types
    are refused. Returns the policy, or ``None`` where it is unusable (a
    fault is recorded). Pin-dependent bounds (the safety margin, the request
    overhead, the soft-vs-hard order, the output cap and the Model Context
    Window) are proven in phase 2 against the Workflow's Pinned Model.
    """
    where = f"{step_where}.context-thresholds"
    mapping = check_keys(problems, where, raw, STEP_THRESHOLD_FIELDS, frozenset({"hard-tokens"}))
    if mapping is None:
        return None
    hard = positive_int_at(
        mapping.get("hard-tokens"), f"{where}.hard-tokens", problems, "'hard-tokens'"
    )
    if hard is None:
        return None
    soft: int | None = None
    if mapping.get("soft-tokens") is not None:
        soft = positive_int_at(
            mapping.get("soft-tokens"), f"{where}.soft-tokens", problems, "'soft-tokens'"
        )
        if soft is None:
            return None
    return ContextThresholds(hard_tokens=hard, soft_tokens=soft)

def check_step_thresholds(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
    models: Mapping[str, ModelDecl] | None,
) -> None:
    """Pin-dependent bounds for every opted-in step (§3, decision 5).

    Static and offline: hard must exceed the code-owned safety margin plus
    request overhead, and hard plus the pin's output cap must fit the Model
    Context Window. Where a soft bound is configured it must sit strictly
    between the safety margin plus overhead and the hard bound. Faults name
    the offending `context-thresholds` leaf.

    Runs over the typed ``Workflow``: the policies come from the single read.
    """
    pin = _pin_for_workflow(models, workflow.model)
    if pin is None:
        return
    output_and_window = _pin_output_and_window(pin)
    if output_and_window is None:
        return
    output_cap, window = output_and_window
    _, _, safety, overhead, _ = gateway_code_owned()
    floor_sum = safety + overhead
    for step_id in sorted(workflow.steps):
        policy = workflow.steps[step_id].context_thresholds
        if policy is None:
            continue
        hard = policy.hard_tokens
        step_where = f"{workflow_where}.steps.{step_id}.context-thresholds"
        if hard <= floor_sum:
            problems.add(
                f"{step_where}.hard-tokens",
                f"'hard-tokens' ({hard}) must exceed the code-owned safety "
                f"margin ({safety}) plus request overhead ({overhead})",
            )
        if hard + output_cap > window:
            problems.add(
                f"{step_where}.hard-tokens",
                f"'hard-tokens' ({hard}) plus 'output-cap-tokens' "
                f"({output_cap}) must not exceed 'context-window-tokens' "
                f"({window})",
            )
        soft = policy.soft_tokens
        if soft is not None and (soft <= floor_sum or soft >= hard):
            problems.add(
                f"{step_where}.soft-tokens",
                f"'soft-tokens' ({soft}) must sit strictly between the "
                f"code-owned safety margin ({safety}) plus request overhead "
                f"({overhead}) and 'hard-tokens' ({hard})",
            )
