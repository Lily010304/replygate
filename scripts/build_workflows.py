"""Writes the two n8n workflow files, so they are reviewable as code."""
import json
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "n8n"
API = "http://127.0.0.1:8000"
MAIL = "http://127.0.0.1:8025/send"
CRED = {"httpHeaderAuth": {"id": "replygateAuto1", "name": "replygate automation key"}}


def node(name, kind, version, x, y, parameters, **extra):
    return {"id": name.lower().replace(" ", "-"), "name": name, "type": f"n8n-nodes-base.{kind}",
            "typeVersion": version, "position": [x, y], "parameters": parameters, **extra}


def api_call(name, x, y, url, body=None, **extra):
    params = {"method": "POST", "url": url, "authentication": "genericCredentialType",
              "genericAuthType": "httpHeaderAuth", "options": {"timeout": 30000}}
    if body:
        params.update(sendBody=True, specifyBody="json", jsonBody=body)
    return node(name, "httpRequest", 4.2, x, y, params, credentials=CRED, **extra)


def link(*targets):
    return {"main": [[{"node": t, "type": "main", "index": 0}] if t else [] for t in targets]}


def save(file, workflow_id, name, nodes, connections):
    data = {"id": workflow_id, "name": name, "active": False, "nodes": nodes,
            "connections": connections, "settings": {"executionOrder": "v1"}}
    (OUT / file).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


intake = [
    node("Webhook", "webhook", 2, 0, 0,
         {"httpMethod": "POST", "path": "support-message", "responseMode": "lastNode", "options": {}},
         webhookId="replygate-support-message"),
    api_call("Triage", 260, 0, API + "/messages", "={{ JSON.stringify($json.body) }}",
             retryOnFail=True, maxTries=3, waitBetweenTries=2000),  # safe: intake is idempotent
]
save("intake.json", "replygateIntake1", "replygate intake", intake, {"Webhook": link("Triage")})

report = "={{{{ JSON.stringify({{ attempt: $('Each reply').item.json.attempt, sent: {}, error: {} }}) }}}}"
report_url = "=" + API + "/outbox/{{ $('Each reply').item.json.id }}/report"
sender = [
    node("Every 10 seconds", "scheduleTrigger", 1.2, 0, 0,
         {"rule": {"interval": [{"field": "seconds", "secondsInterval": 10}]}}),
    api_call("Claim", 240, 0, API + "/outbox/claim"),
    node("Each reply", "splitOut", 1, 480, 0, {"fieldToSplitOut": "items", "options": {}}),
    # No retry here on purpose: a repeated send is a second email.
    node("Send", "httpRequest", 4.2, 720, 0, {
        "method": "POST", "url": MAIL, "sendHeaders": True,
        "headerParameters": {"parameters": [{"name": "Idempotency-Key", "value": "={{ $json.idempotency_key }}"}]},
        "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify({ to: $json.to, subject: $json.subject, text: $json.text }) }}",
        "options": {"timeout": 15000, "response": {"response": {"fullResponse": True, "neverError": True}}},
    }, onError="continueErrorOutput"),  # network error: report nothing, the lease expires to "unknown"
    node("Accepted", "if", 2.2, 960, 0, {"conditions": {
        "options": {"caseSensitive": True, "typeValidation": "strict", "version": 2}, "combinator": "and",
        "conditions": [{"id": "ok", "leftValue": "={{ $json.statusCode >= 200 && $json.statusCode < 300 }}",
                        "rightValue": "", "operator": {"type": "boolean", "operation": "true", "singleValue": True}}]},
        "options": {}}),
    node("Refused", "if", 2.2, 1200, 160, {"conditions": {
        "options": {"caseSensitive": True, "typeValidation": "strict", "version": 2}, "combinator": "and",
        "conditions": [{"id": "no", "leftValue": "={{ $json.statusCode >= 400 && $json.statusCode < 500 }}",
                        "rightValue": "", "operator": {"type": "boolean", "operation": "true", "singleValue": True}}]},
        "options": {}}),
    api_call("Report sent", 1200, -80, report_url, report.format("true", "''"),
             retryOnFail=True, maxTries=3, waitBetweenTries=2000),
    api_call("Report refused", 1440, 160, report_url,
             report.format("false", "'mail service answered ' + $json.statusCode"),
             retryOnFail=True, maxTries=3, waitBetweenTries=2000),
]
save("sender.json", "replygateSender1", "replygate sender", sender, {
    "Every 10 seconds": link("Claim"), "Claim": link("Each reply"), "Each reply": link("Send"),
    "Send": link("Accepted", None), "Accepted": link("Report sent", "Refused"),
    "Refused": link("Report refused", None),  # 5xx: outcome unknown, report nothing
})
