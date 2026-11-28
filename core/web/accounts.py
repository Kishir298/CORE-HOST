"""Local authentication only. User documents and service results live in RESCS."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

DEFAULT_MEMBER_GRANTS = ("asis",)


class Accounts:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "accounts.sqlite3"
        self.lock = threading.RLock()
        self.owner_apply_lock = threading.Lock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        grants_existed = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='service_grants'"
        ).fetchone() is not None
        self.db.executescript('''
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY, username TEXT UNIQUE,
          name TEXT, role TEXT, salt TEXT, digest TEXT, created REAL);
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id TEXT REFERENCES users(id),
          csrf TEXT, expires REAL);
        CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, at REAL, user_id TEXT,
          action TEXT, detail TEXT);
        CREATE TABLE IF NOT EXISTS devices(id TEXT PRIMARY KEY, user_id TEXT REFERENCES users(id),
          name TEXT, device_type TEXT, platform TEXT, digest TEXT, created REAL,
          last_seen REAL, expires REAL, revoked INTEGER NOT NULL DEFAULT 0,
          status TEXT NOT NULL DEFAULT 'approved', approved_at REAL, approved_by TEXT,
          rejected_reason TEXT);
        CREATE INDEX IF NOT EXISTS devices_user ON devices(user_id);
        CREATE INDEX IF NOT EXISTS devices_status ON devices(status, created);
        CREATE TABLE IF NOT EXISTS service_grants(user_id TEXT REFERENCES users(id),
          service TEXT NOT NULL, created REAL, granted_by TEXT, PRIMARY KEY(user_id, service));
        CREATE INDEX IF NOT EXISTS service_grants_user ON service_grants(user_id);
        CREATE TABLE IF NOT EXISTS owner_actions(id TEXT PRIMARY KEY,
          requested_by TEXT REFERENCES users(id), action TEXT NOT NULL, payload TEXT NOT NULL,
          status TEXT NOT NULL, created REAL, decided_by TEXT, decided_at REAL, error TEXT);
        CREATE INDEX IF NOT EXISTS owner_actions_status ON owner_actions(status, created);
        ''')
        self.db.execute("CREATE TABLE IF NOT EXISTS password_changes(user_id TEXT PRIMARY KEY REFERENCES users(id), required INTEGER NOT NULL)")
        if 'admin_until' not in [r[1] for r in self.db.execute("PRAGMA table_info(sessions)")]:
            self.db.execute("ALTER TABLE sessions ADD COLUMN admin_until REAL NOT NULL DEFAULT 0")
        if 'device_id' not in [r[1] for r in self.db.execute("PRAGMA table_info(sessions)")]:
            self.db.execute("ALTER TABLE sessions ADD COLUMN device_id TEXT NOT NULL DEFAULT ''")
        # Device-approval migration. Existing rows predate per-device approval
        # and were already active, so they keep working (status='approved').
        device_columns = [r[1] for r in self.db.execute("PRAGMA table_info(devices)")]
        if 'status' not in device_columns:
            self.db.execute("ALTER TABLE devices ADD COLUMN status TEXT NOT NULL DEFAULT 'approved'")
        if 'approved_at' not in device_columns:
            self.db.execute("ALTER TABLE devices ADD COLUMN approved_at REAL")
        if 'approved_by' not in device_columns:
            self.db.execute("ALTER TABLE devices ADD COLUMN approved_by TEXT")
        if 'rejected_reason' not in device_columns:
            self.db.execute("ALTER TABLE devices ADD COLUMN rejected_reason TEXT")
        if not grants_existed:
            now = time.time()
            for user_id, in self.db.execute("SELECT id FROM users WHERE role IN ('pending','member')"):
                for service in DEFAULT_MEMBER_GRANTS:
                    self.db.execute("INSERT OR IGNORE INTO service_grants(user_id,service,created) VALUES(?,?,?)",
                                    (user_id, service, now))
        self.db.commit()
        if os.name == "posix": self.path.chmod(0o600)

    @staticmethod
    def _hash(password, salt):
        return hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()

    def empty(self):
        with self.lock: return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0

    def public(self, row):
        result = {k: row[k] for k in ("id", "username", "name", "role")}
        if self.must_change_password(row["id"]): result["password_change_required"] = True
        return result

    def must_change_password(self, user_id):
        with self.lock:
            row = self.db.execute("SELECT required FROM password_changes WHERE user_id=?", (user_id,)).fetchone()
            return bool(row and row[0])

    def bootstrap_owner(self, seed):
        """Import a salted verifier only into an empty database; never replace an owner."""
        username, name = seed.get("email"), seed.get("name")
        salt, digest = seed.get("salt"), seed.get("digest")
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", username) or len(username)>254:
            raise ValueError("Bootstrap email is invalid.")
        if not isinstance(name, str) or not name.strip() or len(name)>80:
            raise ValueError("Bootstrap name is invalid.")
        if not isinstance(salt,str) or not re.fullmatch(r"[a-f0-9]{32}",salt) or not isinstance(digest,str) or not re.fullmatch(r"[a-f0-9]{128}",digest):
            raise ValueError("Bootstrap verifier is invalid.")
        with self.lock, self.db:
            if not self.empty(): return False
            user_id=uuid.uuid4().hex
            self.db.execute("INSERT INTO users VALUES(?,?,?,?,?,?,?)",(user_id,username.lower(),name.strip(),"owner",salt,digest,time.time()))
            self.db.execute("INSERT INTO password_changes VALUES(?,1)",(user_id,))
            return True

    def change_password(self, user_id, current, new):
        if not isinstance(current,str) or len(current)>256 or not isinstance(new,str) or not 12<=len(new)<=256:
            raise ValueError("Use a new password between 12 and 256 characters.")
        with self.lock, self.db:
            row=self.db.execute("SELECT * FROM users WHERE id=?",(user_id,)).fetchone()
            if row is None or not hmac.compare_digest(self._hash(current,row["salt"]),row["digest"]):
                raise PermissionError("Current password is incorrect.")
            if hmac.compare_digest(current,new): raise ValueError("Choose a different password.")
            salt=secrets.token_hex(16)
            self.db.execute("UPDATE users SET salt=?,digest=? WHERE id=?",(salt,self._hash(new,salt),user_id))
            self.db.execute("DELETE FROM password_changes WHERE user_id=?",(user_id,))
            self.db.execute("DELETE FROM sessions WHERE user_id=?",(user_id,))
            self.db.execute("UPDATE devices SET revoked=1 WHERE user_id=?",(user_id,))

    def create(self, username, password, name, *, first=False, pending=False):
        if not isinstance(username, str) or not (re.fullmatch(r"[A-Za-z0-9_.-]{3,40}", username) or (len(username)<=254 and re.fullmatch(r"[A-Za-z0-9_.+%-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", username))):
            raise ValueError("Use a valid email or a username of 3–40 letters, numbers, dots, underscores or dashes.")
        if not isinstance(password, str) or not 12 <= len(password) <= 256:
            raise ValueError("Use a password between 12 and 256 characters.")
        if not isinstance(name, str) or not name.strip() or len(name) > 80:
            raise ValueError("A display name of 1–80 characters is required.")
        salt = secrets.token_hex(16)
        digest = self._hash(password, salt)
        with self.lock:
            if first and not self.empty(): raise ValueError("Initial setup is already complete.")
            try:
                with self.db:
                    user_id = uuid.uuid4().hex
                    self.db.execute("INSERT INTO users VALUES(?,?,?,?,?,?,?)",
                                    (user_id, username.lower(), name.strip(), "owner" if first else "pending" if pending else "member", salt, digest, time.time()))
                    if not first:
                        for service in DEFAULT_MEMBER_GRANTS:
                            self.db.execute("INSERT INTO service_grants(user_id,service,created) VALUES(?,?,?)",
                                            (user_id, service, time.time()))
            except sqlite3.IntegrityError as exc:
                raise ValueError("Username already exists.") from exc
            return self.public(self.db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())

    def login(self, username, password):
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > 256:
            raise PermissionError("Invalid username or password.")
        with self.lock:
            row = self.db.execute("SELECT * FROM users WHERE username=?", (username.lower(),)).fetchone()
            salt = row["salt"] if row else "00" * 16
            actual = self._hash(password, salt)
            if row is None or not hmac.compare_digest(actual, row["digest"]):
                raise PermissionError("Invalid username or password.")
            if row["role"] not in ("owner", "member"):
                raise PermissionError("Your access request is pending approval or was rejected. Contact the portal owner.")
            return self.issue_session(row)

    def issue_session(self, row, device_id=""):
        """Create a fresh 12-hour session bound to an optional registered device."""
        with self.lock:
            token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            with self.db:
                self.db.execute("DELETE FROM sessions WHERE expires<?", (time.time(),))
                self.db.execute("INSERT INTO sessions(token,user_id,csrf,expires,device_id) VALUES(?,?,?,?,?)",
                                (hashlib.sha256(token.encode()).hexdigest(), row["id"], csrf, time.time()+43200, device_id or ""))
            return token, csrf, self.public(row)

    def bind_session(self, token, device_id):
        """Attach a newly issued session to an active device owned by the same user."""
        if not isinstance(token, str) or not isinstance(device_id, str):
            raise PermissionError("Session could not be bound to this device.")
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT sessions.user_id,devices.user_id AS device_user FROM sessions "
                "JOIN devices ON devices.id=? WHERE sessions.token=? AND sessions.expires>? "
                "AND devices.status='approved' AND devices.revoked=0 AND devices.expires>?",
                (device_id, digest, time.time(), time.time()),
            ).fetchone()
            if row is None or row["user_id"] != row["device_user"]:
                raise PermissionError("Session could not be bound to this device.")
            self.db.execute("UPDATE sessions SET device_id=? WHERE token=?", (device_id, digest))

    def session(self, token):
        if not isinstance(token, str): return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock:
            row = self.db.execute("SELECT users.*,sessions.csrf,sessions.admin_until,sessions.device_id FROM sessions JOIN users ON users.id=sessions.user_id WHERE token=? AND expires>? AND users.role IN ('owner','member')",
                                  (digest, time.time())).fetchone()
            if not row: return None
            return {**self.public(row), "csrf": row["csrf"], "admin_until": row["admin_until"], "device_id": row["device_id"]}

    def reauthenticate(self, token, password):
        if not isinstance(password,str) or len(password)>256:
            raise PermissionError("Password verification failed.")
        digest=hashlib.sha256(token.encode()).hexdigest()
        with self.lock,self.db:
            row=self.db.execute("SELECT users.*,sessions.device_id FROM sessions JOIN users ON users.id=sessions.user_id WHERE token=? AND expires>? AND role='owner'",(digest,time.time())).fetchone()
            if row is None or not hmac.compare_digest(self._hash(password,row['salt']),row['digest']):
                raise PermissionError("Password verification failed.")
            if not row["device_id"]:
                raise PermissionError("Sign in from a registered owner device before unlocking administration.")
            device=self.db.execute("SELECT 1 FROM devices WHERE id=? AND user_id=? AND revoked=0 AND expires>?",
                                  (row["device_id"],row["id"],time.time())).fetchone()
            if device is None:
                raise PermissionError("Sign in from a registered owner device before unlocking administration.")
            self.db.execute("UPDATE sessions SET admin_until=? WHERE token=?",(time.time()+300,digest))

    def renew_session(self, token, seconds=43200):
        if not isinstance(token, str):
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT users.*,sessions.csrf FROM sessions JOIN users ON users.id=sessions.user_id "
                "WHERE token=? AND expires>? AND users.role IN ('owner','member')",
                (digest, time.time()),
            ).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE sessions SET expires=? WHERE token=?", (time.time()+int(seconds), digest))
            return {"profile": self.public(row), "csrf": row["csrf"], "expires_in": int(seconds)}

    def issue_device(self, user_id, name, device_type="desktop", platform="", *, bootstrap=False):
        """Enroll a device.

        New devices are `pending` by default: the credential exists but is
        inert until an owner approves the device.  ``bootstrap`` is the only
        exception and is reserved for the very first owner device (see
        :meth:`approve_device`); it is still rejected when the account already
        has an approved device.
        """
        name = (name or "Desktop").strip()[:80] or "Desktop"
        device_type = (device_type or "desktop").strip().lower()[:32]
        platform = (platform or "").strip()[:120]
        if not re.fullmatch(r"[a-z0-9_.-]{1,32}", device_type):
            device_type = "desktop"
        with self.lock, self.db:
            active = self.db.execute(
                "SELECT COUNT(*) FROM devices WHERE user_id=? AND revoked=0 AND expires>?",
                (user_id, time.time()),
            ).fetchone()[0]
            if active >= 10:
                raise ValueError("This account has reached its 10-device limit. Revoke an old device first.")
            approved = self.db.execute(
                "SELECT COUNT(*) FROM devices WHERE user_id=? AND status='approved' AND revoked=0 AND expires>?",
                (user_id, time.time()),
            ).fetchone()[0]
            status = "approved" if (bootstrap and approved == 0) else "pending"
            now = time.time()
            identity, secret = uuid.uuid4().hex, secrets.token_urlsafe(32)
            self.db.execute(
                "INSERT INTO devices(id,user_id,name,device_type,platform,digest,created,last_seen,expires,revoked,status,approved_at,approved_by) "
                "VALUES(?,?,?,?,?,?,?,?,?,0,?,?,?)",
                (identity, user_id, name, device_type, platform,
                 hashlib.sha256(secret.encode()).hexdigest(), now, now, now+90*86400,
                 status, now if status == "approved" else None,
                 "bootstrap" if status == "approved" else None),
            )
            if status == "approved":
                self.audit(user_id, "device_bootstrap_approved", {"device": identity})
        return {"device_id": identity, "credential": identity + "." + secret,
                "device_name": name, "device_type": device_type, "platform": platform,
                "status": status, "expires_in": 90*86400}

    def device_login(self, credential):
        if not isinstance(credential, str) or len(credential) > 256 or "." not in credential:
            raise PermissionError("This device credential is not valid.")
        identity, secret = credential.split(".", 1)
        if not re.fullmatch(r"[a-f0-9]{32}", identity) or not secret:
            raise PermissionError("This device credential is not valid.")
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT users.*,devices.id AS device_id,devices.digest AS device_digest,"
                "devices.revoked AS device_revoked,devices.expires AS device_expires,"
                "devices.status AS device_status "
                "FROM devices JOIN users ON users.id=devices.user_id "
                "WHERE devices.id=?", (identity,),
            ).fetchone()
            if row is None or row["device_revoked"] or row["device_expires"] <= time.time():
                raise PermissionError("This device credential has expired or was revoked.")
            if not hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), row["device_digest"]):
                raise PermissionError("This device credential is not valid.")
            if row["device_status"] == "pending":
                raise PermissionError("This device is awaiting owner approval. You can check its status but cannot sign in yet.")
            if row["device_status"] == "rejected":
                raise PermissionError("This device enrollment was rejected by the account owner.")
            if row["device_status"] != "approved":
                raise PermissionError("This device is not approved for access.")
            if row["role"] not in ("owner", "member"):
                raise PermissionError("This account is not approved for access.")
            self.db.execute("UPDATE devices SET last_seen=? WHERE id=?", (time.time(), identity))
            return row

    def device_status(self, credential):
        """Report a device's enrollment status without granting a session."""
        if not isinstance(credential, str) or len(credential) > 256 or "." not in credential:
            raise PermissionError("This device credential is not valid.")
        identity, secret = credential.split(".", 1)
        if not re.fullmatch(r"[a-f0-9]{32}", identity) or not secret:
            raise PermissionError("This device credential is not valid.")
        with self.lock:
            row = self.db.execute(
                "SELECT name,status,created,expires,revoked,digest FROM devices WHERE id=?",
                (identity,),
            ).fetchone()
        if row is None or not hmac.compare_digest(
            hashlib.sha256(secret.encode()).hexdigest(), row["digest"]
        ):
            raise PermissionError("This device credential is not valid.")
        if row["revoked"]:
            status = "revoked"
        elif row["expires"] <= time.time():
            status = "expired"
        else:
            status = row["status"]
        return {"device_id": identity, "device_name": row["name"], "status": status,
                "created": row["created"], "expires": row["expires"]}

    def pending_devices(self, user_id=None):
        """List devices awaiting owner approval."""
        return [device for device in self.devices(user_id)
                if device["status"] == "pending"]

    def approved_device_count(self, user_id):
        with self.lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM devices WHERE user_id=? AND status='approved' "
                "AND revoked=0 AND expires>?",
                (user_id, time.time()),
            ).fetchone()[0]

    def approve_device(self, device_id, owner_id):
        """Owner approval of a pending enrollment (caller must reauthenticate)."""
        with self.lock, self.db:
            owner = self.db.execute("SELECT role FROM users WHERE id=?", (owner_id,)).fetchone()
            if owner is None or owner["role"] != "owner":
                raise PermissionError("Only the host owner can approve devices.")
            row = self.db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
            if row is None:
                raise ValueError("Device not found.")
            if row["revoked"]:
                raise ValueError("This device was revoked; it cannot be approved.")
            if row["status"] == "approved":
                return self.devices(row["user_id"])
            if row["status"] != "pending":
                raise ValueError("Only a pending device can be approved.")
            self.db.execute(
                "UPDATE devices SET status='approved',approved_at=?,approved_by=?,rejected_reason=NULL WHERE id=?",
                (time.time(), owner_id, device_id),
            )
            self.audit(owner_id, "device_approved", {"device": device_id, "user": row["user_id"]})
        return self.devices(row["user_id"])

    def reject_device(self, device_id, owner_id, reason=""):
        """Owner rejection of a pending enrollment (caller must reauthenticate)."""
        with self.lock, self.db:
            owner = self.db.execute("SELECT role FROM users WHERE id=?", (owner_id,)).fetchone()
            if owner is None or owner["role"] != "owner":
                raise PermissionError("Only the host owner can reject devices.")
            row = self.db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
            if row is None:
                raise ValueError("Device not found.")
            if row["status"] != "pending":
                raise ValueError("Only a pending device can be rejected.")
            self.db.execute(
                "UPDATE devices SET status='rejected',revoked=1,rejected_reason=? WHERE id=?",
                (str(reason)[:500], device_id),
            )
            self.audit(owner_id, "device_rejected", {"device": device_id, "user": row["user_id"]})
        return self.devices(row["user_id"])

    def devices(self, user_id=None):
        query, params = "SELECT * FROM devices", []
        if user_id:
            query += " WHERE user_id=?"
            params.append(user_id)
        query += " ORDER BY last_seen DESC"
        now = time.time()
        with self.lock:
            result = []
            for row in self.db.execute(query, params):
                if row["revoked"]:
                    status = "revoked"
                elif row["expires"] <= now:
                    status = "expired"
                elif row["status"] in ("pending", "rejected"):
                    status = row["status"]
                else:
                    status = "active"
                result.append({"device_id": row["id"], "id": row["id"], "user_id": row["user_id"],
                               "device_name": row["name"], "device_type": row["device_type"],
                               "platform": row["platform"], "created": row["created"],
                               "last_seen": row["last_seen"], "expires": row["expires"],
                               "status": status, "approval_status": row["status"],
                               "approved_at": row["approved_at"], "approved_by": row["approved_by"],
                               "rejected_reason": row["rejected_reason"] or ""})
            return result

    def revoke_device(self, device_id, user_id=None):
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM devices WHERE id=?", (device_id,)).fetchone()
            if row is None or (user_id and row["user_id"] != user_id):
                raise ValueError("Device not found.")
            self.db.execute("UPDATE devices SET revoked=1 WHERE id=?", (device_id,))
            self.db.execute("DELETE FROM sessions WHERE device_id=?", (device_id,))
            self.audit(row["user_id"], "device_revoked", {"device": device_id})
            return row["user_id"]

    def revoke_user_devices(self, user_id, except_id=""):
        with self.lock, self.db:
            if except_id:
                self.db.execute("UPDATE devices SET revoked=1 WHERE user_id=? AND id<>?", (user_id, except_id))
                self.db.execute("DELETE FROM sessions WHERE user_id=? AND device_id<>?", (user_id, except_id))
            else:
                self.db.execute("UPDATE devices SET revoked=1 WHERE user_id=?", (user_id,))
                self.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))

    def request_owner_action(self, user_id, action, payload):
        """Queue a privileged request; it is never applied without owner approval."""
        if action not in ("service_grant", "service_revoke", "quota_set"):
            raise ValueError("Unsupported owner action.")
        if not isinstance(payload, dict):
            raise ValueError("Owner action payload is invalid.")
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if len(encoded) > 8192:
            raise ValueError("Owner action payload is too large.")
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
                raise ValueError("Profile not found.")
            pending = self.db.execute(
                "SELECT COUNT(*) FROM owner_actions WHERE requested_by=? AND status='pending'", (user_id,)
            ).fetchone()[0]
            if pending >= 20:
                raise ValueError("Too many pending owner actions; wait for a decision before adding more.")
            identity = uuid.uuid4().hex
            self.db.execute(
                "INSERT INTO owner_actions(id,requested_by,action,payload,status,created) VALUES(?,?,?,?,?,?)",
                (identity, user_id, action, encoded, "pending", time.time()),
            )
        return self.owner_action(identity)

    def owner_action(self, action_id):
        if not isinstance(action_id, str):
            raise ValueError("Owner action not found.")
        with self.lock:
            row = self.db.execute("SELECT * FROM owner_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ValueError("Owner action not found.")
            return self._owner_action(row)

    @staticmethod
    def _owner_action(row):
        try:
            payload = json.loads(row["payload"])
        except ValueError:
            payload = {}
        return {"id": row["id"], "requested_by": row["requested_by"], "action": row["action"],
                "payload": payload, "status": row["status"], "created": row["created"],
                "decided_by": row["decided_by"], "decided_at": row["decided_at"], "error": row["error"] or ""}

    def owner_actions(self, status=None, requested_by=None):
        query, params = "SELECT * FROM owner_actions", []
        clauses = []
        if status:
            clauses.append("status=?")
            params.append(status)
        if requested_by:
            clauses.append("requested_by=?")
            params.append(requested_by)
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created DESC LIMIT 200"
        with self.lock:
            return [self._owner_action(row) for row in self.db.execute(query, params)]

    def claim_owner_action(self, action_id, owner_id):
        """Claim a pending action for application, or resume the same owner's claim."""
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM owner_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ValueError("Owner action not found.")
            if row["status"] == "pending":
                self.db.execute(
                    "UPDATE owner_actions SET status='applying',decided_by=?,decided_at=?,error='' WHERE id=?",
                    (owner_id, time.time(), action_id),
                )
            elif row["status"] == "applying" and row["decided_by"] == owner_id:
                pass
            elif row["status"] == "applying":
                raise ValueError("This owner action is being applied by another owner.")
            else:
                raise ValueError("This owner action was already decided.")
        return self.owner_action(action_id)

    def decide_owner_action(self, action_id, owner_id, status, error=""):
        if status not in ("approved", "rejected", "failed"):
            raise ValueError("Invalid owner action decision.")
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM owner_actions WHERE id=?", (action_id,)).fetchone()
            if row is None:
                raise ValueError("Owner action not found.")
            if row["status"] not in ("pending", "applying"):
                raise ValueError("This owner action was already decided.")
            if status == "rejected" and row["status"] == "applying":
                raise ValueError("This owner action is already being applied.")
            self.db.execute(
                "UPDATE owner_actions SET status=?,decided_by=?,decided_at=?,error=? WHERE id=?",
                (status, owner_id, time.time(), str(error)[:500], action_id),
            )
        return self.owner_action(action_id)

    def account_id(self, username):
        if not isinstance(username,str):raise ValueError("Account is unavailable.")
        with self.lock:
            row=self.db.execute("SELECT id FROM users WHERE username=? AND role IN ('owner','member')",(username.lower(),)).fetchone()
            if row is None:raise ValueError("Account is unavailable.")
            return row[0]

    def service_grants(self, user_id=None):
        """Return stored explicit grants; owners always have every service."""
        with self.lock:
            if user_id:
                return [row[0] for row in self.db.execute(
                    "SELECT service FROM service_grants WHERE user_id=? ORDER BY service", (user_id,))]
            result = {}
            for row in self.db.execute("SELECT user_id,service FROM service_grants ORDER BY user_id,service"):
                result.setdefault(row[0], []).append(row[1])
            return result

    def service_allowed(self, user_id, service):
        if not isinstance(service, str) or not service:
            return False
        with self.lock:
            row = self.db.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
            if row is None:
                return False
            if row["role"] == "owner":
                return True
            return self.db.execute("SELECT 1 FROM service_grants WHERE user_id=? AND service=?",
                                   (user_id, service)).fetchone() is not None

    def grant_service(self, user_id, service, granted_by=None):
        if not isinstance(service, str) or not service:
            raise ValueError("A service ID is required.")
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
                raise ValueError("Profile not found.")
            self.db.execute("INSERT OR IGNORE INTO service_grants(user_id,service,created,granted_by) VALUES(?,?,?,?)",
                            (user_id, service, time.time(), granted_by))
        return self.service_grants(user_id)

    def revoke_service(self, user_id, service):
        if not isinstance(service, str) or not service:
            raise ValueError("A service ID is required.")
        with self.lock, self.db:
            if self.db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone() is None:
                raise ValueError("Profile not found.")
            self.db.execute("DELETE FROM service_grants WHERE user_id=? AND service=?", (user_id, service))
        return self.service_grants(user_id)

    def logout(self, token):
        with self.lock, self.db:
            self.db.execute("DELETE FROM sessions WHERE token=?", (hashlib.sha256(token.encode()).hexdigest(),))

    def register(self, username, password, name):
        with self.lock:
            if self.empty(): raise ValueError("The portal owner must finish first-run setup before public registration.")
            if self.db.execute("SELECT COUNT(*) FROM users WHERE role='pending'").fetchone()[0] >= 1000:
                raise ValueError("The portal has reached its pending-request limit.")
            return self.create(username, password, name, pending=True)

    def review(self, user_id, action):
        if action not in ("approve", "reject", "revoke"):
            raise ValueError("Choose approve, reject or revoke.")
        with self.lock, self.db:
            row = self.db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
            if row is None or row["role"] == "owner":
                raise ValueError("This account cannot be reviewed.")
            if action in ("approve", "reject") and row["role"] != "pending":
                raise ValueError("Only a pending request can be approved or rejected.")
            role = "member" if action == "approve" else "rejected" if action == "reject" else "pending"
            self.db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
            self.db.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
            self.db.execute("UPDATE devices SET revoked=1 WHERE user_id=?", (user_id,))
            return self.public(self.db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())

    def profiles(self):
        with self.lock: return [self.public(row) for row in self.db.execute("SELECT * FROM users ORDER BY created")]

    def audit(self, user, action, detail=""):
        # Never record credentials or prompt bodies in the administrative log.
        with self.lock, self.db:
            self.db.execute("INSERT INTO audit(at,user_id,action,detail) VALUES(?,?,?,?)",
                            (time.time(), user, action, json.dumps(detail)[:300]))
            self.db.execute("DELETE FROM audit WHERE id NOT IN (SELECT id FROM audit ORDER BY id DESC LIMIT 2000)")

    def events(self):
        with self.lock: return [dict(row) for row in self.db.execute("SELECT at,user_id,action,detail FROM audit ORDER BY id DESC LIMIT 100")]

    def close(self):
        with self.lock: self.db.close()
