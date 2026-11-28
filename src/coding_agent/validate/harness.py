from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from coding_agent.profile.schema import ProjectProfile
from coding_agent.profile.substitution import render_command
from coding_agent.validate.baseline import (
    BaseRevisionRunner,
    ValidationEvidence,
    evaluate_validation,
)
from coding_agent.validate.junit import MalformedJUnitReport, parse_junit_xml
from coding_agent.validate.results import RawCommandResult
from coding_agent.validate.runner import CommandRunner


@dataclass(frozen=True)
class _ValidationCommand:
    """One entry of the Validation Contract, as the harness needs it: the
    command template and, where declared, the evidence-path template that
    names its individual results (contract §7, §11).

    MVP row ids: P-CMD-1.
    """

    command_template: str
    evidence_template: str | None

    @property
    def evidence_declared(self) -> bool:
        return self.evidence_template is not None


def _validation_contract_commands(profile: ProjectProfile) -> dict[str, _ValidationCommand]:
    """Every command the `validate` harness node covers (contract §8):
    `test_all` and every named check. `test_targeted` is the model's own
    tool during implementation (contract §4), never run by this node."""
    commands: dict[str, _ValidationCommand] = {
        "test_all": _ValidationCommand(profile.test_all, profile.evidence.test_all),
    }
    for check in profile.checks:
        commands[check.name] = _ValidationCommand(check.command, check.evidence)
    return commands


@dataclass(frozen=True)
class CommandContext:
    """Where and how one Validation Contract command run happens: the
    `CommandRunner` adapter, the tree it executes against, and the
    per-Attempt directory its evidence is written under (contract §7's
    `{evidence_dir}`). Checking out the tree `working_directory` names —
    the Delivery Snapshot, or the Base Revision — is the caller's concern;
    this harness only runs commands and reads the evidence they declare."""

    runner: CommandRunner
    working_directory: Path
    evidence_dir: Path
    workspace_root: Path | None = None


def _run_one(
    name: str, spec: _ValidationCommand, context: CommandContext, *, path: str | None = None
) -> RawCommandResult:
    """Run one contract command through the runner's per-command timeout.

    Contract: ``docs/contract/mvp-runtime-contract.md`` §11 (every workspace
    command runs in its own process group with a per-command timeout; a
    timeout kills the whole group and is classified the way the node already
    classifies a failure — here by the existing exit-code and evidence
    rules, with ``timed_out`` preserved on the result).

    MVP row ids: P-CMD-1.
    """
    command = render_command(spec.command_template, evidence_dir=context.evidence_dir, path=path)
    executed = context.runner.run(command, cwd=context.working_directory)

    junit = None
    if spec.evidence_template is not None:
        evidence_path = Path(
            render_command(spec.evidence_template, evidence_dir=context.evidence_dir, path=path)
        )
        try:
            junit = parse_junit_xml(evidence_path.read_text(encoding="utf-8"))
        except (OSError, MalformedJUnitReport):
            junit = None

    return RawCommandResult(
        name=name,
        command=command,
        exit_code=executed.exit_code,
        junit=junit,
        evidence_declared=spec.evidence_declared,
        stdout=executed.stdout,
        stderr=executed.stderr,
        timed_out=executed.timed_out,
    )


class UnknownCheckError(KeyError):
    """A ``run_named_check`` name the pinned Validation Contract declares no
    command for (contract §8).

    A subclass of :class:`KeyError` so callers that indexed the command table
    directly keep their behaviour; the ``run_check`` tool refuses such a name
    with a tool result and executes nothing.
    """


def _command_spec(profile: ProjectProfile, name: str) -> _ValidationCommand:
    """The pinned spec for one Validation Contract command by name.

    Covers ``test_all``, every declared check, and ``test_targeted`` — which
    ``run_validation_contract`` never runs (see ``_validation_contract_commands``)
    but ``run_targeted_test`` and the ``test_targeted`` tool path still render
    through this same lookup. Raises :class:`UnknownCheckError` where the
    pinned contract declares no command ``name``.
    """
    if name == "test_targeted":
        return _ValidationCommand(profile.test_targeted, profile.evidence.test_targeted)
    commands = _validation_contract_commands(profile)
    try:
        return commands[name]
    except KeyError:
        raise UnknownCheckError(name) from None


def run_named_check(
    profile: ProjectProfile, context: CommandContext, name: str, *, path: str | None = None
) -> RawCommandResult:
    """Run one Validation Contract command by name against whatever tree
    ``context.working_directory`` currently holds (contract §8, §11).

    The single entry point the harness-level command runs share —
    ``final_checks`` (via :func:`run_validation_contract`), the readiness
    and baseline nodes, ``run_targeted_test`` and the implementing Step's
    ``run_check`` tool — so an in-loop check and ``final_checks`` render from
    the same pinned
    template with the same code. The only permitted difference between two
    runs of the same command is the ``{evidence_dir}`` (and, for
    ``test_targeted``/``run_targeted_test``, ``{path}``) substitution the
    caller renders into ``context``. Raises :class:`UnknownCheckError` where
    the pinned contract declares no command ``name``.

    MVP row ids: P-CMD-1.
    """
    return _run_one(name, _command_spec(profile, name), context, path=path)


def run_validation_contract(profile: ProjectProfile, context: CommandContext) -> tuple[RawCommandResult, ...]:
    """Run every Validation Contract command against whatever tree
    `context.working_directory` currently holds (contract §8, §11).

    MVP row ids: P-CMD-1 (each command runs under the runner's per-command
    timeout, killing its whole process group on expiry).
    """
    return tuple(
        run_named_check(profile, context, name)
        for name in _validation_contract_commands(profile)
    )


def run_test_all(profile: ProjectProfile, context: CommandContext) -> RawCommandResult:
    """Run only the profile's full-suite command for pre-model readiness."""
    return run_named_check(profile, context, "test_all")


class CommandBaseRevisionRunner:
    """The production `BaseRevisionRunner`: re-runs the same named command
    via a `CommandRunner`, in whatever tree `context.working_directory`
    holds when it is called. The caller checks out the Base Revision into
    that tree before invoking it — this class knows nothing about git."""

    def __init__(self, profile: ProjectProfile, context: CommandContext) -> None:
        self._profile = profile
        self._context = context

    def run_at_base(self, command_name: str) -> RawCommandResult:
        return run_named_check(self._profile, self._context, command_name)


def run_targeted_test(profile: ProjectProfile, context: CommandContext, path: str) -> RawCommandResult:
    """Run `test_targeted` against one named test file (L2-2). Never part of
    `run_validation_contract`: `test_targeted` is the model's own tool
    during implementation (contract §4), not something the `validate` node
    runs on its own — this exists so a caller outside the model's tool
    loop (S2c's in-image proof, and later `agent validate --targeted`) can
    still exercise the same rendering and evidence-parsing path."""
    return run_named_check(profile, context, "test_targeted", path=path)


def validate(
    profile: ProjectProfile, context: CommandContext, base_runner: BaseRevisionRunner
) -> ValidationEvidence:
    """The `validate` harness node (contract §4, §8), run outside the
    model's tool loop: run the Validation Contract against the Delivery
    Snapshot, then lazily against the Base Revision for whatever failed,
    and produce Validation Evidence."""
    delivery = run_validation_contract(profile, context)
    return evaluate_validation(delivery, base_runner)
