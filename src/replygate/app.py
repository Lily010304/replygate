from __future__ import annotations

import hmac
import os
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .classify import LLMClassifier, redact_cards, rules
from .store import Conflict, NotFound, Store


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Incoming(Strict):
    source: str = Field(min_length=1, max_length=50)
    external_id: str = Field(min_length=1, max_length=200)
    sender: str = Field(min_length=3, max_length=320, pattern=r"^[^\s@,;<>]+@[^\s@,;<>]+$")
    subject: str = Field(default="", max_length=300, pattern=r"^[^\r\n]*$")
    body: str = Field(min_length=1, max_length=20_000)


class Approve(Strict):
    version: int
    reviewer: str = Field(min_length=1, max_length=80)
    reply: str | None = Field(default=None, min_length=1, max_length=5000)


class Reject(Strict):
    version: int
    reviewer: str = Field(min_length=1, max_length=80)


class Report(Strict):
    attempt: int
    sent: bool
    error: str = Field(default="", max_length=500)


class Resolve(Strict):
    reviewer: str = Field(min_length=1, max_length=80)
    resend: bool


def create_app(store: Store, classifier, automation_key: str, reviewer_key: str) -> FastAPI:
    """Two keys on purpose: the automation (n8n) can never approve its own drafts."""
    if min(len(automation_key), len(reviewer_key)) < 16 or automation_key == reviewer_key:
        raise ValueError("set two different keys of at least 16 characters")
    app = FastAPI(title="replygate")

    def require(expected: str):
        def check(x_api_key: str = Header(default="")):
            if not hmac.compare_digest(x_api_key.encode(), expected.encode()):
                raise HTTPException(401, "wrong or missing X-API-Key")
        return Depends(check)

    automation, reviewer = require(automation_key), require(reviewer_key)

    @app.exception_handler(Conflict)
    def conflict(_, error):
        return JSONResponse({"detail": str(error)}, 409)

    @app.exception_handler(NotFound)
    def not_found(_, error):
        return JSONResponse({"detail": str(error)}, 404)

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/")
    def page():
        return FileResponse(Path(__file__).parent / "static" / "review.html")

    @app.post("/messages", dependencies=[automation])
    def receive(item: Incoming):
        digest = store.content_hash(item.sender, item.subject, item.body)
        known = store.find(item.source, item.external_id)
        subject, card_in_subject = redact_cards(item.subject)
        body, card_in_body = redact_cards(item.body)
        if known:  # a redelivery: no second model call
            result = None
        else:
            result = classifier(subject, body)
            if card_in_subject or card_in_body:
                result.flags.append("card_number_redacted")
        message, created = store.add(source=item.source, external_id=item.external_id, digest=digest,
                                     sender=item.sender, subject=subject, body=body, result=result)
        return JSONResponse({"id": message["id"], "created": created, "category": message["category"],
                             "priority": message["priority"], "flags": message["flags"]},
                            201 if created else 200)

    @app.get("/queue", dependencies=[reviewer])
    def queue(status: str = "pending"):
        return store.queue(status)

    @app.get("/messages/{message_id}", dependencies=[reviewer])
    def history(message_id: int):
        return store.history(message_id)

    @app.post("/messages/{message_id}/approve", dependencies=[reviewer])
    def approve(message_id: int, decision: Approve):
        return store.decide(message_id, version=decision.version, reviewer=decision.reviewer,
                            approve=True, reply=decision.reply)

    @app.post("/messages/{message_id}/reject", dependencies=[reviewer])
    def reject(message_id: int, decision: Reject):
        return store.decide(message_id, version=decision.version, reviewer=decision.reviewer, approve=False)

    @app.post("/outbox/claim", dependencies=[automation])
    def claim(limit: int = 10, lease_seconds: int = 120):
        return {"items": store.claim(max(1, min(limit, 50)), max(10, min(lease_seconds, 900)))}

    @app.post("/outbox/{outbox_id}/report", dependencies=[automation])
    def report(outbox_id: int, body: Report):
        return {"state": store.report(outbox_id, body.attempt, body.sent, body.error)}

    @app.get("/outbox/problems", dependencies=[reviewer])
    def problems():
        return store.problems()

    @app.post("/outbox/{outbox_id}/resolve", dependencies=[reviewer])
    def resolve(outbox_id: int, body: Resolve):
        return {"state": store.resolve(outbox_id, body.reviewer, body.resend)}

    return app


def from_env() -> FastAPI:
    """uvicorn --factory replygate.app:from_env"""
    env = os.environ
    classifier = rules
    if env.get("LLM_BASE_URL"):
        classifier = LLMClassifier(env["LLM_BASE_URL"].rstrip("/") + "/", env["LLM_MODEL"],
                                   env.get("LLM_API_KEY", ""))
    return create_app(Store(env.get("REPLYGATE_DB", "replygate.db")), classifier,
                      env.get("REPLYGATE_AUTOMATION_KEY", ""), env.get("REPLYGATE_REVIEWER_KEY", ""))
