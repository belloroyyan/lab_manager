# PLEM — Py-Lab Environment Manager

## 1. What PLEM does in this release

PLEM is a declarative, profile-driven provisioning prototype inside Lab Manager. It applies a reviewed list of supported setup actions to **the Windows computer running Lab Manager**. It is not yet a fleet provisioning service and does not provision selected LAN agents.

The supported profile steps are deliberately narrow:

1. **`winget_package`** — install/ensure one exact, pinned WinGet package version for the current Windows user. The profile must use a package ID, concrete version, and `scope: user`.
2. **`python_venv`** — create a Python virtual environment under the selected provisioning root, using the same major/minor Python version running PLEM.
3. **`pip_install`** — install a list of exact `package==version` pins into a virtual environment declared earlier in the same profile.

PLEM does not accept shell scripts, arbitrary executables, command-line switches, URLs as pip sources, environment-variable injection, credentials, or absolute/parent-traversal target paths. The executor constructs argument arrays and uses `shell=False`.

## 2. Where to find it

1. Start Lab Manager on Windows.
2. Open the Flask interface.
3. Select **Operate → Provision PCs**.
4. Review the platform status and the default target root shown on the page.

The built-in `standard-lab` example is read-only. Imported profiles are stored in Lab Manager's per-user application-data directory, not in the project source tree. An imported profile version is immutable; publish a changed profile by importing a new version.

## 3. Operator workflow

### A. Prepare a target folder

Create a normal working folder on the target PC, for example `C:\LabProvisioning`. The folder must already exist. PLEM rejects drive roots and protected Windows/program directories. The profile's relative paths are resolved beneath this root.

### B. Select or import a profile

Choose a built-in or imported profile. To import one, expand **Import a YAML profile**, paste the YAML, and choose **Validate and import profile**. Validation checks the API version, allowed keys, metadata, step types, package IDs, versions, step order, and path safety. Duplicate YAML keys and YAML aliases are rejected.

A profile has:

- `api_version`: must be `labmanager.plem/v1`.
- `metadata`: lowercase profile name, numeric version, and short description.
- `target.platforms`: a non-empty unique list containing only `windows`.
- `steps`: 1–40 uniquely identified supported steps.

### C. Preview before applying

Select the profile and target root, then choose **Preview provisioning plan**. Preview does not install anything. It validates the profile again, inspects the target, checks the running Python version, calculates the fixed actions, and produces a plan fingerprint.

Read every step, especially package IDs, pinned versions, virtual-environment paths, and Python package pins. If the preview is not what you intended, cancel and edit/import a new profile version.

### D. Approve and apply

The confirmation phrase is plan-specific and has this form:

`APPLY <profile-name> <first-12-characters-of-plan-digest>`

Type the exact phrase. The plan expires after 15 minutes and is single-use. Before execution, PLEM recomputes the plan so a stale or changed profile/target cannot silently reuse the old approval. Apply runs as a background Lab Manager job; watch the session tape for step progress and the final result.

Execution stops at the first failed step. Earlier successful changes remain in place; this prototype does not roll them back. Re-run Preview after correcting the cause.

### E. Manage imported profiles

Imported profile versions can be deleted from the profile list. Deleting a profile only deletes that saved YAML profile; it does not uninstall software, remove virtual environments, or reverse a previous apply. Built-in profiles cannot be deleted.

## 4. Profile step reference

### WinGet package

```yaml
- id: install-git
  type: winget_package
  package_id: Git.Git
  version: 2.49.0
  scope: user
```

- `id`: unique lowercase step identifier using letters, digits, and hyphens.
- `package_id`: fixed WinGet package ID (not a command).
- `version`: concrete version; `latest` and `*` are rejected.
- `scope`: must be `user`; elevated/machine-wide installation is not part of this draft.

The executor calls WinGet with the exact ID and version and accepts package/source agreements in silent mode. WinGet must be installed and available on PATH. Package availability and the requested version depend on the configured WinGet sources.

### Python virtual environment

```yaml
- id: create-tools-venv
  type: python_venv
  path: .venvs/lab-tools
  python_version: "3.12"
```

- `path` is relative to the selected target root.
- `python_version` must match the Python major/minor version running PLEM.
- PLEM does not currently download or install another Python version.
- If the destination already contains a valid venv, preview marks it as already satisfied.
- A frozen Lab Manager build requires the Windows `py` launcher to create venvs.

### Exact pip package pins

```yaml
- id: install-tools-python-packages
  type: pip_install
  venv: .venvs/lab-tools
  packages:
    - requests==2.32.4
    - packaging==24.2
```

- `venv` must refer to a `python_venv` step declared earlier, or an existing valid venv beneath the target root.
- Each entry must be one exact `name==version` pin.
- URL/VCS requirements, extras, markers, wildcard versions, pip options, and unpinned requirements are rejected.
- One step can contain 1–100 package pins.

## 5. Built-in example profile

`labmanager/plem/profiles/standard-lab.example.yaml` demonstrates a simple Windows lab baseline: install a pinned Git for Windows version for the current user, create a `.venvs/lab-tools` environment, and install pinned `requests` and `packaging` versions into it.

Use it as a starting point, not as a universal software baseline. Check package versions, licensing, compatibility, and lab policy before applying it to real machines.

## 6. Current limitations and operational cautions

- **Windows only:** profile execution is disabled on non-Windows hosts in this release.
- **Local target only:** the target is the PC running Lab Manager. There is no remote-agent or multi-PC rollout.
- **No rollback:** a failure stops later steps but leaves earlier successful changes in place.
- **No staged fleet deployment:** there are no pilot rings, canary groups, or fleet-wide acknowledgements.
- **No package provenance enforcement:** the current prototype pins versions but does not require signed package metadata or pip hashes.
- **No full installed-package diff:** review the preview and profile; the preview is not a complete dependency-resolution report.
- **No admin elevation:** WinGet scope is user-only; do not interpret PLEM as an elevated machine configuration manager.
- **Existing environments:** package steps can modify a previously existing venv if its path is selected. Use a dedicated provisioning root and review the preview.
- **Network access:** WinGet and pip may contact their configured package sources during apply.

PLEM is suitable for controlled experimentation and repeatable setup of a small set of user-scoped development tools. It is not yet a substitute for production endpoint management or a hardened fleet provisioning platform.


## 7. Fleet coordinator development milestone

See `PLEM_FLEET_COORDINATOR.md` for the staged rollout data model, API surface, and the explicit endpoint-dispatch limitations in v3.2.0.
