"""Validation of the named Step Result report and its payload (§9.5)."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

from coding_agent.runtime.graph.step_deps import (
    EvidenceStore,
)
from coding_agent.runtime.graph.step_opening import (
    _list_item_plural,
)
from coding_agent.workflow.schema import (
    EnumType,
    FieldType,
    ListType,
    WorkflowStep,
)


def _json_type_name(value: object) -> str:
    """JSON type name for a report payload value (§9.5)."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _received_text(value: object) -> str:
    """Caller-facing description of a received payload value (§9.5)."""
    if isinstance(value, dict):
        keys = sorted(str(key) for key in value)
        inner = ", ".join(f'"{key}"' for key in keys)
        return f"object {{{inner}}}" if inner else "object {}"
    if isinstance(value, str) and not value.strip():
        return "blank string"
    return _json_type_name(value)


def validate_payload_value(field_type: FieldType, value: object) -> str | None:
    """Return the violation where ``value`` breaks ``field_type`` (§9.5)."""
    if isinstance(field_type, ListType):
        if not isinstance(value, list):
            return (
                f"expected a JSON array of {_list_item_plural(field_type.item)}, "
                f"got {_received_text(value)}"
            )
        for index, item in enumerate(value):
            error = validate_payload_value(field_type.item, item)
            if error is not None:
                return f"list item {index}: {error}"
        return None
    if isinstance(field_type, EnumType):
        if value not in field_type.values:
            return f"expected one of [{', '.join(field_type.values)}], got {value!r}"
        return None
    if field_type == "document":
        if not isinstance(value, str):
            return (
                "expected a non-blank document string, "
                f"got {_received_text(value)}"
            )
        if not value.strip():
            return "expected a non-blank document string, got blank string"
        return None
    if field_type == "string":
        if not isinstance(value, str):
            return f"expected a string, got {_received_text(value)}"
        return None
    if field_type == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            return f"expected an integer, got {_received_text(value)}"
        return None
    if field_type == "boolean":
        if not isinstance(value, bool):
            return f"expected a boolean, got {_received_text(value)}"
        return None
    if field_type == "evidence-ref":
        if not isinstance(value, str):
            return (
                f"expected a test identifier string, got {_received_text(value)}"
            )
        if not value.strip():
            return "expected a non-blank test identifier string, got blank string"
        return None
    return f"unknown field type {field_type!r}"


def validate_step_report(
    step: WorkflowStep,
    result: object,
    payload: object,
    *,
    evidence: EvidenceStore,
    tree_id: str,
) -> tuple[str | None, dict[str, object] | None, list[str]]:
    """Validate one Step Result report (§9.5).

    Returns the accepted ``(result_name, payload)`` or ``(None, None, errors)``
    describing every violation: an undeclared name, a payload breaking its
    schema, or an `evidence-ref` — scalar or inside a ``{list: evidence-ref}``
    field — that did not run through the tests tool and pass on the current
    tree.
    """
    assert step.agent is not None
    errors: list[str] = []
    if not isinstance(result, str) or result not in step.agent.results:
        errors.append(f"undeclared result {result!r}")
        return None, None, errors
    if not isinstance(payload, dict):
        return None, None, [f"payload for {result!r} must be a JSON object"]
    schema = step.agent.results[result]
    for name in sorted(payload):
        if name not in schema:
            errors.append(f"unknown payload field {name!r} for result {result!r}")
    for name in sorted(schema):
        if name not in payload:
            errors.append(f"missing payload field {name!r} for result {result!r}")
            continue
        field_type = schema[name]
        violation = validate_payload_value(field_type, payload[name])
        if violation is not None:
            errors.append(f"field {name!r}: {violation}")
            continue
        if field_type == "evidence-ref":
            held = evidence.check(str(payload[name]), tree_id)
            if held is not None:
                errors.append(f"field {name!r}: {held}")
        elif isinstance(field_type, ListType) and field_type.item == "evidence-ref":
            items = payload[name]
            if isinstance(items, list):
                for index, test_id in enumerate(items):
                    if not isinstance(test_id, str):
                        continue
                    held = evidence.check(test_id, tree_id)
                    if held is not None:
                        errors.append(
                            f"field {name!r}: list item {index}: {held}"
                        )
    if errors:
        return None, None, errors
    return result, {str(key): payload[key] for key in payload}, []
