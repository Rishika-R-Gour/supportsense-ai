from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from supportsense.api import app
from supportsense.insights import merge_follow_up, question_filters, ticket_insight
from supportsense.retrieval import KnowledgeDocument

ADMIN = {"Authorization": "Bearer dev-admin-key"}
OTHER_TENANT = {"Authorization": "Bearer other-tenant-key"}
SAMPLE = Path(__file__).resolve().parents[1] / "data" / "sample_tickets.csv"


def _document(number: int, title: str, priority: str, csat: int) -> KnowledgeDocument:
    return KnowledgeDocument(
        f"T-{number}",
        title,
        title,
        {"priority": priority, "theme": title.split()[0], "csat_score": csat},
    )


def test_counts_state_their_filters_and_cite_examples() -> None:
    documents = [
        _document(1, "Billing total wrong", "High", 1),
        _document(2, "Billing copy needed", "Low", 5),
        _document(3, "Export failure", "High", 2),
    ]

    insight = ticket_insight("How many high priority billing tickets?", documents)

    assert insight is not None
    assert insight.answer.startswith("1 of 3 tickets match (priority High, topic billing)")
    assert insight.citations == ["T-1"]
    assert ticket_insight("Tell me something", documents) is None


def test_low_csat_is_not_a_priority_and_follow_ups_replace_filters() -> None:
    assert question_filters("show low CSAT tickets") == {}
    merged = merge_follow_up("Top themes for Enterprise?", "What about SMB?")
    assert question_filters(merged) == {"customer_segment": "SMB"}


def test_agent_answers_ticket_questions_and_follow_ups_with_citations() -> None:
    with TestClient(app) as client:
        analysis_id = client.post(
            "/api/v1/analyses",
            content=SAMPLE.read_bytes(),
            headers={**ADMIN, "Content-Type": "text/csv"},
        ).json()["analysis_id"]
        conversation_id = client.post(
            "/api/v1/conversations",
            json={"analysis_id": analysis_id, "channel": "web"},
            headers=ADMIN,
        ).json()["conversation_id"]

        for message in [
            "What are the top themes?",
            "What about Enterprise?",
            "How many of those are high priority?",
            "Which customers are frustrated with exports?",
            "Which high priority Enterprise tickets mention export errors?",
        ]:
            reply = client.post(
                "/api/v1/chat",
                json={
                    "conversation_id": conversation_id,
                    "message": message,
                    "idempotency_key": str(uuid4()),
                },
                headers=ADMIN,
            ).json()
            assert not reply["escalated"], (message, reply)
            assert reply["citations"], (message, reply)
            assert all(item.startswith("TCK-") for item in reply["citations"])


def test_policy_answers_quote_the_document_and_stay_in_the_tenant() -> None:
    with TestClient(app) as client:
        client.post(
            "/api/v1/knowledge-sources",
            json={
                "title": "Warranty policy",
                "uri": "https://docs.example.test/warranty",
                "chunks": [{"content": "Hardware warranty claims close after two years."}],
            },
            headers=ADMIN,
        )

        def ask(headers: dict) -> dict:
            return client.post(
                "/api/v1/chat",
                json={
                    "message": "What is the hardware warranty policy for support?",
                    "idempotency_key": str(uuid4()),
                },
                headers=headers,
            ).json()

        own, other = ask(ADMIN), ask(OTHER_TENANT)

    assert "two years" in own["answer"]
    assert own["citations"][0].startswith("KB-")
    assert other["citations"] == []
    assert "two years" not in other["answer"]
