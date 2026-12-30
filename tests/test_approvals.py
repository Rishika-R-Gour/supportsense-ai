from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from supportsense.api import app
from supportsense.tooling import sandbox_backend

ADMIN = {"Authorization": "Bearer dev-admin-key"}
AGENT = {"Authorization": "Bearer dev-agent-key"}
SUPERVISOR = {"Authorization": "Bearer dev-supervisor-key"}
REFUND = {
    "customer_id": "cus_demo",
    "payment_id": "pay_demo",
    "amount_cents": 500,
    "reason": "Duplicate charge",
}


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def _conversation(client: TestClient, headers: dict = AGENT) -> str:
    return client.post(
        "/api/v1/conversations", json={"channel": "web"}, headers=headers
    ).json()["conversation_id"]


def _call(client, conversation_id, tool, arguments, key, approval_id=None, headers=AGENT):
    return client.post(
        f"/api/v1/conversations/{conversation_id}/tools/{tool}",
        json={
            "arguments": arguments,
            "idempotency_key": key,
            "approval_id": approval_id,
        },
        headers=headers,
    )


def _decide(client, approval_id, approved=True, headers=SUPERVISOR):
    return client.post(
        f"/api/v1/approvals/{approval_id}/decision",
        json={"approved": approved, "reason": "Reviewed"},
        headers=headers,
    )


def _refunds() -> int:
    return sandbox_backend.executions.get("refund_customer", 0)


def test_approving_runs_the_request_once_and_updates_the_conversation(client) -> None:
    conversation_id = _conversation(client)
    before = _refunds()
    pending = _call(client, conversation_id, "refund_customer", REFUND, str(uuid4())).json()

    decision = _decide(client, pending["approval_id"])

    assert decision.status_code == 200, decision.text
    assert decision.json()["executed"]
    assert decision.json()["execution"]["result"]["amount_cents"] == 500
    assert _refunds() == before + 1
    assert _decide(client, pending["approval_id"]).json()["code"] == (
        "approval_already_decided"
    )
    messages = client.get(
        f"/api/v1/conversations/{conversation_id}", headers=AGENT
    ).json()["messages"]
    assert "Refund re_" in messages[-1]["content"]
    assert messages[-1]["citations"][0]["reference"] == f"tool:{pending['tool_log_id']}"


@pytest.mark.parametrize(
    "changes", [{"amount_cents": 999_900}, {"payment_id": "pay_other"}, {}]
)
def test_used_approval_cannot_authorize_another_refund(client, changes) -> None:
    conversation_id = _conversation(client)
    pending = _call(client, conversation_id, "refund_customer", REFUND, str(uuid4())).json()
    _decide(client, pending["approval_id"])
    before = _refunds()

    misuse = _call(
        client,
        conversation_id,
        "refund_customer",
        {**REFUND, **changes},
        str(uuid4()),
        pending["approval_id"],
    )

    assert misuse.status_code == 409
    assert misuse.json()["code"] == "approval_already_used"
    assert _refunds() == before


def test_requester_cannot_approve_their_own_request(client) -> None:
    conversation_id = _conversation(client, SUPERVISOR)
    before = _refunds()
    pending = _call(
        client, conversation_id, "refund_customer", REFUND, str(uuid4()), headers=SUPERVISOR
    ).json()

    own = _decide(client, pending["approval_id"], headers=SUPERVISOR)

    assert own.status_code == 403
    assert own.json()["code"] == "self_approval_forbidden"
    assert _refunds() == before
    assert _decide(client, pending["approval_id"], headers=ADMIN).status_code == 200
    assert _refunds() == before + 1


def test_denied_request_never_runs(client) -> None:
    conversation_id = _conversation(client)
    before = _refunds()
    key = str(uuid4())
    pending = _call(client, conversation_id, "refund_customer", REFUND, key).json()

    assert _decide(client, pending["approval_id"], approved=False).json()["status"] == "denied"

    retry = _call(
        client, conversation_id, "refund_customer", REFUND, key, pending["approval_id"]
    )
    assert retry.status_code == 409
    assert retry.json()["code"] == "approval_denied"
    assert _refunds() == before


def test_payment_credential_is_resubmitted_and_must_match(client) -> None:
    conversation_id = _conversation(client)
    before = sandbox_backend.executions.get("update_billing", 0)
    key = str(uuid4())
    original = {"customer_id": "cus_demo", "payment_method_token": "pm_original_1"}
    pending = _call(client, conversation_id, "update_billing", original, key).json()

    decision = _decide(client, pending["approval_id"]).json()
    assert decision["requires_resubmission"]
    assert not decision["executed"]

    swapped = _call(
        client,
        conversation_id,
        "update_billing",
        {**original, "payment_method_token": "pm_attacker_1"},
        key,
        pending["approval_id"],
    )
    assert swapped.json()["code"] == "approval_mismatch"
    assert sandbox_backend.executions.get("update_billing", 0) == before

    accepted = _call(
        client, conversation_id, "update_billing", original, key, pending["approval_id"]
    )
    assert accepted.json()["status"] == "succeeded"
    assert sandbox_backend.executions["update_billing"] == before + 1
