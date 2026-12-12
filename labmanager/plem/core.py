"""Declarative, Windows-first PLEM profile validation and execution draft.

Profiles select only fixed action types. They cannot provide shell commands,
executables, URLs, installer switches, or arbitrary environment variables.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Callable, Iterable

import yaml
from packaging.requirements import InvalidRequirement, Requirement
from packaging.version import InvalidVersion, Version

API_VERSION = "labmanager.plem/v1"
MAX_PROFILE_BYTES = 256 * 1024
MAX_STEPS = 40
MAX_PIP_PACKAGES = 100
MAX_OUTPUT_CHARS = 1200
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_STEP_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
_PACKAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_VERSION_RE = re.compile(r"^\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9.-]+)?$")
_PYTHON_VERSION_RE = re.compile(r"^\d+\.\d+$")


class ProfileError(ValueError):
    """Profile content or target paths do not satisfy PLEM's strict schema."""


class PlanError(ValueError):
    """A plan is stale or the requested approval is incorrect."""


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Safe YAML loader that also rejects duplicate mapping keys."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise yaml.YAMLError("YAML aliases are not allowed in PLEM profiles")
        return super().compose_node(parent, index)


def _construct_unique_mapping(loader: _UniqueKeySafeLoader, node, deep=False):
    loader.flatten_mapping(node)
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                "found an unhashable key", key_node.start_mark,
            ) from exc
        if duplicate:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping", node.start_mark,
                f"duplicate key {key!r}", key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


@dataclass(frozen=True)
class ProfileStep:
    step_id: str
    kind: str
    values: tuple[tuple[str, str], ...]

    def value(self, key: str) -> str:
        return dict(self.values)[key]


@dataclass(frozen=True)
class PlanItem:
    step_id: str
    action: str
    state: str
    detail: str
    values: tuple[tuple[str, str], ...]

    def as_dict(self) -> dict[str, str]:
        return {"id": self.step_id, "action": self.action,
                "state": self.state, "detail": self.detail}


@dataclass(frozen=True)
class Plan:
    profile_name: str
    profile_version: str
    root: Path
    profile_path: Path
    profile_sha256: str
    platform: str
    python_version: str
    items: tuple[PlanItem, ...]
    digest: str

    @property
    def confirmation(self) -> str:
        return f"APPLY {self.profile_name} {self.digest[:12]}"

    def as_dict(self) -> dict:
        return {
            "profile": self.profile_name,
            "version": self.profile_version,
            "target_root": str(self.root),
            "platform": self.platform,
            "plan_digest": self.digest,
            "confirmation": self.confirmation,
            "steps": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True)
class ApplyResult:
    ok: bool
    plan_digest: str
    completed: tuple[str, ...]
    failed_step: str | None = None
    error: str | None = None


Runner = Callable[[list[str], int], subprocess.CompletedProcess | int]


def _require_keys(value: object, required: set[str], optional: set[str], where: str) -> dict:
    if not isinstance(value, dict) or any(not isinstance(k, str) for k in value):
        raise ProfileError(f"{where} must be a YAML mapping")
    missing = required - value.keys()
    extra = value.keys() - required - optional
    if missing:
        raise ProfileError(f"{where} is missing: {', '.join(sorted(missing))}")
    if extra:
        raise ProfileError(f"{where} has unknown keys: {', '.join(sorted(extra))}")
    return value


def _text(value: object, where: str, *, max_length: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ProfileError(f"{where} must be a non-empty string (max {max_length} chars)")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ProfileError(f"{where} contains a forbidden control character")
    return value.strip()


def _pinned_requirement(value: object, where: str) -> str:
    raw = _text(value, where, max_length=200)
    if raw.startswith("-"):
        raise ProfileError(f"{where} must be a pinned package, not a pip option")
    try:
        req = Requirement(raw)
    except InvalidRequirement as exc:
        raise ProfileError(f"{where} is not a valid Python package requirement") from exc
    specifiers = list(req.specifier)
    if req.url or req.marker or req.extras or len(specifiers) != 1:
        raise ProfileError(f"{where} must be one exact version pin (no URLs, extras, or markers)")
    spec = specifiers[0]
    if spec.operator != "==" or "*" in spec.version:
        raise ProfileError(f"{where} must use an exact == version pin")
    try:
        Version(spec.version)
    except InvalidVersion as exc:
        raise ProfileError(f"{where} has an invalid pinned version") from exc
    return f"{req.name}=={spec.version}"


def _safe_relative_path(raw: object, where: str) -> str:
    value = _text(raw, where, max_length=240)
    win = PureWindowsPath(value)
    posix = PurePosixPath(value)
    if win.is_absolute() or win.drive or posix.is_absolute():
        raise ProfileError(f"{where} must be a relative path")
    if ".." in win.parts or ".." in posix.parts:
        raise ProfileError(f"{where} cannot traverse to a parent directory")
    return value


def _resolve_under(root: Path, raw: str, where: str) -> Path:
    candidate = (root / Path(raw)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ProfileError(f"{where} resolves outside the selected provisioning root") from exc
    return candidate


def _is_protected_root(root: Path) -> bool:
    """Reject OS/program directories and volume roots as provisioning roots."""
    if root == Path(root.anchor):
        return True
    protected = []
    for key in ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        raw = os.environ.get(key)
        if raw:
            try:
                protected.append(Path(raw).expanduser().resolve())
            except (OSError, RuntimeError):
                continue
    for base in protected:
        try:
            root.relative_to(base)
            return True
        except ValueError:
            continue
    return False


def _parse_profile_bytes(raw: bytes) -> tuple[dict, str]:
    if len(raw) > MAX_PROFILE_BYTES:
        raise ProfileError(f"Profile exceeds {MAX_PROFILE_BYTES} bytes")
    try:
        loaded = yaml.load(raw.decode("utf-8"), Loader=_UniqueKeySafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise ProfileError(f"Invalid UTF-8 or YAML profile: {exc}") from exc
    if loaded is None:
        raise ProfileError("Profile is empty")
    if not isinstance(loaded, dict):
        raise ProfileError("Profile root must be a YAML mapping")
    return loaded, hashlib.sha256(raw).hexdigest()


def validate_profile_text(text: str) -> dict[str, str | int]:
    """Validate user-supplied UTF-8 YAML without touching the filesystem."""
    if not isinstance(text, str):
        raise ProfileError("Profile must be text")
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProfileError("Profile contains invalid Unicode") from exc
    loaded, digest = _parse_profile_bytes(raw)
    name, version, description, steps = _parse_profile(loaded)
    return {"name": name, "version": version, "description": description,
            "step_count": len(steps), "sha256": digest}


def profile_metadata(profile_path: str | Path) -> dict[str, str | int]:
    """Read and validate a saved profile, returning safe metadata for the UI."""
    path = Path(profile_path).expanduser().resolve()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ProfileError(f"Could not read profile: {exc}") from exc
    loaded, digest = _parse_profile_bytes(raw)
    name, version, description, steps = _parse_profile(loaded)
    return {"name": name, "version": version, "description": description,
            "step_count": len(steps), "sha256": digest}


def _read_profile(profile_path: str | Path) -> tuple[dict, str]:
    path = Path(profile_path).expanduser().resolve()
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ProfileError(f"Could not read profile: {exc}") from exc
    return _parse_profile_bytes(raw)


def _parse_profile(raw: dict) -> tuple[str, str, str, tuple[ProfileStep, ...]]:
    _require_keys(raw, {"api_version", "metadata", "target", "steps"}, set(), "profile")
    if raw["api_version"] != API_VERSION:
        raise ProfileError(f"api_version must be {API_VERSION!r}")

    metadata = _require_keys(raw["metadata"], {"name", "version", "description"}, set(), "metadata")
    name = _text(metadata["name"], "metadata.name", max_length=40)
    if not _NAME_RE.fullmatch(name):
        raise ProfileError("metadata.name must be lowercase letters, digits, and hyphens")
    version = _text(metadata["version"], "metadata.version", max_length=40)
    if not _VERSION_RE.fullmatch(version):
        raise ProfileError("metadata.version must be a numeric version such as 0.1.0")
    description = _text(metadata["description"], "metadata.description", max_length=240)

    target = _require_keys(raw["target"], {"platforms"}, set(), "target")
    platforms = target["platforms"]
    if (not isinstance(platforms, list) or not platforms
            or any(platform != "windows" for platform in platforms)
            or len(set(platforms)) != len(platforms)):
        raise ProfileError("this PLEM draft accepts a unique, non-empty target.platforms list containing only 'windows'")

    raw_steps = raw["steps"]
    if not isinstance(raw_steps, list) or not 1 <= len(raw_steps) <= MAX_STEPS:
        raise ProfileError(f"steps must contain between 1 and {MAX_STEPS} entries")

    steps: list[ProfileStep] = []
    seen_ids: set[str] = set()
    declared_venvs: set[str] = set()
    for index, raw_step in enumerate(raw_steps):
        where = f"steps[{index}]"
        if not isinstance(raw_step, dict):
            raise ProfileError(f"{where} must be a mapping")
        kind = raw_step.get("type")
        if kind == "winget_package":
            step = _require_keys(raw_step, {"id", "type", "package_id", "version", "scope"}, set(), where)
            package_id = _text(step["package_id"], f"{where}.package_id", max_length=128)
            if not _PACKAGE_ID_RE.fullmatch(package_id):
                raise ProfileError(f"{where}.package_id contains unsupported characters")
            package_version = _text(step["version"], f"{where}.version", max_length=40)
            try:
                Version(package_version)
            except InvalidVersion as exc:
                raise ProfileError(f"{where}.version must be a concrete version") from exc
            if package_version in {"*", "latest"}:
                raise ProfileError(f"{where}.version must be pinned")
            scope = _text(step["scope"], f"{where}.scope", max_length=16)
            if scope != "user":
                raise ProfileError(f"{where}.scope must be 'user' in this non-elevating draft")
            values = (("package_id", package_id), ("version", package_version), ("scope", scope))
        elif kind == "python_venv":
            step = _require_keys(raw_step, {"id", "type", "path", "python_version"}, set(), where)
            venv_path = _safe_relative_path(step["path"], f"{where}.path")
            python_version = _text(step["python_version"], f"{where}.python_version", max_length=8)
            if not _PYTHON_VERSION_RE.fullmatch(python_version):
                raise ProfileError(f"{where}.python_version must look like '3.12'")
            if venv_path in declared_venvs:
                raise ProfileError(f"{where}.path duplicates an earlier virtual environment")
            declared_venvs.add(venv_path)
            values = (("path", venv_path), ("python_version", python_version))
        elif kind == "pip_install":
            step = _require_keys(raw_step, {"id", "type", "venv", "packages"}, set(), where)
            venv_path = _safe_relative_path(step["venv"], f"{where}.venv")
            if venv_path not in declared_venvs:
                raise ProfileError(f"{where}.venv must name a python_venv declared earlier in the profile")
            packages = step["packages"]
            if not isinstance(packages, list) or not 1 <= len(packages) <= MAX_PIP_PACKAGES:
                raise ProfileError(f"{where}.packages must contain 1 to {MAX_PIP_PACKAGES} exact pins")
            pins = tuple(_pinned_requirement(pkg, f"{where}.packages[{i}]") for i, pkg in enumerate(packages))
            if len({pin.lower() for pin in pins}) != len(pins):
                raise ProfileError(f"{where}.packages contains duplicate pins")
            values = (("venv", venv_path),) + tuple((f"package_{i}", pin) for i, pin in enumerate(pins))
        else:
            raise ProfileError(f"{where}.type must be one of: winget_package, python_venv, pip_install")

        step_id = _text(raw_step.get("id"), f"{where}.id", max_length=40)
        if not _STEP_ID_RE.fullmatch(step_id) or step_id in seen_ids:
            raise ProfileError(f"{where}.id must be unique and use lowercase letters, digits, and hyphens")
        seen_ids.add(step_id)
        steps.append(ProfileStep(step_id, kind, values))

    return name, version, description, tuple(steps)


def _venv_python(venv_path: Path) -> Path:
    return venv_path / "Scripts" / "python.exe"


def _is_venv_ready(path: Path) -> bool:
    if not path.exists():
        return False
    if not path.is_dir() or not (path / "pyvenv.cfg").is_file():
        raise ProfileError(f"Target exists but is not a valid virtual environment: {path}")
    return True


def preview(
    profile_path: str | Path,
    root: str | Path,
    *,
    host_platform: str | None = None,
    python_version: str | None = None,
) -> Plan:
    """Validate a profile and build a no-side-effect plan for one Windows target."""
    raw, profile_hash = _read_profile(profile_path)
    name, version, _description, steps = _parse_profile(raw)
    root_path = Path(root).expanduser().resolve()
    if not root_path.is_dir():
        raise ProfileError("Provisioning root must already exist and be a directory")
    current_platform = host_platform or ("windows" if os.name == "nt" else sys.platform)
    if current_platform not in {"windows", "win32"}:
        raise ProfileError("This PLEM core draft executes Windows profiles only")
    if _is_protected_root(root_path):
        raise ProfileError("Choose a normal work folder, not a drive root or Windows/program directory")
    current_python = python_version or f"{sys.version_info.major}.{sys.version_info.minor}"

    items: list[PlanItem] = []
    for step in steps:
        if step.kind == "winget_package":
            detail = f"Ensure {step.value('package_id')} version {step.value('version')} for the current user via winget"
            items.append(PlanItem(step.step_id, step.kind, "ensure", detail, step.values))
        elif step.kind == "python_venv":
            if step.value("python_version") != current_python:
                raise ProfileError(
                    f"{step.step_id} requires Python {step.value('python_version')}; "
                    f"the running PLEM uses Python {current_python}"
                )
            if getattr(sys, "frozen", False) and not shutil.which("py"):
                raise ProfileError("This frozen Lab Manager build needs the Windows 'py' launcher to create virtual environments")
            target = _resolve_under(root_path, step.value("path"), f"{step.step_id}.path")
            ready = _is_venv_ready(target)
            state = "already-satisfied" if ready else "create"
            detail = f"Virtual environment {target} is present" if ready else f"Create virtual environment at {target}"
            items.append(PlanItem(step.step_id, step.kind, state, detail, step.values))
        else:
            target = _resolve_under(root_path, step.value("venv"), f"{step.step_id}.venv")
            if not _is_venv_ready(target) and not any(
                prior.kind == "python_venv" and prior.value("path") == step.value("venv")
                for prior in steps[:steps.index(step)]
            ):
                raise ProfileError(f"{step.step_id} targets a virtual environment that is not ready")
            packages = [value for key, value in step.values if key.startswith("package_")]
            detail = f"Install exact package pins into {target}: {', '.join(packages)}"
            items.append(PlanItem(step.step_id, step.kind, "ensure", detail, step.values))

    canonical = {
        "profile_sha256": profile_hash,
        "profile": name,
        "version": version,
        "root": str(root_path),
        "platform": "windows",
        "python_version": current_python,
        "steps": [
            {"id": item.step_id, "action": item.action, "state": item.state,
             "values": list(item.values)} for item in items
        ],
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return Plan(name, version, root_path, Path(profile_path).expanduser().resolve(),
                profile_hash, "windows", current_python, tuple(items), digest)


def _command_for(item: PlanItem, root: Path) -> tuple[list[str], int]:
    values = dict(item.values)
    if item.action == "winget_package":
        return ([
            "winget", "install", "--id", values["package_id"], "--exact",
            "--version", values["version"], "--scope", "user", "--silent",
            "--accept-package-agreements", "--accept-source-agreements",
        ], 1800)
    if item.action == "python_venv":
        target = _resolve_under(root, values["path"], f"{item.step_id}.path")
        if getattr(sys, "frozen", False):
            launcher = shutil.which("py")
            if not launcher:
                raise ProfileError("The Windows 'py' launcher is required to create virtual environments from a frozen build")
            interpreter = [launcher, f"-{values['python_version']}"]
        else:
            interpreter = [sys.executable]
        return ([*interpreter, "-m", "venv", str(target)], 600)
    if item.action == "pip_install":
        target = _resolve_under(root, values["venv"], f"{item.step_id}.venv")
        packages = [value for key, value in item.values if key.startswith("package_")]
        return ([str(_venv_python(target)), "-m", "pip", "install",
                 "--disable-pip-version-check", "--no-input", "--require-virtualenv", *packages], 1800)
    raise ProfileError(f"Unsupported internal action: {item.action}")


def _subprocess_runner(argv: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, shell=False, check=False, capture_output=True, text=True,
        timeout=timeout, env={**os.environ, "PIP_NO_INPUT": "1"},
    )


def apply(
    profile_path: str | Path,
    root: str | Path,
    *,
    expected_digest: str,
    confirmation: str,
    runner: Runner | None = None,
    on_event: Callable[[str, str], None] | None = None,
    host_platform: str | None = None,
    python_version: str | None = None,
) -> ApplyResult:
    """Rebuild the plan, require digest-bound typed approval, then execute fixed actions.

    This draft does not roll back completed steps. It stops at the first failure and
    returns completed step IDs for an operator-controlled recovery decision.
    """
    plan = preview(profile_path, root, host_platform=host_platform, python_version=python_version)
    if expected_digest != plan.digest:
        raise PlanError("Profile or target state changed after preview; create a new plan")
    if confirmation != plan.confirmation:
        raise PlanError(f"Typed confirmation must exactly match: {plan.confirmation}")

    run = runner or _subprocess_runner
    completed: list[str] = []
    for item in plan.items:
        if item.state == "already-satisfied":
            completed.append(item.step_id)
            if on_event:
                on_event(f"{item.step_id}: already satisfied", "info")
            continue
        try:
            if on_event:
                on_event(f"{item.step_id}: starting {item.action}", "info")
            argv, timeout = _command_for(item, plan.root)
            if item.action == "python_venv":
                Path(argv[-1]).parent.mkdir(parents=True, exist_ok=True)
            result = run(argv, timeout)
            returncode = result if isinstance(result, int) else result.returncode
            if returncode != 0:
                stderr = "" if isinstance(result, int) else (result.stderr or result.stdout or "")
                message = stderr.strip()[:MAX_OUTPUT_CHARS] or f"Command exited with status {returncode}"
                if on_event:
                    on_event(f"{item.step_id}: failed: {message}", "error")
                return ApplyResult(False, plan.digest, tuple(completed), item.step_id, message)
            completed.append(item.step_id)
            if on_event:
                on_event(f"{item.step_id}: completed", "info")
        except Exception as exc:
            if on_event:
                on_event(f"{item.step_id}: failed: {str(exc)[:MAX_OUTPUT_CHARS]}", "error")
            return ApplyResult(False, plan.digest, tuple(completed), item.step_id,
                               str(exc)[:MAX_OUTPUT_CHARS])
    return ApplyResult(True, plan.digest, tuple(completed))
