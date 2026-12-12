from labmanager.services.events import EventStore


def test_agent_lifecycle_uses_started_then_restarted(tmp_path):
    store = EventStore(tmp_path / "events.ndjson", agent_id="PC1")
    store.record_start("PC1")
    store.emit("agent.stopped", agent_id="PC1")
    store.record_start("PC1")
    assert [x["event"] for x in store.recent()] == [
        "agent.restarted", "agent.stopped", "agent.started"]


def test_remote_ingest_deduplicates_and_advances_cursor(tmp_path):
    store = EventStore(tmp_path / "events.ndjson", agent_id="ADMIN")
    record = {"id": "event-1", "seq": 7, "timestamp": "2026-12-10T00:00:00+00:00",
              "event": "task.completed", "agent_id": "PC1", "details": {"task": "telemetry.collect"}}
    assert store.ingest_remote("10.0.0.5", "PC1", [record]) == 1
    assert store.ingest_remote("10.0.0.5", "PC1", [record]) == 0
    assert store.cursor("10.0.0.5") == 7
    saved = store.recent()[0]
    assert saved["source"] == "remote" and saved["source_ip"] == "10.0.0.5"


def test_health_events_are_emitted_only_on_threshold_transitions(tmp_path):
    store = EventStore(tmp_path / "events.ndjson", agent_id="PC1")
    record = {"ram_used_percent": 91, "storage": [{"device": "D:/", "used_percent": 94}]}
    store.track_health(record)
    store.track_health(record)
    store.track_health({"ram_used_percent": 40, "storage": [{"device": "D:/", "used_percent": 50}]})
    rows = [x for x in store.recent() if x["event"] == "health.threshold_changed"]
    assert len(rows) == 4
    assert {x["details"]["status"] for x in rows} == {"critical", "healthy"}


def test_event_store_enforces_configured_retention(tmp_path):
    from labmanager.services.events import EventStore
    store = EventStore(tmp_path / "events.ndjson", max_events=100)
    for i in range(105):
        store.emit("sample.event", {"index": i})
    result = store.query(per_page=100)
    assert result["retained"] == 100
    assert result["total"] == 100
