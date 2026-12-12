"""Controlled, previewable management of a safe subset of agent settings.

Remote settings changes are deliberately narrower than the local Settings UI:
paths, commands, software checks, Git configuration, and identity/role fields
are not remotely editable. Capability policy is an explicit exception: it is
admin-controlled, validated against the fixed task registry, and still requires
the listener's administrator-signed task protocol.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from ..context import AppContext
from ..settings import SettingsValidationError, validate
from ..results import OpResult

# Scalar settings whose remote change is bounded and does not introduce a new
# path, executable, repository, or capability. Keep this list explicit.
REMOTE_EDITABLE_SETTINGS = frozenset({
    "GENERAL.school_name", "GENERAL.lab_name",
    "NETWORK.max_port_attempts", "NETWORK.auto_scan_on_startup", "NETWORK.ping_timeout",
    "LISTENER.port", "LISTENER.listening_window",
    "BACKUP.skip",
    "CLEANUP.min_age_hours",
    "SECURITY.require_admin_privileges",
    "SECURITY.lockdown_mode", "SECURITY.agent_only_mode", "SECURITY.allowed_capabilities",
    "PRIVACY.collect_hardware_identifiers", "PRIVACY.report_retention_days",
    "PRIVACY.event_retention_count",
    "HEALTH.list_packages", "HEALTH.save_reports",
})

KNOWN_CAPABILITIES = frozenset({
    "telemetry.collect", "inventory.software",
    "remote.operation.plan", "remote.operation.execute",
    "remote.git.plan", "remote.git.execute",
    "remote.settings.plan", "remote.settings.execute",
})


@dataclass(frozen=True)
class SettingsPlan:
    """A re-checkable settings change plan."""

    changes: dict[str, Any]
    before: dict[str, Any]
    after: dict[str, Any]
    changed_sections: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "changes": copy.deepcopy(self.changes),
            "before": copy.deepcopy(self.before),
            "after": copy.deepcopy(self.after),
            "changed_sections": list(self.changed_sections),
        }


class AgentSettingsService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx

    @staticmethod
    def _path_value(settings: dict[str, Any], dotted: str) -> Any:
        section, key = dotted.split(".", 1)
        return settings[section][key]

    @classmethod
    def _validate_changes(cls, current: dict[str, Any], changes: Any) -> dict[str, Any]:
        if not isinstance(changes, dict) or not 1 <= len(changes) <= len(REMOTE_EDITABLE_SETTINGS):
            raise ValueError(f"Provide between 1 and {len(REMOTE_EDITABLE_SETTINGS)} editable agent settings.")
        if any(not isinstance(k, str) or k not in REMOTE_EDITABLE_SETTINGS for k in changes):
            raise ValueError("One or more settings are not remotely editable.")
        normalized: dict[str, Any] = {}
        for dotted, value in changes.items():
            old = cls._path_value(current, dotted)
            # Remote JSON must preserve the setting's scalar type. In
            # particular, bool must not be accepted as an integer.
            if type(value) is not type(old):
                raise ValueError(f"{dotted} must be a {type(old).__name__} value.")
            if dotted == "SECURITY.allowed_capabilities":
                if (not isinstance(value, list) or len(value) > 32
                        or any(not isinstance(item, str) or item not in KNOWN_CAPABILITIES for item in value)):
                    raise ValueError(f"{dotted} must contain only known agent capabilities.")
                value = list(dict.fromkeys(value))
            elif isinstance(value, str) and not value.strip():
                raise ValueError(f"{dotted} must not be empty.")
            normalized[dotted] = value.strip() if isinstance(value, str) else value
        return normalized

    def plan(self, changes: Any) -> SettingsPlan:
        current = self.ctx.settings.current()
        normalized = self._validate_changes(current, changes)
        after = copy.deepcopy(current)
        before: dict[str, Any] = {}
        changed_sections: set[str] = set()
        for dotted, value in normalized.items():
            section, key = dotted.split(".", 1)
            before[dotted] = current[section][key]
            after[section][key] = value
            if before[dotted] != value:
                changed_sections.add(section)
        problems = validate(after)
        if problems:
            raise SettingsValidationError(problems)
        return SettingsPlan(
            changes=normalized,
            before=before,
            after={dotted: self._path_value(after, dotted) for dotted in normalized},
            changed_sections=tuple(sorted(changed_sections)),
        )

    def execute(self, plan: SettingsPlan) -> OpResult:
        try:
            # SettingsStore performs a second whole-file validation and writes
            # atomically. The dispatcher has already compared the plan's
            # fingerprint with a freshly built plan before arriving here.
            self.ctx.settings.apply(plan.changes)
        except (SettingsValidationError, OSError, ValueError) as exc:
            return OpResult.failure(f"Agent settings were not saved: {exc}")
        changed = {key: value for key, value in plan.after.items()
                   if plan.before.get(key) != value}
        return OpResult.success("Agent settings updated.", changes=changed,
                                changed_sections=list(plan.changed_sections))
