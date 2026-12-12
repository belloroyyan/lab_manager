import sys
import time
from pathlib import Path

import pytest

from labmanager.plem import core
from labmanager.web.app import PAGES, create_app

TOKEN = "plem-test-token"


@pytest.fixture
def client(ctx):
    app = create_app(ctx, TOKEN)
    app.config["TESTING"] = False
    c = app.test_client()
    c.get(f"/?token={TOKEN}", follow_redirects=True)
    return c


def csrf(client):
    with client.session_transaction() as session:
        return session["csrf"]


def post(client, url, data=None):
    return client.post(url, json=data or {}, headers={"X-CSRF-Token": csrf(client)})


def run(client, url, data=None, timeout=10):
    response = post(client, url, data)
    payload = response.get_json()
    assert response.status_code == 200 and payload.get("job"), payload
    deadline = time.time() + timeout
    while time.time() < deadline:
        jobs = {job["id"]: job for job in client.get("/api/jobs").get_json()["jobs"]}
        job = jobs[payload["job"]]
        if job["state"] in {"done", "failed", "cancelled"}:
            return job["result"]
        time.sleep(0.02)
    raise AssertionError("PLEM web job did not finish")


PYTHON_VERSION = f"{sys.version_info.major}.{sys.version_info.minor}"
PROFILE = f"""\
api_version: labmanager.plem/v1
metadata:
  name: web-smoke
  version: 0.1.0
  description: PLEM web route test profile.
target:
  platforms: [windows]
steps:
  - id: tools-venv
    type: python_venv
    path: .venvs/tools
    python_version: "{PYTHON_VERSION}"
"""


def test_plem_page_is_available_in_operate_navigation(client):
    assert ("plem", "Provision PCs", "Operate") in PAGES
    response = client.get("/plem")
    assert response.status_code == 200
    assert b"this PC" in response.data
    assert b"Remote package provisioning is not enabled" in response.data
    assert b"Import a YAML profile" in response.data


def test_profile_import_rejects_unsafe_yaml_and_manages_versions(client, ctx):
    unsafe = PROFILE.replace("type: python_venv", "type: shell\n    command: whoami")
    assert post(client, "/api/plem/profiles/import", {"profile_yaml": unsafe}).status_code == 400

    imported = post(client, "/api/plem/profiles/import", {"profile_yaml": PROFILE})
    assert imported.status_code == 200
    profile_id = imported.get_json()["data"]["profile"]["id"]
    listed = client.get("/api/plem/profiles").get_json()
    assert listed["ok"] and listed["target"] == "This PC running Lab Manager"
    assert any(p["id"] == profile_id and p["source"] == "Imported" for p in listed["profiles"])

    duplicate = post(client, "/api/plem/profiles/import", {"profile_yaml": PROFILE})
    assert duplicate.status_code == 409
    assert post(client, "/api/plem/profiles/delete", {"profile_id": profile_id}).status_code == 400
    phrase = "DELETE PROFILE web-smoke 0.1.0"
    assert post(client, "/api/plem/profiles/delete", {"profile_id": profile_id, "confirm": phrase}).get_json()["ok"]
    assert not any(p["id"] == profile_id for p in client.get("/api/plem/profiles").get_json()["profiles"])
    assert {e["event"] for e in ctx.events.recent()} >= {"plem.profile_imported", "plem.profile_deleted"}


def test_preview_requires_windows_on_non_windows_hosts(client, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("This test covers the unsupported-platform response")
    profile = post(client, "/api/plem/profiles/import", {"profile_yaml": PROFILE}).get_json()["data"]["profile"]
    response = post(client, "/api/plem/preview", {"profile_id": profile["id"], "root": str(Path.cwd())})
    assert response.status_code == 400
    assert "Windows profiles only" in response.get_json()["message"]


def test_preview_and_apply_are_typed_expiring_and_single_use(client, ctx, tmp_path, monkeypatch):
    profile = post(client, "/api/plem/profiles/import", {"profile_yaml": PROFILE}).get_json()["data"]["profile"]
    root = tmp_path / "provision-root"
    root.mkdir()
    real_preview = core.preview
    monkeypatch.setattr(core, "preview", lambda path, target: real_preview(
        path, target, host_platform="windows", python_version=PYTHON_VERSION))
    captured = {}

    def fake_apply(profile_path, target_root, *, expected_digest, confirmation, on_event=None):
        captured.update(path=profile_path, root=target_root, digest=expected_digest, confirmation=confirmation)
        if on_event:
            on_event("tools-venv: completed", "info")
        return core.ApplyResult(True, expected_digest, ("tools-venv",))

    monkeypatch.setattr(core, "apply", fake_apply)
    preview = post(client, "/api/plem/preview", {"profile_id": profile["id"], "root": str(root)})
    data = preview.get_json()
    assert preview.status_code == 200 and data["ok"]
    assert data["target"] == "This PC running Lab Manager"
    assert data["expires_in_seconds"] == 900
    plan = data["plan"]
    assert plan["steps"][0]["id"] == "tools-venv"

    wrong = post(client, "/api/plem/apply", {"plan_id": data["plan_id"], "confirm": "APPLY"})
    assert wrong.status_code == 400
    result = run(client, "/api/plem/apply", {"plan_id": data["plan_id"], "confirm": plan["confirmation"]})
    assert result["ok"] and result["data"]["completed_steps"] == ["tools-venv"]
    assert captured["digest"] == plan["plan_digest"] and captured["root"] == root.resolve()
    assert post(client, "/api/plem/apply", {"plan_id": data["plan_id"], "confirm": plan["confirmation"]}).status_code == 410
    events = {e["event"] for e in ctx.events.recent()}
    assert {"plem.plan_created", "plem.apply_started", "plem.apply_completed"} <= events
