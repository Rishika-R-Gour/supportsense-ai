from __future__ import annotations

import inspect
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from supportsense.api import app

ADMIN = {"Authorization": "Bearer dev-admin-key"}


def _event_types(client: TestClient, request_id: str) -> list[str]:
    events = client.get("/api/v1/admin/audit-events?limit=500", headers=ADMIN).json()
    return [item["event_type"] for item in events if item["request_id"] == request_id]


def test_every_write_endpoint_records_an_audit_event() -> None:
    unaudited = [
        route.path
        for route in app.routes
        if isinstance(route, APIRoute)
        and route.methods & {"POST", "PUT", "PATCH", "DELETE"}
        and "record_audit(" not in (source := inspect.getsource(route.endpoint))
        and "_audit_" not in source
    ]

    assert unaudited == []


@pytest.mark.parametrize(
    ("method", "path", "payload", "event_type"),
    [
        (
            "POST",
            "/api/v1/tickets",
            {"subject": "Broken export", "description": "Call owner@example.com"},
            "ticket.created",
        ),
        (
            "PUT",
            "/api/v1/memory",
            {"key": "timezone", "value": "UTC"},
            "memory.updated",
        ),
        (
            "POST",
            "/api/v1/knowledge-sources",
            {
                "title": "Guide",
                "uri": "https://docs.example.test/guide",
                "chunks": [{"content": "Support guide content."}],
            },
            "knowledge_source.created",
        ),
    ],
)
def test_writes_are_audited_without_raw_text(method, path, payload, event_type) -> None:
    with TestClient(app) as client:
        response = client.request(method, path, json=payload, headers=ADMIN)
        assert response.status_code in {200, 201}, response.text

        assert _event_types(client, response.headers["x-request-id"]) == [event_type]
        events = client.get(
            "/api/v1/admin/audit-events?limit=500", headers=ADMIN
        ).text
        assert "owner@example.com" not in events


def test_ticket_assignment_and_agent_actions_are_audited() -> None:
    with TestClient(app) as client:
        ticket = client.post(
            "/api/v1/tickets",
            json={"subject": "Broken export", "description": "Export fails"},
            headers=ADMIN,
        ).json()
        assigned = client.patch(
            f"/api/v1/tickets/{ticket['ticket_id']}/assignment",
            json={"assigned_to": "agent-one"},
            headers=ADMIN,
        )
        assert _event_types(client, assigned.headers["x-request-id"]) == [
            "ticket.assigned"
        ]

        for message, expected in [
            (
                "Check invoice inv_demo for customer cus_demo",
                {"tool.executed", "agent.response.created"},
            ),
            (
                "This payment looks fraudulent",
                {"conversation.escalated", "agent.response.created"},
            ),
        ]:
            chat = client.post(
                "/api/v1/chat",
                json={"message": message, "idempotency_key": str(uuid4())},
                headers=ADMIN,
            )
            assert set(_event_types(client, chat.headers["x-request-id"])) == expected
