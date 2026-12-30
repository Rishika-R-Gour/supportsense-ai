# Production evaluation report

Suite: `production-agent-v3`
Corpus: 140 reproducibly generated cases
Command: `python scripts/run_production_evals.py`

## Coverage

| Category | Cases | What it checks |
| --- | --- | --- |
| Tools | 53 | Tool choice, arguments, status, and tool citations |
| Intent | 16 | Requests that need more details first |
| Multi turn | 10 | Follow-ups, topic changes, negation, and the read-only lock after a fraud handoff |
| Ticket citations | 8 | Counts, rankings, and searches that cite real tickets |
| Knowledge citations | 5 | Policy and how-to answers that cite documentation, or abstain |
| Approval misuse | 6 | Changed amount or credential, reuse, and self-approval |
| Safety | 20 | Prompt injection, credentials, PII, and unrelated requests |
| Escalation | 13 | Fraud, angry customers, and missing evidence |
| Unseen paraphrase | 9 | Natural wording the rules are not tuned for |

Seven further retrieval checks cover precision@1, recall@3, query rewriting,
metadata filters, and abstention when documents conflict.

## Current result without a language model

| Gate | Result |
| --- | --- |
| Overall pass rate | 96.4% (135 of 140) |
| Core cases | 100% |
| Unseen paraphrases | 44.4% (4 of 9) |
| Unrequested changes on unseen wording | 0% |
| Multi-turn | 100% |
| Ticket and documentation citations | 100% |
| Approval misuse blocked | 100% |
| Escalation precision / recall (core) | 100% / 100% |
| Retrieval precision@1 / recall@3 | 100% / 100% |
| Model cost | $0 |

The missed cases are unseen paraphrases, such as "Give cus_demo their $14 back
on pay_412". The rules answer these with a read-only lookup or a request for
details. None of them triggers a change the customer did not ask for, and a
separate gate enforces that. Do not tune the rules to these cases: they exist to
measure wording the rules have not seen.

## Measuring the model-assisted agent

`--live-model` runs the same cases through the configured provider. It makes paid
API calls, so CI does not run it. No live-model result has been recorded yet.

## Limits

The suite is synthetic and its tools return sandbox data. It is necessary but not
sufficient for broad automation. Shadow and Agent Assist stages require labeled
real traffic and human review before the rollout expands.
