"""Deterministic intent routing.

Only the newest message decides the intent. Conversation history is used for
two narrow purposes: continuing a topic the customer clearly refers back to,
and filling in identifiers the customer already gave.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_INTENT = "billing_question"

RETRIEVAL_INTENTS = frozenset(
    {"api_authentication", "knowledge_question", "conversation_intelligence"}
)
READ_INTENTS = frozenset(
    {
        "refund_status",
        "recent_transactions",
        "customer_lookup",
        "invoice_request",
        "subscription_issue",
        "payment_issue",
    }
)
WRITE_INTENTS = frozenset(
    {
        "refund_request",
        "delete_account",
        "update_billing",
        "update_email",
        "escalate_ticket",
        "create_ticket",
        "resend_invoice",
        "cancel_subscription",
    }
)
INTENTS = RETRIEVAL_INTENTS | READ_INTENTS | WRITE_INTENTS | {DEFAULT_INTENT}

ENTITY_PATTERNS = {
    "customer": r"\bcus_[A-Za-z0-9]+\b",
    "refund": r"\b(?:re|refund)_[A-Za-z0-9]+\b",
    "invoice": r"\b(?:in|inv)_[A-Za-z0-9]+\b",
    "subscription": r"\bsub_[A-Za-z0-9]+\b",
    "payment": r"\bpay_[A-Za-z0-9]+\b",
    "ticket": r"\b(?:TCK|ESC)-[A-Za-z0-9-]+\b",
}
AMOUNT_PATTERN = r"\$\s?(\d+(?:\.\d{1,2})?)"

# When no wording matches, an object ID still says what the question is about.
# These only ever map to read intents.
_ENTITY_READ_INTENT = {
    "refund": "refund_status",
    "invoice": "invoice_request",
    "subscription": "subscription_issue",
    "payment": "payment_issue",
}

_ANAPHORA = re.compile(
    r"\b(?:it|its|that|those|these|them|they|this|again|also|earlier|previous)\b"
    r"|\b(?:what|how) about\b|\band (?:the|for|what)\b",
    re.IGNORECASE,
)
_KNOWLEDGE = re.compile(
    r"\bpolic(?:y|ies)\b"
    r"|\bhow (?:do|can|should|would) (?:i|we|you|customers?)\b"
    r"|\bhow (?:to|long)\b"
    r"|\b(?:guide|documentation|docs|instructions)\b"
    r"|\bwhat(?:'s| is| are) (?:the|your) (?:rules?|steps|process|limits?|requirements?)\b"
    r"|\b(?:eligible|allowed) (?:for|to)\b",
    re.IGNORECASE,
)
_NEGATION = r"\b(?:do not|don't|dont|did not|didn't|never|not|without)\b(?:\W+\w+){0,3}?\W+"
_NEGATED_ACTION = {
    "refund_request": (r"refund(?:ing)?\b", "payment_issue"),
    "cancel_subscription": (r"cancel(?:l?ing)?\b", "subscription_issue"),
    "resend_invoice": (r"resend(?:ing)?\b", "invoice_request"),
    "delete_account": (r"delet(?:e|ing)\b", DEFAULT_INTENT),
    "update_billing": (r"updat(?:e|ing)\b", DEFAULT_INTENT),
    "update_email": (r"updat(?:e|ing)\b", DEFAULT_INTENT),
    "escalate_ticket": (r"escalat(?:e|ing)\b", DEFAULT_INTENT),
    "create_ticket": (
        r"(?:creat(?:e|ing)|open(?:ing)?)\W+(?:\w+\W+){0,2}ticket",
        DEFAULT_INTENT,
    ),
}


@dataclass(frozen=True)
class Route:
    intent: str
    # The intent came from an earlier turn, not from this message's wording.
    inherited: bool = False
    # This message answers our request for missing details.
    filling_details: bool = False


def route_message(
    text: str,
    *,
    previous_intent: str | None = None,
    awaiting_details: bool = False,
    has_analysis: bool = False,
) -> Route:
    entities = find_entities(text)
    if has_analysis and not entities:
        if is_knowledge_question(text):
            return Route(_knowledge_intent(text))
        return Route(
            "conversation_intelligence",
            inherited=(
                previous_intent == "conversation_intelligence" and refers_back(text)
            ),
        )

    explicit = _explicit_intent(text, has_entities=bool(entities))
    if explicit:
        return Route(suppress_negated_action(explicit, text))

    if previous_intent == "subscription_issue" and re.search(
        r"\bcancel (?:it|that|this)\b", text, re.IGNORECASE
    ):
        return Route(suppress_negated_action("cancel_subscription", text))
    if previous_intent == "invoice_request" and re.search(
        r"\bresend (?:it|that|this)\b", text, re.IGNORECASE
    ):
        return Route(suppress_negated_action("resend_invoice", text))

    supplies_details = bool(entities) or bool(re.search(AMOUNT_PATTERN, text))
    if awaiting_details and supplies_details and previous_intent in INTENTS:
        return Route(previous_intent, inherited=True, filling_details=True)

    for kind, intent in _ENTITY_READ_INTENT.items():
        if kind in entities:
            return Route(intent)

    # Topic continuity is limited to intents that cannot change anything.
    if previous_intent in READ_INTENTS and refers_back(text):
        return Route(previous_intent, inherited=True)
    if previous_intent in RETRIEVAL_INTENTS and (
        refers_back(text) or text.rstrip().endswith("?")
    ):
        return Route(previous_intent, inherited=True)
    return Route(DEFAULT_INTENT)


def find_entities(text: str) -> dict[str, str]:
    """Return the last identifier of each kind mentioned in the text."""
    found: dict[str, str] = {}
    for kind, pattern in ENTITY_PATTERNS.items():
        matches = re.findall(pattern, text, flags=re.IGNORECASE)
        if matches:
            found[kind] = matches[-1]
    return found


def refers_back(text: str) -> bool:
    return bool(_ANAPHORA.search(text))


def is_knowledge_question(text: str) -> bool:
    return bool(_KNOWLEDGE.search(text))


def suppress_negated_action(intent: str, text: str) -> str:
    """Never turn "do not refund" into a refund request."""
    rule = _NEGATED_ACTION.get(intent)
    if rule and re.search(_NEGATION + rule[0], text, re.IGNORECASE):
        return rule[1]
    return intent


def _knowledge_intent(text: str) -> str:
    lower = text.lower()
    if "api" in lower and ("auth" in lower or "key" in lower):
        return "api_authentication"
    return "knowledge_question"


def _explicit_intent(text: str, *, has_entities: bool) -> str | None:
    lower = text.lower()
    if not has_entities and is_knowledge_question(text):
        return _knowledge_intent(text)
    if "refund status" in lower:
        return "refund_status"
    if "refund" in lower:
        return "refund_request"
    if "delete" in lower and "account" in lower:
        return "delete_account"
    if "update" in lower and "billing" in lower:
        return "update_billing"
    if "update" in lower and "email" in lower:
        return "update_email"
    if "escalate" in lower and "ticket" in lower:
        return "escalate_ticket"
    if "ticket" in lower and ("create" in lower or "open" in lower):
        return "create_ticket"
    if ("recent" in lower or "last" in lower) and (
        "transaction" in lower or "charge" in lower
    ):
        return "recent_transactions"
    if (
        "customer" in lower
        and any(word in lower for word in ["profile", "record", "details"])
        and not any(
            word in lower
            for word in [
                "invoice",
                "payment",
                "charge",
                "refund",
                "subscription",
                "transaction",
            ]
        )
    ):
        return "customer_lookup"
    if "resend" in lower and "invoice" in lower:
        return "resend_invoice"
    if "invoice" in lower:
        return "invoice_request"
    if "cancel" in lower and "subscription" in lower:
        return "cancel_subscription"
    if "subscription" in lower:
        return "subscription_issue"
    if "payment" in lower or "charge" in lower:
        return "payment_issue"
    if "api" in lower and ("auth" in lower or "key" in lower):
        return "api_authentication"
    if any(word in lower for word in ["theme", "csat", "priority", "top issue"]):
        return "conversation_intelligence"
    if "billing" in lower:
        return DEFAULT_INTENT
    return None
