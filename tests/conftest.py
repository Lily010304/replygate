import pytest
from fastapi.testclient import TestClient

from replygate.app import create_app
from replygate.classify import rules
from replygate.store import Store

AUTO = {"X-API-Key": "test-automation-key-000"}
HUMAN = {"X-API-Key": "test-reviewer-key-0000"}


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def calls():
    return []


@pytest.fixture
def client(tmp_path, clock, calls):
    def classifier(subject, body):
        calls.append(body)
        return rules(subject, body)

    store = Store(str(tmp_path / "t.db"), max_attempts=2, clock=clock)
    return TestClient(create_app(store, classifier, AUTO["X-API-Key"], HUMAN["X-API-Key"]))


def send(client, external_id="m1", **changes):
    message = {"source": "test", "external_id": external_id, "sender": "customer@example.com",
               "subject": "Refund", "body": "I was charged twice, please refund.", **changes}
    return client.post("/messages", json=message, headers=AUTO)


def approve(client, message_id, version=1, **extra):
    return client.post(f"/messages/{message_id}/approve", headers=HUMAN,
                       json={"version": version, "reviewer": "sam", **extra})


def claim(client):
    return client.post("/outbox/claim", headers=AUTO).json()["items"]


def report(client, item, sent, error=""):
    return client.post(f"/outbox/{item['id']}/report", headers=AUTO,
                       json={"attempt": item["attempt"], "sent": sent, "error": error})
