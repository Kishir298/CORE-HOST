"""RESCS pushes capacity reports; owners see the latest snapshot."""

from __future__ import annotations

import pytest

from core.web.gateway import Gateway

PASSWORD = "test-password-long-enough"


def make_report() -> dict:
    return {
        "schema_version": 1,
        "units": {"bytes": 1, "gb": 1024**3, "seconds": 1},
        "capacity": {
            "total_budget_bytes": 200 * 1024**3,
            "reserved_free_bytes": 20 * 1024**3,
            "available_bytes": 180 * 1024**3,
            "allocated_bytes": 180 * 1024**3,
            "unreserved_remaining_bytes": 0,
        },
        "ai_memory_cap_bytes": 20 * 1024**3,
        "active_accounts": 1,
        "accounts": {
            "alice": {
                "account": "alice",
                "limits": {"user_storage": 100, "chat_logs": 10, "ai_memory": 30},
                "usage": {"user_storage": 40, "chat_logs": 0, "ai_memory": 5},
                "status": {"user_storage": "ok", "chat_logs": "ok", "ai_memory": "ok"},
                "overall": "ok",
                "over_limits": [],
                "deletion_allowed": True,
                "growth_allowed": True,
            }
        },
        "io": {
            "read_latency_ms": None,
            "write_latency_ms": None,
            "throughput_bytes_per_second": None,
            "measured": False,
        },
    }


@pytest.fixture()
def portal(tmp_path):
    gateway = Gateway(directory=tmp_path)
    gateway.accounts.create("owner", PASSWORD, "Owner", first=True)
    status, body, cookie = gateway.dispatch(
        "POST",
        "/api/login",
        {"username": "owner", "password": PASSWORD, "remember_device": True},
        {},
    )
    assert status == 200
    headers = {"Cookie": cookie.split(";")[0], "X-Core-CSRF": body["csrf"]}
    yield gateway, headers
    gateway.close()


def test_report_requires_the_shared_service_key(portal):
    gateway, _ = portal
    with pytest.raises(PermissionError):
        gateway.dispatch("POST", "/api/internal/rescs/report", make_report(), {})
    with pytest.raises(PermissionError):
        gateway.dispatch(
            "POST",
            "/api/internal/rescs/report",
            make_report(),
            {"Authorization": "Bearer wrong-key-wrong-key-wrong-key"},
        )


def test_valid_report_is_persisted_and_shown_to_owners(portal):
    gateway, headers = portal
    key = gateway.config["rescs_key"]
    status, body, _ = gateway.dispatch(
        "POST",
        "/api/internal/rescs/report",
        make_report(),
        {"Authorization": f"Bearer {key}"},
    )
    assert status == 202
    assert body == {"accepted": True}

    status, security, _ = gateway.dispatch("GET", "/api/security", {}, headers)
    assert status == 200
    storage = security["storage"]
    assert storage["capacity"]["available_bytes"] == 180 * 1024**3
    assert storage["received_at"]
    assert storage["io"]["read_latency_ms"] is None

    gateway.dispatch(
        "POST", "/api/reauth", {"password": PASSWORD}, headers
    )
    status, quotas, _ = gateway.dispatch("GET", "/api/quotas", {}, headers)
    assert status == 200
    assert quotas["capacity"]["accounts"]["alice"]["usage"]["user_storage"] == 40


def test_unsupported_schema_and_negative_values_are_rejected(portal):
    gateway, _ = portal
    key = gateway.config["rescs_key"]
    headers = {"Authorization": f"Bearer {key}"}

    bad = make_report()
    bad["schema_version"] = 2
    with pytest.raises(ValueError):
        gateway.dispatch("POST", "/api/internal/rescs/report", bad, headers)

    negative = make_report()
    negative["capacity"]["available_bytes"] = -1
    with pytest.raises(ValueError):
        gateway.dispatch("POST", "/api/internal/rescs/report", negative, headers)


def test_storage_is_not_exposed_to_members(portal):
    gateway, _ = portal
    gateway.store_rescs_report(make_report())
    member = gateway.accounts.create("member", PASSWORD, "Member", pending=True)
    gateway.accounts.review(member["id"], "approve")
    status, body, cookie = gateway.dispatch(
        "POST", "/api/login", {"username": "member", "password": PASSWORD}, {}
    )
    assert status == 200
    member_headers = {"Cookie": cookie.split(";")[0]}
    _, security, _ = gateway.dispatch("GET", "/api/security", {}, member_headers)
    assert security["storage"] is None
