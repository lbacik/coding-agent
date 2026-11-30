"""Shared-core coverage for empty vs non-empty Skill Bundle paths (issue #741).

Covers each remaining difference through the public Phase-API seams:
``prepare_skill_bundle``, ``verify_skill_bundle_deployment`` and
``verify_run_inputs`` keep their signatures and diagnostics.
"""

from __future__ import annotations

import ast
import inspect
import json
from pathlib import Path

import pytest
from support.skill_bundle import (
    COMMIT_A,
    SOURCE_A,
    DeclaredMember,
    build_policy_document,
    fake_store_spec_for,
    minimal_config_text,
    skills_entries_for,
    write_policy_file,
)

from coding_agent.skillbundle import deployment as deployment_module
from coding_agent.skillbundle.canonical import dumps_canonical
from coding_agent.skillbundle.deployment import (
    _BindingInputs,
    prepare_skill_bundle,
    verify_run_inputs,
    verify_skill_bundle_deployment,
)
from coding_agent.skillbundle.installer import FakeInstallerAdapter, write_fake_store
from coding_agent.workflow.configuration import (
    LoadedWorkflowConfiguration,
    load_workflow_configuration,
)


def _loaded_config(path: Path) -> LoadedWorkflowConfiguration:
    loaded, faults = load_workflow_configuration(path)
    assert loaded is not None, [str(f) for f in faults]
    return loaded


def _with_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "test-github-token")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")


def _write_empty_roots(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "workflow.yml"
    config.write_text(minimal_config_text([]), encoding="utf-8")
    policy = tmp_path / "skill-policy.json"
    write_policy_file(policy, {"kind": "coding-agent.skill-bundle-policy", "reviews": [], "schemaVersion": 1})
    bundle_dir = tmp_path / "bundle"
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    return config, policy, bundle_dir, home


def _write_non_empty_roots(
    tmp_path: Path, members: list[DeclaredMember]
) -> tuple[Path, Path, Path, Path]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "workflow.yml"
    config.write_text(minimal_config_text(skills_entries_for(members)), encoding="utf-8")
    policy = tmp_path / "skill-policy.json"
    write_policy_file(policy, build_policy_document(members))
    bundle_dir = tmp_path / "bundle"
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    write_fake_store(home, fake_store_spec_for(members))
    return config, policy, bundle_dir, home


def test_no_function_is_longer_than_about_150_lines() -> None:
    path = Path(deployment_module.__file__)
    tree = ast.parse(path.read_text(encoding="utf-8"))
    offenders: list[str] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.end_lineno is not None
            length = node.end_lineno - node.lineno + 1
            if length > 150:
                offenders.append(f"{node.name}:{length}")
    assert offenders == [], f"functions exceed ~150 lines: {offenders}"


def test_public_seams_keep_signatures_and_binding_value_object_exists() -> None:
    prepare_params = list(inspect.signature(prepare_skill_bundle).parameters)
    assert prepare_params == [
        "config",
        "policy",
        "bundle_dir",
        "home",
        "mode",
        "resolution_manifest",
        "installer",
    ]
    verify_params = list(inspect.signature(verify_skill_bundle_deployment).parameters)
    assert verify_params == ["config", "policy", "bundle_dir", "home"]
    run_params = list(inspect.signature(verify_run_inputs).parameters)
    assert run_params == ["config", "policy", "bundle_dir", "home"]
    fields = set(_BindingInputs.__dataclass_fields__)
    assert {
        "config",
        "policy",
        "bundle_dir",
        "home",
        "config_raw",
        "policy_raw",
        "cfg",
        "sources",
        "req_raw",
        "man_raw",
        "man_doc",
        "val_doc",
        "requirements_path",
        "manifest_path",
        "validation_path",
        "faults",
        "collection",
    }.issubset(fields)


def test_publish_empty_and_non_empty_share_prompts_but_differ_in_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_env(monkeypatch)
    empty_config, empty_policy, empty_bundle, empty_home = _write_empty_roots(tmp_path / "empty")
    empty_prepared = prepare_skill_bundle(
        config=_loaded_config(empty_config),
        policy=empty_policy,
        bundle_dir=empty_bundle,
        home=empty_home,
        mode="installed",
        installer=FakeInstallerAdapter(),
    )
    assert empty_prepared.ok, [str(f) for f in empty_prepared.faults]
    empty_manifest = json.loads((empty_bundle / "manifest.json").read_bytes())
    assert empty_manifest["artifacts"] == []
    assert empty_manifest["resolutions"] == []
    assert empty_manifest["producer"]["installerVersion"] == "empty-bundle"

    members = [DeclaredMember(name="alpha", source=SOURCE_A, commit=COMMIT_A)]
    config, policy, bundle_dir, home = _write_non_empty_roots(tmp_path / "full", members)
    prepared = prepare_skill_bundle(
        config=_loaded_config(config),
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        mode="installed",
        installer=FakeInstallerAdapter(),
    )
    assert prepared.ok, [str(f) for f in prepared.faults]
    manifest = json.loads((bundle_dir / "manifest.json").read_bytes())
    assert [a["name"] for a in manifest["artifacts"]] == ["alpha"]
    assert manifest["resolutions"] == []
    assert manifest["producer"]["installerVersion"] != "empty-bundle"
    verified = verify_skill_bundle_deployment(
        config=_loaded_config(config), policy=policy, bundle_dir=bundle_dir, home=home
    )
    assert verified.ok, [str(f) for f in verified.faults]
    empty_verified = verify_skill_bundle_deployment(
        config=_loaded_config(empty_config),
        policy=empty_policy,
        bundle_dir=empty_bundle,
        home=empty_home,
    )
    assert empty_verified.ok, [str(f) for f in empty_verified.faults]


def test_verify_empty_refuses_resolutions_while_non_empty_checks_membership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_env(monkeypatch)
    empty_config, empty_policy, empty_bundle, empty_home = _write_empty_roots(tmp_path / "empty2")
    prepared = prepare_skill_bundle(
        config=_loaded_config(empty_config),
        policy=empty_policy,
        bundle_dir=empty_bundle,
        home=empty_home,
        mode="installed",
        installer=FakeInstallerAdapter(),
    )
    assert prepared.ok, [str(f) for f in prepared.faults]
    manifest_path = empty_bundle / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["resolutions"] = [
        {"ref": "main", "resolvedCommit": "a" * 40, "sourceIdentity": SOURCE_A}
    ]
    manifest_path.write_bytes(dumps_canonical(manifest))
    refused = verify_skill_bundle_deployment(
        config=_loaded_config(empty_config),
        policy=empty_policy,
        bundle_dir=empty_bundle,
        home=empty_home,
    )
    assert not refused.ok
    assert any("empty bundle must carry no resolutions" in f.detail for f in refused.faults)

    members = [DeclaredMember(name="alpha", source=SOURCE_A, commit=COMMIT_A)]
    config, policy, bundle_dir, home = _write_non_empty_roots(tmp_path / "full2", members)
    prepared2 = prepare_skill_bundle(
        config=_loaded_config(config),
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        mode="installed",
        installer=FakeInstallerAdapter(),
    )
    assert prepared2.ok, [str(f) for f in prepared2.faults]
    manifest_path2 = bundle_dir / "manifest.json"
    manifest2 = json.loads(manifest_path2.read_bytes())
    manifest2["artifacts"] = []
    manifest_path2.write_bytes(dumps_canonical(manifest2))
    refused2 = verify_skill_bundle_deployment(
        config=_loaded_config(config), policy=policy, bundle_dir=bundle_dir, home=home
    )
    assert not refused2.ok
    assert any("manifest membership does not match" in f.detail for f in refused2.faults)


def test_adoption_strict_review_aid_only_in_installed_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _with_env(monkeypatch)
    skill_md = "---\nname: alpha\ndescription: x\n---\n\n# alpha\n\nSee /unruled for details.\n"
    members = [DeclaredMember(name="alpha", source=SOURCE_A, commit=COMMIT_A, skill_md=skill_md)]
    config, policy, bundle_dir, home = _write_non_empty_roots(tmp_path / "strict", members)
    refused = prepare_skill_bundle(
        config=_loaded_config(config),
        policy=policy,
        bundle_dir=bundle_dir,
        home=home,
        mode="installed",
        installer=FakeInstallerAdapter(),
    )
    assert not refused.ok
    assert any("unruled reference" in f.detail for f in refused.faults)
