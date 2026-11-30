"""Admission floor and limit arithmetic over the typed Workflows (phase 2).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from coding_agent.workflow.checks.core import (
    Problems,
    gateway_code_owned,
)
from coding_agent.workflow.schema import (
    METERS,
    ModelDecl,
    Workflow,
)

# --- Workflow phase 2: limits, graph, required inputs ------------------------------


def check_limits_arithmetic(
    problems: Problems, workflow_where: str, workflow: Workflow
) -> None:
    """Proves the Attempt Ceiling covers the Reserved Steps (§3, §11).

    Runs over the typed ``Workflow``: the Reserved Step allowances plus the
    Work Pool hold the Attempt Ceiling, and every non-reserved agent Step
    Allowance fits the Work Pool. The single read already parsed every limit.
    """
    ceiling = workflow.ceiling.by_meter()
    reserved_allow = {
        step_id: step.limits
        for step_id, step in workflow.steps.items()
        if step.reserved
    }
    pool = {
        meter: ceiling[meter] - sum(allow.get(meter, 0.0) for allow in reserved_allow.values())
        for meter in METERS
    }
    for meter in METERS:
        if pool[meter] <= 0:
            problems.add(
                f"{workflow_where}.limits.{meter}",
                f"Reserved Step allowances ({ceiling[meter] - pool[meter]}) "
                f"must stay below the Attempt Ceiling ({ceiling[meter]})",
            )
    if any(pool[meter] <= 0 for meter in METERS):
        return
    for step_id, step in workflow.steps.items():
        if step.agent is None or step.reserved:
            continue
        for meter, value in step.limits.items():
            if value > pool[meter]:
                problems.add(
                    f"{workflow_where}.steps.{step_id}.limits.{meter}",
                    f"Step Allowance {value} exceeds the Work Pool {pool[meter]}",
                )


@dataclass(frozen=True)

class AdmissionFloor:
    """One maximal Admission hold for a Workflow's Pinned Model (§3, §11.4).

    The largest single hold is Usable Threshold + output cap: the whole
    Conversation Context (at most the Usable Threshold) priced as uncached
    input, plus the request's output cap. A gateway pin prices the context
    part at max(`input`, `cache-write`); a direct pin at the `input` price.
    Prices are USD per million tokens, so the `cost-usd` minimum divides by
    one million. Usable Threshold is the pin's context threshold minus the
    code-owned safety margin and request overhead.
    """

    usable_threshold: int
    output_cap: int
    token_minimum: int
    cost_minimum: float
    input_price: float
    output_price: float
    gateway: bool
    pin_input_price: float
    pin_cache_write_price: float


FLOOR_METERS: tuple[str, str] = ("effective-tokens", "cost-usd")
"""The meters one maximal Admission hold is measured in (§3)."""

def _pin_for_workflow(
    models: Mapping[str, ModelDecl] | None,
    model_id: str,
) -> ModelDecl | None:
    """The parsed pin entry for the Workflow's model, if usable."""
    if models is None:
        return None
    return models.get(model_id)

def _pin_output_and_window(pin: ModelDecl) -> tuple[int, int] | None:
    """The pin's validated output cap and Model Context Window, if usable."""
    output_cap = pin.output_cap_tokens
    window = pin.context_window_tokens
    if output_cap is None or window is None:
        return None
    return output_cap, window

def admission_floor_for(pin: ModelDecl) -> AdmissionFloor | None:
    """The floor for a parsed pin entry, or None when it carries no usable
    token budget (a phase-1 fault already refused it)."""
    from coding_agent.runtime.context_budget import usable_from_raw

    threshold = pin.context_threshold_tokens
    if threshold is None:
        return None
    _, _, safety, overhead, _ = gateway_code_owned()
    usable = usable_from_raw(threshold, safety, overhead)
    if usable is None or usable <= 0:
        return None
    return admission_floor_with_usable(pin, usable)

def admission_floor_with_usable(
    pin: ModelDecl, usable: int
) -> AdmissionFloor | None:
    """The floor for a parsed pin entry at one Usable Threshold.

    The largest admissible input carries ``usable`` context tokens priced as
    uncached input (a gateway pin prices at max(`input`, `cache-write`)),
    plus the pin's full output cap. ``None`` where the pin carries no usable
    budget, including a non-positive Usable Threshold (the Context Budget
    module refuses it).
    """
    cap = pin.output_cap_tokens
    if cap is None:
        return None
    input_price = pin.prices.input
    output_price = pin.prices.output
    cache_write_price = pin.prices.cache_write
    gateway = pin.gateway_kind is not None
    from coding_agent.runtime.context_budget import (
        admission_floor,
        effective_input_price,
    )

    bound = admission_floor(
        usable,
        cap,
        input_price=float(input_price),
        output_price=float(output_price),
        cache_write_price=float(cache_write_price),
        is_gateway=gateway,
    )
    if bound is None:
        return None
    token_minimum, cost_minimum = bound
    effective_input = effective_input_price(
        float(input_price), float(cache_write_price), is_gateway=gateway
    )
    return AdmissionFloor(
        usable_threshold=usable,
        output_cap=cap,
        token_minimum=token_minimum,
        cost_minimum=cost_minimum,
        input_price=effective_input,
        output_price=float(output_price),
        gateway=gateway,
        pin_input_price=float(input_price),
        pin_cache_write_price=float(cache_write_price),
    )

def _floor_bits(floor: AdmissionFloor) -> dict[str, str]:
    """The per-meter minimum components, in the window rule's shape."""
    token_bits = (
        f"Usable Threshold {floor.usable_threshold} "
        f"+ output-cap-tokens {floor.output_cap}"
    )
    if floor.gateway:
        cost_bits = (
            f"Usable Threshold {floor.usable_threshold} "
            f"* input price {floor.input_price} "
            f"(max of input {floor.pin_input_price} "
            f"and cache-write {floor.pin_cache_write_price}) "
            f"+ output-cap-tokens {floor.output_cap} "
            f"* output price {floor.output_price}"
        )
    else:
        cost_bits = (
            f"Usable Threshold {floor.usable_threshold} "
            f"* input price {floor.input_price} "
            f"+ output-cap-tokens {floor.output_cap} "
            f"* output price {floor.output_price}"
        )
    return {"effective-tokens": token_bits, "cost-usd": cost_bits}

def _floor_minima(floor: AdmissionFloor) -> dict[str, float]:
    """The per-meter minima for one Admission floor, keyed by meter."""
    return {
        "effective-tokens": floor.token_minimum,
        "cost-usd": floor.cost_minimum,
    }

def check_admission_floor(
    problems: Problems,
    workflow_where: str,
    workflow: Workflow,
    models: Mapping[str, ModelDecl] | None,
) -> None:
    """Refuse any limit below one maximal Admission hold (§3, decision 5).

    Static, offline, with no warning: the Attempt Ceiling must hold the
    largest per-step maximal hold over all agent steps, the Work Pool the
    largest over non-reserved agent steps, and every Reserved Step allowance
    and every non-reserved Step Allowance that declares `effective-tokens`
    or `cost-usd` must hold its own step's maximal hold. One step's maximal
    hold is its largest admissible input — its soft Usable Threshold where
    the step configures soft, else its hard or pin-default Usable Threshold,
    raised to the pin-default Usable Threshold where the step can start
    Sub-agents — plus the pin's full output cap (priced at the pin's
    prices for `cost-usd`). A limit that does not declare the meter is not
    checked for it. The guarantee is one full-context request per fresh limit.

    Runs over the typed ``Workflow``: thresholds, allowances, Advisor pins
    and the subagents tool group all come from the single read.
    """
    workflow_id = workflow.id
    ceiling = workflow.ceiling.by_meter()
    pin = _pin_for_workflow(models, workflow.model)
    if pin is None:
        return
    pin_floor = admission_floor_for(pin)
    if pin_floor is None:
        return
    from coding_agent.runtime.context_budget import (
        select_usable_threshold,
        usable_from_raw,
    )

    _, _, safety, overhead, _ = gateway_code_owned()
    floors: dict[str, AdmissionFloor] = {}
    floors_minima: dict[str, dict[str, float]] = {}
    floors_bits: dict[str, dict[str, str]] = {}
    for step_id in sorted(workflow.steps):
        step = workflow.steps[step_id]
        if step.agent is None:
            continue
        policy = step.context_thresholds
        hard = policy.hard_tokens if policy is not None else None
        soft = policy.soft_tokens if policy is not None else None
        hard_usable = (
            usable_from_raw(hard, safety, overhead) if hard is not None else None
        )
        soft_usable = (
            usable_from_raw(soft, safety, overhead) if soft is not None else None
        )
        usable = select_usable_threshold(
            soft_usable, hard_usable, pin_floor.usable_threshold
        )
        assert usable is not None
        if "subagents" in step.agent.tools:
            usable = max(usable, pin_floor.usable_threshold)
        floor = admission_floor_with_usable(pin, usable)
        if floor is None:
            continue
        floors[step_id] = floor
        minima = _floor_minima(floor)
        bits = _floor_bits(floor)
        advisor_id = step.agent.advisor.model if step.agent.advisor is not None else None
        advisor_pin = models.get(advisor_id) if models is not None and advisor_id is not None else None
        advisor_floor = (
            admission_floor_for(advisor_pin)
            if advisor_pin is not None
            else None
        )
        if advisor_floor is not None:
            advisor_minima = _floor_minima(advisor_floor)
            advisor_bits = _floor_bits(advisor_floor)
            for meter in FLOOR_METERS:
                if advisor_minima[meter] > minima[meter]:
                    minima[meter] = advisor_minima[meter]
                    bits[meter] = (
                        f"{advisor_bits[meter]} (Advisor pin {advisor_id!r})"
                    )
        floors_minima[step_id] = minima
        floors_bits[step_id] = bits
    if not floors:
        return
    ceiling_id = max(floors, key=lambda item: floors_minima[item]["effective-tokens"])
    pool_ids = [step_id for step_id in floors if not workflow.steps[step_id].reserved]
    pool_id = (
        max(pool_ids, key=lambda item: floors_minima[item]["effective-tokens"])
        if pool_ids
        else None
    )
    ceiling_bits = floors_bits[ceiling_id]
    ceiling_minima = floors_minima[ceiling_id]
    for meter in FLOOR_METERS:
        value = ceiling.get(meter)
        if value is not None and value < ceiling_minima[meter]:
            problems.add(
                f"{workflow_where}.limits.{meter}",
                f"Attempt Ceiling {value} is below one maximal Admission hold "
                f"in workflow {workflow_id!r}: {meter!r} minimum {ceiling_minima[meter]} "
                f"({ceiling_bits[meter]})",
            )
    reserved_allow = {
        step_id: step.limits
        for step_id, step in workflow.steps.items()
        if step.reserved
    }
    pool = {
        meter: ceiling[meter]
        - sum(allow.get(meter, 0.0) for allow in reserved_allow.values())
        for meter in METERS
    }
    if pool_id is not None:
        pool_bits = floors_bits[pool_id]
        pool_minima = floors_minima[pool_id]
        for meter in FLOOR_METERS:
            if 0 < pool[meter] < pool_minima[meter]:
                problems.add(
                    f"{workflow_where}.limits.{meter}",
                    f"Work Pool {pool[meter]} is below one maximal Admission hold "
                    f"in workflow {workflow_id!r}: {meter!r} minimum {pool_minima[meter]} "
                    f"({pool_bits[meter]})",
                )
    for step_id in sorted(reserved_allow):
        allow = reserved_allow[step_id]
        step_bits = floors_bits.get(step_id, ceiling_bits)
        step_minima = floors_minima.get(step_id, ceiling_minima)
        for meter in FLOOR_METERS:
            if meter in allow and allow[meter] < step_minima[meter]:
                problems.add(
                    f"{workflow_where}.steps.{step_id}.limits.{meter}",
                    f"Reserved Step {step_id!r} allowance {allow[meter]} is below "
                    f"one maximal Admission hold in workflow {workflow_id!r}: "
                    f"{meter!r} minimum {step_minima[meter]} ({step_bits[meter]})",
                )
    for step_id in sorted(workflow.steps):
        step = workflow.steps[step_id]
        if step.agent is None or step.reserved:
            continue
        allow = step.limits
        step_bits = floors_bits.get(step_id, ceiling_bits)
        step_minima = floors_minima.get(step_id, ceiling_minima)
        for meter in FLOOR_METERS:
            if meter in allow and allow[meter] < step_minima[meter]:
                problems.add(
                    f"{workflow_where}.steps.{step_id}.limits.{meter}",
                    f"Step Allowance {allow[meter]} of step {step_id!r} is below "
                    f"one maximal Admission hold in workflow {workflow_id!r}: "
                    f"{meter!r} minimum {step_minima[meter]} ({step_bits[meter]})",
                )
