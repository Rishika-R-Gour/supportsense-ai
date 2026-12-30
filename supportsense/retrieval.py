from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer

from supportsense.guardrails import validate_citations

# A document must contain most of the question's meaningful terms before its
# text is shown as an answer without a language model checking it.
MINIMUM_COVERAGE = 0.6

QUERY_EXPANSIONS = {
    "auth": ["authentication", "login", "api key"],
    "bill": ["billing", "invoice", "charge"],
    "refund": ["refund", "reimbursement", "money back"],
    "slow": ["latency", "timeout", "performance"],
    "export": ["download", "csv", "report"],
}


STOPWORDS = frozenset(
    (
        "a about after all also an and any are as ask at be been before being but by can "
        "could customer customers did do does for from get give had handle handled has "
        "have her his how i if in into is it its just know let like long many may me "
        "might mention more most much must my need needs not of on one or our out over "
        "please should show so some support supportsense tell than that the their them "
        "then there these they this those ticket tickets to too us use used using very "
        "want was we were what when where which while who why will with would you your"
    ).split()
)


@dataclass(frozen=True)
class KnowledgeDocument:
    document_id: str
    title: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RetrievalHit:
    document_id: str
    title: str
    content: str
    metadata: dict[str, Any]
    keyword_rank: int | None
    semantic_rank: int | None
    fused_score: float
    rerank_score: float


@dataclass(frozen=True)
class RetrievalResponse:
    query: str
    rewritten_query: str
    hits: list[RetrievalHit]
    confidence: float
    confidence_label: str
    citations_valid: bool
    conflicts: list[str] = field(default_factory=list)


class HybridRetriever:
    """Local reference implementation of hybrid retrieval and reranking.

    The interface is intentionally backend-neutral so OpenSearch/pgvector can
    replace the local scorer without changing orchestration or evaluations.
    """

    def __init__(
        self,
        documents: Iterable[KnowledgeDocument],
        semantic_search: (
            Callable[
                [str, Sequence[KnowledgeDocument], int],
                dict[str, float],
            ]
            | None
        ) = None,
    ) -> None:
        self.documents = list(documents)
        self.semantic_search = semantic_search
        corpus = [f"{doc.title}\n{doc.content}" for doc in self.documents]
        self.vectorizer = TfidfVectorizer(
            stop_words="english",
            ngram_range=(1, 2),
            max_features=20_000,
            sublinear_tf=True,
        )
        self.matrix = (
            self.vectorizer.fit_transform(corpus)
            if corpus
            else None
        )

    def retrieve(
        self,
        query: str,
        *,
        top_k: int = 5,
        metadata_filters: dict[str, Any] | None = None,
    ) -> RetrievalResponse:
        if top_k <= 0:
            raise ValueError("top_k must be positive")
        rewritten = rewrite_query(query)
        candidate_indexes = [
            index
            for index, document in enumerate(self.documents)
            if _metadata_matches(document.metadata, metadata_filters or {})
        ]
        if not candidate_indexes or self.matrix is None:
            return RetrievalResponse(query, rewritten, [], 0, "insufficient", False, [])

        query_terms = _terms(rewritten)
        keyword_scores = {
            index: _keyword_score(query_terms, self.documents[index])
            for index in candidate_indexes
        }
        keyword_order = sorted(
            candidate_indexes, key=lambda index: keyword_scores[index], reverse=True
        )

        external_scores = (
            self.semantic_search(
                rewritten,
                [self.documents[index] for index in candidate_indexes],
                max(top_k * 4, 20),
            )
            if self.semantic_search
            else {}
        )
        if external_scores:
            semantic_scores = {
                index: external_scores.get(
                    self.documents[index].document_id,
                    0,
                )
                for index in candidate_indexes
            }
        else:
            query_vector = self.vectorizer.transform([rewritten])
            semantic_values = (
                self.matrix[candidate_indexes] @ query_vector.T
            ).toarray().ravel()
            semantic_scores = dict(
                zip(candidate_indexes, semantic_values, strict=True)
            )
        semantic_order = sorted(
            candidate_indexes, key=lambda index: semantic_scores[index], reverse=True
        )

        keyword_rank = {index: rank for rank, index in enumerate(keyword_order, 1)}
        semantic_rank = {index: rank for rank, index in enumerate(semantic_order, 1)}
        hits: list[RetrievalHit] = []
        coverages: dict[str, float] = {}
        for index in candidate_indexes:
            fused = 1 / (60 + keyword_rank[index]) + 1 / (60 + semantic_rank[index])
            coverage = _coverage(query, self.documents[index])
            rerank = fused + 0.04 * coverage + 0.02 * semantic_scores[index]
            document = self.documents[index]
            coverages[document.document_id] = coverage
            hits.append(
                RetrievalHit(
                    document_id=document.document_id,
                    title=document.title,
                    content=document.content,
                    metadata=document.metadata,
                    keyword_rank=keyword_rank[index],
                    semantic_rank=semantic_rank[index],
                    fused_score=round(fused, 6),
                    rerank_score=round(rerank, 6),
                )
            )
        hits.sort(key=lambda hit: hit.rerank_score, reverse=True)
        # Rank fusion always ranks something first, so drop documents that share
        # far fewer of the question's terms than the best match does.
        best_coverage = max(
            (coverages[hit.document_id] for hit in hits), default=0
        )
        hits = [
            hit
            for hit in hits
            if hit.rerank_score > 0.025
            and coverages[hit.document_id] >= 0.5 * best_coverage
        ][:top_k]
        confidence = _confidence(hits, query_terms)
        if best_coverage < MINIMUM_COVERAGE:
            confidence = min(confidence, 0.4)
        conflicts = _conflicting_topics(hits)
        if conflicts:
            confidence = 0
        citations = [hit.document_id for hit in hits]
        return RetrievalResponse(
            query=query,
            rewritten_query=rewritten,
            hits=hits,
            confidence=confidence,
            confidence_label=(
                "insufficient"
                if conflicts
                else "high"
                if confidence >= 0.75
                else "medium"
                if confidence >= 0.45
                else "insufficient"
            ),
            citations_valid=validate_citations(citations, set(citations)),
            conflicts=conflicts,
        )


def rewrite_query(query: str) -> str:
    normalized = " ".join(query.lower().split())
    additions: list[str] = []
    for trigger, expansions in QUERY_EXPANSIONS.items():
        if trigger in normalized:
            additions.extend(expansions)
    return " ".join(dict.fromkeys([normalized, *additions]))


def ticket_documents(dataframe) -> list[KnowledgeDocument]:
    documents: list[KnowledgeDocument] = []
    for row in dataframe.to_dict("records"):
        documents.append(
            KnowledgeDocument(
                document_id=str(row["ticket_id"]),
                title=str(row.get("subject") or row["ticket_id"]),
                content=str(row.get("ticket_text") or row.get("description") or ""),
                metadata={
                    key: _json_value(row.get(key))
                    for key in [
                        "customer_segment",
                        "priority",
                        "status",
                        "product_area",
                        "theme",
                    ]
                    if key in row
                },
            )
        )
    return documents


def grounded_ticket_answer(
    response: RetrievalResponse,
    *,
    source: str = "ticket",
) -> dict[str, Any]:
    if response.confidence_label == "insufficient" or not response.hits:
        return {
            "answer": "I could not find enough matching ticket evidence.",
            "citations": [],
            "confidence": response.confidence,
            "abstained": True,
        }
    # Tickets are listed by subject. Documentation is quoted, because a title
    # alone does not answer a policy or how-to question.
    lines = [
        (
            f"{best_passage(response.query, hit.content)} [{hit.document_id}]"
            if source == "knowledge"
            else f"{hit.title} [{hit.document_id}]"
        )
        for hit in response.hits[:3]
    ]
    heading = (
        "From the support documentation:"
        if source == "knowledge"
        else "Most relevant ticket evidence:"
    )
    citations = [hit.document_id for hit in response.hits[:3]]
    if not validate_citations(citations, {hit.document_id for hit in response.hits}):
        return {
            "answer": "Citation validation failed.",
            "citations": [],
            "confidence": 0,
            "abstained": True,
        }
    return {
        "answer": f"{heading}\n" + "\n".join(lines),
        "citations": citations,
        "confidence": response.confidence,
        "abstained": False,
    }


def _terms(text: str) -> set[str]:
    return {
        term
        for term in re.findall(r"[a-z0-9_]{3,}", text.lower())
        if term not in {"the", "and", "for", "with", "this", "that"}
    }


def _keyword_score(terms: set[str], document: KnowledgeDocument) -> float:
    text = f"{document.title} {document.content}".lower()
    return sum((2 if term in document.title.lower() else 1) * text.count(term) for term in terms)


def stem(word: str) -> str:
    """Fold common English endings so "exports" matches "export"."""
    value = word.lower()
    for suffix in ("ings", "ing", "ies", "ed", "es", "s"):
        if value.endswith(suffix) and len(value) - len(suffix) >= 3:
            value = value[: -len(suffix)] + ("y" if suffix == "ies" else "")
            break
    if len(value) > 3 and value[-1] == value[-2] and value[-1] not in "ls":
        value = value[:-1]
    return value.removesuffix("e") if len(value) > 3 else value


def text_stems(text: str) -> set[str]:
    return {stem(word) for word in re.findall(r"[a-z0-9_]{2,}", text.lower())}


def content_stems(text: str) -> dict[str, str]:
    """Map each meaningful word in a question to its stem."""
    return {
        word: stem(word)
        for word in re.findall(r"[a-z0-9_]{3,}", text.lower())
        if word not in STOPWORDS
    }


def best_passage(query: str, content: str, limit: int = 300) -> str:
    """Quote short documents whole, otherwise the sentence closest to the question."""
    whole = " ".join(content.split())
    if len(whole) <= limit:
        return whole
    sentences = [
        item.strip()
        for item in re.split(r"(?<=[.!?])\s+|\n+", content)
        if item.strip()
    ]
    if not sentences:
        return ""
    wanted = set(content_stems(query).values())
    best = max(sentences, key=lambda item: len(wanted & text_stems(item)))
    return best if len(best) <= limit else best[: limit - 1].rstrip() + "…"


def _coverage(query: str, document: KnowledgeDocument) -> float:
    """Share of the question's meaningful terms that the document covers."""
    wanted = set(content_stems(query).values())
    if not wanted:
        return 0
    present = text_stems(f"{document.title} {document.content}")
    synonyms = {
        stem(trigger): {
            stem(word) for expansion in expansions for word in expansion.split()
        }
        for trigger, expansions in QUERY_EXPANSIONS.items()
    }
    return sum(
        term in present or bool(synonyms.get(term, set()) & present)
        for term in wanted
    ) / len(wanted)


def _metadata_matches(metadata: dict[str, Any], filters: dict[str, Any]) -> bool:
    return all(
        metadata.get(key) in value if isinstance(value, (list, set, tuple))
        else metadata.get(key) == value
        for key, value in filters.items()
    )


def _confidence(hits: list[RetrievalHit], query_terms: set[str]) -> float:
    if not hits:
        return 0
    top = hits[0]
    coverage_component = min(1, max(0, (top.rerank_score - top.fused_score) / 0.06))
    margin = (
        top.rerank_score - hits[1].rerank_score
        if len(hits) > 1
        else top.rerank_score
    )
    score = 0.25 + 0.55 * coverage_component + min(0.2, max(0, margin * 5))
    if not query_terms:
        score = 0
    return round(min(1, score), 3)


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, float) and math.isnan(value):
        return None
    if isinstance(value, np.generic):
        return value.item()
    return value


def _conflicting_topics(hits: list[RetrievalHit]) -> list[str]:
    policies: dict[str, set[str]] = {}
    for hit in hits:
        topic = hit.metadata.get("topic")
        value = hit.metadata.get("policy_value")
        if topic and value is not None:
            policies.setdefault(str(topic), set()).add(str(value))
    return sorted(topic for topic, values in policies.items() if len(values) > 1)
