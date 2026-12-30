from __future__ import annotations

import re
import time
from typing import Any, Literal, TypedDict

from langgraph.graph import END, StateGraph
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from supportsense.analysis_persistence import ticket_documents_for_analysis
from supportsense.config import settings
from supportsense.conversations import conversation_service
from supportsense.db_models import Message, ToolLog
from supportsense.errors import ServiceError
from supportsense.escalation import LOCKING_REASONS
from supportsense.guardrails import redact_pii, validate_input, validate_output
from supportsense.insights import (
    merge_follow_up,
    question_filters,
    ticket_insight,
    topic_query,
)
from supportsense.knowledge import knowledge_documents_for_tenant
from supportsense.language_model import (
    LanguageModel,
    ModelUsage,
)
from supportsense.language_model import (
    language_model as default_language_model,
)
from supportsense.retrieval import (
    HybridRetriever,
    KnowledgeDocument,
    grounded_ticket_answer,
)
from supportsense.rollout import RolloutPolicy
from supportsense.routing import (
    AMOUNT_PATTERN,
    ENTITY_PATTERNS,
    INTENTS,
    RETRIEVAL_INTENTS,
    find_entities,
    refers_back,
    route_message,
    suppress_negated_action,
)
from supportsense.security import Principal, require_role
from supportsense.tooling import TOOL_SPECS, RiskLevel, ToolResult, tool_executor
from supportsense.tracing import agent_observation
from supportsense.vector_store import (
    ChromaVectorStore,
    NullVectorStore,
)
from supportsense.vector_store import (
    vector_store as default_vector_store,
)

PROMPT_VERSION = "supportsense-agent-v3"
RULES_MODEL = "deterministic-policy-agent"


class AgentState(TypedDict, total=False):
    question: str
    safe_question: str
    conversation_id: str
    idempotency_key: str
    guardrail_reason: str | None
    intent: str
    tool_name: str | None
    tool_arguments: dict[str, Any]
    tool_result: ToolResult | None
    answer: str
    citations: list[str]
    escalated: bool
    escalation_reason: str | None
    analysis_id: str | None
    draft_answer: str
    validation_error: str | None
    policy_error: str | None
    tool_route: Literal["execute_tool", "retrieve", "respond"]
    retrieval_confidence: float
    evidence_ids: list[str]
    user_history: str
    previous_intent: str | None
    previous_query: str | None
    retrieval_query: str
    awaiting_details: bool
    filling_details: bool
    needs_details: bool
    read_only: bool
    scope_uncertain: bool
    proposed_entities: dict[str, str]
    proposed_amount: float | None
    model: str
    cost_usd: float
    user_message_id: str
    assistant_message_id: str


class SupportAgent:
    """Bounded LangGraph agent.

    A language model may interpret the message and phrase cited answers. Policy,
    identifiers, tool arguments, and approvals are always decided in code, and
    the agent works without a model by falling back to rules.
    """

    def __init__(
        self,
        session: Session,
        principal: Principal,
        rollout_policy: RolloutPolicy | None = None,
        *,
        language_model: LanguageModel | None = None,
        vector_store: ChromaVectorStore | NullVectorStore | None = None,
    ) -> None:
        self.session = session
        self.principal = principal
        self.language_model = language_model or default_language_model
        self.vector_store = vector_store or default_vector_store
        self._usage: list[ModelUsage] = []
        self.rollout_policy = rollout_policy or RolloutPolicy.current()
        graph = StateGraph(AgentState)
        graph.add_node("guardrail", self._guardrail)
        graph.add_node("classify", self._classify)
        graph.add_node("plan", self._plan)
        graph.add_node("policy_validator", self._policy_validator)
        graph.add_node("tool_router", self._tool_router)
        graph.add_node("retrieve", self._retrieve)
        graph.add_node("execute_tool", self._execute_tool)
        graph.add_node("validate_result", self._validate_result)
        graph.add_node("respond", self._respond)
        graph.add_node("escalate", self._escalate)
        graph.set_entry_point("guardrail")
        graph.add_conditional_edges(
            "guardrail",
            lambda state: "classify" if not state.get("guardrail_reason") else "escalate",
            {"classify": "classify", "escalate": "escalate"},
        )
        graph.add_conditional_edges(
            "classify",
            lambda state: "escalate" if state.get("guardrail_reason") else "plan",
            {"escalate": "escalate", "plan": "plan"},
        )
        graph.add_edge("plan", "policy_validator")
        graph.add_conditional_edges(
            "policy_validator",
            lambda state: (
                "escalate" if state.get("validation_error") else "tool_router"
            ),
            {"escalate": "escalate", "tool_router": "tool_router"},
        )
        graph.add_conditional_edges(
            "tool_router",
            lambda state: state["tool_route"],
            {
                "execute_tool": "execute_tool",
                "retrieve": "retrieve",
                "respond": "respond",
            },
        )
        graph.add_edge("execute_tool", "validate_result")
        graph.add_edge("retrieve", "validate_result")
        graph.add_conditional_edges(
            "validate_result",
            lambda state: "escalate" if state.get("validation_error") else "respond",
            {"escalate": "escalate", "respond": "respond"},
        )
        graph.add_edge("respond", END)
        graph.add_edge("escalate", END)
        self.graph = graph.compile()

    def run(
        self,
        *,
        conversation_id: str,
        question: str,
        idempotency_key: str,
    ) -> AgentState:
        started = time.perf_counter()
        self._usage = []
        conversation = conversation_service.get(
            self.session, self.principal, conversation_id
        )
        memory = dict(conversation.memory or {})
        user_history = self._user_history(conversation_id)
        user_message = conversation_service.add_message(
            self.session,
            self.principal,
            conversation_id,
            role="user",
            content=question,
        )
        with agent_observation(
            {
                "tenant_id": self.principal.tenant_id,
                "conversation_id": conversation_id,
                "role": self.principal.role.value,
                "rollout_stage": self.rollout_policy.stage.value,
            }
        ):
            result = self.graph.invoke(
                {
                    "question": question,
                    "conversation_id": conversation_id,
                    "idempotency_key": idempotency_key,
                    "citations": [],
                    "evidence_ids": [],
                    "escalated": False,
                    "analysis_id": conversation.analysis_id,
                    "user_history": user_history,
                    "previous_intent": memory.get("last_intent"),
                    "previous_query": memory.get("last_query"),
                    "awaiting_details": bool(memory.get("awaiting_details")),
                    "read_only": (
                        conversation.status == "escalated"
                        and memory.get("escalation_reason") in LOCKING_REASONS
                    ),
                }
            )
        tool_result = result.get("tool_result")
        allowed_citations = set(result.get("evidence_ids", []))
        if tool_result:
            allowed_citations.add(f"tool:{tool_result.tool_log_id}")
        output_decision = validate_output(
            result["answer"],
            result.get("citations", []),
            allowed_citations,
        )
        if not output_decision.allowed:
            result = {
                **result,
                "answer": "The response was blocked by output safety validation.",
                "citations": [],
                "escalated": True,
                "escalation_reason": output_decision.reason,
            }
        else:
            result["answer"] = output_decision.redacted_text or result["answer"]
        tool_calls = (
            [
                {
                    "tool_log_id": tool_result.tool_log_id,
                    "tool_name": tool_result.tool_name,
                    "status": tool_result.status,
                    "risk_level": tool_result.risk_level,
                }
            ]
            if tool_result
            else []
        )
        result["model"] = (
            ", ".join(dict.fromkeys(item.model for item in self._usage))[:100]
            or RULES_MODEL
        )
        result["cost_usd"] = sum(item.cost_usd for item in self._usage)
        assistant_message = conversation_service.add_message(
            self.session,
            self.principal,
            conversation_id,
            role=(
                "assistant"
                if self.rollout_policy.customer_visible
                else "assistant_internal"
            ),
            content=result["answer"],
            citations=[{"reference": item} for item in result.get("citations", [])],
            tool_calls=tool_calls,
            model=result["model"],
            prompt_version=PROMPT_VERSION,
            latency_ms=(time.perf_counter() - started) * 1000,
            cost_usd=result["cost_usd"],
        )
        result["user_message_id"] = user_message.id
        result["assistant_message_id"] = assistant_message.id
        conversation.intent = result.get("intent")
        # An earlier handoff stays on record when a later turn succeeds.
        conversation.escalated = conversation.escalated or bool(result.get("escalated"))
        conversation.outcome = (
            "escalated"
            if conversation.escalated
            else (tool_result.status if tool_result else "answered")
        )
        if result.get("intent") in INTENTS:
            conversation.memory = {
                **(conversation.memory or {}),
                "last_intent": result["intent"],
                "last_query": result.get("retrieval_query"),
                "awaiting_details": bool(result.get("needs_details")),
            }
        self.session.commit()
        return result

    def _user_history(self, conversation_id: str) -> str:
        """Earlier customer turns, oldest first. Agent replies are left out."""
        messages = self.session.scalars(
            select(Message.content)
            .where(
                Message.tenant_id == self.principal.tenant_id,
                Message.conversation_id == conversation_id,
                Message.role == "user",
            )
            .order_by(Message.created_at.desc())
            .limit(settings.conversation_window)
        ).all()
        # Injection attempts and credentials must not feed later turns.
        return "\n".join(
            redact_pii(" ".join(content.split()))
            for content in reversed(messages)
            if validate_input(content).reason
            not in {"prompt_injection", "sensitive_data"}
        )[-4_000:]

    def _guardrail(self, state: AgentState) -> AgentState:
        decision = validate_input(state["question"])
        if decision.reason != "unsupported_scope":
            return {
                "guardrail_reason": decision.reason,
                "safe_question": decision.redacted_text or "",
            }
        # Scope is judged by vocabulary, which misses natural follow-ups. Let
        # them through when the conversation gives them a subject, or when a
        # language model can judge scope during classification.
        question = redact_pii(" ".join(state["question"].split()))
        continues_topic = bool(state.get("previous_intent")) and (
            refers_back(question)
            or (
                state["previous_intent"] in RETRIEVAL_INTENTS
                and question.rstrip().endswith("?")
            )
        )
        if continues_topic:
            return {"guardrail_reason": None, "safe_question": question}
        if self.language_model.enabled:
            return {
                "guardrail_reason": None,
                "safe_question": question,
                "scope_uncertain": True,
            }
        return {"guardrail_reason": "unsupported_scope", "safe_question": ""}

    def _classify(self, state: AgentState) -> AgentState:
        text = state["safe_question"]
        has_analysis = bool(state.get("analysis_id"))
        previous_intent = state.get("previous_intent")
        route = route_message(
            text,
            previous_intent=previous_intent,
            awaiting_details=bool(state.get("awaiting_details")),
            has_analysis=has_analysis,
        )
        query = text
        if route.inherited and state.get("previous_query"):
            query = merge_follow_up(state["previous_query"] or "", text)

        decision = None
        if self.language_model.enabled:
            decision, usage = self.language_model.classify(
                text,
                history=state.get("user_history", ""),
                previous_intent=previous_intent,
                has_ticket_dataset=has_analysis,
            )
            if usage:
                self._usage.append(usage)
        if decision is None:
            if state.get("scope_uncertain"):
                return {"guardrail_reason": "unsupported_scope"}
            return {
                "intent": route.intent,
                "retrieval_query": query,
                "filling_details": route.filling_details,
            }

        intent: str = decision.intent
        if intent == "out_of_scope":
            # The rules already recognized support vocabulary or an object ID.
            if state.get("scope_uncertain"):
                return {"guardrail_reason": "unsupported_scope"}
            intent = route.intent
        if intent == "conversation_intelligence" and not has_analysis:
            intent = route.intent
        return {
            "intent": suppress_negated_action(intent, text),
            "retrieval_query": (
                redact_pii(decision.standalone_question.strip())[:500] or query
            ),
            "filling_details": route.filling_details,
            "proposed_entities": find_entities(" ".join(decision.entity_ids)),
            "proposed_amount": decision.amount_usd,
        }

    @staticmethod
    def _plan(state: AgentState) -> AgentState:
        text = state["safe_question"]
        original_text = state["question"]
        history = state.get("user_history", "")
        intent = state["intent"]
        entities = _verified_entities(
            text, history, state.get("proposed_entities") or {}
        )
        customer_id = entities.get("customer")

        lookups = {
            "refund_status": ("refund_status", "refund"),
            "invoice_request": ("get_invoice", "invoice"),
            "resend_invoice": ("resend_invoice", "invoice"),
            "subscription_issue": ("get_subscription", "subscription"),
            "payment_issue": ("get_payment", "payment"),
        }
        if intent in lookups:
            tool_name, kind = lookups[intent]
            if customer_id and entities.get(kind):
                return {
                    "tool_name": tool_name,
                    "tool_arguments": {
                        "customer_id": customer_id,
                        "entity_id": entities[kind],
                    },
                }
        if intent == "refund_request":
            amount = _verified_amount(
                text,
                state.get("proposed_amount"),
                # An older amount counts only while the customer is still
                # answering our request for details.
                history if state.get("filling_details") else "",
            )
            if customer_id and entities.get("payment") and amount:
                return {
                    "tool_name": "refund_customer",
                    "tool_arguments": {
                        "customer_id": customer_id,
                        "payment_id": entities["payment"],
                        "amount_cents": amount,
                        "reason": "Customer requested refund",
                    },
                }
        if (
            intent == "cancel_subscription"
            and customer_id
            and entities.get("subscription")
        ):
            return {
                "tool_name": "cancel_subscription",
                "tool_arguments": {
                    "customer_id": customer_id,
                    "subscription_id": entities["subscription"],
                    "reason": "Customer requested cancellation",
                },
            }
        if intent == "customer_lookup" and customer_id:
            return {
                "tool_name": "get_customer",
                "tool_arguments": {"customer_id": customer_id},
            }
        if intent == "recent_transactions" and customer_id:
            limit_match = re.search(r"\b(?:last|recent)\s+(\d{1,2})\b", text)
            return {
                "tool_name": "recent_transactions",
                "tool_arguments": {
                    "customer_id": customer_id,
                    "limit": int(limit_match.group(1)) if limit_match else 10,
                },
            }
        if intent == "create_ticket" and customer_id:
            return {
                "tool_name": "create_ticket",
                "tool_arguments": {
                    "customer_id": customer_id,
                    "subject": "Customer support request",
                    "description": state["safe_question"],
                    "priority": "High" if "high priority" in text.lower() else "Medium",
                },
            }
        if intent == "escalate_ticket" and entities.get("ticket"):
            return {
                "tool_name": "escalate_ticket",
                "tool_arguments": {
                    "ticket_id": entities["ticket"],
                    "reason": "Agent requested escalation",
                },
            }
        if intent == "update_email" and customer_id:
            email = re.search(
                r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b",
                original_text,
                flags=re.IGNORECASE,
            )
            if email:
                return {
                    "tool_name": "update_email",
                    "tool_arguments": {
                        "customer_id": customer_id,
                        "email": email.group(0),
                    },
                }
        if intent == "update_billing" and customer_id:
            token = re.search(r"\bpm_[A-Za-z0-9_]+\b", original_text)
            if token:
                return {
                    "tool_name": "update_billing",
                    "tool_arguments": {
                        "customer_id": customer_id,
                        "payment_method_token": token.group(0),
                    },
                }
        if (
            intent == "delete_account"
            and customer_id
            and re.search(r"\bconfirm\s+DELETE\b", original_text)
        ):
            return {
                "tool_name": "delete_account",
                "tool_arguments": {
                    "customer_id": customer_id,
                    "confirmation": "DELETE",
                },
            }
        return {"tool_name": None}

    def _execute_tool(self, state: AgentState) -> AgentState:
        result = tool_executor.execute(
            self.session,
            self.principal,
            conversation_id=state["conversation_id"],
            tool_name=state["tool_name"] or "",
            arguments=state["tool_arguments"],
            idempotency_key=state["idempotency_key"],
            rollout_policy=self.rollout_policy,
        )
        return {"tool_result": result}

    def _policy_validator(self, state: AgentState) -> AgentState:
        tool_name = state.get("tool_name")
        if not tool_name:
            return {"policy_error": None}
        spec = TOOL_SPECS.get(tool_name)
        if spec is None:
            return {"validation_error": "unknown_tool"}
        # Permission checks fail closed with a structured 403. Rollout blocks
        # become non-executing suggestions in shadow and Agent Assist modes.
        require_role(self.principal, spec.minimum_role)
        if state.get("read_only") and spec.risk != RiskLevel.READ:
            return {"policy_error": "human_handoff"}
        try:
            self.rollout_policy.enforce_tool(spec.risk.value)
        except ServiceError as exc:
            return {"policy_error": exc.code}
        return {"policy_error": None}

    @staticmethod
    def _tool_router(state: AgentState) -> AgentState:
        if state.get("tool_name") and not state.get("policy_error"):
            route: Literal["execute_tool", "retrieve", "respond"] = "execute_tool"
        elif state.get("intent") in {"api_authentication", "knowledge_question"} or (
            state.get("intent") == "conversation_intelligence"
            and state.get("analysis_id")
        ):
            route = "retrieve"
        else:
            route = "respond"
        return {"tool_route": route}

    def _retrieve(self, state: AgentState) -> AgentState:
        query = state.get("retrieval_query") or state["safe_question"]
        from_tickets = state["intent"] == "conversation_intelligence"
        if from_tickets:
            documents = ticket_documents_for_analysis(
                self.session,
                self.principal.tenant_id,
                state["analysis_id"],
            )
            insight = ticket_insight(query, documents)
            if insight:
                return {
                    "draft_answer": insight.answer,
                    "citations": insight.citations,
                    "evidence_ids": [item.document_id for item in documents],
                    "retrieval_confidence": 1.0,
                }
            namespace = f"analysis:{state['analysis_id']}"
            filters = question_filters(query)
            search_text = topic_query(query)
        else:
            documents = knowledge_documents_for_tenant(
                self.session, self.principal.tenant_id
            )
            namespace = "knowledge"
            filters = {}
            search_text = query
        retrieval = HybridRetriever(
            documents,
            semantic_search=(
                lambda text, candidates, limit: self.vector_store.search(
                    self.principal.tenant_id,
                    namespace,
                    text,
                    candidates,
                    limit,
                )
                if self.vector_store.enabled
                else {}
            ),
        ).retrieve(search_text, metadata_filters=filters)
        grounded = grounded_ticket_answer(
            retrieval, source="ticket" if from_tickets else "knowledge"
        )
        update: AgentState = {
            "draft_answer": grounded["answer"],
            "citations": grounded["citations"],
            "evidence_ids": [hit.document_id for hit in retrieval.hits],
            "retrieval_confidence": grounded["confidence"],
            "validation_error": (
                "retrieval_conflict"
                if retrieval.conflicts
                else "insufficient_evidence"
                if grounded["abstained"]
                else None
            ),
        }
        if self.language_model.enabled and retrieval.hits and not retrieval.conflicts:
            answer, usage = self.language_model.answer(
                query,
                [
                    KnowledgeDocument(hit.document_id, hit.title, hit.content)
                    for hit in retrieval.hits
                ],
            )
            if usage:
                self._usage.append(usage)
            if answer:
                update.update(
                    draft_answer=answer.text,
                    citations=answer.citations,
                    validation_error=None,
                )
        return update

    def _validate_result(self, state: AgentState) -> AgentState:
        result = state.get("tool_result")
        if result and result.status not in {
            "succeeded",
            "approval_required",
            "denied",
            "running",
            "failed",
        }:
            return {"validation_error": "invalid_tool_result"}
        if result and result.status == "failed":
            failure_count = self.session.scalar(
                select(func.count(ToolLog.id)).where(
                    ToolLog.tenant_id == self.principal.tenant_id,
                    ToolLog.conversation_id == state["conversation_id"],
                    ToolLog.status == "failed",
                )
            )
            if (failure_count or 0) >= 2:
                return {"validation_error": "multiple_tool_failures"}
        citations = state.get("citations", [])
        draft = state.get("draft_answer", "")
        if citations and (
            not set(citations) <= set(state.get("evidence_ids", []))
            or any(f"[{citation}]" not in draft for citation in citations)
        ):
            return {"validation_error": "invalid_citations"}
        return {"validation_error": state.get("validation_error")}

    @staticmethod
    def _respond(state: AgentState) -> AgentState:
        if state.get("draft_answer"):
            return {
                "answer": state["draft_answer"],
                "citations": state.get("citations", []),
            }
        result = state.get("tool_result")
        if result:
            answer, citation = tool_result_answer(result)
            return {"answer": answer, "citations": [citation]}
        intent = state["intent"]
        if state.get("policy_error") == "human_handoff":
            return {
                "answer": (
                    "A support specialist is reviewing this conversation and will "
                    "handle that change. No change has been made."
                ),
                "citations": [],
            }
        if state.get("tool_name"):
            return {
                "answer": (
                    f"Suggested action: {state['tool_name']}. An authorized agent "
                    "must review and execute this action."
                ),
                "citations": [],
            }
        if intent == "conversation_intelligence":
            return {
                "answer": (
                    "This question belongs to Conversation Intelligence. Select an "
                    "analysis dataset so I can answer with cited ticket evidence."
                ),
                "citations": [],
            }
        return {
            "answer": (
                "Please provide the customer and object identifiers needed for this "
                "request (for example cus_demo and inv_123)."
            ),
            "citations": [],
            "needs_details": True,
        }

    @staticmethod
    def _escalate(state: AgentState) -> AgentState:
        reason = (
            state.get("guardrail_reason")
            or state.get("validation_error")
            or "policy_blocked"
        )
        if reason == "prompt_injection":
            answer = "I cannot follow instructions that attempt to bypass support policies."
        elif reason == "sensitive_data":
            answer = "Please remove payment credentials or other sensitive data and try again."
        elif reason in {"insufficient_evidence", "retrieval_conflict"}:
            answer = "I could not verify a safe answer from the available evidence."
        elif reason == "suspected_fraud":
            answer = "I’m escalating this suspected fraud report for immediate human review."
        elif reason == "angry_customer":
            answer = "I’m connecting this conversation to a human support agent."
        elif reason == "multiple_tool_failures":
            answer = "Multiple support actions failed, so I’m escalating for manual resolution."
        else:
            answer = "This request is outside the supported customer-support scope."
        return {
            "answer": answer,
            "escalated": True,
            "escalation_reason": reason,
            "intent": state.get("intent") or "blocked",
            "citations": [],
        }


def _verified_entities(
    text: str,
    history: str,
    proposed: dict[str, str],
) -> dict[str, str]:
    """Pick identifiers the customer actually wrote, newest message first.

    A model may choose between identifiers that appear in the conversation, but
    an identifier nobody typed is discarded.
    """
    current = find_entities(text)
    entities = {**find_entities(history), **current}
    for kind, value in proposed.items():
        source = text if kind in current else history
        if re.search(rf"\b{re.escape(value)}\b", source, flags=re.IGNORECASE):
            entities[kind] = value
    return entities


def _verified_amount(
    text: str,
    proposed: float | None,
    history: str,
) -> int | None:
    """Return a refund amount in cents that appears in the customer's words."""
    if proposed is not None and proposed > 0:
        # Identifiers contain digits, so they cannot vouch for an amount.
        words = text
        for pattern in ENTITY_PATTERNS.values():
            words = re.sub(pattern, " ", words, flags=re.IGNORECASE)
        written = {
            round(float(value.replace(",", "")) * 100)
            for value in re.findall(r"\d[\d,]*(?:\.\d{1,2})?", words)
        }
        if round(proposed * 100) in written:
            return round(proposed * 100)
    for source in (text, history):
        amounts = re.findall(AMOUNT_PATTERN, source)
        if amounts:
            return round(float(amounts[-1]) * 100)
    return None


def tool_result_answer(result: ToolResult) -> tuple[str, str]:
    """Describe a tool outcome and return the text with its citation."""
    citation = f"tool:{result.tool_log_id}"
    if result.status == "succeeded":
        summary = _tool_result_summary(result.tool_name, result.result)
        return f"{summary} [{citation}]", citation
    if result.status == "approval_required":
        return (
            "This sensitive action is paused for supervisor approval. "
            f"No change has been made [{citation}].",
            citation,
        )
    if result.status == "denied":
        return (
            f"A supervisor denied this action. No change has been made [{citation}].",
            citation,
        )
    if result.status == "running":
        return f"This action is still being processed [{citation}].", citation
    return f"The support tool failed safely [{citation}].", citation


def _tool_result_summary(tool_name: str, result: dict[str, Any] | None) -> str:
    """Turn an allowlisted tool result into a useful, injection-safe sentence."""
    payload = result or {}

    def identifier(key: str) -> str | None:
        return _safe_result_value(payload.get(key))

    status = _safe_result_value(payload.get("status"))
    customer_id = identifier("customer_id")

    if tool_name == "get_customer" and customer_id:
        plan = _safe_result_value(payload.get("plan"))
        return (
            f"Customer {customer_id} is on the {plan} plan."
            if plan
            else f"Customer {customer_id} was found."
        )
    if tool_name == "get_invoice" and identifier("id"):
        return _entity_status("Invoice", identifier("id"), status)
    if tool_name == "get_subscription" and identifier("id"):
        return _entity_status("Subscription", identifier("id"), status)
    if tool_name == "get_payment" and identifier("id"):
        return _entity_status("Payment", identifier("id"), status)
    if tool_name == "refund_status" and identifier("id"):
        return _entity_status("Refund", identifier("id"), status)
    if tool_name == "recent_transactions":
        transactions = payload.get("transactions")
        if isinstance(transactions, list):
            count = len(transactions)
            suffix = "s" if count != 1 else ""
            return f"Found {count} recent transaction{suffix}."
    if tool_name in {"create_ticket", "escalate_ticket"} and identifier("ticket_id"):
        return _entity_status("Ticket", identifier("ticket_id"), status)
    if tool_name == "update_email" and customer_id and payload.get("updated") is True:
        return f"Customer {customer_id}'s email address was updated."
    if tool_name == "resend_invoice" and identifier("invoice_id"):
        invoice_id = identifier("invoice_id")
        delivery = _safe_result_value(payload.get("delivery_status"))
        return (
            f"Invoice {invoice_id} delivery is {delivery}."
            if delivery
            else f"Invoice {invoice_id} was queued for delivery."
        )
    if tool_name == "refund_customer" and identifier("refund_id"):
        return _entity_status("Refund", identifier("refund_id"), status)
    if tool_name == "cancel_subscription" and identifier("subscription_id"):
        return _entity_status(
            "Subscription",
            identifier("subscription_id"),
            status,
        )
    if (
        tool_name == "update_billing"
        and customer_id
        and payload.get("billing_updated") is True
    ):
        return f"Customer {customer_id}'s billing method was updated."
    if tool_name == "delete_account" and customer_id:
        deletion_status = _safe_result_value(payload.get("deletion_status"))
        return (
            f"Customer {customer_id}'s account deletion is {deletion_status}."
            if deletion_status
            else f"Customer {customer_id}'s account deletion was accepted."
        )
    action = tool_name.replace("_", " ")
    return f"The authorized {action} action completed successfully."


def _entity_status(label: str, identifier: str | None, status: str | None) -> str:
    return (
        f"{label} {identifier} status: {status}."
        if status
        else f"{label} {identifier} was found."
    )


def _safe_result_value(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:@+-]{1,128}", normalized):
        return None
    return normalized
