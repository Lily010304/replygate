# replygate

Support-inbox triage for n8n where **nothing is sent until a person approves it**.

n8n receives a message, a small FastAPI service classifies it and drafts a reply, a reviewer
approves or edits it, and n8n sends only what was approved.

## The problem

Webhooks are redelivered and failed steps are retried, so a naive workflow does the same side
effect twice: two replies to one customer
([community guide](https://community.n8n.io/t/your-n8n-workflow-runs-twice-and-nobody-notices-idempotency-patterns-that-fix-it/320198)).
Letting a model reply on its own adds a second risk.

## How it works

```
webhook -> n8n "intake" -> POST /messages        store once, classify, draft
                           review page           a person approves, edits or rejects
n8n "sender" (every 10 s) -> POST /outbox/claim  only approved replies
                          -> mail service        with an Idempotency-Key
                          -> POST /outbox/{id}/report
```

## Design choices

| Choice | Why |
|---|---|
| `(source, external_id)` is unique | A redelivered webhook is stored and classified once; the same id with new content is refused |
| Two API keys | n8n holds a key that cannot approve anything |
| Versioned approval | Two reviewers clicking at once queue one reply |
| Outbox row written in the approval transaction | An approval is never lost, nothing unapproved can be claimed |
| A silent send becomes `unknown`, not a retry | If the sender died, the mail may be gone already; a person decides |
| Only an explicit 4xx counts as "not sent" | 5xx and network errors are ambiguous |
| Card numbers masked (Luhn check) | Before storage and before any model call |
| Rules first, LLM optional | Model output is validated, falls back to rules, and cannot lower urgency |

## Run it

Needs [uv](https://docs.astral.sh/uv/) and Python 3.11+.

```powershell
uv sync
$env:REPLYGATE_AUTOMATION_KEY = [guid]::NewGuid().ToString()
$env:REPLYGATE_REVIEWER_KEY = [guid]::NewGuid().ToString()
uv run uvicorn --factory replygate.app:from_env --port 8000
```

Review page: http://127.0.0.1:8000/

In a second terminal, start the **simulated** mail service: `uv run python examples/mailbox.py`.

In n8n: create a "Header Auth" credential named `replygate automation key`
(header `X-API-Key`, value = the automation key), import `n8n/intake.json` and `n8n/sender.json`,
select the credential in their HTTP nodes, and publish (2.x) or activate (1.x) both.

Optional LLM (any OpenAI-compatible endpoint): set `LLM_BASE_URL`, `LLM_MODEL` and, if needed,
`LLM_API_KEY`.

## Tests

```powershell
uv run pytest
```

End to end with a real n8n (imports both workflows into a throwaway n8n folder). It checks that a
redelivered webhook is stored once, nothing is sent before approval, an approved reply is sent once,
and a refused address stops after 3 attempts. The first run takes several minutes:

```powershell
uv run python scripts/e2e.py path\to\node_modules\n8n\bin\n8n
```

## Limits

- The end-to-end run used n8n 1.123.112 on Node 22, on one Windows machine, with the simulated mail
  service. n8n 2.x has not been run.
- The LLM path is tested against a fake HTTP endpoint only, not a real model. No accuracy is claimed.
- Rules are a short English and Arabic keyword list, not a trained classifier.
- The mail service is simulated. A real one should honour the idempotency key.
- Card masking covers card numbers only, not other personal data.
- One SQLite file and two shared keys: fine for one small team, not for many reviewers or hosts.
  Reviewer names are self-declared.
