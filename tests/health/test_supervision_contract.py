from __future__ import annotations

from core.health.contract import (
    AdmissionOutcome,
    AlertStore,
    ComponentKind,
    FailureTracker,
    HealthReport,
    HealthStatus,
    ResourceSample,
    Severity,
    admit_job,
    sample_resources,
)


def test_report_is_versioned_and_serialises_uptime():
    report = HealthReport(
        component_id="core",
        kind=ComponentKind.SERVER,
        status=HealthStatus.HEALTHY,
        ready=True,
        heartbeat_at=100.0,
        started_at=40.0,
        resources=ResourceSample(memory_available_bytes=1),
    )
    payload = report.to_dict()
    assert payload["schema_version"] == 1
    assert payload["uptime_seconds"] == 60.0
    assert payload["kind"] == "server"
    assert payload["resources"]["memory_available_bytes"] == 1


def test_unmeasured_resources_are_none_not_zero():
    sample = sample_resources(storage_path="/definitely/not/a/path")
    payload = sample.to_dict()
    assert payload["storage_total_bytes"] is None
    assert payload["storage_free_bytes"] is None
    assert payload["cpu_percent"] is None


def test_stale_heartbeat_detection():
    report = HealthReport(
        component_id="c", kind=ComponentKind.CLIENT,
        status=HealthStatus.HEALTHY, heartbeat_at=10.0,
    )
    assert report.is_stale(now=100.0, max_age=30) is True
    assert report.is_stale(now=20.0, max_age=30) is False


def test_alerts_deduplicate_by_component_and_code():
    store = AlertStore()
    first = store.raise_alert("core", "storage.unavailable", "RESCS down", Severity.ERROR)
    second = store.raise_alert("core", "storage.unavailable", "RESCS still down", Severity.ERROR)
    assert first.alert_id == second.alert_id
    assert second.count == 2
    assert len(store.active()) == 1
    assert store.active(Severity.CRITICAL) == []


def test_alert_resolution_and_retention_bound():
    store = AlertStore(max_alerts=2, retention_seconds=0.001)
    store.raise_alert("a", "x", "one", Severity.INFO)
    store.raise_alert("b", "y", "two", Severity.WARNING)
    assert store.resolve("a", "x") is True
    assert store.resolve("a", "x") is False
    store.raise_alert("c", "z", "three", Severity.ERROR)
    assert len(store.active()) <= 2


def test_alert_retention_prunes_expired_entries(monkeypatch):
    store = AlertStore(retention_seconds=10)
    monkeypatch.setattr("core.health.contract.time.time", lambda: 1000.0)
    store.raise_alert("a", "old", "old", Severity.INFO)
    monkeypatch.setattr("core.health.contract.time.time", lambda: 2000.0)
    store.raise_alert("b", "new", "new", Severity.INFO)
    assert [alert.code for alert in store.active()] == ["new"]


def test_failure_tracker_backoff_and_restart_limit():
    tracker = FailureTracker(max_restarts=3, base_backoff_seconds=2, max_backoff_seconds=10)
    assert tracker.next_backoff() == 2
    tracker.record_failure()
    assert tracker.next_backoff() == 2
    tracker.record_failure()
    assert tracker.next_backoff() == 4
    tracker.record_failure()
    assert tracker.next_backoff() == 8
    tracker.record_failure()
    assert tracker.next_backoff() == 10
    for _ in range(3):
        assert tracker.note_restart() is True
    assert tracker.note_restart() is False
    assert tracker.exhausted is True
    tracker.reset()
    assert tracker.exhausted is False
    tracker.record_success()
    assert tracker.consecutive_failures == 0


def test_admission_admits_with_enough_memory():
    decision = admit_job(
        memory_available_bytes=8 * 1024**3,
        memory_required_bytes=1 * 1024**3,
        reserve_bytes=2 * 1024**3,
    )
    assert decision.outcome is AdmissionOutcome.ADMIT


def test_admission_queues_when_unmeasured():
    decision = admit_job(
        memory_available_bytes=None,
        memory_required_bytes=1,
        reserve_bytes=0,
    )
    assert decision.outcome is AdmissionOutcome.QUEUE
    assert "not measured" in decision.reason


def test_admission_rejects_below_reserve_and_queues_oversized():
    below = admit_job(memory_available_bytes=1024, memory_required_bytes=1, reserve_bytes=4096)
    assert below.outcome is AdmissionOutcome.REJECT
    oversized = admit_job(
        memory_available_bytes=4 * 1024**3,
        memory_required_bytes=3 * 1024**3,
        reserve_bytes=2 * 1024**3,
    )
    assert oversized.outcome is AdmissionOutcome.QUEUE
    assert "reserve" in oversized.reason


def test_admission_queues_under_cpu_pressure():
    decision = admit_job(
        memory_available_bytes=8 * 1024**3,
        memory_required_bytes=1,
        reserve_bytes=0,
        cpu_percent=95.0,
    )
    assert decision.outcome is AdmissionOutcome.QUEUE
    assert "CPU pressure" in decision.reason
