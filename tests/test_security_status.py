"""The security status surface exposes posture, not an AI agent."""

from __future__ import annotations

import pytest

from core.web.gateway import Gateway

PASSWORD = "test-password-long-enough"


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


def test_security_status_reports_policy_and_devices(portal):
    gateway, headers = portal
    status, body, _ = gateway.dispatch("GET", "/api/security", {}, headers)
    assert status == 200
    assert body["schema_version"] == 1
    assert body["policy"]["mode"] in ("embedded", "daemon")
    assert "enforced" in body["policy"]
    assert body["devices"]["approved"] >= 1
    assert "security_status_v1" in body["capabilities"]
    # No AI-agent surface is advertised.
    assert "chat" not in body
    assert "model" not in body


def test_security_status_requires_authentication(portal):
    gateway, _ = portal
    with pytest.raises(PermissionError):
        gateway.dispatch("GET", "/api/security", {}, {})


def test_pending_device_approval_requires_reauth(portal):
    gateway, headers = portal
    member = gateway.accounts.create(
        "member", PASSWORD, "Member", pending=True
    )
    gateway.accounts.review(member["id"], "approve")
    device = gateway.accounts.issue_device(member["id"], "Laptop")
    pending = gateway.dispatch("GET", "/api/security", {}, headers)[1]["pending_devices"]
    assert [item["device_id"] for item in pending] == [device["device_id"]]
    with pytest.raises(PermissionError, match="Reauthenticate"):
        gateway.dispatch(
            "POST", f"/api/devices/{device['device_id']}/approve", {}, headers
        )
