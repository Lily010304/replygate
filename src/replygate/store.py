"""SQLite storage. Every state change is one transaction with an audit row."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  source TEXT NOT NULL, external_id TEXT NOT NULL, content_hash TEXT NOT NULL,
  sender TEXT NOT NULL, subject TEXT NOT NULL, body TEXT NOT NULL,
  category TEXT NOT NULL, priority TEXT NOT NULL, flags TEXT NOT NULL,
  classifier TEXT NOT NULL, draft TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','approved','rejected')),
  version INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL,
  UNIQUE (source, external_id)
);
CREATE TABLE IF NOT EXISTS outbox (
  id INTEGER PRIMARY KEY,
  message_id INTEGER NOT NULL UNIQUE REFERENCES messages(id),
  recipient TEXT NOT NULL, subject TEXT NOT NULL, reply TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'ready' CHECK (state IN ('ready','claimed','sent','unknown','dead')),
  attempts INTEGER NOT NULL DEFAULT 0, lease_until REAL, last_error TEXT
);
CREATE TABLE IF NOT EXISTS audit (
  id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL, at REAL NOT NULL,
  actor TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL
);
"""


class Conflict(Exception):
    pass


class NotFound(Exception):
    pass


class Store:
    def __init__(self, path: str, max_attempts: int = 3, clock=time.time):
        self.path, self.max_attempts, self.clock = path, max_attempts, clock
        db = sqlite3.connect(path)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        finally:
            db.close()

    @contextmanager
    def tx(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")  # one writer at a time, so check-then-write is safe
            yield db
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()

    def _audit(self, db, message_id: int, actor: str, action: str, detail: str = ""):
        db.execute("INSERT INTO audit (message_id, at, actor, action, detail) VALUES (?,?,?,?,?)",
                   (message_id, self.clock(), actor, action, detail))

    @staticmethod
    def content_hash(sender: str, subject: str, body: str) -> str:
        return hashlib.sha256(json.dumps([sender, subject, body]).encode()).hexdigest()

    def find(self, source: str, external_id: str) -> dict | None:
        with self.tx() as db:
            row = db.execute("SELECT * FROM messages WHERE source=? AND external_id=?",
                             (source, external_id)).fetchone()
        return _message(row) if row else None

    def add(self, *, source, external_id, digest, sender, subject, body, result) -> tuple[dict, bool]:
        """Insert once. Returns (message, created)."""
        with self.tx() as db:
            row = db.execute("SELECT * FROM messages WHERE source=? AND external_id=?",
                             (source, external_id)).fetchone()
            if row:
                if row["content_hash"] != digest:
                    raise Conflict("this external_id was already used for different content")
                return _message(row), False
            new_id = db.execute(
                "INSERT INTO messages (source, external_id, content_hash, sender, subject, body,"
                " category, priority, flags, classifier, draft, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (source, external_id, digest, sender, subject, body, result.category, result.priority,
                 json.dumps(result.flags), result.classifier, result.draft, self.clock())).lastrowid
            self._audit(db, new_id, "intake", "received", result.classifier)
            return _message(self._row(db, new_id)), True

    def _row(self, db, message_id: int):
        row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if not row:
            raise NotFound("no such message")
        return row

    def queue(self, status: str) -> list[dict]:
        with self.tx() as db:
            rows = db.execute(
                "SELECT * FROM messages WHERE status=? ORDER BY CASE priority"
                " WHEN 'high' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END, id LIMIT 200", (status,)).fetchall()
        return [_message(r) for r in rows]

    def history(self, message_id: int) -> dict:
        with self.tx() as db:
            message = _message(self._row(db, message_id))
            out = db.execute("SELECT state, attempts, last_error FROM outbox WHERE message_id=?",
                             (message_id,)).fetchone()
            audit = db.execute("SELECT at, actor, action, detail FROM audit WHERE message_id=? ORDER BY id",
                               (message_id,)).fetchall()
        return {**message, "delivery": dict(out) if out else None, "audit": [dict(a) for a in audit]}

    def decide(self, message_id: int, *, version: int, reviewer: str, approve: bool,
               reply: str | None = None) -> dict:
        with self.tx() as db:
            row = self._row(db, message_id)
            if row["status"] != "pending" or row["version"] != version:
                raise Conflict("message changed or was already decided; reload it")
            status = "approved" if approve else "rejected"
            db.execute("UPDATE messages SET status=?, version=version+1 WHERE id=?", (status, message_id))
            if approve:
                text = reply if reply is not None else row["draft"]
                db.execute("INSERT INTO outbox (message_id, recipient, subject, reply) VALUES (?,?,?,?)",
                           (message_id, row["sender"], "Re: " + row["subject"], text))
            edited = approve and reply is not None and reply != row["draft"]
            self._audit(db, message_id, reviewer, status, "reply edited" if edited else "")
            return _message(self._row(db, message_id))

    # --- delivery ---------------------------------------------------------

    def _expire_leases(self, db):
        """A sender that never reported back may or may not have sent. Never guess."""
        rows = db.execute("SELECT id, message_id FROM outbox WHERE state='claimed' AND lease_until < ?",
                          (self.clock(),)).fetchall()
        for row in rows:
            db.execute("UPDATE outbox SET state='unknown', lease_until=NULL WHERE id=?", (row["id"],))
            self._audit(db, row["message_id"], "system", "delivery_unknown", "lease expired")

    def claim(self, limit: int, lease_seconds: int) -> list[dict]:
        with self.tx() as db:
            self._expire_leases(db)
            rows = db.execute("SELECT * FROM outbox WHERE state='ready' ORDER BY id LIMIT ?", (limit,)).fetchall()
            claimed = []
            for row in rows:
                attempt = row["attempts"] + 1
                db.execute("UPDATE outbox SET state='claimed', attempts=?, lease_until=? WHERE id=?",
                           (attempt, self.clock() + lease_seconds, row["id"]))
                claimed.append({"id": row["id"], "attempt": attempt, "to": row["recipient"],
                                "subject": row["subject"], "text": row["reply"],
                                "idempotency_key": f"replygate-{row['message_id']}"})
            return claimed

    def report(self, outbox_id: int, attempt: int, sent: bool, error: str = "") -> str:
        with self.tx() as db:
            row = db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            if not row:
                raise NotFound("no such delivery")
            if row["attempts"] != attempt or row["state"] not in ("claimed", "unknown", "sent"):
                raise Conflict("stale delivery report")
            if row["state"] == "sent":
                if sent:
                    return "sent"  # repeated acknowledgement
                raise Conflict("already recorded as sent")
            if sent:
                state = "sent"
            elif row["state"] == "unknown":
                raise Conflict("outcome is unknown; a reviewer must resolve it")
            else:
                state = "dead" if attempt >= self.max_attempts else "ready"
            db.execute("UPDATE outbox SET state=?, lease_until=NULL, last_error=? WHERE id=?",
                       (state, error or None, outbox_id))
            self._audit(db, row["message_id"], "sender", "delivery_" + state, error)
            return state

    def problems(self) -> list[dict]:
        with self.tx() as db:
            self._expire_leases(db)
            rows = db.execute("SELECT id, message_id, recipient, state, attempts, last_error FROM outbox"
                              " WHERE state IN ('unknown','dead') ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    def resolve(self, outbox_id: int, reviewer: str, resend: bool) -> str:
        """A person checked the mail provider and says whether to send again."""
        with self.tx() as db:
            row = db.execute("SELECT * FROM outbox WHERE id=?", (outbox_id,)).fetchone()
            if not row:
                raise NotFound("no such delivery")
            if row["state"] not in ("unknown", "dead"):
                raise Conflict("nothing to resolve")
            state = "ready" if resend else "sent"
            # attempts keeps counting, so a late report from an old claim cannot match a new one
            db.execute("UPDATE outbox SET state=? WHERE id=?", (state, outbox_id))
            self._audit(db, row["message_id"], reviewer, "resolved_resend" if resend else "resolved_sent")
            return state


def _message(row) -> dict:
    data = dict(row)
    data.pop("content_hash")
    data["flags"] = json.loads(data["flags"])
    return data
