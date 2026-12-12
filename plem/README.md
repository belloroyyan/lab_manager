# PLEM web prototype

PLEM (Py-Lab Environment Manager) is available in Lab Manager's **Operate > Provision PCs** page as a Windows-first local provisioning prototype. It applies a profile to the PC running Lab Manager. It does not target LAN agents, and package installation remains outside the remote-task protocol.

## Operator workflow

The operator can select the built-in example profile, import additional YAML profile versions, and remove imported versions. Imported profiles are saved under the user's Lab Manager app-data folder. A profile version is immutable after import; import an incremented version to make a change. Built-in profiles are read-only.

To provision this PC, choose a profile and an existing target root folder, then request a preview. Lab Manager validates the profile, checks the local target state, and displays each fixed action. The operator types the exact plan-specific confirmation to apply. Plans expire after 15 minutes, are single-use, and are recomputed by the core before execution. Apply runs as a background job, with step messages in the session tape. PLEM profile and apply events are added to Lab Manager's local event history.

## Supported profile steps

The strict YAML schema supports pinned per-user winget packages, virtual environments using the specified version of the running Python interpreter, and exact-version pip packages installed into those environments. A frozen Lab Manager build requires the Windows `py` launcher to create virtual environments. Profiles cannot contain shell commands, arbitrary executables, package-manager switches, URLs, secrets, or absolute/parent-traversal target paths. Processes use argument arrays with `shell=False`.

Use the [profile schema](profile.schema.json) and [example profile](profiles/standard-lab.example.yaml) as the reference. The built-in example is packaged with the Python module so it remains available in the frozen Windows build.

## Prototype limits

The prototype runs only on Windows. It provisions only the Lab Manager host, not selected PCs or groups of agents. It has no staged fleet rollout or rollback; execution stops on the first failure and earlier changes remain. Package provenance and pip hashes are not yet enforced. Package steps currently request the declared version rather than presenting a complete installed-package diff, so review the preview and profile carefully. This page is not a substitute for production configuration management.
