from concurrent.futures import ThreadPoolExecutor

import pytest

from conftest import AUTO, HUMAN, approve, claim, report, send
from replygate.app import create_app
from replygate.classify import rules
from replygate.store import Store


def test_redelivery_is_stored_and_classified_once(client, calls):
    first, second = send(client), send(client)
    assert (first.status_code, second.status_code) == (201, 200)
    assert first.json()["id"] == second.json()["id"]
    assert len(calls) == 1


def test_reused_id_with_other_content_is_refused(client):
    send(client)
    assert send(client, body="something else").status_code == 409


def test_concurrent_redeliveries_create_one_message(client):
    with ThreadPoolExecutor(8) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: send(client), range(16)))
    assert codes.count(201) == 1 and codes.count(200) == 15


def test_nothing_is_sendable_before_approval(client):
    send(client)
    assert claim(client) == []


def test_automation_key_cannot_approve(client):
    send(client)
    response = client.post("/messages/1/approve", headers=AUTO, json={"version": 1, "reviewer": "bot"})
    assert response.status_code == 401
    assert claim(client) == []


@pytest.mark.parametrize("headers", [{}, {"X-API-Key": "nope"}])
def test_missing_or_wrong_key(client, headers):
    assert client.get("/queue", headers=headers).status_code == 401


def test_rejected_message_is_never_sent(client):
    send(client)
    client.post("/messages/1/reject", headers=HUMAN, json={"version": 1, "reviewer": "sam"})
    assert claim(client) == []
    assert approve(client, 1, version=2).status_code == 409


def test_concurrent_approvals_queue_one_reply(client):
    send(client)
    with ThreadPoolExecutor(8) as pool:
        codes = [r.status_code for r in pool.map(lambda _: approve(client, 1), range(8))]
    assert codes.count(200) == 1 and codes.count(409) == 7
    assert len(claim(client)) == 1


def test_edited_reply_is_what_gets_sent_and_audited(client):
    send(client)
    approve(client, 1, reply="Refunded today.")
    item = claim(client)[0]
    assert item["text"] == "Refunded today." and item["idempotency_key"] == "replygate-1"
    assert claim(client) == []  # leased
    assert report(client, item, True).json() == {"state": "sent"}
    assert report(client, item, True).status_code == 200  # repeated ack is harmless
    history = client.get("/messages/1", headers=HUMAN).json()
    assert [a["action"] for a in history["audit"]] == ["received", "approved", "delivery_sent"]
    assert history["audit"][1]["detail"] == "reply edited"


def test_known_failures_retry_then_stop(client):
    send(client)
    approve(client, 1)
    assert report(client, claim(client)[0], False, "refused").json() == {"state": "ready"}
    assert report(client, claim(client)[0], False, "refused").json() == {"state": "dead"}
    assert claim(client) == []
    assert client.get("/outbox/problems", headers=HUMAN).json()[0]["state"] == "dead"


def test_silent_sender_is_not_resent_without_a_person(client, clock):
    send(client)
    approve(client, 1)
    old = claim(client)[0]
    clock.now += 3600
    assert claim(client) == []
    assert client.get("/outbox/problems", headers=HUMAN).json()[0]["state"] == "unknown"
    assert report(client, old, False).status_code == 409
    client.post("/outbox/1/resolve", headers=HUMAN, json={"reviewer": "sam", "resend": True})
    new = claim(client)[0]
    assert new["attempt"] == 2
    assert report(client, old, True).status_code == 409  # late report from the old claim


def test_late_success_report_settles_an_unknown(client, clock):
    send(client)
    approve(client, 1)
    item = claim(client)[0]
    clock.now += 3600
    client.get("/outbox/problems", headers=HUMAN)
    assert report(client, item, True).json() == {"state": "sent"}


def test_card_numbers_are_not_stored_or_classified(client, calls):
    send(client, body="My card 4111 1111 1111 1111 was charged twice")
    stored = client.get("/messages/1", headers=HUMAN).json()
    assert "4111 1111" not in stored["body"] and "4111 1111" not in calls[0]
    assert "[card ending 1111]" in stored["body"]
    assert "card_number_redacted" in stored["flags"]


@pytest.mark.parametrize("changes", [
    {"sender": "a@b.com, c@d.com"}, {"subject": "hi\r\nBcc: x@y.com"}, {"body": ""}, {"extra": 1}])
def test_bad_input_is_rejected(client, changes):
    assert send(client, **changes).status_code == 422


def test_unknown_message_is_404(client):
    assert approve(client, 99).status_code == 404


@pytest.mark.parametrize("keys", [("short", "x" * 20), ("x" * 20, "x" * 20), ("", "")])
def test_weak_or_shared_keys_refuse_to_start(tmp_path, keys):
    with pytest.raises(ValueError):
        create_app(Store(str(tmp_path / "k.db")), rules, *keys)


def test_review_page_is_served(client):
    assert "Waiting for approval" in client.get("/").text
