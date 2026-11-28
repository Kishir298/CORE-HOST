from __future__ import annotations

import pytest

from core.web.accounts import Accounts


@pytest.fixture()
def accounts(tmp_path):
    store = Accounts(tmp_path / "core")
    owner = store.create("owner@example.com", "correct-horse-battery", "Owner", first=True)
    member = store.create(
        "member@example.com", "another-long-password", "Member", pending=True
    )
    store.review(member["id"], "approve")
    return store, owner, member


def _enroll(store, user_id, name="Laptop"):
    return store.issue_device(user_id, name, "desktop", "linux")


def test_new_device_is_pending_and_credential_is_inert(accounts):
    store, _, member = accounts
    device = _enroll(store, member["id"])
    assert device["status"] == "pending"
    with pytest.raises(PermissionError, match="awaiting owner approval"):
        store.device_login(device["credential"])

    status = store.device_status(device["credential"])
    assert status["status"] == "pending"


def test_approved_account_login_does_not_auto_approve_new_device(accounts):
    store, _, member = accounts
    first = _enroll(store, member["id"], "First")
    store.approve_device(first["device_id"], accounts[1]["id"])
    second = _enroll(store, member["id"], "Second")
    assert second["status"] == "pending"
    assert store.approved_device_count(member["id"]) == 1
    assert len(store.pending_devices(member["id"])) == 1


def test_owner_approval_activates_credential_and_audits(accounts):
    store, owner, member = accounts
    device = _enroll(store, member["id"])
    store.approve_device(device["device_id"], owner["id"])
    row = store.device_login(device["credential"])
    assert row["id"] == member["id"]
    events = [event["action"] for event in store.events()]
    assert "device_approved" in events


def test_rejection_blocks_login_permanently(accounts):
    store, owner, member = accounts
    device = _enroll(store, member["id"])
    store.reject_device(device["device_id"], owner["id"], "unknown hardware")
    with pytest.raises(PermissionError):
        store.device_login(device["credential"])
    assert store.device_status(device["credential"])["status"] in ("revoked", "rejected")
    assert "device_rejected" in [event["action"] for event in store.events()]


def test_non_owner_cannot_approve(accounts):
    store, _, member = accounts
    device = _enroll(store, member["id"])
    with pytest.raises(PermissionError):
        store.approve_device(device["device_id"], member["id"])


def test_bootstrap_only_for_first_device_of_account(accounts):
    store, owner, _ = accounts
    first = store.issue_device(owner["id"], "Bootstrap", bootstrap=True)
    assert first["status"] == "approved"
    second = store.issue_device(owner["id"], "Second", bootstrap=True)
    assert second["status"] == "pending"


def test_revocation_invalidates_sessions_immediately(accounts):
    store, owner, member = accounts
    device = _enroll(store, member["id"])
    store.approve_device(device["device_id"], owner["id"])
    row = store.device_login(device["credential"])
    token, _csrf, _profile = store.issue_session(row, device["device_id"])
    assert store.session(token) is not None
    store.revoke_device(device["device_id"])
    assert store.session(token) is None


def test_session_cannot_bind_to_pending_device(accounts):
    store, _, member = accounts
    device = _enroll(store, member["id"])
    token, _csrf, _profile = store.issue_session(
        store.db.execute("SELECT * FROM users WHERE id=?", (member["id"],)).fetchone()
    )
    with pytest.raises(PermissionError):
        store.bind_session(token, device["device_id"])


def test_expired_device_credentials_are_rejected(accounts):
    store, owner, member = accounts
    device = _enroll(store, member["id"])
    store.approve_device(device["device_id"], owner["id"])
    with store.db:
        store.db.execute("UPDATE devices SET expires=? WHERE id=?", (0, device["device_id"]))
    with pytest.raises(PermissionError, match="expired or was revoked"):
        store.device_login(device["credential"])
