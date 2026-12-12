from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from labmanager.plem.core import PlanError, ProfileError, apply, preview


PROFILE = """\
api_version: labmanager.plem/v1
metadata:
  name: standard-lab
  version: 0.1.0
  description: Test profile.
target:
  platforms: [windows]
steps:
  - id: git
    type: winget_package
    package_id: Git.Git
    version: 2.49.0
    scope: user
  - id: tools-venv
    type: python_venv
    path: .venvs/tools
    python_version: "3.12"
  - id: python-tools
    type: pip_install
    venv: .venvs/tools
    packages:
      - requests==2.32.4
"""


def make_profile(tmp_path: Path, content: str = PROFILE) -> Path:
    path = tmp_path / "profile.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def test_preview_is_side_effect_free_and_requires_digest_bound_confirmation(tmp_path):
    profile = make_profile(tmp_path)
    root = tmp_path / "target"
    root.mkdir()
    plan = preview(profile, root, host_platform="windows", python_version="3.12")
    assert plan.as_dict()["confirmation"] == f"APPLY standard-lab {plan.digest[:12]}"
    assert [item.action for item in plan.items] == ["winget_package", "python_venv", "pip_install"]
    assert not (root / ".venvs").exists()

    calls = []
    with pytest.raises(PlanError, match="Typed confirmation"):
        apply(profile, root, expected_digest=plan.digest, confirmation="APPLY", runner=lambda argv, timeout: calls.append(argv) or 0,
              host_platform="windows", python_version="3.12")
    assert calls == []


def test_apply_uses_fixed_argument_arrays_and_completes_in_order(tmp_path):
    profile = make_profile(tmp_path)
    root = tmp_path / "target"
    root.mkdir()
    plan = preview(profile, root, host_platform="windows", python_version="3.12")
    calls = []

    def fake_runner(argv, timeout):
        assert isinstance(argv, list)
        assert all(isinstance(arg, str) for arg in argv)
        assert ";" not in " ".join(argv)
        calls.append((argv, timeout))
        return subprocess.CompletedProcess(argv, 0, "", "")

    result = apply(profile, root, expected_digest=plan.digest,
                   confirmation=plan.confirmation, runner=fake_runner,
                   host_platform="windows", python_version="3.12")
    assert result.ok
    assert result.completed == ("git", "tools-venv", "python-tools")
    assert calls[0][0][:4] == ["winget", "install", "--id", "Git.Git"]
    assert "--scope" in calls[0][0] and calls[0][0][calls[0][0].index("--scope") + 1] == "user"
    assert calls[1][0][1:3] == ["-m", "venv"]
    assert calls[2][0][-1] == "requests==2.32.4"
    assert (root / ".venvs").is_dir()


def test_changed_profile_invalidates_preview(tmp_path):
    profile = make_profile(tmp_path)
    root = tmp_path / "target"
    root.mkdir()
    plan = preview(profile, root, host_platform="windows", python_version="3.12")
    profile.write_text(PROFILE.replace("2.49.0", "2.50.0"), encoding="utf-8")
    with pytest.raises(PlanError, match="changed after preview"):
        apply(profile, root, expected_digest=plan.digest, confirmation=plan.confirmation,
              runner=lambda argv, timeout: 0, host_platform="windows", python_version="3.12")


def test_changed_target_state_invalidates_preview(tmp_path):
    profile = make_profile(tmp_path)
    root = tmp_path / "target"
    root.mkdir()
    plan = preview(profile, root, host_platform="windows", python_version="3.12")
    venv = root / ".venvs" / "tools"
    venv.mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = test\n", encoding="utf-8")
    with pytest.raises(PlanError, match="changed after preview"):
        apply(profile, root, expected_digest=plan.digest, confirmation=plan.confirmation,
              runner=lambda argv, timeout: 0, host_platform="windows", python_version="3.12")


def test_rejects_unsafe_or_unpinned_profile_values(tmp_path):
    root = tmp_path / "target"
    root.mkdir()
    unsafe = PROFILE.replace("path: .venvs/tools", "path: ../outside")
    with pytest.raises(ProfileError, match="parent directory"):
        preview(make_profile(tmp_path, unsafe), root, host_platform="windows", python_version="3.12")

    unpinned = PROFILE.replace("requests==2.32.4", "requests>=2.32")
    with pytest.raises(ProfileError, match="exact == version pin"):
        preview(make_profile(tmp_path, unpinned), root, host_platform="windows", python_version="3.12")


def test_rejects_unknown_command_fields_and_duplicate_yaml_keys(tmp_path):
    root = tmp_path / "target"
    root.mkdir()
    injected = PROFILE.replace("scope: user", "scope: user\n    command: powershell -Command whoami")
    with pytest.raises(ProfileError, match="unknown keys"):
        preview(make_profile(tmp_path, injected), root, host_platform="windows", python_version="3.12")

    duplicate = PROFILE.replace("version: 0.1.0", "version: 0.1.0\n  version: 0.1.1")
    with pytest.raises(ProfileError, match="Invalid UTF-8 or YAML"):
        preview(make_profile(tmp_path, duplicate), root, host_platform="windows", python_version="3.12")


def test_windows_only_and_matching_python_version(tmp_path):
    profile = make_profile(tmp_path)
    root = tmp_path / "target"
    root.mkdir()
    with pytest.raises(ProfileError, match="Windows profiles only"):
        preview(profile, root, host_platform="linux", python_version="3.12")
    with pytest.raises(ProfileError, match="requires Python 3.12"):
        preview(profile, root, host_platform="windows", python_version="3.11")


def test_yaml_aliases_are_rejected(tmp_path):
    root = tmp_path / "target"
    root.mkdir()
    aliased = PROFILE.replace("path: .venvs/tools", "path: &venv .venvs/tools").replace(
        "venv: .venvs/tools", "venv: *venv"
    )
    with pytest.raises(ProfileError, match="Invalid UTF-8 or YAML"):
        preview(make_profile(tmp_path, aliased), root, host_platform="windows", python_version="3.12")


def test_windows_system_directory_cannot_be_a_target_root(tmp_path, monkeypatch):
    profile = make_profile(tmp_path)
    protected = tmp_path / "windows"
    nested = protected / "system32"
    nested.mkdir(parents=True)
    monkeypatch.setenv("SystemRoot", str(protected))
    with pytest.raises(ProfileError, match="Windows/program directory"):
        preview(profile, nested, host_platform="windows", python_version="3.12")
