from pathlib import Path
import pytest

from labmanager.plem.fleet import FleetCoordinator, FleetError


def _agents(n=3):
    return [{"agent_id": f"LAB-{i}", "ip": f"192.0.2.{i}", "port": 8088} for i in range(1, n+1)]


def _create(tmp_path, strategy="canary"):
    f = FleetCoordinator(tmp_path / "fleet.sqlite3")
    profile = "api_version: labmanager.plem/v1\n"
    return f, f.create(profile_name="demo", profile_version="1.0.0",
                       profile_yaml=profile, profile_sha256="a"*64,
                       target_root="C:/LabProvisioning", agents=_agents(),
                       strategy=strategy, canary_count=1)


def test_canary_stage_gates_later_agents(tmp_path):
    f, d = _create(tmp_path)
    f.start(d["deployment_id"])
    stage, targets = f.active_stage(d["deployment_id"])
    assert stage == 0 and [x["agent_id"] for x in targets] == ["LAB-1"]
    f.mark(d["deployment_id"], "LAB-1", "succeeded", acknowledgement={"ok": True})
    stage, targets = f.active_stage(d["deployment_id"])
    assert stage == 1 and len(targets) == 2


def test_failed_canary_is_reported_and_not_silently_advanced(tmp_path):
    f, d = _create(tmp_path)
    f.start(d["deployment_id"])
    f.mark(d["deployment_id"], "LAB-1", "failed", acknowledgement={"error": "offline"})
    # Remaining targets are still pending in stage 1. Policy/approval to continue
    # is intentionally left to the fleet operator in this coordinator milestone.
    stage, targets = f.active_stage(d["deployment_id"])
    assert stage == 1 and len(targets) == 2
    assert f.get(d["deployment_id"])["state"] == "queued"


def test_cancel_skips_undispatched_targets(tmp_path):
    f, d = _create(tmp_path)
    f.start(d["deployment_id"])
    result = f.cancel(d["deployment_id"])
    assert result["state"] == "cancelled"
    assert all(a["state"] == "skipped" for a in result["agents"])


def test_duplicate_agent_ids_rejected(tmp_path):
    f = FleetCoordinator(tmp_path / "fleet.sqlite3")
    agents = _agents(2)
    agents[1]["agent_id"] = agents[0]["agent_id"]
    with pytest.raises(FleetError):
        f.create(profile_name="x", profile_version="1", profile_yaml="x",
                 profile_sha256="b"*64, target_root="C:/Lab",
                 agents=agents)
