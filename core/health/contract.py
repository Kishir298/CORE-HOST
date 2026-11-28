"""Shared health/reporting contract for server and client components.

This module defines the versioned envelope every C.O.R.E.-coordinated
component uses to report liveness, readiness, resource measurements and
alerts.  It is deliberately transport-free: HTTP/WSS and CLI surfaces serialise
these objects.

Honesty rules
=============
* A measurement that is not supported or cannot be read is ``None`` — never
  ``0``.
* Changing a Python setting does not reserve physical RAM.  Admission uses
  measured free memory and configured reserves; it does not claim to pin
  memory.
* C.O.R.E. coordinates application state; the OS service manager (systemd or
  runit) supervises processes.  Restart policy here is *advisory* and bounded
  so it cannot compete with the service manager.
"""

from __future__ import annotations

import os
import shutil
import time
from dataclasses import dataclass, field
from enum import Enum
from threading import RLock
from typing import Any, Mapping

SCHEMA_VERSION = 1
HEARTBEAT_STALE_SECONDS = 30
MAX_ALERTS = 500


class ComponentKind(str, Enum):
    SERVER = "server"
    CLIENT = "client"


class HealthStatus(str, Enum):
    UNKNOWN = "unknown"
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return {
            Severity.INFO: 0,
            Severity.WARNING: 1,
            Severity.ERROR: 2,
            Severity.CRITICAL: 3,
        }[self]


class AdmissionOutcome(str, Enum):
    ADMIT = "admit"
    QUEUE = "queue"
    REJECT = "reject"


@dataclass(frozen=True)
class ResourceSample:
    """Measured resources.  ``None`` means 'not measured', not zero."""

    cpu_percent: float | None = None
    memory_total_bytes: int | None = None
    memory_available_bytes: int | None = None
    storage_total_bytes: int | None = None
    storage_free_bytes: int | None = None
    load_average_1m: float | None = None
    sampled_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_percent": self.cpu_percent,
            "memory_total_bytes": self.memory_total_bytes,
            "memory_available_bytes": self.memory_available_bytes,
            "storage_total_bytes": self.storage_total_bytes,
            "storage_free_bytes": self.storage_free_bytes,
            "load_average_1m": self.load_average_1m,
            "sampled_at": self.sampled_at,
        }


@dataclass(frozen=True)
class HealthReport:
    component_id: str
    kind: ComponentKind
    status: HealthStatus
    version: str = ""
    ready: bool = False
    heartbeat_at: float = field(default_factory=time.time)
    started_at: float | None = None
    resources: ResourceSample | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "component_id": self.component_id,
            "kind": self.kind.value,
            "status": self.status.value,
            "ready": self.ready,
            "version": self.version,
            "heartbeat_at": self.heartbeat_at,
            "uptime_seconds": (
                None
                if self.started_at is None
                else max(0.0, self.heartbeat_at - self.started_at)
            ),
            "resources": self.resources.to_dict() if self.resources else None,
            "details": dict(self.details),
        }

    def is_stale(self, now: float | None = None, max_age: float = HEARTBEAT_STALE_SECONDS) -> bool:
        return (now or time.time()) - self.heartbeat_at > max_age


def sample_resources(storage_path: str | os.PathLike[str] | None = None) -> ResourceSample:
    """Best-effort measured sample; unsupported fields stay ``None``."""
    total = available = None
    load = None
    cpu = None
    meminfo = "/proc/meminfo"
    if os.path.exists(meminfo):
        try:
            values: dict[str, int] = {}
            with open(meminfo, encoding="utf-8") as handle:
                for line in handle:
                    key, _, rest = line.partition(":")
                    values[key] = int(rest.strip().split()[0]) * 1024
            total = values.get("MemTotal")
            available = values.get("MemAvailable")
        except (OSError, ValueError, IndexError):
            total = available = None
    try:
        load = float(os.getloadavg()[0])
    except (AttributeError, OSError):
        load = None
    storage_total = storage_free = None
    if storage_path is not None:
        try:
            usage = shutil.disk_usage(storage_path)
            storage_total, storage_free = usage.total, usage.free
        except OSError:
            storage_total = storage_free = None
    return ResourceSample(
        cpu_percent=cpu,
        memory_total_bytes=total,
        memory_available_bytes=available,
        storage_total_bytes=storage_total,
        storage_free_bytes=storage_free,
        load_average_1m=load,
    )


@dataclass(frozen=True)
class Alert:
    alert_id: str
    component_id: str
    code: str
    severity: Severity
    message: str
    first_seen: float
    last_seen: float
    count: int = 1
    resolved_at: float | None = None

    @property
    def active(self) -> bool:
        return self.resolved_at is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "component_id": self.component_id,
            "code": self.code,
            "severity": self.severity.value,
            "message": self.message,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "count": self.count,
            "active": self.active,
            "resolved_at": self.resolved_at,
        }


class AlertStore:
    """Bounded, deduplicating alert store with retention."""

    def __init__(
        self,
        *,
        max_alerts: int = MAX_ALERTS,
        retention_seconds: float = 7 * 86400,
    ) -> None:
        if max_alerts <= 0:
            raise ValueError("max_alerts must be > 0")
        self.max_alerts = max_alerts
        self.retention_seconds = retention_seconds
        self._alerts: dict[tuple[str, str], Alert] = {}
        self._lock = RLock()

    def raise_alert(
        self,
        component_id: str,
        code: str,
        message: str,
        severity: Severity = Severity.WARNING,
    ) -> Alert:
        now = time.time()
        key = (component_id, code)
        with self._lock:
            existing = self._alerts.get(key)
            if existing is not None and existing.active:
                updated = Alert(
                    alert_id=existing.alert_id,
                    component_id=component_id,
                    code=code,
                    severity=severity,
                    message=message,
                    first_seen=existing.first_seen,
                    last_seen=now,
                    count=existing.count + 1,
                )
            else:
                updated = Alert(
                    alert_id=f"{component_id}:{code}",
                    component_id=component_id,
                    code=code,
                    severity=severity,
                    message=message,
                    first_seen=now,
                    last_seen=now,
                )
            self._alerts[key] = updated
            self._prune(now)
            return updated

    def resolve(self, component_id: str, code: str) -> bool:
        with self._lock:
            alert = self._alerts.get((component_id, code))
            if alert is None or not alert.active:
                return False
            self._alerts[(component_id, code)] = Alert(
                alert_id=alert.alert_id,
                component_id=alert.component_id,
                code=alert.code,
                severity=alert.severity,
                message=alert.message,
                first_seen=alert.first_seen,
                last_seen=time.time(),
                count=alert.count,
                resolved_at=time.time(),
            )
            return True

    def active(self, minimum: Severity | None = None) -> list[Alert]:
        with self._lock:
            alerts = [alert for alert in self._alerts.values() if alert.active]
        if minimum is not None:
            alerts = [alert for alert in alerts if alert.severity.rank >= minimum.rank]
        return sorted(alerts, key=lambda alert: (-alert.severity.rank, alert.last_seen))

    def _prune(self, now: float) -> None:
        cutoff = now - self.retention_seconds
        self._alerts = {
            key: alert
            for key, alert in self._alerts.items()
            if alert.last_seen >= cutoff
        }
        if len(self._alerts) <= self.max_alerts:
            return
        ordered = sorted(self._alerts.items(), key=lambda item: item[1].last_seen)
        for key, _ in ordered[: len(self._alerts) - self.max_alerts]:
            del self._alerts[key]


@dataclass
class FailureTracker:
    """Bounded restart policy for one component (advisory to the OS manager)."""

    max_restarts: int = 5
    base_backoff_seconds: float = 2.0
    max_backoff_seconds: float = 300.0
    consecutive_failures: int = 0
    restarts: int = 0
    last_failure_at: float | None = None
    _lock: RLock = field(default_factory=RLock, repr=False)

    def record_success(self) -> None:
        with self._lock:
            self.consecutive_failures = 0

    def record_failure(self, now: float | None = None) -> None:
        with self._lock:
            self.consecutive_failures += 1
            self.last_failure_at = now or time.time()

    def next_backoff(self) -> float:
        with self._lock:
            exponent = max(0, self.consecutive_failures - 1)
            return min(
                self.max_backoff_seconds,
                self.base_backoff_seconds * (2**exponent),
            )

    def note_restart(self) -> bool:
        """Record a restart; returns False once the restart limit is reached."""
        with self._lock:
            if self.restarts >= self.max_restarts:
                return False
            self.restarts += 1
            return True

    @property
    def exhausted(self) -> bool:
        with self._lock:
            return self.restarts >= self.max_restarts

    def reset(self) -> None:
        with self._lock:
            self.consecutive_failures = 0
            self.restarts = 0
            self.last_failure_at = None


@dataclass(frozen=True)
class AdmissionDecision:
    outcome: AdmissionOutcome
    reason: str
    memory_available_bytes: int | None = None
    memory_required_bytes: int | None = None
    reserve_bytes: int | None = None
    cpu_percent: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "reason": self.reason,
            "memory_available_bytes": self.memory_available_bytes,
            "memory_required_bytes": self.memory_required_bytes,
            "reserve_bytes": self.reserve_bytes,
            "cpu_percent": self.cpu_percent,
        }


def admit_job(
    *,
    memory_available_bytes: int | None,
    memory_required_bytes: int,
    reserve_bytes: int,
    cpu_percent: float | None = None,
    cpu_pressure_limit: float = 90.0,
    measured: bool = True,
) -> AdmissionDecision:
    """Admit, queue or reject a job using measured resources.

    Unmeasured memory is never assumed sufficient: when no measurement is
    available the job is queued with an explicit reason.  The reserve preserves
    capacity for C.O.R.E., RESCS and other hosted sites.
    """
    if memory_required_bytes < 0:
        raise ValueError("memory_required_bytes must be >= 0")
    if not measured or memory_available_bytes is None:
        return AdmissionDecision(
            outcome=AdmissionOutcome.QUEUE,
            reason="free memory is not measured; job queued",
            memory_available_bytes=memory_available_bytes,
            memory_required_bytes=memory_required_bytes,
            reserve_bytes=reserve_bytes,
            cpu_percent=cpu_percent,
        )
    if cpu_percent is not None and cpu_percent >= cpu_pressure_limit:
        return AdmissionDecision(
            outcome=AdmissionOutcome.QUEUE,
            reason=f"CPU pressure {cpu_percent:.0f}% >= {cpu_pressure_limit:.0f}%",
            memory_available_bytes=memory_available_bytes,
            memory_required_bytes=memory_required_bytes,
            reserve_bytes=reserve_bytes,
            cpu_percent=cpu_percent,
        )
    usable = memory_available_bytes - reserve_bytes
    if usable < 0:
        return AdmissionDecision(
            outcome=AdmissionOutcome.REJECT,
            reason="measured free memory is below the configured reserve",
            memory_available_bytes=memory_available_bytes,
            memory_required_bytes=memory_required_bytes,
            reserve_bytes=reserve_bytes,
            cpu_percent=cpu_percent,
        )
    if memory_required_bytes > usable:
        return AdmissionDecision(
            outcome=AdmissionOutcome.QUEUE if usable > 0 else AdmissionOutcome.REJECT,
            reason=(
                f"needs {memory_required_bytes} bytes but only {usable} are usable "
                f"after a {reserve_bytes}-byte reserve"
            ),
            memory_available_bytes=memory_available_bytes,
            memory_required_bytes=memory_required_bytes,
            reserve_bytes=reserve_bytes,
            cpu_percent=cpu_percent,
        )
    return AdmissionDecision(
        outcome=AdmissionOutcome.ADMIT,
        reason="resources available",
        memory_available_bytes=memory_available_bytes,
        memory_required_bytes=memory_required_bytes,
        reserve_bytes=reserve_bytes,
        cpu_percent=cpu_percent,
    )


__all__ = [
    "AdmissionDecision",
    "AdmissionOutcome",
    "Alert",
    "AlertStore",
    "ComponentKind",
    "FailureTracker",
    "HEARTBEAT_STALE_SECONDS",
    "HealthReport",
    "HealthStatus",
    "MAX_ALERTS",
    "ResourceSample",
    "SCHEMA_VERSION",
    "Severity",
    "admit_job",
    "sample_resources",
]
